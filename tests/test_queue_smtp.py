import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from tests.route_fixtures import initialize, seed, ROUTE
from tests.test_local_logging import capture_worker_output
from email.message import EmailMessage
from email.policy import SMTP
from pathlib import Path
from unittest.mock import Mock, patch
from PIL import Image
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from trailcam_smtp_bridge import camera_smtp
from trailcam_smtp_bridge.mail_message import build_message
from trailcam_smtp_bridge.queue_smtp import DeliveryError, message_batches, ready_rows, process, main
from trailcam_smtp_bridge.smtp_size import effective_limit, message_bytes
from trailcam_smtp_bridge.smtp_transport import transmit


ROOT = Path(__file__).resolve().parents[1]


class QueueSMTPTests(unittest.TestCase):
    def setUp(self, *, split=False):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = sqlite3.connect(Path(self.tmp.name) / 'test.sqlite3')
        self.addCleanup(self.db.close)
        initialize(self.db)
        self.path = Path(self.tmp.name) / 'native.jpg'
        Image.new('RGB', (12, 8)).save(self.path, 'JPEG')
        data = self.path.read_bytes()
        for ident, stamp, state in [('a', 100, 'downloaded'), ('b', 200, 'downloaded'), ('c', 300, 'pending')]:
            event = {'itemid': ident, 'et_utc': stamp, 'type': 1, 'battery': 87}
            uid = 'ucon:second' if split and ident == 'b' else 'ucon:own'
            seed(self.db, uid, ident, stamp, state, json.dumps(event))
            if state == 'downloaded':
                self.db.execute('INSERT INTO downloads VALUES (?,?,?,?,?,?,?,?)',
                                (uid, ident, stamp, str(self.path), hashlib.sha256(data).hexdigest(), len(data), 12, 8))
        self.db.commit()

    def load(self, path):
        data = path.read_bytes()
        with Image.open(BytesIO(data)) as im:
            im.load()
            return data, im.format.lower().replace('jpeg', 'jpg'), *im.size, path.name

    def build(self, sender, recipient, image, event, **_):
        msg = EmailMessage()
        msg['Subject'] = 'test'
        msg['Message-ID'] = f'<{event["itemid"]}@example.invalid>'
        msg.set_content(json.dumps(event))
        msg.add_attachment(image[0], maintype='image', subtype='jpeg', filename=image[4])
        return msg

    def run_batch(self, send=None, begin=1, end=400, mode="single", state="downloaded", **kwargs):
        return process(self.db, ready_rows(self.db, begin, end, 3, state), load_image=self.load,
                       build_message=self.build, sender='s@example.invalid', recipient='r@example.invalid', route=ROUTE,
                       send=send, emit=lambda _: None, mode=mode, **kwargs)

    def localized_worker(self, language, mode, log_file, limit=3):
        fixture = QueueSMTPTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        route = dict(ROUTE, name='Cam_1')
        send = Mock()

        def run():
            return process(
                fixture.db, ready_rows(fixture.db, 1, 400, limit), load_image=fixture.load,
                build_message=build_message, sender=route['sender'], recipient=route['recipient'],
                route=route, send=send, emit=print, mode=mode, timezone='UTC', mail_language=language,
            )

        path = Path(fixture.tmp.name).resolve() / 'service.log' if log_file else None
        rc, console, log = capture_worker_output(path, run)
        messages = [call.args[0] for call in send.call_args_list]
        return rc, console, log, messages

    def test_worker_logs_are_language_independent_for_single_and_grouped_photos(self):
        expected = {
            ('single', 3): {
                'de': ['Wildkamera Cam_1 - 01.01.1970 00:01:40 UTC',
                       'Wildkamera Cam_1 - 01.01.1970 00:03:20 UTC'],
                'en': ['Trail camera Cam_1 - 1970-01-01 00:01:40 UTC',
                       'Trail camera Cam_1 - 1970-01-01 00:03:20 UTC'],
            },
            ('grouped', 1): {
                'de': ['Wildkamera Cam_1 - 1 Originalbild - 01.01.1970 00:01:40 UTC'],
                'en': ['Trail camera Cam_1 - 1 original photo - 1970-01-01 00:01:40 UTC'],
            },
            ('grouped', 3): {
                'de': ['Wildkamera Cam_1 - 2 Originalbilder - 01.01.1970 00:01:40 UTC bis '
                       '01.01.1970 00:03:20 UTC'],
                'en': ['Trail camera Cam_1 - 2 original photos - 1970-01-01 00:01:40 UTC to '
                       '1970-01-01 00:03:20 UTC'],
            },
        }
        for (mode, limit), subjects in expected.items():
            for log_file in (False, True):
                with self.subTest(mode=mode, limit=limit, log_file=log_file):
                    german = self.localized_worker('de', mode, log_file, limit)
                    english = self.localized_worker('en', mode, log_file, limit)
                    self.assertEqual(german[0], 0)
                    self.assertEqual(german[:3], english[:3])
                    self.assertEqual([str(msg['Subject']) for msg in german[3]], subjects['de'])
                    self.assertEqual([str(msg['Subject']) for msg in english[3]], subjects['en'])
                    self.assertIn('Original verified:', german[1])
                    subject_lines = [f'Subject: {subject}' for subject in subjects['de']]
                    for output in (german[1], english[1]):
                        self.assertEqual([line for line in output.splitlines()
                                          if line.startswith('Subject: ')], subject_lines)
                    for output in (german[1], german[2], english[1], english[2]):
                        if output is not None:
                            self.assertNotIn('<localized>', output)
                            self.assertNotIn('capture_utc=', output)
                            for line in subject_lines:
                                self.assertIn(line, output)
                    for subject in subjects['en']:
                        self.assertNotIn(f'Subject: {subject}', english[1])

    def manual_preview(self, language, preview_sent):
        fixture = QueueSMTPTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        if preview_sent:
            fixture.run_batch(Mock(), mode='grouped')
        root = Path(fixture.tmp.name)
        config = root / 'config.toml'
        config.write_text(f'''timezone = "UTC"
mail_language = "{language}"
[[cameras]]
name = "Cam_1"
provider = "ucon"
uid = "own"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
[[cameras.smtp_routes]]
name = "primary"
host = "smtp.example.invalid"
port = 465
security = "tls"
from = "s@example.invalid"
to = "r@example.invalid"
mode = "grouped"
limit = 3
''', encoding='utf-8')

        def evidence():
            return (
                fixture.db.execute('SELECT * FROM deliveries ORDER BY camera_uid,route_name,itemid').fetchall(),
                fixture.db.execute('SELECT * FROM delivery_routes ORDER BY camera_uid,route_name,itemid').fetchall(),
                fixture.states(),
            )

        before = evidence()
        args = ['camera_smtp', '--config', str(config), '--queue-db', str(root / 'test.sqlite3'),
                '--day', '1970-01-01', '--tz', 'UTC']
        if preview_sent:
            args.append('--preview-sent')
        output = StringIO()
        with (patch.object(sys, 'argv', args), redirect_stdout(output),
              patch('trailcam_smtp_bridge.mail_message.send_message') as send,
              patch('trailcam_smtp_bridge.smtp_transport.smtplib.SMTP') as smtp,
              patch('trailcam_smtp_bridge.smtp_transport.smtplib.SMTP_SSL') as smtp_ssl):
            rc = camera_smtp.main()
        return rc, output.getvalue(), before, evidence(), send, smtp, smtp_ssl

    def test_manual_preview_shows_localized_subject_without_smtp_or_receipt_changes(self):
        expected = {
            'de': 'Wildkamera Cam_1 - 2 Originalbilder - 01.01.1970 00:01:40 UTC bis '
                  '01.01.1970 00:03:20 UTC',
            'en': 'Trail camera Cam_1 - 2 original photos - 1970-01-01 00:01:40 UTC to '
                  '1970-01-01 00:03:20 UTC',
        }
        for preview_sent in (False, True):
            for language in ('de', 'en'):
                with self.subTest(preview_sent=preview_sent, language=language):
                    rc, output, before, after, send, smtp, smtp_ssl = self.manual_preview(language, preview_sent)
                    self.assertEqual(rc, 0, output)
                    self.assertEqual(after, before)
                    send.assert_not_called()
                    smtp.assert_not_called()
                    smtp_ssl.assert_not_called()
                    self.assertIn(f'Subject: {expected[language]}\n', output)
                    other = 'en' if language == 'de' else 'de'
                    self.assertNotIn(f'Subject: {expected[other]}', output)
                    self.assertNotIn('<localized>', output)

    def test_conflict_after_planning_rolls_back_whole_group_before_submission(self):
        planned = ready_rows(self.db, 1, 400, 3, for_delivery=True)
        with self.db:
            seed(self.db, 'ucon:own', 'later', 202)
        send = Mock()
        with self.assertRaises(DeliveryError):
            process(self.db, planned, load_image=self.load, build_message=self.build,
                    sender='a@example.invalid', recipient='r@example.invalid', route=ROUTE,
                    mode='grouped', send=send, emit=lambda _: None)
        send.assert_not_called()
        self.assertEqual(self.states().count('downloaded'), 2)
        self.assertNotIn('uncertain', self.states())
        self.assertEqual([r[1] for r in ready_rows(self.db, 1, 400, 1, for_delivery=True,
                                                 emit=lambda _: None)], ['a'])
        with self.db:
            self.db.execute("UPDATE events SET et_utc=99 WHERE itemid='later'")
        self.assertEqual([r[1] for r in ready_rows(self.db, 1, 400, 1, for_delivery=True,
                                                 emit=lambda _: None)], ['b'])

    def states(self):
        return [r[0] for r in self.db.execute('SELECT state FROM events ORDER BY et_utc')]

    def pad_original(self, itemid, padding):
        original = Path(self.tmp.name) / f'{itemid}-padded.jpg'
        data = self.path.read_bytes() + bytes(padding)
        original.write_bytes(data)
        with self.db:
            self.db.execute('UPDATE downloads SET path=?, size=?, sha256=? WHERE itemid=?',
                            (str(original), len(data), hashlib.sha256(data).hexdigest(), itemid))
        return original

    def test_default_german_preserves_legacy_builder_signature(self):
        def legacy_builder(sender, recipient, image, event=None, *, camera_name=None,
                           observation=None, sd_original=False, timezone='Europe/Berlin',
                           footer_text=None, video_derived=None):
            return build_message(sender, recipient, image, event, camera_name=camera_name,
                                 observation=observation, sd_original=sd_original, timezone=timezone,
                                 footer_text=footer_text, video_derived=video_derived)

        send = Mock()
        self.assertEqual(process(self.db, ready_rows(self.db, 1, 400, 3), load_image=self.load,
                                 build_message=legacy_builder, sender='s@example.invalid',
                                 recipient='r@example.invalid', route=ROUTE, send=send,
                                 emit=lambda _: None), 0)
        self.assertEqual(send.call_count, 2)
        self.assertTrue(all(str(call.args[0]['Subject']).startswith('Wildkamera - ')
                            for call in send.call_args_list))

    def test_default_mime_boundary(self):
        row = ready_rows(self.db, 1, 400, 1)[0]
        data = self.path.read_bytes().ljust(7_662_000, b'\0')
        message = build_message('s@example.invalid', 'r@example.invalid',
                                (data, 'jpg', 12, 8, self.path.name))
        message.set_boundary('smtp-size-fixture')
        body = message.get_body(preferencelist=('plain',))
        text = 'Photo fixture'
        body.set_content(text, cte='7bit')
        default = 10_485_760
        # Adjust the 7-bit body by individual bytes while keeping the JPEG fixed.
        padding = default - message_bytes(message)
        self.assertGreater(padding, 1)
        for size in (default - 1, default, default + 1):
            with self.subTest(size=size):
                body.set_content(text + 'x' * (padding + size - default), cte='7bit')
                self.assertEqual(len(message.as_bytes(policy=SMTP)), size)
                self.assertEqual(message_bytes(message), size)
                batches, holds = message_batches([(row, message)], 'single')
                self.assertEqual(batches, [([row], message)] if size <= default else [])
                self.assertEqual(holds, [(row, size)] if size > default else [])

    def test_checkout_cli_default_and_explicit_limit(self):
        self.pad_original('a', 8 * 1024 * 1024)
        env = dict(os.environ, PYTHONPATH=str(ROOT / 'src'))
        command = [sys.executable, '-m', 'trailcam_smtp_bridge.queue_smtp',
                   '--queue-db', str(Path(self.tmp.name) / 'test.sqlite3'),
                   '--day', '1970-01-01', '--tz', 'UTC', '--mode', 'single']
        default = subprocess.run(command, env=env, capture_output=True, text=True, check=True, timeout=15)
        self.assertIn('SMTP plan: mode=single, messages=1, images=2', default.stdout)
        self.assertIn('limit_bytes=10485760', default.stdout)
        override = subprocess.run(command + ['--max-message-bytes', '12582912'],
                                  env=env, capture_output=True, text=True, check=True, timeout=15)
        self.assertIn('SMTP plan: mode=single, messages=2, images=2', override.stdout)
        self.assertNotIn('SMTP size hold', override.stdout)
        self.assertEqual(self.states(), ['downloaded', 'downloaded', 'pending'])

    def test_validation_only(self):
        self.assertEqual(self.run_batch(), 0)
        self.assertEqual(self.states(), ['downloaded', 'downloaded', 'pending'])
        self.assertIsNone(self.db.execute("SELECT 1 FROM deliveries").fetchone())

    def test_success_and_no_resend(self):
        send = Mock()
        self.assertEqual(self.run_batch(send), 0)
        self.assertEqual(self.states(), ['sent', 'sent', 'pending'])
        self.assertEqual(send.call_count, 2)
        msg = send.call_args_list[0].args[0]
        attachment, = msg.iter_attachments()
        self.assertEqual(attachment.get_filename(), 'native.jpg')
        self.assertEqual(attachment.get_payload(decode=True), self.path.read_bytes())
        self.assertEqual(self.db.execute('SELECT count(*) FROM deliveries WHERE accepted_utc IS NOT NULL').fetchone()[0], 2)
        self.run_batch(send)
        self.assertEqual(send.call_count, 2)

    def test_language_change_does_not_resend_or_rewrite_accepted_receipts(self):
        send = Mock()
        self.run_batch(send)
        before = (self.db.execute('SELECT * FROM deliveries').fetchall(),
                  self.db.execute('SELECT * FROM delivery_routes').fetchall(), self.states())
        self.run_batch(send, mail_language='en')
        self.assertEqual(send.call_count, 2)
        after = (self.db.execute('SELECT * FROM deliveries').fetchall(),
                 self.db.execute('SELECT * FROM delivery_routes').fetchall(), self.states())
        self.assertEqual(after, before)

    def test_language_change_preserves_uncertain_receipts_and_blocks_resend(self):
        send = Mock(side_effect=TimeoutError)
        self.assertEqual(self.run_batch(send), 1)
        before = (self.db.execute('SELECT * FROM deliveries').fetchall(),
                  self.db.execute('SELECT * FROM delivery_routes').fetchall(), self.states())
        later = Mock()
        with self.assertRaises(DeliveryError):
            self.run_batch(later, mail_language='en')
        later.assert_not_called()
        after = (self.db.execute('SELECT * FROM deliveries').fetchall(),
                 self.db.execute('SELECT * FROM delivery_routes').fetchall(), self.states())
        self.assertEqual(after, before)

    def test_uncertain_before_send_and_failure(self):
        def fail(msg):
            self.assertEqual(self.states()[0], 'uncertain')
            raise TimeoutError
        self.assertEqual(self.run_batch(fail), 1)
        self.assertEqual(self.states(), ['uncertain', 'downloaded', 'pending'])
        self.assertIsNone(self.db.execute('SELECT accepted_utc FROM deliveries').fetchone()[0])
        self.assertEqual(len(ready_rows(self.db, 1, 400, 3)), 1)

    def test_receipt_commit_failure_preserves_entire_message_group(self):
        from trailcam_smtp_bridge.automatic_receipts import list_uncertain, resolve_uncertain
        def accepted(_):
            self.db.execute("""CREATE TRIGGER fixture_fail BEFORE UPDATE OF accepted_utc ON deliveries
                WHEN OLD.itemid='b' BEGIN SELECT RAISE(ABORT, 'fixture commit failure'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_batch(accepted, mode='grouped')
        group, = list_uncertain(self.db, 'ucon:own')
        self.assertEqual(group.items, (('a', 100), ('b', 200)))
        self.assertEqual(self.states(), ['uncertain', 'uncertain', 'pending'])
        self.db.execute('DROP TRIGGER fixture_fail')
        resolve_uncertain(self.db, group, 'accepted', group.started_utc, 'Fixture acceptance')
        self.assertEqual(self.states(), ['sent', 'sent', 'pending'])

    def test_uncertainty_outside_selected_window_blocks_send(self):
        self.assertEqual(self.run_batch(Mock(side_effect=TimeoutError), begin=100, end=101), 1)
        later = Mock()
        with self.assertRaises(DeliveryError):
            self.run_batch(later, begin=200, end=201)
        later.assert_not_called()

    def test_individual_size_hold_preserves_original_and_sends_next(self):
        original = self.pad_original('a', 4000)
        data = original.read_bytes()
        send = Mock()
        rows = ready_rows(self.db, 1, 400, 3)
        self.assertEqual(process(self.db, rows, load_image=self.load, build_message=self.build,
                                 sender='s@example.invalid', recipient='r@example.invalid', route=ROUTE, send=send,
                                 mode='grouped', max_message_bytes=1600, emit=lambda _: None), 0)
        self.assertEqual(self.states(), ['smtp_oversize', 'sent', 'pending'])
        self.assertEqual(original.read_bytes(), data)
        send.assert_called_once()
        self.assertEqual(self.db.execute('SELECT itemid FROM deliveries').fetchall(), [('b',)])

    def test_advertised_limit_splits_group_without_uncertainty(self):
        rows = ready_rows(self.db, 1, 400, 3)
        route = dict(route_name='primary', host='smtp.example.invalid', port=25, security='none',
                     sender='s@example.invalid', recipient='r@example.invalid')
        with patch('trailcam_smtp_bridge.smtp_transport.smtplib.SMTP') as factory:
            client = factory.return_value.__enter__.return_value
            client.esmtp_features = {'size': '1600'}
            client.send_message.return_value = {}
            self.assertEqual(process(self.db, rows, load_image=self.load, build_message=self.build,
                                     sender=route['sender'], recipient=route['recipient'],
                                     send=lambda msg: transmit(msg, route['host'], route['port'], route['security']),
                                     mode='grouped', route=route, emit=lambda _: None), 0)
            self.assertEqual(client.ehlo_or_helo_if_needed.call_count, 3)
        self.assertEqual(self.states(), ['sent', 'sent', 'pending'])
        submitted = [call.args[0] for call in client.send_message.call_args_list]
        self.assertEqual([len(list(msg.iter_attachments())) for msg in submitted], [1, 1])
        for message in submitted:
            self.assertLessEqual(message_bytes(message), 1600)
        self.assertEqual(effective_limit(self.db, 'ucon:own', route, 10_485_760), 1600)
        self.assertEqual(effective_limit(self.db, 'ucon:own', route, 1500), 1500)
        self.assertEqual(self.db.execute('SELECT count(DISTINCT message_id) FROM deliveries '
                                         'WHERE accepted_utc IS NOT NULL').fetchone(), (2,))

    def test_safe_smtp_failure_retry_and_success(self):
        from trailcam_smtp_bridge.smtp_transport import SafeSMTPFailure
        send = Mock(side_effect=SafeSMTPFailure('setup failed'))
        with patch('trailcam_smtp_bridge.queue_smtp.time.time', return_value=1000):
            self.assertEqual(self.run_batch(send), 1)
        self.assertEqual(self.states(), ['downloaded', 'downloaded', 'pending'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM deliveries').fetchone()[0], 0)
        send.reset_mock()
        send.side_effect = None
        with patch('trailcam_smtp_bridge.queue_smtp.time.time', return_value=1299):
            self.assertEqual(self.run_batch(send), 1)
        send.assert_not_called()
        with patch('trailcam_smtp_bridge.queue_smtp.time.time', return_value=1300):
            self.assertEqual(self.run_batch(send), 0)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.states(), ['sent', 'sent', 'pending'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM smtp_retries').fetchone()[0], 0)

    def test_failed_attempt_consumes_slot_and_throttling_is_not_uncertain(self):
        from trailcam_smtp_bridge.smtp_pacing import Pacer, NANOSECONDS
        from trailcam_smtp_bridge.smtp_transport import SafeSMTPFailure
        now = 100 * NANOSECONDS
        pacer = Pacer(self.db, clock=lambda: now)
        send = Mock(side_effect=SafeSMTPFailure('setup failed'))
        rows = ready_rows(self.db, 1, 400, 3)
        self.assertEqual(process(self.db, rows, load_image=self.load,
                                 build_message=self.build, sender='s@example.invalid',
                                 recipient='r@example.invalid', route=ROUTE, send=send,
                                 emit=lambda _: None, pacer=pacer), 1)
        self.assertFalse(pacer.due())
        self.assertEqual(self.states(), ['downloaded','downloaded','pending'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM deliveries').fetchone(), (0,))

    def test_paced_grouped_one_attempt_for_multiple_images(self):
        from trailcam_smtp_bridge.smtp_pacing import Pacer, NANOSECONDS
        pacer = Pacer(self.db, clock=lambda: 100 * NANOSECONDS)
        send = Mock()
        self.assertEqual(process(self.db, ready_rows(self.db, 1, 400, 3),
                                 load_image=self.load, build_message=self.build,
                                 sender='s@example.invalid', recipient='r@example.invalid', route=ROUTE,
                                 send=send, emit=lambda _: None, pacer=pacer, mode='grouped'), 0)
        send.assert_called_once()
        self.assertEqual(self.states(), ['sent','sent','pending'])
        self.assertFalse(pacer.due())

    def test_grouped_safe_smtp_failure_restores_all(self):
        from trailcam_smtp_bridge.smtp_transport import SafeSMTPFailure
        send = Mock(side_effect=SafeSMTPFailure('setup failed'))
        self.assertEqual(self.run_batch(send, mode='grouped'), 1)
        send.assert_called_once()
        self.assertEqual(self.states(), ['downloaded', 'downloaded', 'pending'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM deliveries').fetchone()[0], 0)

    def test_corrupted_file_stops_before_send(self):
        Image.new('RGB', (20, 8)).save(self.path, 'JPEG')
        send = Mock()
        with self.assertRaises(DeliveryError):
            self.run_batch(send)
        send.assert_not_called()
        self.assertEqual(self.states()[0], 'downloaded')

    def test_missing_receipt_or_bad_metadata(self):
        self.db.execute("DELETE FROM downloads WHERE itemid='b'")
        self.db.commit()
        send = Mock()
        with self.assertRaises(DeliveryError):
            self.run_batch(send)
        send.assert_not_called()
        self.assertEqual(self.states()[0], 'downloaded')

    def test_day_and_limit(self):
        self.assertEqual(len(ready_rows(self.db, 1, 400, 1)), 1)
        send = Mock()
        self.run_batch(send, begin=150, end=250)
        self.assertEqual(self.states(), ['downloaded', 'sent', 'pending'])
        send.assert_called_once()

    def test_single_mode_distinct_subject_and_exactly_one_attachment(self):
        send = Mock()
        self.run_batch(send)
        messages = [call.args[0] for call in send.call_args_list]
        self.assertEqual(len(messages), 2)
        self.assertNotEqual(messages[0]['Subject'], messages[1]['Subject'])
        for message in messages:
            self.assertTrue(message['Subject'].startswith('Wildkamera - native.jpg - '))
            self.assertEqual(len(list(message.iter_attachments())), 1)

    def test_english_fallback_subjects_without_camera(self):
        send = Mock()
        self.run_batch(send, mail_language='en')
        self.assertEqual([str(call.args[0]['Subject']) for call in send.call_args_list], [
            'Trail camera - native.jpg - 1970-01-01T00:01:40+00:00',
            'Trail camera - native.jpg - 1970-01-01T00:03:20+00:00',
        ])

    def test_english_grouped_fallback_without_camera(self):
        send = Mock()
        self.run_batch(send, mode='grouped', mail_language='en')
        message = send.call_args.args[0]
        self.assertEqual(message['Subject'], 'Trail camera - 2 original photos')
        body = message.get_body().get_content()
        self.assertIn('Image 1\n', body)
        self.assertIn('Image 2\n', body)
        self.assertNotIn('Bild ', body)

    def test_grouped_mode_metadata_bytes_and_receipts(self):
        send = Mock()
        self.assertEqual(self.run_batch(send, mode='grouped'), 0)
        send.assert_called_once()
        from email import policy
        from email.parser import BytesParser
        msg = BytesParser(policy=policy.default).parsebytes(send.call_args.args[0].as_bytes())
        self.assertEqual(msg['Subject'], 'Wildkamera - 2 Originalbilder')
        attachments = list(msg.iter_attachments())
        self.assertEqual(len(attachments), 2)
        for part in attachments:
            self.assertEqual(part.get_filename(), 'native.jpg')
            self.assertEqual(part.get_payload(decode=True), self.path.read_bytes())
        body = msg.get_body(preferencelist=('plain',)).get_content()
        self.assertIn('Bild 1\n', body)
        self.assertIn('Bild 2\n', body)
        self.assertIn('"itemid": "a"', body)
        self.assertIn('"itemid": "b"', body)
        self.assertEqual(self.states(), ['sent', 'sent', 'pending'])
        self.assertEqual(self.db.execute('SELECT count(DISTINCT message_id) FROM deliveries').fetchone()[0], 1)

    def test_grouped_failure_marks_all_uncertain(self):
        def fail(msg):
            self.assertEqual(self.states(), ['uncertain', 'uncertain', 'pending'])
            raise TimeoutError
        self.assertEqual(self.run_batch(fail, mode='grouped'), 1)
        self.assertEqual(self.states(), ['uncertain', 'uncertain', 'pending'])
        self.assertEqual(self.db.execute('SELECT count(*) FROM deliveries WHERE accepted_utc IS NULL').fetchone()[0], 2)

    def test_preview_sent_is_read_only(self):
        self.run_batch(Mock())
        before = self.db.execute('SELECT * FROM deliveries').fetchall()
        self.assertEqual(len(ready_rows(self.db, 1, 400, 3, 'sent')), 2)
        self.assertEqual(self.run_batch(mode='grouped', state='sent'), 0)
        self.assertEqual(self.states(), ['sent', 'sent', 'pending'])
        self.assertEqual(self.db.execute('SELECT * FROM deliveries').fetchall(), before)

    def test_queue_cli_forwards_plain_auth_opt_in_for_grouped_delivery(self):
        values = {'SMTP_HOST': 'smtp.portal.example.invalid', 'SMTP_SECURITY': 'none',
                  'SMTP_FROM': 'sender@example.invalid', 'SMTP_TO': ROUTE['recipient'],
                  'SMTP_USERNAME': 'sender@example.invalid', 'SMTP_PASSWORD': 'REPLACE_WITH_PASSWORD'}
        args = ['queue_smtp', '--queue-db', str(Path(self.tmp.name) / 'test.sqlite3'),
                '--day', '1970-01-01', '--tz', 'UTC', '--mode', 'grouped', '--send']
        with (patch.object(sys, 'argv', args), redirect_stdout(StringIO()),
              patch('trailcam_smtp_bridge.smtp_settings.read_secret_values', return_value=values),
              patch('trailcam_smtp_bridge.smtp_transport.smtplib.SMTP') as factory):
            self.assertEqual(main(), 1)
            factory.assert_not_called()
            self.assertEqual(self.states(), ['downloaded', 'downloaded', 'pending'])
            values['SMTP_ALLOW_INSECURE_AUTH'] = 'true'
            client = factory.return_value.__enter__.return_value
            client.send_message.return_value = {}
            self.assertEqual(main(), 0)
            client.login.assert_called_once_with(values['SMTP_USERNAME'], values['SMTP_PASSWORD'])
            client.send_message.assert_called_once()
            self.assertEqual(len(list(client.send_message.call_args.args[0].iter_attachments())), 2)
            self.assertEqual(self.states(), ['sent', 'sent', 'pending'])
