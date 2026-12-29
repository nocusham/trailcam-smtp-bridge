"""Offline UBox originals through the regular worker, KCP and simulated SMTP."""
import json
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from trailcam_smtp_bridge.event_queue import open_queue
from trailcam_smtp_bridge.sd_photo_evidence import new_photo_candidates
from trailcam_smtp_bridge.service_download import delivery_hold
from trailcam_smtp_bridge.ubox_download import select_unprocessed_clips
from .test_dl04_original import HD, data_frames, metadata
from .test_dl04_sd import page
from .test_multi_provider import BASE_NOW as T, MIXED_CONFIG, UBOX_KEY, UBOX_ROUTE
from .test_sd_photo_evidence import add_cleanup, add_event, add_mark, photo
from .test_ubox_intake import UBoxWorkerFixture, video
from .test_ubox_relay import ClipRelay

LABELLED = UBOX_ROUTE.replace('ubox_archive', 'labelled').replace('ubox-archive@', 'labelled@')
CONFIG = (MIXED_CONFIG.replace('provider = "ubox"', 'provider = "ubox"\nmedia_mode = "photo"')
          + LABELLED + '[cameras.smtp_routes.image_footer]\nenabled = true\n')


class UBoxPhotoTests(UBoxWorkerFixture):
    def setUp(self):
        super().setUp()
        self.config.write_text(CONFIG, encoding='utf-8')
        self.inventory = [photo(T+10, event_type=5, src_event=5)]
        self.stamp = T+10
        self.medium = 3

    def link(self, *args):
        peer = ClipRelay(self.clock)
        peer.pages = [page(len(self.inventory), *(row.key for row in self.inventory))]
        peer.offer = metadata(HD, 'still.JPEG')
        peer.blocks = data_frames(HD, stamp=self.stamp, file_type=self.medium)
        self.sessions.append(peer)
        return peer

    def test_baseline_original_two_routes_and_idle_after_refresh(self):
        self.worker((T, T-60))
        self.directory.assert_not_awaited()
        self.post = T+95
        self.worker((T+60, T+10))
        self.assertEqual(self.rows('SELECT baseline_active_utc,pending_active_utc FROM sd_intake'), [(T+95, None)])
        self.worker((T+120, T+95), (T+300, T+95))
        self.assertEqual([peer.closed for peer in self.sessions], [1])
        self.assertFalse(self.temp_paths)
        (path, raw), = self.rows('SELECT path,metadata_json FROM downloads JOIN events USING(camera_uid,itemid)')
        self.assertEqual(Path(path).read_bytes(), HD)
        self.assertEqual(json.loads(raw), {'itemid': f'ubox-photo-{T+10}', 'et_utc': T+10, 'type': 4,
                                           'sd_event_type': 5, 'battery': 82})
        self.assertCountEqual([str(call.args[0]['To']) for call in self.sent.call_args_list],
                              ['labelled@example.invalid', 'ubox-archive@example.invalid'])
        for call in self.sent.call_args_list:
            msg = call.args[0]
            self.assertIsNone(msg['X-Trailcam-Source-Kind'])
            attachment, = msg.iter_attachments()
            body = msg.get_body().get_content()
            self.assertIn('Ereignis: Foto', body)
            self.assertIn('Auslöser: Code 5', body)
            if msg['To'] == 'labelled@example.invalid':
                self.assertNotEqual(attachment.get_payload(decode=True), HD)
                self.assertIn('ubox_shared | 5 | BAT 82% | SIG 5', body)
            else:
                self.assertEqual(attachment.get_payload(decode=True), HD)
        self.assertEqual(self.rows('SELECT state FROM events'), [('sent',)])

    def test_adjacent_originals_drain_oldest_first_across_restart(self):
        self.inventory.insert(0, photo(T+11))
        self.worker((T, T-60), (T+30, T+15), send=False)
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T+10,)])
        self.assertEqual(self.rows('SELECT more_items FROM sd_intake'), [(1,)])
        self.stamp = T+11
        self.worker((T+60, T+15))
        self.worker(*[(T+offset, T+15) for offset in (90, 120, 150, 210)])
        self.assertEqual(len(self.sessions), 2)
        self.assertEqual(self.rows('SELECT et_utc,state FROM events ORDER BY et_utc'), [(T+10, 'sent'), (T+11, 'sent')])
        self.assertEqual(self.sent.call_count, 4)
        for call in self.sent.call_args_list:
            self.assertIn('Ereignis: Foto', call.args[0].get_body().get_content())
        self.assertTrue(any('Auslöser: PIR' in call.args[0].get_body().get_content()
                            for call in self.sent.call_args_list))
        self.assertTrue(any('ubox_shared | PIR |' in call.args[0].get_body().get_content()
                            for call in self.sent.call_args_list))

    def test_video_only_and_empty_scans_consume_the_hint(self):
        self.inventory = [video(T+10)]
        self.worker((T, T), (T+60, T+10), (T+120, T+60))
        self.inventory = []
        self.worker((T+240, T+200), (T+450, T+240))
        self.assertEqual([len(peer.controls) for peer in self.sessions], [4, 4])
        self.assertEqual(self.rows('SELECT pending_active_utc,more_items,failures FROM sd_intake'), [(None, 0, 0)])
        self.sent.assert_not_called()

    def test_failed_transfer_preserves_hint_and_retries_only_when_due(self):
        self.medium = 2
        with patch('trailcam_smtp_bridge.media_evidence.MediaEvidence.observe_original') as observe:
            self.worker((T, T), (T+60, T+10), expected=1)
            (due, hint, reason), = self.rows('SELECT next_due,pending_active_utc,reason FROM sd_intake')
            self.assertEqual((hint, reason), (T+10, 'not_original'))
            self.worker((due-1, T+10))
            self.assertEqual(len(self.sessions), 1)
            observe.assert_not_called()
            self.medium = 3
            self.worker((due, T+10))
            observe.assert_called_once()
        self.assertEqual(self.rows('SELECT failures,pending_active_utc FROM sd_intake'), [(0, None)])
        self.assertEqual(self.rows('SELECT sd_time FROM downloads'), [(T+10,)])

    def test_failed_storage_does_not_confirm_or_publish_a_photo(self):
        with patch('trailcam_smtp_bridge.ubox_download.write_native', side_effect=OSError), \
                patch('trailcam_smtp_bridge.media_evidence.MediaEvidence.observe_original') as observe:
            self.worker((T, T), (T+60, T+10), expected=1)
            observe.assert_not_called()
        self.assertEqual(self.rows('SELECT failures,pending_active_utc FROM sd_intake'), [(1, T+10)])
        self.assertFalse(self.rows('SELECT itemid FROM events'))
        self.sent.assert_not_called()

    def test_each_sd_namespace_blocks_both_modes_and_same_second_conflicts_hold(self):
        with closing(open_queue(self.queue)) as db:
            with db:
                add_event(db, UBOX_KEY, f'ubox-sd-{T}', T)
                add_event(db, UBOX_KEY, f'ubox-photo-{T+1}', T+1)
                add_mark(db, UBOX_KEY, f'ubox-photo-{T+2}', T+2)
                add_cleanup(db, UBOX_KEY, f'ubox-photo-{T+3}', T+50)
            self.assertEqual(new_photo_candidates(db, UBOX_KEY, map(photo, range(T, T+5))), (photo(T+4),))
            self.assertEqual(select_unprocessed_clips(db, UBOX_KEY, map(video, range(T, T+5)),
                                                      start_utc=T, now=T+5), [video(T+4)])
            row = db.execute('SELECT camera_uid,itemid,et_utc,metadata_json,et_utc FROM events WHERE et_utc=?',
                             (T+1,)).fetchone()
            self.assertIsNone(delivery_hold(db, row))
            add_event(db, UBOX_KEY, f'ubox-sd-{T+1}', T+1)
            self.assertEqual(delivery_hold(db, row), 'ambiguous')
