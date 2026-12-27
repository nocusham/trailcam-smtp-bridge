"""Synthetic SMTP dispatch; no network, sleep or real credentials."""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from tests.route_fixtures import seed, initialize
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch
from PIL import Image
from trailcam_smtp_bridge import history_send
from trailcam_smtp_bridge.camera_smtp import Destination
from trailcam_smtp_bridge.camera_telemetry import record_history
from trailcam_smtp_bridge.history_send import send_export,preflight,eligible
from trailcam_smtp_bridge.history_receipts import camera_uncertain
from trailcam_smtp_bridge.smtp_pacing import Pacer,NANOSECONDS
from trailcam_smtp_bridge.smtp_size import message_bytes
from trailcam_smtp_bridge.smtp_transport import SafeSMTPFailure, SMTPSizeLimit
from trailcam_smtp_bridge.smtp_retry import retry_due


class HistorySendTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        self.db=sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.profile=Destination('fixture','a',True,'smtp.example.invalid',587,'starttls',
                            's@example.invalid','r@example.invalid','user','PASS','single',3,'primary')
        self.now=1000
        self.pacer=Pacer(self.db,30,clock=lambda:self.now*NANOSECONDS)
        self.send=Mock()
        self.sleeps=0

    def add(self,ident,stamp,state='pending',*,padding=0,size=(12,8),orientation=None,exif_bytes=None):
        folder=self.root/ident
        folder.mkdir()
        path=folder/'original.jpg'
        save_kwargs={}
        if exif_bytes is not None:
            save_kwargs['exif']=exif_bytes
        elif orientation is not None:
            exif=Image.Exif()
            exif[274]=orientation
            save_kwargs['exif']=exif
        Image.new('RGB',size).save(path,'JPEG',**save_kwargs)
        if padding:
            with path.open('ab') as out:
                out.write(bytes(padding))
        data=path.read_bytes()
        meta=dict(itemid=ident,et_utc=stamp,type=1)
        if state!='unknown_history':
            with self.db:
                seed(self.db, 'ucon:a', ident, stamp, state, json.dumps(meta))
        rec=dict(camera_uid='ucon:a',itemid=ident,et_utc=stamp,prior_state=state,metadata=meta,
                 sd_time=stamp,file=path.relative_to(self.root).as_posix(),
                 sha256=hashlib.sha256(data).hexdigest(),size=len(data),width=size[0],height=size[1])
        with (self.root/'manifest.jsonl').open('a') as out:
            out.write(json.dumps(rec)+'\n')
        return path

    def sleep(self,n):
        self.sleeps+=1
        self.now+=n

    def run_send(self,*,emit=lambda _:None,**kw):
        return send_export(self.db,self.profile,self.root,self.pacer,self.send,
                           sleep=self.sleep,now=lambda:self.now,emit=emit,**kw)

    def test_order_and_shared_pacing(self):
        from dataclasses import replace
        self.profile = replace(self.profile, timezone='UTC')
        self.add('b',200)
        self.add('a',100)
        record_history(self.db, ['ucon:a'], [{'device_uid': 'a', 'dynamic_info': {'signal': 0}}], self.now)
        self.assertTrue(self.pacer.reserve())
        self.assertEqual(self.run_send(),0)
        self.assertEqual(self.sleeps,60)
        self.assertEqual(self.send.call_count,2)
        for item, when, call in zip(('a', 'b'), ('00:01:40', '00:03:20'), self.send.call_args_list):
            message = call.args[0]
            body = message.get_body(preferencelist=('plain',)).get_content()
            self.assertEqual(message['Subject'], f'Wildkamera fixture - 01.01.1970 {when} UTC')
            self.assertIn('Kameraprofil: fixture\n', body)
            self.assertIn(f'Aufnahme (UBIA): 01.01.1970, {when} UTC\n', body)
            self.assertIn('Empfang: UBIA-Signalwert 0 · Stand 01.01.1970, 00:16:40 UTC\n', body)
            self.assertIn(f'UBIA-Bild-ID: {item}\n', body)
        self.assertEqual(self.db.execute('SELECT itemid,accepted_utc FROM historical_deliveries ORDER BY accepted_utc').fetchall(),
                         [('a',1030),('b',1060)])
        self.assertEqual(self.db.execute('SELECT count(*) FROM deliveries').fetchone(),(0,))

    def test_unknown_and_known_require_explicit_flags(self):
        self.add('a',100,'unknown_history')
        with self.assertRaises(ValueError):
            self.run_send()
        self.send.assert_not_called()
        self.assertEqual(self.run_send(allow_unknown=True),0)
        self.assertFalse(eligible('sent',allow_unknown=True))
        self.assertFalse(eligible('unknown_history',resend=True))
        self.assertFalse(eligible('uncertain',True,True))

    def test_safe_failure_rolls_back_and_cooldown(self):
        self.add('a',100)
        self.send.side_effect=SafeSMTPFailure('fixture')
        self.assertEqual(self.run_send(),1)
        self.assertFalse(camera_uncertain(self.db,'ucon:a'))
        self.assertEqual(self.db.execute('SELECT count(*) FROM historical_deliveries').fetchone(),(0,))
        self.assertFalse(retry_due(self.db,'ucon:a','primary',self.now))
        self.assertFalse(self.pacer.due())

    def test_uncertain_blocks_later_mail_and_preflight(self):
        self.add('a',100)
        self.add('b',200)
        self.send.side_effect=RuntimeError('fixture')
        self.assertEqual(self.run_send(),1)
        self.send.assert_called_once()
        self.assertTrue(camera_uncertain(self.db,'ucon:a'))
        with self.assertRaises(ValueError):
            preflight(self.db,self.profile,{'PASS':'test'},now=self.now)
        self.assertEqual(self.db.execute('SELECT accepted_utc FROM historical_deliveries').fetchall(),[(None,)])

    def test_changed_export_stops_before_any_attempt(self):
        first = self.add('a',100)
        path=self.add('b',200)
        original = path.read_bytes()
        Image.new('RGB',(14,8)).save(path,'JPEG')
        with self.assertRaises(Exception):
            self.run_send()
        self.send.assert_not_called()
        self.assertTrue(self.pacer.due())

        # A cached message must still match its export after a pacing wait.
        path.write_bytes(original)
        self.assertTrue(self.pacer.reserve())
        sleep = self.sleep

        def change_during_wait(seconds):
            if not self.sleeps:
                first.write_bytes(bytes(first.stat().st_size))
            sleep(seconds)

        with patch.object(self, 'sleep', change_during_wait), self.assertRaisesRegex(ValueError, 'after preflight'):
            self.run_send()
        self.send.assert_not_called()
        self.assertTrue(self.pacer.due())
        self.assertIsNone(self.db.execute('SELECT 1 FROM historical_deliveries').fetchone())

    def test_grouped_uses_one_slot(self):
        from dataclasses import replace
        self.profile=replace(self.profile,mode='grouped')
        self.add('a',100)
        self.add('b',200)
        self.assertEqual(self.run_send(),0)
        self.send.assert_called_once()
        self.assertEqual(len(list(self.send.call_args.args[0].iter_attachments())),2)
        self.assertEqual(self.db.execute('SELECT count(DISTINCT message_id) FROM historical_deliveries').fetchone(),(1,))

        # Replan a rejected pair from the preflight messages without rendering again.
        cap = message_bytes(self.send.call_args.args[0]) - 200
        self.send.reset_mock()
        self.send.side_effect = [SMTPSizeLimit(cap), None, None]
        with patch.object(history_send, 'prepare', wraps=history_send.prepare) as prepare:
            self.assertEqual(self.run_send(resend=True), 0)
            self.assertEqual(prepare.call_count, 2)
        self.assertEqual([len(list(call.args[0].iter_attachments())) for call in self.send.call_args_list],
                         [2, 1, 1])
        self.assertEqual(self.db.execute('SELECT count(accepted_utc) FROM historical_deliveries').fetchone(), (4,))

    def test_english_history_group_and_rebuilt_size_split(self):
        from dataclasses import replace
        self.profile = replace(self.profile, mode='grouped', timezone='UTC', mail_language='en')
        self.add('a', 100)
        self.add('b', 200)
        self.assertEqual(self.run_send(), 0)
        first = self.send.call_args.args[0]
        self.assertEqual(first['Subject'],
                         'Trail camera fixture - 2 original photos - 1970-01-01 00:01:40 UTC '
                         'to 1970-01-01 00:03:20 UTC')
        body = first.get_body().get_content()
        self.assertIn('Image 1\n', body)
        self.assertIn('Image 2\n', body)
        self.assertIn('Capture (UBIA): 1970-01-01 00:01:40 UTC', body)
        self.assertNotIn('Aufnahme (UBIA):', body)

        cap = message_bytes(first) - 200
        self.send.reset_mock()
        self.send.side_effect = [SMTPSizeLimit(cap), None, None]
        self.assertEqual(self.run_send(resend=True), 0)
        self.assertEqual(self.send.call_count, 3)
        messages = [call.args[0] for call in self.send.call_args_list]
        self.assertEqual([len(list(message.iter_attachments())) for message in messages], [2, 1, 1])
        for message in messages:
            self.assertTrue(message['Subject'].startswith('Trail camera fixture - '))
            self.assertIn('Capture (UBIA): 1970-01-01 ', message.get_body().get_content())
            self.assertNotIn('Bild ', message.get_body().get_content())
        self.assertGreater(message_bytes(messages[0]), cap)
        self.assertLessEqual(max(message_bytes(message) for message in messages[1:]), cap)
        self.assertEqual(self.db.execute('SELECT count(accepted_utc) FROM historical_deliveries').fetchone(), (4,))

    def test_historical_size_hold_continues_and_retains_export(self):
        from dataclasses import replace
        self.profile=replace(self.profile,mode='grouped',max_message_bytes=2300)
        held=self.add('a',100,'smtp_oversize',padding=5000)
        self.add('b',200)
        warnings = []
        with (patch.object(history_send, 'MAX_CACHED_PAYLOAD', 0),
              patch.object(history_send, 'prepare', wraps=history_send.prepare) as prepare):
            self.assertEqual(self.run_send(emit=warnings.append), 1)
        self.assertEqual([call.args[0][1] for call in prepare.call_args_list], ['a', 'b', 'b'])
        self.assertEqual(sum('Historical SMTP size hold' in line for line in warnings), 1)
        self.send.assert_called_once()
        self.assertEqual(self.db.execute('SELECT itemid FROM historical_deliveries').fetchall(), [('b',)])
        self.assertGreater(held.stat().st_size, 5000)

    def test_historical_default_limit_holds_export_before_submission(self):
        held = self.add('a', 100, padding=8 * 1024 * 1024)
        original = held.read_bytes()
        self.add('b', 200)
        emit = Mock()
        self.assertEqual(self.run_send(emit=emit), 1)
        self.assertIn('limit_bytes=10485760', emit.call_args_list[0].args[0])
        self.send.assert_called_once()
        self.assertEqual(held.read_bytes(), original)
        self.assertEqual(self.db.execute('SELECT itemid, accepted_utc FROM historical_deliveries').fetchall(),
                         [('b', self.now)])
        self.assertFalse(camera_uncertain(self.db, 'ucon:a'))

    def test_historical_send_with_oriented_footer_copy_and_unchanged_export(self):
        from dataclasses import replace
        from trailcam_smtp_bridge.camera_smtp import ImageFooter
        self.profile = replace(self.profile, timezone='UTC',
                               image_footer=ImageFooter(enabled=True, timezone='UTC'))
        path = self.add('a', 100, size=(640, 480), orientation=6)
        original_bytes = path.read_bytes()
        self.assertEqual(self.run_send(), 0)
        self.send.assert_called_once()
        part, = self.send.call_args.args[0].iter_attachments()
        payload = part.get_payload(decode=True)
        self.assertNotEqual(payload, original_bytes)
        self.assertEqual(part.get_filename(), 'original.jpg')
        with Image.open(BytesIO(payload)) as im:
            self.assertEqual(im.size, (480, 665))
            self.assertIsNone(im.getexif().get(274))
        # The private export original stays byte-identical and unrotated.
        self.assertEqual(path.read_bytes(), original_bytes)
        raw, = self.db.execute('SELECT route_json FROM historical_deliveries').fetchone()
        entry, = json.loads(raw)['image_footer']['attachments']
        self.assertEqual(entry['sha256'], hashlib.sha256(payload).hexdigest())
        self.assertEqual((entry['width'], entry['height'], entry['size']), (480, 665, len(payload)))

    def test_historical_corrupt_exif_skips_the_footer_route(self):
        from dataclasses import replace
        from trailcam_smtp_bridge.camera_smtp import ImageFooter
        from tests.test_image_footer import ambiguous_exif, ifd0_exif_block, truncated_exif
        self.profile = replace(self.profile, timezone='UTC',
                               image_footer=ImageFooter(enabled=True, timezone='UTC'))
        cases = (
            ('bad-ambiguous', 100, ambiguous_exif()),
            ('bad-truncated', 200, truncated_exif()),
            # Contradictory duplicate tag-274 entries and a Pillow-skipped entry.
            ('bad-duplicate', 300, ifd0_exif_block('<', ((274, 3, 1, 6), (274, 3, 1, 3)))),
            ('bad-zero-count', 400, ifd0_exif_block('<', ((274, 3, 0, 0),))),
        )
        for ident, stamp, exif_bytes in cases:
            self.add(ident, stamp, size=(640, 480), exif_bytes=exif_bytes)
        warnings = []
        self.assertEqual(self.run_send(emit=warnings.append), 1)
        # The historical preflight skips every corrupt copy; nothing is sent.
        self.send.assert_not_called()
        self.assertEqual(self.db.execute('SELECT count(*) FROM historical_deliveries').fetchone(), (0,))
        orientation_failures = [line for line in warnings if 'category=footer_orientation' in line]
        self.assertEqual(len(orientation_failures), len(cases), warnings)
        for _, stamp, _ in cases:
            self.assertTrue(any(f'capture_utc={stamp}' in line for line in orientation_failures))

    def test_historical_invalid_orientation_skips_the_footer_route(self):
        from dataclasses import replace
        from trailcam_smtp_bridge.camera_smtp import ImageFooter
        self.profile = replace(self.profile, timezone='UTC',
                               image_footer=ImageFooter(enabled=True, timezone='UTC'))
        self.add('a', 100, size=(640, 480), orientation=9)
        warnings = []
        self.assertEqual(self.run_send(emit=warnings.append), 1)
        self.send.assert_not_called()
        self.assertTrue(any('category=footer_orientation' in line for line in warnings))
        self.assertEqual(self.db.execute('SELECT count(*) FROM historical_deliveries').fetchone(), (0,))

    def test_history_plain_auth_preflight_and_delivery(self):
        from dataclasses import replace
        from trailcam_smtp_bridge.mail_message import send_message

        self.add('a', 100)
        route = replace(self.profile, port=25, security='none')
        values = {'PASS': 'REPLACE_WITH_PASSWORD'}
        with self.assertRaisesRegex(ValueError, 'allow_insecure_auth'):
            history_send.preflight_routes(self.db, [route], values)
        route = replace(route, allow_insecure_auth=True)
        with self.assertRaisesRegex(ValueError, 'Missing configured SMTP password'):
            history_send.preflight_routes(self.db, [route], {})
        jobs, deferred = history_send.preflight_routes(self.db, [route], values)
        self.assertFalse(deferred)
        logs = []
        with patch('trailcam_smtp_bridge.smtp_transport.smtplib.SMTP') as factory:
            client = factory.return_value.__enter__.return_value
            client.send_message.return_value = {}
            self.assertEqual(history_send.send_routes(
                self.db, jobs, self.root, self.pacer, send_message, sleep=self.sleep,
                now=lambda: self.now, emit=logs.append), 0)
            client.login.assert_called_once_with(route.username, values['PASS'])
            client.send_message.assert_called_once()
        self.assertIn('Unencrypted authentication enabled for: fixture/primary', logs[0])
        for private in (route.host, route.recipient, route.username, values['PASS']):
            self.assertNotIn(private, str(logs))

    def test_preflight_password_and_original_uncertain(self):
        with self.assertRaises(ValueError):
            preflight(self.db,self.profile,{},now=self.now)
        self.assertEqual(preflight(self.db,self.profile,{'PASS':'test'},now=self.now),'test')
        self.add('a',100,'uncertain')
        with self.assertRaises(ValueError):
            preflight(self.db,self.profile,{'PASS':'test'},now=self.now)

    def test_preflight_routes_materializes_iterators_before_all_checks(self):
        from dataclasses import replace
        routes = [
            replace(self.profile, route_name='primary', recipient='first@example.invalid'),
            replace(self.profile, route_name='secondary', recipient='second@example.invalid',
                    password_env='PASS_TWO'),
        ]
        values = {'PASS': 'test', 'PASS_TWO': 'test-two'}
        expected = history_send.preflight_routes(self.db, routes, values, emit=lambda _: None)
        actual = history_send.preflight_routes(self.db, iter(routes), values, emit=lambda _: None)
        self.assertEqual(actual, expected)
        self.assertEqual([route.route_name for route, _ in actual[0]], ['primary', 'secondary'])
        self.assertEqual([password for _, password in actual[0]], ['test', 'test-two'])
        self.assertFalse(actual[1])
        with patch.object(history_send, '_available') as available:
            with self.assertRaisesRegex(ValueError, 'Missing configured SMTP password'):
                history_send.preflight_routes(self.db, iter(routes), {'PASS': 'test'})
            available.assert_not_called()
