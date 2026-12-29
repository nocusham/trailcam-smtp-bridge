"""Third-round review regressions for the UBox photo/video intake.

Each test reproduces a reported failure against the real worker, controlled
clock, temporary SQLite file and simulated counterparts, then verifies the fix.
Synthetic data only; no real provider, relay, camera or SMTP connection.
"""
import unittest
from contextlib import closing
from unittest.mock import AsyncMock, patch

from trailcam_smtp_bridge import cloud_api, native_download, ubox_download
from trailcam_smtp_bridge.camera import CameraError, Reason, Stage, ubox_relay
from trailcam_smtp_bridge.event_queue import open_queue
from .test_multi_provider import UBOX_ASSIGNED_ORIGIN, UCON_ORIGIN, UCON_ROUTE
from .test_ubox_photo import (
    PHOTO_CONFIG, ROUTE_B, PhotoWorkerFixture, device,
)
from .test_multi_provider import BASE_NOW as T, SHARED_UID
from .test_ubox_relay import FIRST, make_jpeg


class IntakeReviewTests(PhotoWorkerFixture):
    def setUp(self):
        super().setUp()
        self.addCleanup(ubox_download._reset_close_uncertain)
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')

    def test_followup_during_refresh(self):
        """A hint arriving via the post-session refresh must not be absorbed."""
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60))

        async def refresh(*args, **kwargs):
            self.now = T + 64
            self.photos[T + 63] = make_jpeg(color=(7, 8, 9))
            return [device(T + 63)]

        self.refresh.side_effect = refresh
        self.worker((T + 60, T + 10))
        self.refresh.side_effect = self.list_devices
        self.worker((T + 120, T + 63), (T + 240, T + 63), (T + 360, T + 63))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 63,)])

    def test_delayed_photo_with_older_clip(self):
        """An open clip must not suppress the photo recheck for delayed visibility."""
        self.rows_override = [(T + 9, 8, 4, 1)]
        self.worker((T, T - 60), (T + 60, T + 10))
        self.photos[T + 10] = make_jpeg()
        self.rows_override.append((T + 10, 65535, 4, 1))
        self.worker((T + 180, T + 10), (T + 300, T + 10), (T + 600, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])

    def test_followup_with_older_clip(self):
        """The other mode's flag must not consume a genuine follow-up hint."""
        self.photos = {T + 10: make_jpeg()}
        self.rows_override = [(T + 9, 8, 4, 1), (T + 10, 65535, 4, 1)]
        self.worker((T, T - 60), (T + 60, T + 10))
        self.photos[T + 70] = make_jpeg(color=(7, 8, 9))
        self.rows_override.append((T + 70, 65535, 4, 1))
        self.worker((T + 120, T + 70), (T + 180, T + 70), (T + 300, T + 70))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 70,)])

    def test_echo_chain_with_older_clip(self):
        """An open clip must not turn every own-session echo into a new session."""
        self.rows_override = [(T + 9, 8, 4, 1)]
        self.worker((T, T - 60), (T + 60, T + 10))
        for t in range(180, 901, 120):
            last, = self.rows('SELECT last_session_utc FROM ubox_intake')[0]
            self.worker((T + t, last + 90))
        self.assertLess(len(self.sessions), 8)
        self.sent.assert_not_called()
        # Stable end state: further unchanged cycles add no sessions, and a
        # genuinely new hint still reaches the worker afterwards.
        settled = len(self.sessions)
        last, = self.rows('SELECT last_session_utc FROM ubox_intake')[0]
        self.worker((T + 1020, last + 90), (T + 1140, last + 90))
        self.assertEqual(len(self.sessions), settled)
        self.photos[T + 2000] = make_jpeg()
        self.rows_override.append((T + 2000, 65535, 4, 1))
        self.worker((T + 2060, T + 2000))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 2000,)])

    def test_legacy_video_retry_after_echo(self):
        """A pre-separation video retry must survive an echo-raised baseline."""
        config = self.config.read_text().replace('media_mode = "photo"',
                                                 'media_mode = "video_jpeg"')
        self.config.write_text(config, encoding='utf-8')
        self.worker((T, T - 60))
        with closing(open_queue(self.queue)) as db, db:
            changed = db.execute("""
                UPDATE ubox_intake SET baseline_active_utc=?,pending_active_utc=?,
                more_clips=0,last_session_utc=?,next_due=?,first_failure=?,
                last_failure=?,failures=1,reason='video_decode'""",
                (T + 70, T + 10, T + 60, T + 660, T + 60, T + 60))
            self.assertEqual(changed.rowcount, 1)
        self.worker((T + 659, T + 70))
        self.assertEqual(len(self.sessions), 0)
        self.worker((T + 660, T + 70))
        self.assertEqual(len(self.sessions), 1)

    def test_uncertain_ubox_close_also_blocks_ucon(self):
        """The process-wide close block must cover Ucon relay openings too."""
        self.config.write_text(self.config.read_text() + f"""


[[cameras]]
name = "ucon_camera"
provider = "ucon"
uid = "{SHARED_UID}"
enabled = true
media_mode = "photo"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
{UCON_ROUTE}""", encoding='utf-8')
        self.photos = {T + 10: make_jpeg()}

        real_link = self.link

        def link(*args):
            peer = real_link(*args)

            def failed():
                raise OSError('synthetic close')

            peer.close = failed
            return peer

        async def login(client, account, password, *, provider):
            origin = UCON_ORIGIN if provider == 'ucon' else UBOX_ASSIGNED_ORIGIN
            return cloud_api.ProviderSession(provider, {'scope': provider}, origin), [device(self.active)]

        async def events(*args, **kwargs):
            item = {'uid': SHARED_UID, 'itemid': 'test-photo', 'et_utc': T + 15, 'type': 1}
            return {'items': [item] if self.now > T else []}

        with (patch.object(cloud_api, 'open_session', side_effect=login),
              patch.object(cloud_api, 'list_cloud_events', side_effect=events),
              patch.object(ubox_relay, 'socket', side_effect=link),
              patch.object(native_download, 'discover_relays', new=AsyncMock(return_value=(FIRST,))),
              patch.object(native_download.DL04Reader, 'open',
                           side_effect=CameraError(Stage.OPEN, Reason.TIMEOUT)) as opened):
            self.worker((T, T - 60), (T + 60, T + 10), expected=1)
        self.assertEqual(len(self.sessions), 1)
        opened.assert_not_called()


if __name__ == '__main__':
    unittest.main()
