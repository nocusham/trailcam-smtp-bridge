import json
import unittest
from tests.route_fixtures import camera
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch
from PIL import Image
import hashlib

from tests import test_queue_smtp
from trailcam_smtp_bridge.camera_smtp import Destination, load_profiles, route_batch, warn_plaintext
from trailcam_smtp_bridge.queue_smtp import DeliveryError, process, ready_rows
from trailcam_smtp_bridge.mail_message import send_message


PLAIN_ROUTE = """[[cameras]]
name = "one"
provider = "ucon"
uid = "own"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
[[cameras.smtp_routes]]
name = "primary"
host = "smtp.portal.example.invalid"
security = "none"
from = "s@example.invalid"
to = "r@example.invalid"
"""
AUTH = 'username = "s@example.invalid"\npassword_env = "SMTP_PORTAL_PASSWORD"\n'
OPT_IN = 'allow_insecure_auth = true\n'


class CameraRoutingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_queue_smtp.QueueSMTPTests()
        self.fixture.setUp(split=True)
        self.addCleanup(self.fixture.doCleanups)
        self.db = self.fixture.db
        self.second_path = Path(self.fixture.tmp.name) / 'second.jpg'
        Image.new('RGB', (12, 8), 'red').save(self.second_path, 'JPEG')
        payload = self.second_path.read_bytes()
        self.db.execute("UPDATE downloads SET path=?,sha256=?,size=? WHERE itemid='b'",
                        (str(self.second_path), hashlib.sha256(payload).hexdigest(), len(payload)))
        self.db.commit()
        self.a = Destination('one', 'own', True, 'smtp.one.invalid', 587, 'starttls',
                        's@one.invalid', 'r@example.invalid', 'user1', 'PASS1', 'single', 3, 'primary')
        self.b = Destination('two', 'second', True, 'smtp.two.invalid', 465, 'tls',
                        's@two.invalid', 'r@example.invalid', 'user2', 'PASS2', 'grouped', 3, 'primary')

    def build(self, sender, recipient, image, event, **kwargs):
        msg = self.fixture.build(sender, recipient, image, event, **kwargs)
        msg['From'] = sender
        msg['To'] = recipient
        return msg

    def route(self, profiles, send, **kwargs):
        return route_batch(self.db, [camera(p) for p in profiles], 1, 400, load_image=self.fixture.load,
                           build_message=self.build, send_message=send,
                           emit=lambda _: None, **kwargs)

    def test_scoped_routing_and_receipt(self):
        send = Mock()
        self.assertEqual(self.route([self.b, self.a], send, send_enabled=True,
                                    environ={'PASS1': 'a', 'PASS2': 'b'}), 0)
        self.assertEqual(send.call_count, 2)
        for call, p, secret in zip(send.call_args_list, [self.b, self.a], ['b', 'a']):
            self.assertEqual(call.kwargs, {})
            msg, host, port, security, user, password = call.args
            self.assertEqual((host, port, security, user, password),
                             (p.host, p.port, p.security, p.username, secret))
            self.assertEqual(str(msg['From']), p.sender)
            self.assertEqual(str(msg['To']), p.recipient)
            expected_subject = ('Wildkamera two - 1 Originalbild - 01.01.1970 01:03:20 MEZ'
                                if p.uid == 'second' else 'Wildkamera one - 01.01.1970 01:01:40 MEZ')
            self.assertEqual(str(msg['Subject']), expected_subject)
            attachment, = msg.iter_attachments()
            expected = self.second_path if p.uid == 'second' else self.fixture.path
            self.assertEqual(attachment.get_payload(decode=True), expected.read_bytes())
            snapshot, = self.db.execute('SELECT route_json FROM delivery_routes WHERE camera_uid=?', (p.queue_key,)).fetchone()
            self.assertLessEqual(p.route().items(), json.loads(snapshot).items())
            self.assertNotIn('password', snapshot)

    def test_one_global_english_choice_applies_to_multiple_routes(self):
        first = replace(self.a, mail_language='en')
        second = replace(self.b, mail_language='en')
        send = Mock()
        self.assertEqual(self.route([second, first], send, send_enabled=True,
                                    environ={'PASS1': 'a', 'PASS2': 'b'}), 0)
        self.assertEqual(send.call_count, 2)
        subjects = [str(call.args[0]['Subject']) for call in send.call_args_list]
        self.assertEqual(subjects, [
            'Trail camera two - 1 original photo - 1970-01-01 01:03:20 CET',
            'Trail camera one - 1970-01-01 01:01:40 CET',
        ])
        for (snapshot,) in self.db.execute('SELECT route_json FROM delivery_routes'):
            self.assertNotIn('mail_language', json.loads(snapshot))

    def test_unknown_disabled_and_preview(self):
        send = Mock()
        self.assertEqual(self.route([self.a, replace(self.b, enabled=False)], send), 0)
        send.assert_not_called()
        self.assertEqual(self.fixture.states(), ['downloaded', 'downloaded', 'pending'])
        self.route([self.a], send, send_enabled=True, environ={'PASS1': 'a'})
        self.assertEqual(self.fixture.states(), ['sent', 'downloaded', 'pending'])
        self.route([self.a], send, preview_sent=True)
        self.assertEqual(send.call_count, 1)

    def test_automatic_capture_window_excludes_old_smtp_rows(self):
        from trailcam_smtp_bridge.media_retention import capture_cutoff
        now = 90 * 86400 + 200
        send = Mock()
        self.assertEqual(route_batch(
            self.db, [camera(self.a), camera(self.b)], capture_cutoff(now), now + 1,
            load_image=self.fixture.load, build_message=self.build,
            send_message=send, send_enabled=True, environ={'PASS2':'b'},
            emit=lambda _: None), 0)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(send.call_args.args[1], self.b.host)
        self.assertEqual(self.fixture.states(), ['downloaded', 'sent', 'pending'])

    def test_delivery_uses_toml_message_limits(self):
        held = self.fixture.pad_original('a', 8 * 1024 * 1024)
        self.fixture.pad_original('b', 8 * 1024 * 1024)
        path = Path(self.fixture.tmp.name) / 'profiles.toml'
        path.write_text('''[[cameras]]
name = "one"
provider = "ucon"
uid = "own"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
[[cameras.smtp_routes]]
name = "primary"
host = "smtp.one.invalid"
from = "s@example.invalid"
to = "r@example.invalid"

[[cameras]]
name = "two"
provider = "ucon"
uid = "second"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
[[cameras.smtp_routes]]
name = "primary"
host = "smtp.two.invalid"
from = "s@example.invalid"
to = "r@example.invalid"
max_message_bytes = 12582912
''')
        profiles = [p.routes[0] for p in load_profiles(path)]
        self.assertEqual([p.max_message_bytes for p in profiles], [10_485_760, 12_582_912])
        send = Mock()
        self.assertEqual(self.route(profiles, send, send_enabled=True, environ={}), 0)
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1], 'smtp.two.invalid')
        self.assertEqual(self.fixture.states(), ['smtp_oversize', 'sent', 'pending'])
        self.assertTrue(held.is_file())
        self.assertEqual(self.db.execute('SELECT itemid FROM deliveries WHERE accepted_utc IS NOT NULL').fetchall(),
                         [('b',)])

    def test_paced_global_oldest_and_deferral(self):
        from trailcam_smtp_bridge.smtp_pacing import Pacer, NANOSECONDS
        now = 100 * NANOSECONDS
        pacer = Pacer(self.db, clock=lambda: now)
        send = Mock()
        options = dict(send_enabled=True, environ={'PASS1':'a', 'PASS2':'b'}, pacer=pacer)
        self.assertEqual(self.route([self.b, self.a], send, **options), 0)
        self.assertEqual(send.call_args.args[1], self.a.host)
        self.assertEqual(self.fixture.states(), ['sent','downloaded','pending'])
        self.assertEqual(self.route([self.b, self.a], send, **options), 0)
        self.assertEqual(send.call_count, 1)
        now += 30 * NANOSECONDS
        self.assertEqual(self.route([self.b, self.a], send, **options), 0)
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.fixture.states(), ['sent','sent','pending'])

    def test_missing_password_stops_before_any_send(self):
        send = Mock()
        with self.assertRaises(DeliveryError):
            self.route([self.a, self.b], send, send_enabled=True, environ={'PASS1': 'a'})
        send.assert_not_called()
        self.assertEqual(self.fixture.states(), ['downloaded', 'downloaded', 'pending'])

    def test_uncertain_other_camera_does_not_block(self):
        self.db.execute("UPDATE events SET state='uncertain' WHERE itemid='a'")
        self.db.execute("UPDATE event_routes SET state='uncertain' WHERE itemid='a'")
        self.db.commit()
        send = Mock()
        self.assertEqual(self.route([self.a, self.b], send, send_enabled=True, environ={'PASS2': 'b'}), 1)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(self.fixture.states(), ['uncertain', 'sent', 'pending'])

    def test_mixed_rows_refused_even_single_mode(self):
        with self.assertRaises(DeliveryError):
            process(self.db, ready_rows(self.db, 1, 400, 3), load_image=self.fixture.load,
                    build_message=self.fixture.build, sender=self.a.sender, recipient=self.a.recipient)

    def test_config_validation(self):
        path = Path(self.fixture.tmp.name) / 'profiles.toml'

        def route(name, recipient, mode='single'):
            return f'''[[cameras.smtp_routes]]
name = "{name}"
host = "smtp.example.invalid"
from = "s@example.invalid"
to = "{recipient}"
mode = "{mode}"
'''

        def entry(name, uid, recipient, mode='single'):
            return f'''[[cameras]]
name = "{name}"
provider = "ucon"
uid = "{uid}"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
''' + route('primary', recipient, mode)

        first = entry('one', 'a', 'portal@example.invalid')
        path.write_text(first + entry('two', 'b', 'PORTAL@example.invalid', 'grouped'))
        profiles = load_profiles(path)
        self.assertEqual([p.routes[0].mode for p in profiles], ['single', 'grouped'])
        emit = Mock()
        warn_plaintext(profiles, emit=emit)
        emit.assert_not_called()
        duplicate = route('other', 'PORTAL@example.invalid')
        for enabled in ('true', 'false'):
            path.write_text(first + duplicate + f'enabled = {enabled}\n')
            with self.assertRaisesRegex(DeliveryError, 'Duplicate SMTP recipient'):
                load_profiles(path)
        for bad in (first + entry('two', 'a', 'r@example.invalid'),
                    entry('one', 'a', 'a@example.invalid,b@example.invalid')):
            path.write_text(bad)
            with self.assertRaises(DeliveryError):
                load_profiles(path)

    def test_plain_auth_requires_explicit_boolean_opt_in(self):
        path = Path(self.fixture.tmp.name) / 'profiles.toml'
        for option in ('', 'allow_insecure_auth = false'):
            path.write_text(PLAIN_ROUTE + AUTH + option)
            with self.subTest(option=option), self.assertRaisesRegex(DeliveryError, 'explicit allow_insecure_auth=true'):
                load_profiles(path)
        for value in ('0', '1', '"true"', '"false"', '[]', '{}'):
            path.write_text(PLAIN_ROUTE + AUTH + 'allow_insecure_auth = ' + value)
            with self.subTest(value=value), self.assertRaisesRegex(DeliveryError, 'must be a boolean'):
                load_profiles(path)
        for config in (PLAIN_ROUTE, PLAIN_ROUTE.replace('"none"', '"starttls"') + AUTH,
                       PLAIN_ROUTE.replace('"none"', '"tls"') + AUTH):
            path.write_text(config + OPT_IN)
            with self.subTest(config=config), self.assertRaisesRegex(DeliveryError, 'only valid'):
                load_profiles(path)

    def test_password_env_is_the_only_credential_source_even_on_disabled_routes(self):
        path = Path(self.fixture.tmp.name) / 'profiles.toml'
        for security in ('none', 'starttls', 'tls'):
            base = PLAIN_ROUTE.replace('"none"', f'"{security}"')
            for auth in ('username = "fixture"\n', 'password_env = "PASS"\n',
                         AUTH.replace('SMTP_PORTAL_PASSWORD', '1PASS'), AUTH.replace('SMTP_PORTAL_PASSWORD', 'NOT-A-KEY')):
                path.write_text(base + auth)
                with self.subTest(auth=auth, security=security), self.assertRaisesRegex(DeliveryError, 'password_env'):
                    load_profiles(path)
            for route in (base, base.replace('portal.', '').replace('r@', 'other@') + 'enabled = false\n'):
                for literal in ('password = ""', 'password = "REPLACE_WITH_PASSWORD"',
                                AUTH + 'password = "REPLACE_WITH_PASSWORD"'):
                    path.write_text(route + literal)
                    with self.subTest(route=route, literal=literal), self.assertRaisesRegex(DeliveryError, 'Unknown SMTP route'):
                        load_profiles(path)

    def test_plain_auth_validated_before_queue_submission(self):
        path = Path(self.fixture.tmp.name) / 'profiles.toml'
        path.write_text(PLAIN_ROUTE + AUTH + OPT_IN)
        route, = load_profiles(path)[0].selected()
        self.assertTrue(route.allow_insecure_auth)
        self.assertEqual(route.mode, 'single')
        self.assertFalse(hasattr(route, 'password'))
        values = {'SMTP_PORTAL_PASSWORD': 'REPLACE_WITH_PASSWORD'}
        with patch('trailcam_smtp_bridge.smtp_transport.smtplib.SMTP') as factory:
            with self.assertRaisesRegex(DeliveryError, 'Missing configured SMTP password'):
                self.route([route], send_message, send_enabled=True, environ={})
            with self.assertRaisesRegex(ValueError, 'allow_insecure_auth'):
                self.route([replace(route, allow_insecure_auth=False)], send_message, send_enabled=True, environ=values)
            with self.assertRaisesRegex(ValueError, 'new route name'):
                self.route([replace(route, recipient='other@example.invalid')], send_message, send_enabled=True, environ=values)
            factory.assert_not_called()
            self.assertEqual(self.fixture.states(), ['downloaded', 'downloaded', 'pending'])
            client = factory.return_value.__enter__.return_value
            client.send_message.return_value = {}
            self.assertEqual(self.route([route], send_message, send_enabled=True, environ=values), 0)
            client.starttls.assert_not_called()
            client.login.assert_called_once_with(route.username, values[route.password_env])
            client.send_message.assert_called_once()
        self.assertEqual(self.fixture.states(), ['sent', 'downloaded', 'pending'])
        snapshot, = self.db.execute('SELECT route_json FROM delivery_routes').fetchone()
        self.assertNotIn(values[route.password_env], snapshot)
        self.assertNotIn(route.password_env, snapshot)

    def test_plaintext_warning_only_names_active_routes_and_identifies_auth(self):
        path = Path(self.fixture.tmp.name) / 'profiles.toml'
        path.write_text(PLAIN_ROUTE)
        relay, = load_profiles(path)[0].selected()
        self.assertFalse(relay.allow_insecure_auth)
        auth = replace(self.b, security='none', allow_insecure_auth=True)
        disabled = replace(camera(auth), enabled=False)
        paused = replace(auth, enabled=False, route_name='paused')
        logs = []
        warn_plaintext([camera(relay), disabled, camera(self.b, paused)], emit=logs.append)
        self.assertEqual(logs, ['WARNING: Unencrypted SMTP configured for: one/primary. '
                                'Configure certificate-verified TLS or STARTTLS when available.'])
        warn_plaintext([camera(relay), camera(auth, paused)], emit=logs.append)
        self.assertEqual(logs[-1], 'WARNING: Unencrypted SMTP configured for: one/primary, two/primary. '
                                   'Unencrypted authentication enabled for: two/primary. '
                                   'Configure certificate-verified TLS or STARTTLS when available.')

    def test_camera_password_loaded_from_file(self):
        path = Path(self.fixture.tmp.name) / '.env'
        path.write_text('PASS1=local-secret\n')
        path.chmod(0o600)
        import os
        send = Mock()
        with patch.dict(os.environ, {'TRAILCAM_SECRETS_FILE': str(path)}, clear=True):
            self.assertEqual(self.route([self.a], send, send_enabled=True), 0)
        self.assertEqual(send.call_args.args[-1], 'local-secret')
