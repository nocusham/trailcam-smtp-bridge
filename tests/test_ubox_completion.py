"""Offline UBox completion and activity boundary tests."""
import unittest
from unittest.mock import patch

from tests import test_ubox_intake as video_fixture
from tests.test_ubox_photo import (
    PHOTO_CONFIG, ROUTE_B, T, PhotoWorkerFixture, device, make_jpeg,
)
from trailcam_smtp_bridge.camera import ubox_relay


class CompletionTests(PhotoWorkerFixture):
    def prepare(self, video):
        config = PHOTO_CONFIG.replace(ROUTE_B, '')
        self.photos = {}
        if video:
            config = config.replace('media_mode = "photo"', 'media_mode = "video_jpeg"')
            video_fixture.WorkerTests.setUpClass()
            self.payload = video_fixture.WorkerTests.payload
            self.clips = []
            self.enterContext(patch.object(
                ubox_relay, 'socket', side_effect=lambda *a: video_fixture.WorkerTests.link(self, *a)))
        self.config.write_text(config, encoding='utf-8')

    def add_record(self, second, video):
        if video:
            self.clips.append(T + second)
        else:
            self.photos[T + second] = make_jpeg(color=(7, 8, second))

    def followup(self, video, fail_refresh):
        self.prepare(video)
        self.worker((T, T - 60), (T + 60, T + 10))
        self.assertEqual(len(self.sessions), 1)
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [])
        self.add_record(10, video)

        def link(*args):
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
            if fail_refresh:
                raise TimeoutError()
            return [device(T + 183)]

        self.refresh.reset_mock()
        self.refresh.side_effect = refresh
        with patch.object(ubox_relay, 'socket', side_effect=link):
            self.worker((T + 180, T + 10))
        self.refresh.assert_awaited()
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T + 10,)])
        self.refresh.side_effect = self.list_devices
        self.worker((T + 240, T + 183), (T + 360, T + 183), (T + 480, T + 183))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads ORDER BY sd_time'),
                         [(T + 10,), (T + 183,)])
        self.assertEqual(self.sent.call_count, 2)

    def test_followup_photo(self):
        self.followup(False, False)

    def test_followup_video(self):
        self.followup(True, False)

    def test_failed_refresh_photo(self):
        self.followup(False, True)

    def test_failed_refresh_video(self):
        self.followup(True, True)

    def same_hint(self, video, second):
        self.prepare(video)
        self.add_record(second, video)
        hint = T + second
        self.worker((T, T - 60), (T + 60, hint))
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(hint,)])
        self.worker((T + 120, hint), (T + 240, hint), (T + 360, hint))
        self.assertEqual(self.sent.call_count, 1)
        self.assertEqual(len(self.sessions), 1)

    def test_same_photo(self):
        self.same_hint(False, 59)

    def test_same_video(self):
        self.same_hint(True, 59)

    def test_control_same_photo(self):
        self.same_hint(False, 58)

    def test_control_same_video(self):
        self.same_hint(True, 58)


if __name__ == '__main__':
    unittest.main()
