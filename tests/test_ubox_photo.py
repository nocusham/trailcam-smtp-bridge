"""Offline UBox original-photo intake: real worker, in-memory KCP relay, stub SMTP.

All counterparts are simulated at the system boundaries (cloud, relay, SMTP); the
production path selection, type-3 checks, deduplication and storage/delivery
decisions are the real code. Synthetic data only.
"""
import hashlib
import io
import json
import stat
import struct
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timezone
from ipaddress import IPv4Address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from trailcam_smtp_bridge import cloud_api, route_state, trailcam_service, ubox_download as intake
from trailcam_smtp_bridge.camera import CameraError, Reason, Recording, Stage, ubox_relay
from trailcam_smtp_bridge.camera_smtp import load_profiles
from trailcam_smtp_bridge.cloud_image import validate_original
from trailcam_smtp_bridge.cloud_intake import init_intake
from trailcam_smtp_bridge.cloud_providers import camera_key
from trailcam_smtp_bridge.download_retry import RetryPolicy
from trailcam_smtp_bridge.event_queue import open_queue
from trailcam_smtp_bridge.health_alerts import AlertSettings
from trailcam_smtp_bridge.media_evidence import CONFIRMED, UNKNOWN, MediaEvidence
from trailcam_smtp_bridge.queue_download import store_download
from trailcam_smtp_bridge.sd_photo_evidence import EvidenceStatus, assess_photo_candidates
from trailcam_smtp_bridge.sd_photo_selection import select_photo_candidates
from trailcam_smtp_bridge.service_download import delivery_hold, is_ubox_sd_photo
from .test_dl04_relay import Clock
from .test_dl04_sd import page
from .test_multi_provider import BASE_NOW as T, DAY, SHARED_UID, UBOX_KEY, _make_jpeg_bytes, _private_file
from .test_ubox_relay import FIRST, SECOND, PhotoRelay, make_jpeg, offer, photo_block, reply

ROUTE_A = """[[cameras.smtp_routes]]
name = "archive_a"
host = "smtp.example.invalid"
security = "tls"
from = "sender@example.invalid"
to = "a@example.invalid"
username = "sender@example.invalid"
password_env = "SMTP_PASSWORD"
mode = "single"
limit = 1
"""
ROUTE_B = ROUTE_A.replace('archive_a', 'archive_b').replace('a@example.invalid', 'b@example.invalid')

PHOTO_CONFIG = f"""timezone = "UTC"
[retention]
enabled = true
sent_image_hours = 24

[[cameras]]
name = "ubox_photo"
provider = "ubox"
uid = "{SHARED_UID}"
enabled = true
media_mode = "photo"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
{ROUTE_A}{ROUTE_B}"""


def device(active):
    return {'device_uid': SHARED_UID, 'device_pwd': 'synthetic-only',
            'dynamic_info': {'latest_active_utc': active, 'battery': 82, 'signal': 5}}


def photo_row(stamp):
    return Recording(stamp, 65535, 4, 4, 1)


def photo_name_for(stamp):
    prefix = datetime.fromtimestamp(stamp, timezone.utc).strftime('%Y%m%d_%H%M%S')
    return f'{prefix}_65535_PH.JPG'.encode('ascii')


def photo_meta(stamp):
    ident = f'ubox-photo-{stamp}'
    return ident, json.dumps({'itemid': ident, 'et_utc': stamp, 'type': 4})


class WorkerPhotoRelay(PhotoRelay):
    """Serves the requested stamp's type-3 offer and blocks from a photo mapping."""

    def __init__(self, clock, photos, rows=None):
        super().__init__(clock, data=b'')
        self.photos = dict(photos)
        if rows is None:
            rows = [(s, 65535, 4, 1) for s in sorted(self.photos)]
        self.pages = [page(len(rows), *rows)]

    def respond(self, messages):
        if messages is self.after:
            code, = struct.unpack_from('<I', self.controls[-1], 12)
            if code == 260:
                stamp = struct.unpack_from('<I', self.controls[-1], 24)[0]
                data = self.photos[stamp]
                messages = [reply(261, offer(data, name=photo_name_for(stamp)))]
            elif code == 262:
                stamp = struct.unpack_from('<I', self.controls[-1], 20)[0]
                data = self.photos[stamp]
                count = max(1, (len(data) + 1199) // 1200)
                messages = [reply(263, photo_block(i, count, i * 1200, data[i * 1200:(i + 1) * 1200],
                                                   stamp=stamp, pad=(i == count - 1)), 0x1000004)
                            for i in range(count)]
        super().respond(messages)


class PhotoDueTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = self.root / 'queue.sqlite3'
        self.db = self.enterContext(closing(open_queue(self.queue)))
        init_intake(self.db, [UBOX_KEY], T)
        self.profile = load_profiles(_private_file(self.root / 'config.toml', PHOTO_CONFIG))[0]
        self.routes = self.profile.selected()

    def test_due_requires_pending_hint_and_ignores_clip_series_flag(self):
        db = self.db
        self.assertFalse(intake.ubox_photo_due(db, UBOX_KEY, T + 120, routes=self.routes))
        with db:
            db.execute('UPDATE ubox_intake SET more_clips=1 WHERE camera_uid=?', (UBOX_KEY,))
        self.assertFalse(intake.ubox_photo_due(db, UBOX_KEY, T + 120, routes=self.routes))
        with db:
            db.execute('UPDATE ubox_intake SET pending_active_utc=? WHERE camera_uid=?', (T + 10, UBOX_KEY))
        self.assertTrue(intake.ubox_photo_due(db, UBOX_KEY, T + 120, routes=self.routes))
        # The 30 s session gap is reserved before network I/O and after a session.
        with db:
            db.execute('UPDATE ubox_intake SET last_session_utc=? WHERE camera_uid=?', (T + 100, UBOX_KEY))
        self.assertFalse(intake.ubox_photo_due(db, UBOX_KEY, T + 120, routes=self.routes))
        self.assertTrue(intake.ubox_photo_due(db, UBOX_KEY, T + 131, routes=self.routes))

    def test_first_hint_baselines_and_unchanged_hint_never_wakes(self):
        db = self.db
        intake.sync_ubox_activity(db, UBOX_KEY, device(T - 60), T)
        self.assertFalse(intake.ubox_photo_due(db, UBOX_KEY, T + 120, routes=self.routes))
        for stamp in (T - 60, T - 70, None):
            intake.sync_ubox_activity(db, UBOX_KEY, device(stamp), T + 60)
            self.assertFalse(intake.ubox_photo_due(db, UBOX_KEY, T + 120, routes=self.routes))
        intake.sync_ubox_activity(db, UBOX_KEY, device(T + 10), T + 60)
        self.assertTrue(intake.ubox_photo_due(db, UBOX_KEY, T + 120, routes=self.routes))


class PhotoEvidenceAndDedupTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = self.root / 'queue.sqlite3'
        self.db = self.enterContext(closing(open_queue(self.queue)))
        init_intake(self.db, [UBOX_KEY], T)

    def test_ubox_photo_identity_is_exact_evidence_and_blocks_both_directions(self):
        db = self.db
        stamp = T + 10
        ident, raw = photo_meta(stamp)
        payload = _make_jpeg_bytes()
        with db:
            route_state.create_event(db, UBOX_KEY, ident, stamp, raw,
                                     [('archive_a', 'a@example.invalid')])
            db.execute('INSERT INTO downloads VALUES (?,?,?,?,?,?,?,?)',
                       (UBOX_KEY, ident, stamp, 'x', hashlib.sha256(payload).hexdigest(),
                        len(payload), 64, 48))
        candidate = photo_row(stamp)
        other = photo_row(stamp + 1)
        statuses = assess_photo_candidates(db, UBOX_KEY, [candidate, other])
        self.assertEqual([s.status for s in statuses],
                         [EvidenceStatus.ALREADY_EVIDENCED, EvidenceStatus.NO_RELEVANT_EVIDENCE])
        # The retained photo receipt also blocks the later clip path for this second.
        clips = intake.select_unprocessed_clips(db, UBOX_KEY, [Recording(stamp, 8, 4, 4, 1),
                                                               Recording(stamp + 1, 8, 4, 4, 1)],
                                                start_utc=T, now=T + 60)
        self.assertEqual([r.start_time for r in clips], [stamp + 1])

    def test_photo_receipt_survives_metadata_pruning_as_exact(self):
        db = self.db
        stamp = T + 10
        ident, raw = photo_meta(stamp)
        with db:
            route_state.create_event(db, UBOX_KEY, ident, stamp, raw,
                                     [('archive_a', 'a@example.invalid')])
            db.execute('INSERT INTO downloads VALUES (?,?,?,?,?,?,?,?)',
                       (UBOX_KEY, ident, stamp, 'x', 'y', 1, 1, 1))
            db.execute('INSERT INTO delivery_marks VALUES (?,?,?,?,?)',
                       (UBOX_KEY, ident, 'a@example.invalid', stamp, stamp + 5))
        # Remove the download row; the consistent automatic identity stays exact.
        with db:
            db.execute('DELETE FROM downloads WHERE camera_uid=? AND itemid=?', (UBOX_KEY, ident))
        (status,) = assess_photo_candidates(db, UBOX_KEY, [photo_row(stamp)])
        self.assertEqual(status.status, EvidenceStatus.ALREADY_EVIDENCED)
        clips = intake.select_unprocessed_clips(db, UBOX_KEY, [Recording(stamp, 8, 4, 4, 1)],
                                                start_utc=T, now=T + 60)
        self.assertEqual(clips, [])

    def test_conflicting_photo_identity_is_unclear_not_released(self):
        db = self.db
        stamp = T + 10
        ident, raw = photo_meta(stamp)
        with db:
            route_state.create_event(db, UBOX_KEY, ident, stamp, raw,
                                     [('archive_a', 'a@example.invalid')])
            db.execute('INSERT INTO downloads VALUES (?,?,?,?,?,?,?,?)',
                       (UBOX_KEY, ident, stamp + 30, 'x', 'y', 1, 1, 1))
        (status,) = assess_photo_candidates(db, UBOX_KEY, [photo_row(stamp)])
        self.assertEqual(status.status, EvidenceStatus.UNCLEAR_OR_CONFLICTING)


class PhotoDeliveryHoldTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.queue = self.root / 'queue.sqlite3'
        self.db = self.enterContext(closing(open_queue(self.queue)))
        init_intake(self.db, [UBOX_KEY], T)

    def add_photo(self, stamp):
        ident, raw = photo_meta(stamp)
        with self.db:
            route_state.create_event(self.db, UBOX_KEY, ident, stamp, raw,
                                     [('archive_a', 'a@example.invalid')])
            self.db.execute('INSERT INTO downloads VALUES (?,?,?,?,?,?,?,?)',
                            (UBOX_KEY, ident, stamp, 'x', 'y', 1, 1, 1))
        return ident, raw

    def test_adjacent_proven_photos_do_not_block_each_other(self):
        first = self.add_photo(T + 10)
        second = self.add_photo(T + 11)
        self.assertIsNone(delivery_hold(self.db, (UBOX_KEY, first[0], T + 10, first[1], T + 10)))
        self.assertIsNone(delivery_hold(self.db, (UBOX_KEY, second[0], T + 11, second[1], T + 11)))

    def test_same_second_conflicts_unknown_and_manual_still_block(self):
        ident, raw = self.add_photo(T + 10)
        with self.db:
            self.db.execute("INSERT INTO events VALUES (?,?,?,?,'pending','{}')",
                            (UBOX_KEY, 'conflict', T + 10, raw))
        self.assertEqual(delivery_hold(self.db, (UBOX_KEY, ident, T + 10, raw, T + 10)), 'ambiguous')
        # A manual-looking or mismatched identity never gets the exact-second path.
        self.assertFalse(is_ubox_sd_photo({'type': 4}, UBOX_KEY, 'free-id', T + 10, T + 10))
        self.assertFalse(is_ubox_sd_photo({'type': 1}, UBOX_KEY, f'ubox-photo-{T + 10}', T + 10, T + 10))
        self.assertFalse(is_ubox_sd_photo({'type': 4, 'source_kind': 'video_derived'}, UBOX_KEY,
                                          f'ubox-photo-{T + 10}', T + 10, T + 10))
        self.assertFalse(is_ubox_sd_photo({'type': 4}, 'ucon:x', f'ubox-photo-{T + 10}', T + 10, T + 10))


class PhotoWorkerFixture(unittest.TestCase):
    """Shared worker harness: fixture and helpers only, no test methods.

    Test classes inherit from this fixture so regression modules can reuse the
    harness without re-running every parent test method.
    """

    def setUp(self):
        intake._reset_close_uncertain()
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _private_file(self.root / 'config.toml', PHOTO_CONFIG)
        self.queue = self.root / 'queue.sqlite3'
        self.media = self.root / 'media'
        self.media.mkdir(mode=0o700)
        self.now = T
        self.active = T - 60
        self.ticks = []
        self.photos = {}
        self.rows_override = None
        self.sent = Mock()
        self.refresh = AsyncMock(side_effect=self.list_devices)
        self.directory = AsyncMock(return_value=(FIRST, SECOND))
        self.clock = Clock()
        self.sessions = []
        self.fail_refresh = False
        self.fail_refresh_after_session = False
        self.post = None
        self.enterContext(patch('time.time', side_effect=lambda: self.now))
        self.enterContext(patch('time.time_ns', side_effect=lambda: self.now * 10**9))
        self.enterContext(patch('asyncio.sleep', side_effect=self.advance))
        self.enterContext(patch('httpx.AsyncClient'))
        self.enterContext(patch('trailcam_smtp_bridge.ucon_auth.read_credentials',
                                side_effect=lambda interactive, provider: (provider, 'synthetic')))
        self.enterContext(patch('trailcam_smtp_bridge.camera_smtp.read_secret_values',
                                return_value={'SMTP_PASSWORD': 'synthetic'}))
        self.enterContext(patch.object(cloud_api, 'open_session', side_effect=self.open_session))
        self.enterContext(patch.object(cloud_api, 'list_devices', self.refresh))
        self.enterContext(patch('trailcam_smtp_bridge.mail_message.send_message', self.sent))
        self.enterContext(patch.object(intake.p4p_relay, 'discover_relay_endpoints', self.directory))
        self.enterContext(patch.object(ubox_relay, 'socket', side_effect=self.link))
        self.enterContext(patch.object(ubox_relay, 'monotonic', self.clock))
        self.enterContext(patch.object(IPv4Address, 'is_global', True))

    async def open_session(self, client, account, password, *, provider):
        return cloud_api.ProviderSession(provider, {'scope': provider},
                                         'https://portal-uni.ubianet.com'), [device(self.active)]

    async def list_devices(self, client, session, *, provider):
        if self.fail_refresh:
            raise cloud_api.ApiError('unavailable', stage='device discovery')
        if self.fail_refresh_after_session and len(self.sessions) > 0:
            # Fail only once a relay session has opened, so the post-session
            # refresh inside _complete* is the call that fails (not the poll).
            raise cloud_api.ApiError('unavailable', stage='device discovery')
        return [device(self.post if self.post is not None else self.active)]

    async def advance(self, seconds):
        self.now, self.active = self.ticks.pop(0)

    def link(self, *args):
        link = WorkerPhotoRelay(self.clock, self.photos, rows=self.rows_override)
        self.sessions.append(link)
        return link

    def worker(self, *cycles, expected=0, send=True):
        self.now, self.active = cycles[0]
        self.ticks = list(cycles[1:])
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            rc = trailcam_service.main([
                '--config', str(self.config), '--queue-db', str(self.queue), '--output-dir', str(self.media),
                '--download', '--cycles', str(len(cycles)), *(['--send'] if send else [])])
        self.assertEqual(rc, expected, output.getvalue())
        self.assertFalse(self.ticks)
        for token in (SHARED_UID, 'synthetic-only', FIRST[0], SECOND[0]):
            self.assertNotIn(token, output.getvalue())
        return output.getvalue()

    def rows(self, query):
        with closing(open_queue(self.queue)) as db:
            return db.execute(query).fetchall()


class PhotoWorkerTests(PhotoWorkerFixture):
    def test_explicit_photo_profile_reaches_type3_and_delivers_to_two_routes(self):
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(len(self.sessions), 1)
        # One transfer and one storage; the second route is deferred by SMTP pacing.
        self.assertEqual(self.rows('SELECT itemid,sd_time FROM downloads'),
                         [(f'ubox-photo-{T + 10}', T + 10)])
        self.assertEqual(self.sent.call_count, 1)
        self.worker((T + 95, T + 10))
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.sent.call_count, 2)
        self.assertEqual(self.rows('SELECT route_name,state FROM event_routes ORDER BY route_name'),
                         [('archive_a', 'accepted'), ('archive_b', 'accepted')])
        (raw,), = self.rows('SELECT metadata_json FROM events')
        meta = json.loads(raw)
        self.assertEqual((meta['type'], meta['itemid'], meta['et_utc']),
                         (4, f'ubox-photo-{T + 10}', T + 10))
        self.assertNotIn('source_kind', meta)
        self.assertNotIn('video_derived', meta)
        for call in self.sent.call_args_list:
            msg = call.args[0]
            self.assertNotEqual(msg['X-Trailcam-Source-Kind'], 'video-derived')
            self.assertEqual([a.get_content_type() for a in msg.iter_attachments()], ['image/jpeg'])
        # Byte-identical archived original with a private mode.
        (path, digest), = self.rows('SELECT path,sha256 FROM downloads')
        data = Path(path).read_bytes()
        self.assertEqual(data, self.photos[T + 10])
        self.assertEqual(digest, hashlib.sha256(data).hexdigest())
        self.assertEqual(stat.S_IMODE(Path(path).stat().st_mode), 0o600)

    def test_unchanged_activity_and_unset_mode_never_wake(self):
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60), (T + 30, T - 60), (T + 60, T - 60))
        self.assertEqual(self.sessions, [])
        self.directory.assert_not_awaited()
        # An unset mode keeps only due legacy (video) work; no photo is stored.
        self.config.write_text(PHOTO_CONFIG.replace('media_mode = "photo"\n', ''), encoding='utf-8')
        self.worker((T + 90, T + 10))
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(0,)])
        self.assertEqual(self.rows("SELECT count(*) FROM events WHERE itemid LIKE 'ubox-photo-%'"), [(0,)])
        self.sent.assert_not_called()

    def test_series_drains_oldest_first_exactly_once_across_restart(self):
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.photos = {T + 10: make_jpeg(color=(1, 2, 3)), T + 11: make_jpeg(color=(4, 5, 6)),
                       T + 12: make_jpeg(color=(7, 8, 9))}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'), [(T + 10,)])
        self.worker((T + 120, T + 10))
        self.worker((T + 180, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 11,), (T + 12,)])
        self.assertEqual(self.sent.call_count, 3)
        # A further cycle with unchanged activity adds nothing.
        self.worker((T + 240, T + 10))
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(3,)])
        self.assertEqual(self.sent.call_count, 3)

    def test_type2_offer_and_invalid_data_publish_nothing(self):
        self.photos = {T + 10: make_jpeg()}
        original_respond = WorkerPhotoRelay.respond

        def type2(self_relay, messages):
            if messages is self_relay.after:
                code, = struct.unpack_from('<I', self_relay.controls[-1], 12)
                if code == 262:
                    stamp = struct.unpack_from('<I', self_relay.controls[-1], 20)[0]
                    data = self_relay.photos[stamp]
                    messages = [reply(263, photo_block(0, 1, 0, data, stamp=stamp, medium=2), 0x1000004)]
                    super(WorkerPhotoRelay, self_relay).respond(messages)
                    return
            original_respond(self_relay, messages)

        with patch.object(WorkerPhotoRelay, 'respond', type2):
            self.worker((T, T - 60), (T + 60, T + 10), expected=1)
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(0,)])
        self.assertEqual(self.rows('SELECT count(*) FROM events'), [(0,)])
        self.sent.assert_not_called()

    def test_failed_refresh_after_store_does_not_retrigger(self):
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.photos = {T + 10: make_jpeg()}
        # Fail only once the relay session has opened, so the post-session
        # refresh inside _complete_photo is the call that actually fails.
        self.fail_refresh_after_session = True
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(self.sent.call_count, 1)
        self.assertEqual(len(self.sessions), 1)
        # Prove the post-session refresh was attempted and failed: the session
        # opened, and the refresh mock saw calls both before and after it.
        self.assertGreaterEqual(self.refresh.await_count, 2)
        # A failed post-session refresh never re-triggers the stored photo.
        self.worker((T + 120, T + 10))
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(1,)])
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.sent.call_count, 1)

    def test_relay_failure_backoff_preserves_pending_and_recovers(self):
        self.photos = {T + 10: make_jpeg()}
        self.directory.side_effect = CameraError(Stage.OPEN, Reason.TIMEOUT)
        self.worker((T, T - 60), (T + 60, T + 10), expected=1)
        self.assertEqual(self.rows('SELECT failures,pending_active_utc,reason FROM ubox_intake'),
                         [(1, T + 10, 'photo_relay_timeout')])
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(0,)])
        self.directory.side_effect = None
        self.worker((T + 60 + RetryPolicy().delay(1), T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.assertEqual(self.rows('SELECT failures,pending_active_utc FROM ubox_intake'), [(0, None)])

    def test_per_route_acceptance_and_uncertain_protection(self):
        self.photos = {T + 10: make_jpeg()}
        accepted = []

        def flaky(msg, *args, **kwargs):
            if msg['To'] == 'b@example.invalid':
                raise TimeoutError()
            accepted.append(msg['To'])

        self.sent.side_effect = flaky
        # Route A is accepted; route B is first deferred by SMTP pacing.
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(accepted, ['a@example.invalid'])
        # Once pacing elapses, route B fails and becomes uncertain.
        self.worker((T + 95, T + 10), expected=1)
        states = dict(self.rows('SELECT route_name,state FROM event_routes'))
        self.assertEqual(states, {'archive_a': 'accepted', 'archive_b': 'uncertain'})
        # An uncertain outcome is never retried automatically; the accepted route stays protected.
        self.worker((T + 200, T + 10), expected=1)
        self.assertEqual(accepted, ['a@example.invalid'])
        self.assertEqual(dict(self.rows('SELECT route_name,state FROM event_routes')), states)
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(1,)])

    def test_video_only_inventory_bounded_recheck_ends_without_loop(self):
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        # A video-only device: the inventory holds a clip row, no photo candidate.
        self.rows_override = [(T + 10, 8, 4, 1)]
        self.photos = {}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(0,)])
        self.sent.assert_not_called()
        # The photo session is unproductive (judged by the selected mode only);
        # the clip backlog neither marks it productive nor suppresses the recheck.
        # A bounded recheck anchored to the original hint keeps the photo flag.
        self.assertEqual(self.rows('SELECT pending_active_utc,more_clips,reason FROM ubox_intake'),
                         [(T + 10, 1, 'empty_scan')])
        # The recheck runs inside the window, then ends: the anchor never moves.
        self.worker((T + 120, T + 10), (T + 180, T + 10))
        self.assertEqual(len(self.sessions), 2)
        self.worker((T + 300, T + 10))
        self.assertEqual(len(self.sessions), 3)
        self.assertEqual(self.rows('SELECT pending_active_utc FROM ubox_intake'), [(None,)])
        # Stable end state: unchanged activity never re-wakes (no loop).
        self.worker((T + 420, T + 10), (T + 600, T + 10), (T + 1200, T + 10))
        self.assertEqual(len(self.sessions), 3)
        # The clip handoff is preserved for a later video-mode switch.
        self.assertEqual(self.rows('SELECT more_clips FROM ubox_intake'), [(1,)])

    def test_mode_switch_defers_then_recovers_without_duplication(self):
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.photos = {T + 10: make_jpeg(color=(1, 2, 3)), T + 11: make_jpeg(color=(4, 5, 6))}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        # Switch to video mode: its session shares the camera-level activity hint and
        # may absorb it; the remaining photo is deferred, never lost or duplicated.
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, '').replace(
            'media_mode = "photo"', 'media_mode = "video_jpeg"'), encoding='utf-8')
        self.worker((T + 120, T + 20))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        # Switch back to photo; a fresh hint recovers the deferred original exactly once.
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.worker((T + 240, T + 200))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 11,)])
        self.worker((T + 300, T + 200))
        self.assertEqual(self.rows('SELECT count(*) FROM downloads'), [(2,)])

    def test_video_recheck_must_end(self):
        """Correction round 2: an empty video card must not recheck forever."""
        config = PHOTO_CONFIG.replace(ROUTE_B, '').replace(
            'media_mode = "photo"', 'media_mode = "video_jpeg"')
        self.config.write_text(config, encoding='utf-8')
        self.rows_override = []
        self.worker((T, T - 60), (T + 60, T + 10))
        for t in (180, 300, 420):
            self.worker((T + t, T + 10))
        before = len(self.sessions)
        for t in (540, 660, 780, 900):
            self.worker((T + t, T + 10))
        self.assertEqual(len(self.sessions), before)

    def test_followup_visible_only_after_first_close(self):
        """Correction round 2: a photo added after the first session is fetched."""
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.photos[T + 70] = make_jpeg(color=(7, 8, 9))
        self.worker((T + 120, T + 70), (T + 180, T + 70),
                    (T + 240, T + 70), (T + 1200, T + 70))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 70,)])

    def test_delayed_second_photo_on_nonempty_card(self):
        """Correction round 2: delayed visibility with old processed rows present."""
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.worker((T + 180, T + 150))
        self.photos[T + 150] = make_jpeg(color=(7, 8, 9))
        self.worker((T + 300, T + 150), (T + 420, T + 150))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 150,)])

    def test_old_video_does_not_disable_photo_intake(self):
        """Correction round 2: an old clip row must not block new photo hints."""
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.rows_override = [(T + 10, 8, 4, 1)]
        self.worker((T, T - 60), (T + 60, T + 10))
        self.photos = {T + 200: make_jpeg()}
        self.rows_override.append((T + 200, 65535, 4, 1))
        self.worker((T + 240, T + 200), (T + 360, T + 340), (T + 480, T + 460))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 200,)])

    def test_future_post_refresh_does_not_poison_baseline(self):
        """Correction round 2: a future post-refresh hint must not block real photos."""
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60))
        self.post = T + 86400
        self.worker((T + 60, T + 10))
        self.post = None
        self.photos[T + 180] = make_jpeg(color=(7, 8, 9))
        self.worker((T + 240, T + 180), (T + 360, T + 180))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 180,)])


if __name__ == '__main__':
    unittest.main()
