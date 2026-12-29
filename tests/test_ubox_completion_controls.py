"""Additional controls for UBox completion boundaries and delivery."""
import unittest
from contextlib import closing
from unittest.mock import AsyncMock, Mock, patch

from trailcam_smtp_bridge import cloud_api
from trailcam_smtp_bridge.camera import ubox_relay
from trailcam_smtp_bridge.camera_telemetry import init_telemetry
from trailcam_smtp_bridge.cloud_intake import Intake, init_intake
from trailcam_smtp_bridge.cloud_providers import camera_key
from trailcam_smtp_bridge.event_queue import open_queue
from . import test_ubox_completion as completion_fixture
from .test_multi_provider import SHARED_UID
from .test_ubox_photo import PHOTO_CONFIG, T, PhotoWorkerFixture, device

SECOND_UID = 'SYNTHETIC-SECOND-01'
SECOND_KEY = camera_key('ubox', SECOND_UID)


def second_device(active):
    return {'device_uid': SECOND_UID, 'device_pwd': 'synthetic-only',
            'dynamic_info': {'latest_active_utc': active, 'battery': 82, 'signal': 5}}


class CompletionControlTests(PhotoWorkerFixture):
    prepare = completion_fixture.CompletionTests.prepare
    add_record = completion_fixture.CompletionTests.add_record
    same_hint = completion_fixture.CompletionTests.same_hint
    followup = completion_fixture.CompletionTests.followup

    def test_boundary_same_photo(self):
        self.same_hint(False, 60)

    def test_boundary_same_video(self):
        self.same_hint(True, 60)

    def newer_media_does_not_cover_older_hint(self, video):
        self.prepare(video)
        self.add_record(60, video)
        hint = T + 59
        self.worker((T, T - 60), (T + 60, hint))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 60,)])
        self.add_record(59, video)
        self.worker((T + 120, hint), (T + 240, hint))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 59,), (T + 60,)])
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(self.sent.call_count, 2)

    def test_newer_media_does_not_cover_older_photo_hint(self):
        self.newer_media_does_not_cover_older_hint(False)

    def test_newer_media_does_not_cover_older_video_hint(self):
        self.newer_media_does_not_cover_older_hint(True)

    def same_hint_failed_refresh(self, video):
        self.prepare(video)
        self.add_record(59, video)
        hint = T + 59
        self.fail_refresh_after_session = True
        self.worker((T, T - 60), (T + 60, hint))
        self.fail_refresh_after_session = False
        self.worker((T + 120, hint), (T + 240, hint), (T + 360, hint))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(hint,)])
        self.assertEqual(self.sent.call_count, 1)
        self.assertEqual(len(self.sessions), 1)

    def test_same_photo_failed_refresh(self):
        self.same_hint_failed_refresh(False)

    def test_same_video_failed_refresh(self):
        self.same_hint_failed_refresh(True)

    def test_refresh_only_hint_restart_and_telemetry(self):
        captured = {}
        worker = self.worker

        def observing_worker(*cycles, **kwargs):
            result = worker(*cycles, **kwargs)
            if cycles == ((T + 180, T + 10),):
                captured['state'] = self.rows(
                    'SELECT baseline_active_utc,pending_active_utc,more_clips FROM ubox_intake')
                captured['downloads'] = self.rows('SELECT sd_time FROM downloads')
                captured['telemetry'] = self.rows(
                    'SELECT observed_utc,latest_active_utc FROM camera_telemetry')
            return result

        self.worker = observing_worker
        self.followup(False, False)
        baseline, pending, more = captured['state'][0]
        self.assertLess(baseline, T + 183)
        self.assertEqual((pending, more), (T + 183, 1))
        self.assertEqual(captured['downloads'], [(T + 10,)])
        self.assertEqual(captured['telemetry'], [(T + 188, T + 183)])

    def followup_two_routes(self, video):
        self.prepare(video)
        config = PHOTO_CONFIG if not video else PHOTO_CONFIG.replace(
            'media_mode = "photo"', 'media_mode = "video_jpeg"')
        self.config.write_text(config, encoding='utf-8')
        self.worker((T, T - 60), (T + 60, T + 10))
        self.add_record(10, video)

        def link(*args):
            from . import test_ubox_intake as video_fixture
            peer = video_fixture.WorkerTests.link(self, *args) if video else self.link(*args)
            close = peer.close

            def finish():
                self.add_record(183, video)
                self.now = T + 186
                return close()

            peer.close = finish
            return peer

        async def refresh(*args, **kwargs):
            self.now = T + 188
            return [device(T + 183)]

        self.refresh.reset_mock()
        self.refresh.side_effect = refresh
        with patch.object(ubox_relay, 'socket', side_effect=link):
            self.worker((T + 180, T + 10))
        self.refresh.side_effect = self.list_devices
        self.worker((T + 240, T + 183), (T + 360, T + 183),
                    (T + 480, T + 183), (T + 600, T + 183))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 183,)])
        self.assertEqual(len(self.sessions), 3)
        self.assertEqual(self.sent.call_count, 4)
        routes = self.rows('SELECT itemid,route_name,state FROM event_routes ORDER BY itemid,route_name')
        self.assertEqual(len(routes), 4)
        self.assertEqual({row[1] for row in routes}, {'archive_a', 'archive_b'})
        self.assertEqual({row[2] for row in routes}, {'accepted'})
        prefix = 'ubox-sd-' if video else 'ubox-photo-'
        self.assertEqual({row[0] for row in routes},
                         {f'{prefix}{T + 10}', f'{prefix}{T + 183}'})

    def test_followup_photo_two_routes(self):
        self.followup_two_routes(False)

    def test_followup_video_two_routes(self):
        self.followup_two_routes(True)


class RefreshDeferTests(unittest.IsolatedAsyncioTestCase):
    async def test_refresh_defers_only_named_activity_and_keeps_all_telemetry(self):
        from tempfile import TemporaryDirectory
        from pathlib import Path
        with TemporaryDirectory() as folder:
            queue = Path(folder) / 'queue.sqlite3'
            first = device(T + 183)
            second = second_device(T + 183)
            refresh = AsyncMock(return_value=[first, second])
            on_devices = Mock()
            with closing(open_queue(queue)) as db:
                init_intake(db, [camera_key('ubox', SHARED_UID), SECOND_KEY], T)
                init_telemetry(db)
                intake = Intake(
                    db, [camera_key('ubox', SHARED_UID), SECOND_KEY], provider='ubox',
                    discover=None, api_error=cloud_api.ApiError,
                    refresh_devices=refresh, on_devices=on_devices,
                )
                intake.session = ('synthetic-session', [])
                with patch('time.time', return_value=T + 188):
                    result = await intake.refresh_now(
                        defer_activity_for=camera_key('ubox', SHARED_UID))
                self.assertEqual(result, [first, second])
                refresh.assert_awaited_once_with('synthetic-session')
                args = on_devices.call_args.args
                self.assertEqual(args[0], [first, second])
                self.assertEqual(args[1], T + 188)
                self.assertEqual(args[2], set())
                self.assertEqual(args[3], camera_key('ubox', SHARED_UID))
                history = db.execute(
                    'SELECT camera_uid,observed_utc,latest_active_utc FROM camera_telemetry_history '
                    'ORDER BY camera_uid').fetchall()
                self.assertEqual(history, [
                    (SECOND_KEY, T + 188, T + 183),
                    (camera_key('ubox', SHARED_UID), T + 188, T + 183),
                ])


if __name__ == '__main__':
    unittest.main()
