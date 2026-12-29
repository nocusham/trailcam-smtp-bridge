"""Controls for the UBox timing corrections; all counterparts are synthetic."""
import unittest
from contextlib import closing
from unittest.mock import patch

from trailcam_smtp_bridge.camera import ubox_relay
from trailcam_smtp_bridge.cloud_intake import init_intake
from trailcam_smtp_bridge.download_retry import RetryPolicy
from trailcam_smtp_bridge.event_queue import open_queue
from trailcam_smtp_bridge.ubox_download import sync_ubox_activity
from . import test_ubox_intake as clips_fixture
from .test_multi_provider import BASE_NOW as T, UBOX_KEY
from .test_ubox_intake import page, video
from .test_ubox_photo import (
    PHOTO_CONFIG, ROUTE_B, PhotoWorkerFixture, device, make_jpeg,
)

VIDEO_CONFIG = PHOTO_CONFIG.replace(ROUTE_B, '').replace(
    'media_mode = "photo"', 'media_mode = "video_jpeg"')
UNSET_CONFIG = PHOTO_CONFIG.replace(ROUTE_B, '').replace('media_mode = "photo"\n', '')
STATE_COLUMNS = ('baseline_active_utc,pending_active_utc,more_clips,'
                 'next_due,last_session_utc,failures,reason')


class TimingControlTests(PhotoWorkerFixture):
    def setUp(self):
        super().setUp()
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')

    def enable_video(self):
        self.config.write_text(VIDEO_CONFIG, encoding='utf-8')
        clips_fixture.WorkerTests.setUpClass()
        self.payload = clips_fixture.WorkerTests.payload
        self.clips = [T + 10]

    def video_link(self, *args):
        return clips_fixture.WorkerTests.link(self, *args)

    def video_worker(self, *cycles, expected=0, link=None):
        with patch.object(ubox_relay, 'socket', side_effect=link or self.video_link):
            return self.worker(*cycles, expected=expected)

    def assert_hint_applied_twice_without_change(self):
        query = f'SELECT {STATE_COLUMNS} FROM ubox_intake'
        before = self.rows(query)
        with closing(open_queue(self.queue)) as db:
            init_intake(db, [UBOX_KEY], T + 68)
            self.assertEqual(db.execute(query).fetchall(), before)
            sync_ubox_activity(db, UBOX_KEY, device(T + 63), T + 68)
            once = db.execute(query).fetchall()
            sync_ubox_activity(db, UBOX_KEY, device(T + 63), T + 68)
            twice = db.execute(query).fetchall()
        self.assertEqual(once, before)
        self.assertEqual(twice, before)

    def test_photo_followup_after_close_control_and_duplicate_hint(self):
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60))

        def link(*args):
            peer = self.link(*args)
            close = peer.close

            def finish():
                self.now = T + 62
                result = close()
                self.photos[T + 63] = make_jpeg(color=(7, 8, 9))
                return result

            peer.close = finish
            return peer

        async def refresh(*args, **kwargs):
            self.now = T + 68
            return [device(T + 63)]

        self.refresh.side_effect = refresh
        with patch.object(ubox_relay, 'socket', side_effect=link):
            self.worker((T + 60, T + 10))
        self.refresh.side_effect = self.list_devices
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.assertEqual(self.rows('SELECT pending_active_utc,more_clips FROM ubox_intake'),
                         [(T + 63, 1)])
        self.assert_hint_applied_twice_without_change()
        self.worker((T + 120, T + 63), (T + 240, T + 63), (T + 360, T + 63))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 63,)])
        self.assertEqual(self.sent.call_count, 2)
        self.assertEqual(len(self.sessions), 2)

    def test_video_followup_after_close_control_and_duplicate_hint(self):
        self.enable_video()
        self.worker((T, T - 60))

        def link(*args):
            peer = self.video_link(*args)
            close = peer.close

            def finish():
                self.now = T + 62
                result = close()
                self.clips.append(T + 63)
                return result

            peer.close = finish
            return peer

        async def refresh(*args, **kwargs):
            self.now = T + 68
            return [device(T + 63)]

        self.refresh.side_effect = refresh
        self.video_worker((T + 60, T + 10), link=link)
        self.refresh.side_effect = self.list_devices
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.assertEqual(self.rows('SELECT pending_active_utc,more_clips FROM ubox_intake'),
                         [(T + 63, 1)])
        self.assert_hint_applied_twice_without_change()
        self.video_worker((T + 120, T + 63), (T + 240, T + 63), (T + 360, T + 63))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 63,)])
        self.assertEqual(self.sent.call_count, 2)
        self.assertEqual(len(self.sessions), 2)

    def test_photo_hint_survives_failed_refresh(self):
        self.photos = {T + 10: make_jpeg()}
        self.fail_refresh_after_session = True

        def link(*args):
            peer = self.link(*args)
            close = peer.close

            def finish():
                self.now = T + 66
                result = close()
                self.photos[T + 63] = make_jpeg(color=(7, 8, 9))
                return result

            peer.close = finish
            return peer

        self.worker((T, T - 60))
        with patch.object(ubox_relay, 'socket', side_effect=link):
            self.worker((T + 60, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.fail_refresh_after_session = False
        self.worker((T + 120, T + 63), (T + 240, T + 63))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 63,)])
        self.assertEqual(self.sent.call_count, 2)

    def test_video_hint_survives_failed_refresh(self):
        self.enable_video()
        self.fail_refresh_after_session = True

        def link(*args):
            peer = self.video_link(*args)
            close = peer.close

            def finish():
                self.now = T + 66
                result = close()
                self.clips.append(T + 63)
                return result

            peer.close = finish
            return peer

        self.worker((T, T - 60))
        self.video_worker((T + 60, T + 10), link=link)
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.fail_refresh_after_session = False
        self.video_worker((T + 120, T + 63), (T + 240, T + 63))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 63,)])
        self.assertEqual(self.sent.call_count, 2)

    def test_video_recheck_control_without_photo_backlog(self):
        self.enable_video()
        self.worker((T, T - 60))
        self.video_worker((T + 60, T + 10))
        self.video_worker((T + 1060, T + 1010))
        self.clips.append(T + 1010)
        self.video_worker((T + 1180, T + 1010), (T + 1300, T + 1010), (T + 1420, T + 1010))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 1010,)])
        self.assertEqual(self.sent.call_count, 2)
        self.assertEqual(len(self.sessions), 3)

    def test_video_recheck_preserves_photo_backlog_for_mode_return(self):
        self.enable_video()

        def link(*args):
            peer = self.video_link(*args)
            peer.pages = [page(len(self.clips) + 1, (T + 9, 65535, 4, 1),
                               *(video(stamp).key for stamp in self.clips))]
            return peer

        self.worker((T, T - 60))
        self.video_worker((T + 60, T + 10), (T + 1060, T + 1010), link=link)
        self.clips.append(T + 1010)
        self.video_worker((T + 1180, T + 1010), link=link)
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 1010,)])
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.photos = {T + 9: make_jpeg()}
        self.rows_override = [(T + 9, 65535, 4, 1)]
        self.worker((T + 1300, T + 1010), (T + 1420, T + 1010))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 9,), (T + 10,), (T + 1010,)])
        self.assertEqual(self.sent.call_count, 3)

    def test_photo_recheck_with_old_clip_preserves_both_mode_backlogs(self):
        self.photos = {T + 10: make_jpeg()}
        self.rows_override = [(T + 9, 8, 4, 1), (T + 10, 65535, 4, 1)]
        self.worker((T, T - 60), (T + 60, T + 10), (T + 1060, T + 1010))
        self.photos[T + 1010] = make_jpeg(color=(7, 8, 9))
        self.rows_override.append((T + 1010, 65535, 4, 1))
        self.worker((T + 1180, T + 1010), (T + 1300, T + 1010))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 1010,)])
        self.assertEqual(self.rows('SELECT more_clips FROM ubox_intake'), [(1,)])
        self.assertEqual(self.sent.call_count, 2)
        self.enable_video()
        self.clips = [T + 9]
        self.video_worker((T + 1400, T + 1010), (T + 1520, T + 1010))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 9,), (T + 10,), (T + 1010,)])
        self.assertEqual(self.sent.call_count, 3)

    def test_video_recheck_restart_anchor_and_permanently_missing_clip(self):
        self.enable_video()
        self.worker((T, T - 60))
        self.video_worker((T + 60, T + 10), (T + 1060, T + 1010))
        query = 'SELECT pending_active_utc,more_clips,next_due FROM ubox_intake'
        self.assertEqual(self.rows(query), [(T + 1010, 1, T + 1180)])
        with closing(open_queue(self.queue)) as db:
            init_intake(db, [UBOX_KEY], T + 1070)
            self.assertEqual(db.execute(query).fetchall(), [(T + 1010, 1, T + 1180)])
        self.video_worker((T + 1180, T + 1010))
        self.assertEqual(self.rows('SELECT pending_active_utc,next_due FROM ubox_intake'),
                         [(T + 1010, T + 1300)])
        self.video_worker((T + 1300, T + 1010))
        settled = len(self.sessions)
        self.assertEqual(self.rows('SELECT pending_active_utc,more_clips FROM ubox_intake'),
                         [(None, 0)])
        self.video_worker((T + 1420, T + 1010), (T + 1600, T + 1010))
        self.assertEqual(len(self.sessions), settled)
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.assertEqual(self.sent.call_count, 1)

    def test_photo_failure_backoff_restart_and_unset_mode(self):
        self.photos = {T + 10: make_jpeg(), T + 11: make_jpeg(color=(7, 8, 9))}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.directory.side_effect = TimeoutError()
        self.worker((T + 120, T + 10), expected=1)
        due, = self.rows('SELECT next_due FROM ubox_intake')[0]
        self.assertEqual(self.rows('SELECT failures,reason FROM ubox_intake'),
                         [(1, 'photo_relay_timeout')])
        with closing(open_queue(self.queue)) as db:
            init_intake(db, [UBOX_KEY], T + 121)
            self.assertEqual(db.execute('SELECT next_due,failures,reason FROM ubox_intake').fetchall(),
                             [(due, 1, 'photo_relay_timeout')])
        self.worker((due, T + 10), expected=1)
        second_due, = self.rows('SELECT next_due FROM ubox_intake')[0]
        self.assertEqual(second_due, due + RetryPolicy().delay(2))
        self.directory.side_effect = None
        before = len(self.sessions)
        self.config.write_text(VIDEO_CONFIG, encoding='utf-8')
        self.worker((second_due - 1, T + 10), (second_due, T + 10))
        self.config.write_text(UNSET_CONFIG, encoding='utf-8')
        self.worker((second_due + 60, T + 10))
        self.assertEqual(len(self.sessions), before)
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')
        self.worker((second_due + 120, T + 10), (second_due + 240, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 11,)])
        self.assertEqual(self.sent.call_count, 2)

    def test_legacy_video_transport_retry_waits_then_delivers_once(self):
        self.enable_video()
        self.worker((T, T - 60))
        with closing(open_queue(self.queue)) as db, db:
            db.execute('''UPDATE ubox_intake SET baseline_active_utc=?,pending_active_utc=?,
                          more_clips=0,last_session_utc=?,next_due=?,first_failure=?,
                          last_failure=?,failures=1,reason='relay_timeout' WHERE camera_uid=?''',
                       (T + 70, T + 10, T + 60, T + 660, T + 60, T + 60, UBOX_KEY))
        self.video_worker((T + 659, T + 70))
        self.assertEqual(len(self.sessions), 0)
        self.video_worker((T + 660, T + 70), (T + 780, T + 70))
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.assertEqual(self.sent.call_count, 1)


if __name__ == '__main__':
    unittest.main()
