"""Regression tests for the PR #103 correction order.

Each test reproduces a reported failure mode against the real worker, controlled
clock, temporary SQLite file and simulated counterparts, then verifies the fix.
Synthetic data only; no real provider, relay, camera or SMTP connection.
"""
import json
import struct
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from trailcam_smtp_bridge import route_state, trailcam_service, ubox_download as intake
from trailcam_smtp_bridge.camera import CameraError, Reason, Stage, ubox_relay
from trailcam_smtp_bridge.cloud_providers import camera_key
from trailcam_smtp_bridge.event_queue import open_queue
from trailcam_smtp_bridge.service_download import delivery_hold, is_ubox_sd_photo
from .test_multi_provider import BASE_NOW as T, SHARED_UID, UBOX_KEY, _private_file
from .test_ubox_photo import (
    PHOTO_CONFIG, ROUTE_A, ROUTE_B, PhotoWorkerTests, device, photo_meta, photo_row,
)
from .test_ubox_relay import make_jpeg

VIDEO_CONFIG = PHOTO_CONFIG.replace('media_mode = "photo"', 'media_mode = "video_jpeg"')
UNSET_CONFIG = PHOTO_CONFIG.replace('media_mode = "photo"\n', '')


def write_config(path, text):
    path.write_text(text, encoding='utf-8')


class ModeSwitchRegressionTests(PhotoWorkerTests):
    """Correction #1: no mode may consume or wake the other mode's open work."""

    def test_photo_work_survives_video_interlude_without_new_movement(self):
        """Photo 11 must be due on return to photo mode without a fresh hint."""
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.photos = {T + 10: make_jpeg(color=(1, 2, 3)), T + 11: make_jpeg(color=(4, 5, 6))}
        # Baseline at T, then fetch photo 10 at T+60; photo 11 stays open.
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        # Switch to video at T+1200 with the unchanged hint; no clips exist.
        write_config(self.config, VIDEO_CONFIG.replace(ROUTE_B, ''))
        self.worker((T + 1200, T + 10))
        # The video branch must not absorb the photo hint or advance past photo 11.
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        # Return to photo at T+1260 with the same unchanged hint: photo 11 is due.
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.worker((T + 1260, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 11,)])
        # A later genuinely new hint fetches only the new capture.
        self.photos[T + 1300] = make_jpeg(color=(7, 8, 9))
        self.worker((T + 1320, T + 1300))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 11,), (T + 1300,)])
        # No duplicates after further idle cycles.
        self.worker((T + 1400, T + 1300))
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(3,)])

    def test_unset_mode_also_preserves_open_photo_work(self):
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.photos = {T + 10: make_jpeg(), T + 11: make_jpeg(color=(4, 5, 6))}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        write_config(self.config, UNSET_CONFIG.replace(ROUTE_B, ''))
        self.worker((T + 1200, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.worker((T + 1260, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 11,)])

    def test_video_series_flag_does_not_wake_photo_mode(self):
        """After a clip, more_clips=1 must not open a photo session."""
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.photos = {}
        # Set only the video due flag; the photo flag stays clear.
        with closing(open_queue(self.queue)) as db, db:
            db.execute('UPDATE ubox_intake SET more_clips=1 WHERE camera_uid=?', (UBOX_KEY,))
        sessions_before = len(self.sessions)
        self.worker((T + 120, T + 10))
        self.assertEqual(len(self.sessions), sessions_before)
        self.assertEqual(self.rows("SELECT count(*) FROM events WHERE itemid LIKE 'ubox-photo-%'"),
                         [(0,)])


class BoundedRecheckRegressionTests(PhotoWorkerTests):
    """Correction #2: bounded, restart-safe recheck for delayed SD visibility."""

    def test_delayed_visibility_found_by_bounded_recheck(self):
        """Empty list at T+60, photo visible from T+120: recheck must find it."""
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.photos = {T + 10: make_jpeg()}
        # Initially the inventory is empty (delayed visibility).
        self.rows_override = []
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(0,)])
        self.assertEqual(len(self.sessions), 1)
        # The photo becomes visible; the bounded recheck must find it without a
        # new activity hint.
        self.rows_override = None
        self.worker((T + 60 + intake.RECHECK_DELAY_S, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        # After success, unchanged activity never wakes again.
        sessions = len(self.sessions)
        self.worker((T + 600, T + 10), (T + 1200, T + 10))
        self.assertEqual(len(self.sessions), sessions)

    def test_followup_capture_with_own_hint_is_fetched(self):
        """Photo 70 with its own hint 70 must not be absorbed as echo."""
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.photos = {T + 10: make_jpeg(), T + 70: make_jpeg(color=(4, 5, 6))}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        # New genuine activity at T+70 arrives after the session closed.
        self.worker((T + 120, T + 70))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 70,)])

    def test_empty_card_self_echo_is_bounded(self):
        """Own-session echoes on an empty card must not loop indefinitely."""
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.rows_override = []
        self.photos = {}
        self.worker((T, T - 60), (T + 60, T + 10))
        sessions_after_first = len(self.sessions)
        # Simulate echo 90 s after each session across six 120 s cycles.
        now = T + 60
        for _ in range(6):
            now += 120
            self.worker((now, now - 30))  # echo-like hint 90 s after last session
        # Bounded: clearly fewer than one session per cycle, and it stops.
        self.assertLess(len(self.sessions) - sessions_after_first, 6)
        total = len(self.sessions)
        self.worker((now + 120, now - 30), (now + 240, now - 30))
        self.assertLessEqual(len(self.sessions) - total, 1)

    def test_implausible_future_hint_never_wakes(self):
        """A constant hint 24 h in the future must not cause sessions."""
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60))
        future = T + 24 * 3600
        for offset in (60, 120, 180, 240):
            self.worker((T + offset, future))
        self.assertEqual(self.sessions, [])
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(0,)])


class FailingCandidateRegressionTests(PhotoWorkerTests):
    """Correction #4: a permanently invalid candidate must not block the series."""

    def test_invalid_jpeg_does_not_block_next_candidate(self):
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        # Photo at T+10 is invalid JPEG data; photo at T+11 is valid.
        self.photos = {T + 10: b'\xff\xd8\xff\xe0' + bytes(64), T + 11: make_jpeg()}
        self.worker((T, T - 60), (T + 60, T + 10), expected=1)
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(0,)])
        # Exhaust the permanent-failure budget for T+10. Permanent candidate
        # errors schedule the next session after the minimum gap, not the growing
        # camera backoff, so the series drains quickly across restarts.
        now = T + 60
        for _ in range(1, intake.MAX_PHOTO_ATTEMPTS):
            now += intake.MIN_SESSION_GAP_S + 1
            self.worker((now, T + 10), expected=1)
        # Once the budget is exhausted, the next cycle skips T+10 and processes
        # the valid T+11 instead of retrying T+10 forever.
        now += intake.MIN_SESSION_GAP_S + 1
        self.worker((now, T + 10))
        stamps = [r[0] for r in self.rows('SELECT sd_time FROM downloads ORDER BY sd_time')]
        self.assertIn(T + 11, stamps)
        self.assertNotIn(T + 10, stamps)
        # No further wake attempts for the exhausted candidate.
        self.worker((now + 2000, T + 10))
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(1,)])

    def test_permanent_failure_budget_is_persisted(self):
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.photos = {T + 10: b'\xff\xd8\xff\xe0' + bytes(64), T + 11: make_jpeg()}
        self.worker((T, T - 60), (T + 60, T + 10), expected=1)
        rows = self.rows('SELECT itemid,failures,reason FROM download_retries')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], f'ubox-photo-{T + 10}')
        self.assertEqual(rows[0][2], 'download_invalid')
        # Reopening the queue preserves the budget (restart-safe).
        with closing(open_queue(self.queue)) as db:
            exhausted = intake._exhausted_photo_seconds(db, UBOX_KEY)
        self.assertNotIn(T + 10, exhausted)  # below budget yet
        now = T + 60
        for _ in range(1, intake.MAX_PHOTO_ATTEMPTS):
            now += intake.MIN_SESSION_GAP_S + 1
            self.worker((now, T + 10), expected=1)
        with closing(open_queue(self.queue)) as db:
            exhausted = intake._exhausted_photo_seconds(db, UBOX_KEY)
        self.assertIn(T + 10, exhausted)


class UncertainCloseRegressionTests(PhotoWorkerTests):
    """Correction #5: an uncertain local close blocks further relay sessions."""

    def test_oserror_from_local_close_blocks_further_sessions(self):
        write_config(self.config, PHOTO_CONFIG.replace(ROUTE_B, ''))
        self.photos = {T + 10: make_jpeg()}
        original_close = ubox_relay.socket

        class FlakyClose:
            def __init__(self, inner):
                self.inner = inner

            def __getattr__(self, name):
                return getattr(self.inner, name)

            def close(self):
                self.inner.close()
                raise OSError('simulated local close failure')

        real_link = self.link

        def flaky_link(*args):
            link = real_link(*args)
            return FlakyClose(link)

        with patch.object(ubox_relay, 'socket', side_effect=flaky_link):
            self.worker((T, T - 60), (T + 60, T + 10), expected=1)
        blocked = self.rows('SELECT reason,next_due FROM ubox_intake')
        self.assertEqual(blocked[0][0], 'local_close_uncertain')
        # No further relay session may open, even after the backoff elapses.
        sessions = len(self.sessions)
        self.worker((T + 600, T + 10), (T + 1200, T + 10))
        self.assertEqual(len(self.sessions), sessions)


class ConflictingMetadataRegressionTests(unittest.TestCase):
    """Correction #6: inconsistent UBox photo metadata must never be delivered."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = self.root / 'queue.sqlite3'
        self.db = self.enterContext(closing(open_queue(self.queue)))
        from trailcam_smtp_bridge.cloud_intake import init_intake
        init_intake(self.db, [UBOX_KEY], T)

    def add_photo(self, stamp, meta_override=None):
        ident, raw = photo_meta(stamp)
        meta = json.loads(raw)
        if meta_override:
            meta.update(meta_override)
        raw = json.dumps(meta)
        with self.db:
            route_state.create_event(self.db, UBOX_KEY, ident, stamp, raw,
                                     [('archive_a', 'a@example.invalid')])
            self.db.execute('INSERT INTO downloads VALUES (?,?,?,?,?,?,?,?)',
                            (UBOX_KEY, ident, stamp, 'x', 'y', 1, 1, 1))
        return ident, raw

    def test_float_type_is_rejected(self):
        ident, raw = self.add_photo(T + 10, {'type': 4.0})
        self.assertFalse(is_ubox_sd_photo(json.loads(raw), UBOX_KEY, ident, T + 10, T + 10))
        self.assertEqual(delivery_hold(self.db, (UBOX_KEY, ident, T + 10, raw, T + 10)),
                         'ambiguous')

    def test_float_et_utc_is_rejected(self):
        ident, raw = self.add_photo(T + 10, {'et_utc': float(T + 10)})
        self.assertFalse(is_ubox_sd_photo(json.loads(raw), UBOX_KEY, ident, T + 10, T + 10))
        self.assertEqual(delivery_hold(self.db, (UBOX_KEY, ident, T + 10, raw, T + 10)),
                         'ambiguous')

    def test_explicit_null_source_kind_is_rejected(self):
        ident, raw = self.add_photo(T + 10, {'source_kind': None})
        self.assertFalse(is_ubox_sd_photo(json.loads(raw), UBOX_KEY, ident, T + 10, T + 10))
        self.assertEqual(delivery_hold(self.db, (UBOX_KEY, ident, T + 10, raw, T + 10)),
                         'ambiguous')

    def test_extra_video_derived_is_rejected(self):
        ident, raw = self.add_photo(T + 10, {'video_derived': {'clip_path': 'x'}})
        self.assertFalse(is_ubox_sd_photo(json.loads(raw), UBOX_KEY, ident, T + 10, T + 10))
        self.assertEqual(delivery_hold(self.db, (UBOX_KEY, ident, T + 10, raw, T + 10)),
                         'ambiguous')

    def test_valid_photo_metadata_still_passes(self):
        ident, raw = self.add_photo(T + 10)
        self.assertTrue(is_ubox_sd_photo(json.loads(raw), UBOX_KEY, ident, T + 10, T + 10))
        self.assertIsNone(delivery_hold(self.db, (UBOX_KEY, ident, T + 10, raw, T + 10)))


if __name__ == '__main__':
    unittest.main()
