from unittest.mock import patch
from tests.test_ubox_photo import PhotoWorkerFixture, PHOTO_CONFIG, ROUTE_B, T, device, make_jpeg
from tests import test_ubox_intake as clips_fixture
from tests.test_ubox_intake import page, video
from trailcam_smtp_bridge.camera import ubox_relay


class TimingReviewTests(PhotoWorkerFixture):
    def setUp(self):
        super().setUp()
        self.config.write_text(PHOTO_CONFIG.replace(ROUTE_B, ''), encoding='utf-8')

    def test_followup_between_listing_and_local_close(self):
        self.photos = {T + 10: make_jpeg()}
        self.worker((T, T - 60))

        def link(*args):
            peer = self.link(*args)
            close = peer.close

            def finish():
                self.photos[T + 63] = make_jpeg(color=(7, 8, 9))
                self.now = T + 66
                return close()

            peer.close = finish
            return peer

        async def refresh(*args, **kwargs):
            self.now = T + 68
            return [device(T + 63)]

        self.refresh.side_effect = refresh
        with patch.object(ubox_relay, 'socket', side_effect=link):
            self.worker((T + 60, T + 10))
        self.refresh.assert_awaited()
        self.refresh.side_effect = self.list_devices
        self.worker((T + 120, T + 63), (T + 240, T + 63), (T + 360, T + 63))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 63,)])

    def test_video_recheck_with_stale_photo_backlog(self):
        self.config.write_text(self.config.read_text().replace(
            'media_mode = "photo"', 'media_mode = "video_jpeg"'), encoding='utf-8')
        clips_fixture.WorkerTests.setUpClass()
        self.payload = clips_fixture.WorkerTests.payload
        self.clips = [T + 10]

        def link(*args):
            peer = clips_fixture.WorkerTests.link(self, *args)
            peer.pages = [page(len(self.clips) + 1, (T + 9, 65535, 4, 1),
                               *(video(t).key for t in self.clips))]
            return peer

        with patch.object(ubox_relay, 'socket', side_effect=link):
            self.worker((T, T - 60), (T + 60, T + 10))
            self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
            self.worker((T + 1060, T + 1010))
            self.clips.append(T + 1010)
            self.worker((T + 1180, T + 1010), (T + 1300, T + 1010), (T + 1420, T + 1010))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 1010,)])
        self.assertEqual(self.sent.call_count, 2)

    def test_failed_photo_retry_does_not_wake_video(self):
        self.photos = {T + 10: make_jpeg(), T + 11: make_jpeg(color=(7, 8, 9))}
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.directory.side_effect = TimeoutError()
        self.worker((T + 120, T + 10), expected=1)
        self.directory.side_effect = None
        due, = self.rows('SELECT next_due FROM ubox_intake')[0]
        self.assertGreater(due, T + 120)
        original = self.config.read_text()
        self.config.write_text(original.replace('media_mode = "photo"',
                                                'media_mode = "video_jpeg"'), encoding='utf-8')
        before = len(self.sessions)
        self.worker((due, T + 10))
        self.assertEqual(len(self.sessions), before)
        self.config.write_text(original, encoding='utf-8')
        self.worker((due + 60, T + 10))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 11,)])

    def test_video_followup_between_listing_and_local_close(self):
        self.config.write_text(self.config.read_text().replace(
            'media_mode = "photo"', 'media_mode = "video_jpeg"'), encoding='utf-8')
        clips_fixture.WorkerTests.setUpClass()
        self.payload = clips_fixture.WorkerTests.payload
        self.clips = [T + 10]
        self.worker((T, T - 60))

        def link(*args):
            peer = clips_fixture.WorkerTests.link(self, *args)
            close = peer.close

            def finish():
                self.clips.append(T + 63)
                self.now = T + 66
                return close()

            peer.close = finish
            return peer

        async def refresh(*args, **kwargs):
            self.now = T + 68
            return [device(T + 63)]

        self.refresh.side_effect = refresh
        with patch.object(ubox_relay, 'socket', side_effect=link):
            self.worker((T + 60, T + 10))
        self.refresh.assert_awaited()
        self.refresh.side_effect = self.list_devices
        with patch.object(ubox_relay, 'socket',
                          side_effect=lambda *args: clips_fixture.WorkerTests.link(self, *args)):
            self.worker((T + 120, T + 63), (T + 240, T + 63), (T + 360, T + 63))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 63,)])
        self.assertEqual(self.sent.call_count, 2)
