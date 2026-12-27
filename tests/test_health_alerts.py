import smtplib
import io
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import Mock, patch

from trailcam_smtp_bridge import health_alerts
from trailcam_smtp_bridge.camera_smtp import load_profiles
from trailcam_smtp_bridge.health_alerts import (AlertSettings, Notice, build_alert, dispatch_due, due_notices,
                           init_health, load_alerts, observe, parse_alerts)


ALERT_SECTIONS = """[alerts]
enabled = true
[alerts.smtp]
host = "smtp.example.invalid"
from = "sender@example.invalid"
to = "recipient@example.invalid"
"""
VALID_ALERT_CONFIG = 'mail_language = "en"\n' + ALERT_SECTIONS
LANGUAGE_MARKER = 'invalid-placement-marker'


def misplaced_language_configs():
    placement = f'mail_language = "{LANGUAGE_MARKER}"\n'
    sections = {
        'logging': '[logging]\n' + placement,
        'camera': '[[cameras]]\n' + placement,
        'disabled_camera': '[[cameras]]\nenabled = false\n' + placement,
        'camera_download': '[[cameras]]\n[cameras.download]\n' + placement,
        'camera_image_footer': '[[cameras]]\n[cameras.image_footer]\n' + placement,
        'camera_video_jpeg': '[[cameras]]\n[cameras.video_jpeg]\n' + placement,
        'smtp_route': '[[cameras]]\n[[cameras.smtp_routes]]\n' + placement,
    }
    configs = {name: 'mail_language = "en"\n' + prefix + ALERT_SECTIONS
               for name, prefix in sections.items()}
    configs['alerts'] = VALID_ALERT_CONFIG.replace('[alerts]\n', '[alerts]\n' + placement)
    configs['alert_smtp'] = VALID_ALERT_CONFIG.replace('[alerts.smtp]\n', '[alerts.smtp]\n' + placement)
    return configs


class HealthAlertTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'health.sqlite3'
        self.db = sqlite3.connect(self.path)
        self.addCleanup(lambda: self.db.close())
        init_health(self.db)
        self.settings = AlertSettings(enabled=True, sender='s@example.invalid', recipient='r@example.invalid')
        self.cameras = {'ucon:uid-a': 'cam-a', 'ucon:uid-b': 'cam-b'}
        self.send = Mock()

    def check(self, category, scope, now, healthy=False, **kwargs):
        observe(self.db, category, scope, healthy=healthy, now=now, **kwargs)

    def dispatch(self, now, settings=None):
        return dispatch_due(self.db, settings or self.settings, now, self.cameras,
                            self.send, emit=lambda _: None)

    def test_transient_api_never_alerts(self):
        self.check('api', 'ucon', 0)
        self.check('api', 'ucon', 1800, healthy=True)
        self.assertEqual(self.dispatch(3600), (0, 0))
        self.send.assert_not_called()

    def test_api_needs_actual_failures_spanning_threshold(self):
        self.check('api', 'ucon', 0)
        self.assertEqual(self.dispatch(99999), (0, 0))
        self.check('api', 'ucon', 1800)
        self.assertEqual(self.dispatch(1800), (1, 0))

    def test_blocked_login_matures_without_retry(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        self.assertEqual(self.dispatch(899), (0, 0))
        self.assertEqual(self.dispatch(900), (1, 0))
        self.assertIn('20005', self.send.call_args.args[0].get_content())

    def test_camera_isolated_and_requires_confirmed_span(self):
        self.check('camera', 'ucon:uid-a', 0)
        self.check('camera', 'ucon:uid-b', 0)
        self.check('camera', 'ucon:uid-b', 86400, healthy=True)
        self.assertEqual(self.dispatch(86400), (0, 0))
        self.check('camera', 'ucon:uid-a', 86400)
        self.assertEqual(self.dispatch(86400), (1, 0))
        msg = self.send.call_args.args[0]
        self.assertIn('cam-a', msg['Subject'])
        self.assertNotIn('uid-a', msg.as_string())
        self.assertEqual(list(msg.iter_attachments()), [])

    def test_repeat_and_restart(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        self.dispatch(900)
        self.db.close()
        self.db = sqlite3.connect(self.path)
        init_health(self.db)
        self.assertEqual(self.dispatch(901), (0, 0))
        self.assertEqual(self.dispatch(900 + 86400), (1, 0))
        self.assertEqual(self.send.call_count, 2)

    def test_recovery_once_and_new_incident(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        self.dispatch(900)
        self.check('login', 'ucon', 901, healthy=True)
        self.assertEqual(self.dispatch(901), (1, 0))
        self.assertIn('Entwarnung', self.send.call_args.args[0]['Subject'])
        self.assertEqual(self.dispatch(902), (0, 0))
        self.check('login', 'ucon', 903, code=20005, blocked=True)
        self.assertEqual(self.dispatch(1803), (1, 0))

    def test_failed_alarm_retry_throttled(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        self.send.side_effect = smtplib.SMTPDataError(451, b'fixture rejection')
        self.assertEqual(self.dispatch(900), (0, 1))
        self.assertEqual(self.dispatch(4499), (0, 0))
        self.send.side_effect = None
        self.assertEqual(self.dispatch(4500), (1, 0))

    def test_uncertain_alarm_waits_for_regular_repeat_across_restart(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        self.send.side_effect = TimeoutError
        self.assertEqual(self.dispatch(900), (0, 1))
        original = str(self.send.call_args.args[0]['Message-ID'])
        self.db.close()
        self.db = sqlite3.connect(self.path)
        self.send.side_effect = None
        self.assertEqual(self.dispatch(4500), (0, 0))
        self.assertEqual(self.dispatch(900 + 86400), (1, 0))
        self.assertNotEqual(str(self.send.call_args.args[0]['Message-ID']), original)
        self.assertEqual(self.db.execute('SELECT outcome FROM alert_deliveries ORDER BY started_utc').fetchall(),
                         [('uncertain',),('accepted',)])

    def test_uncertain_recovery_is_not_sent_again(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        self.assertEqual(self.dispatch(900), (1, 0))
        self.check('login', 'ucon', 900, healthy=True)
        self.send.side_effect = TimeoutError
        self.assertEqual(self.dispatch(900), (0, 1))
        self.db.close()
        self.db = sqlite3.connect(self.path)
        self.send.side_effect = None
        self.assertEqual(self.dispatch(900 + 2 * 86400), (0, 0))
        self.assertEqual(self.send.call_count, 2)

    def test_commit_failure_after_acceptance_keeps_uncertain_attempt(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        def accepted(_):
            self.db.execute("""CREATE TRIGGER fixture_fail BEFORE UPDATE OF outcome ON alert_deliveries
                    BEGIN SELECT RAISE(ABORT, 'fixture commit failure'); END""")
        self.send.side_effect = accepted
        with self.assertRaises(sqlite3.IntegrityError):
            self.dispatch(900)
        self.assertEqual(self.db.execute('SELECT outcome FROM alert_deliveries').fetchall(), [('uncertain',)])
        self.assertEqual(self.dispatch(4500), (0, 0))

    def test_shared_pacer_defers_without_marking_alarm_attempt(self):
        from trailcam_smtp_bridge.smtp_pacing import Pacer, NANOSECONDS
        now = 900
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        pacer = Pacer(self.db, clock=lambda: now * NANOSECONDS)
        self.assertTrue(pacer.reserve())
        self.assertEqual(dispatch_due(self.db, self.settings, now, self.cameras, self.send,
                                      pacer=pacer, emit=lambda _: None), (0, 0))
        self.assertEqual(self.db.execute('SELECT last_attempt FROM health_incidents').fetchone(), (None,))
        now += 30
        self.assertEqual(dispatch_due(self.db, self.settings, now, self.cameras, self.send,
                                      pacer=pacer, emit=lambda _: None), (1, 0))
        self.assertFalse(pacer.reserve())

    def test_disabled_and_unknown_camera(self):
        self.check('camera', 'ucon:unknown', 0)
        self.check('camera', 'ucon:unknown', 86400)
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        self.assertEqual(self.dispatch(86400, replace(self.settings, enabled=False)), (0, 0))
        self.assertEqual(len(due_notices(self.db, self.settings, 86400, self.cameras)), 1)

    def test_recovery_disabled(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        self.dispatch(900)
        self.check('login', 'ucon', 901, healthy=True)
        self.assertEqual(self.dispatch(901, replace(self.settings, recovery=False)), (0, 0))

    def test_config_optional_and_strict(self):
        self.assertFalse(parse_alerts(None).enabled)
        raw = {'enabled': True, 'smtp': {'host': 'smtp.example.invalid', 'from': 's@example.invalid',
                                         'to': 'r@example.invalid', 'username': 'u', 'password_env': 'ALERT_PASS'}}
        self.assertEqual(parse_alerts(raw).password_env, 'ALERT_PASS')
        for change in ({'security': 'none'}, {'allow_insecure_auth': True}, {'allow_insecure_auth': False},
                       {'host': 'smtp://smtp.example.invalid'}, {'other': True},
                       {'password': 'REPLACE_WITH_PASSWORD'}, {'password_env': ''},
                       {'to': 'a@example.invalid,b@example.invalid'}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                parse_alerts({**raw, 'smtp': {**raw['smtp'], **change}})
        with self.assertRaises(ValueError):
            parse_alerts({**raw, 'login_minutes': True})

    def test_manual_test_plain_text(self):
        msg = build_alert(self.settings)
        self.assertEqual(msg.get_content_type(), 'text/plain')
        self.assertEqual(msg['To'], 'r@example.invalid')
        self.assertIn('SMTP-Alarmtest', msg.get_content())

    def test_manual_test_english(self):
        msg = build_alert(replace(self.settings, mail_language='en'))
        self.assertEqual(msg['Subject'], 'Trail camera: Health alert test')
        self.assertEqual(msg.get_content(),
                         'This is a manual SMTP health alert test. No camera failure was detected.\n')

    def test_all_alert_categories_failures_repeats_and_recoveries_in_english(self):
        categories = {
            'login': 'Login', 'api': 'Cloud API', 'camera': 'Original download',
            'inactivity': 'Missing activity',
        }
        settings = replace(self.settings, mail_language='en')
        for category, label in categories.items():
            with self.subTest(category=category):
                notice = Notice(category, 'scope', 'Cam_1', 0, 60, 2, 20005, None)
                message = build_alert(settings, notice)
                decoded = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
                self.assertEqual(str(decoded['Subject']), f'Trail camera: Failure – Cam_1 / {label}')
                body = decoded.get_content()
                self.assertIn(f'Failure: Cam_1 / {label}', body)
                self.assertIn('First failure: 1970-01-01T00:00:00+00:00', body)
                self.assertIn('Last failure: 1970-01-01T00:01:00+00:00', body)
                self.assertIn('Failed checks: 2', body)
                self.assertIn('API code: 20005', body)
                repeated = build_alert(settings, notice)
                self.assertEqual(str(repeated['Subject']), str(message['Subject']))
                self.assertEqual(repeated.get_content(), message.get_content())
                if category == 'inactivity':
                    self.assertIn('this alone does not prove that the camera is offline', body)
                recovered = build_alert(settings, replace(notice, recovered_at=120))
                self.assertIn('Recovery', str(recovered['Subject']))
                self.assertIn('Successful check: 1970-01-01T00:02:00+00:00', recovered.get_content())
                if category == 'inactivity':
                    self.assertIn('New activity reported.', recovered.get_content())

    def test_invalid_language_stops_before_alarm_queue_write_or_send(self):
        self.check('login', 'ucon', 0, code=20005, blocked=True)
        before = self.db.serialize()
        with self.assertRaisesRegex(ValueError, 'Invalid mail_language'):
            self.dispatch(900, replace(self.settings, mail_language='DE'))
        self.send.assert_not_called()
        self.assertEqual(self.db.serialize(), before)


class AlertConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.config = Path(temporary.name) / 'config.toml'

    def run_cli(self, raw):
        self.config.write_text(raw, encoding='utf-8')
        output = io.StringIO()
        sender = Mock()
        with (patch.object(health_alerts, 'smtp_sender', return_value=sender) as factory,
              patch('sys.argv', ['health-alerts', '--config', str(self.config), '--send-test']),
              redirect_stdout(output)):
            rc = health_alerts.main()
        return rc, output.getvalue(), factory, sender

    def test_both_parsers_reject_every_misplaced_language_key(self):
        for name, raw in misplaced_language_configs().items():
            for loader in (load_alerts, load_profiles):
                with self.subTest(section=name, loader=loader.__name__):
                    self.config.write_text(raw, encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, '^Invalid mail_language placement$') as caught:
                        loader(self.config)
                    self.assertNotIn(LANGUAGE_MARKER, str(caught.exception))

    def test_send_test_cli_rejects_misplaced_language_before_smtp(self):
        for name, raw in misplaced_language_configs().items():
            with self.subTest(section=name):
                rc, output, factory, sender = self.run_cli(raw)
                self.assertEqual(rc, 1)
                self.assertIn('Alert test failed;', output)
                self.assertNotIn(LANGUAGE_MARKER, output)
                factory.assert_not_called()
                sender.assert_not_called()

    def test_send_test_cli_accepts_english_alerts_without_cameras(self):
        self.config.write_text(VALID_ALERT_CONFIG, encoding='utf-8')
        settings = load_alerts(self.config)
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.mail_language, 'en')
        rc, output, factory, sender = self.run_cli(VALID_ALERT_CONFIG)
        self.assertEqual(rc, 0, output)
        factory.assert_called_once()
        sender.assert_called_once()
        message = sender.call_args.args[0]
        self.assertEqual(str(message['Subject']), 'Trail camera: Health alert test')
        self.assertEqual(message.get_content(),
                         'This is a manual SMTP health alert test. No camera failure was detected.\n')
