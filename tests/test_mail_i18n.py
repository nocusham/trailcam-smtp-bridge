import datetime as dt
import hashlib
import io
import tempfile
import unittest
from contextlib import redirect_stderr
from email import policy
from email.parser import BytesParser
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from string import Formatter
from unittest.mock import patch

from deploy import config_compatibility
from trailcam_smtp_bridge.camera_smtp import DeliveryError, load_profiles
from trailcam_smtp_bridge.camera_telemetry import CameraObservation
from trailcam_smtp_bridge.health_alerts import load_alerts
from trailcam_smtp_bridge.mail_i18n import (
    CATALOGS, config_mail_language, mail_catalog, parse_mail_language,
)
from trailcam_smtp_bridge.mail_message import build_message, mail_heading, tag_text
from trailcam_smtp_bridge.mail_subject import camera_subject, capture_time
from trailcam_smtp_bridge.video_jpeg import CLASSIFICATIONS, FALLBACK_REASONS


VALID_CONFIG = """[[cameras]]
name = "Cam_1"
provider = "ucon"
uid = "synthetic"
enabled = true
[cameras.download]
reader = "native"
camera_timezone = "UTC"
[[cameras.smtp_routes]]
name = "primary"
host = "smtp.example.invalid"
from = "sender@example.invalid"
to = "recipient@example.invalid"
"""


def stamp(iso):
    return int(dt.datetime.fromisoformat(iso).timestamp())


def decoded(message):
    return BytesParser(policy=policy.default).parsebytes(message.as_bytes(policy=policy.SMTP))


def placeholders(text):
    return {field for _, field, _, _ in Formatter().parse(text) if field is not None}


class CatalogTests(unittest.TestCase):
    def test_catalogs_have_matching_keys_and_template_parameters(self):
        self.assertEqual(set(CATALOGS), {'de', 'en'})
        self.assertEqual(CATALOGS['de'].keys(), CATALOGS['en'].keys())
        for key, german in CATALOGS['de'].items():
            english = CATALOGS['en'][key]
            with self.subTest(key=key):
                if isinstance(german, dict):
                    self.assertEqual(german.keys(), english.keys())
                    for form, text in german.items():
                        self.assertEqual(placeholders(text), placeholders(english[form]))
                else:
                    self.assertEqual(placeholders(german), placeholders(english))
        for language, catalog in CATALOGS.items():
            for value in CLASSIFICATIONS:
                self.assertIn(f'value.classification.{value}', catalog)
            for value in FALLBACK_REASONS:
                self.assertIn(f'value.fallback.{value}', catalog)

    def test_language_validation_is_exact_default_and_sanitized(self):
        self.assertEqual(parse_mail_language(), 'de')
        self.assertEqual(config_mail_language({}), 'de')
        self.assertEqual(config_mail_language({'mail_language': 'de'}), 'de')
        self.assertEqual(config_mail_language({'mail_language': 'en'}), 'en')
        for value in (None, '', 'DE', ' en ', 'de-DE', 'fr', True, False, 1, 1.0, [], {}, ['de']):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'Invalid mail_language'):
                parse_mail_language(value)
        with self.assertRaises(ValueError) as caught:
            parse_mail_language('not-a-registered-language')
        self.assertNotIn('not-a-registered-language', str(caught.exception))

    def test_formatting_and_repeated_language_switches(self):
        winter = stamp('2026-01-15T13:52:05+00:00')
        summer = stamp('2026-07-15T13:52:05+00:00')
        for language, expected_winter, expected_summer, size in (
            ('de', '15.01.2026 14:52:05 MEZ', '15.07.2026 15:52:05 MESZ',
             '264.116 Bytes (258 KiB)'),
            ('en', '2026-01-15 14:52:05 CET', '2026-07-15 15:52:05 CEST',
             '264,116 bytes (258 KiB)'),
            ('de', '15.01.2026 14:52:05 MEZ', '15.07.2026 15:52:05 MESZ',
             '264.116 Bytes (258 KiB)'),
        ):
            with self.subTest(language=language):
                catalog = mail_catalog(language)
                self.assertEqual(capture_time(winter, mail_language=language), expected_winter)
                self.assertEqual(capture_time(summer, mail_language=language), expected_summer)
                self.assertEqual(catalog.file_size(264_116), size)
                self.assertEqual(catalog.unknown, 'unbekannt' if language == 'de' else 'unknown')
                self.assertEqual(catalog.boolean(True), 'ja' if language == 'de' else 'yes')
                self.assertEqual(catalog.boolean(False), 'nein' if language == 'de' else 'no')
        first = stamp('2026-10-25T00:30:00+00:00')
        second = stamp('2026-10-25T01:30:00+00:00')
        self.assertEqual(capture_time(first, mail_language='en'), '2026-10-25 02:30:00 CEST')
        self.assertEqual(capture_time(second, mail_language='en'), '2026-10-25 02:30:00 CET')
        self.assertEqual(capture_time(summer, timezone='Asia/Kathmandu', mail_language='en'),
                         '2026-07-15 19:37:05 +0545')
        self.assertEqual(camera_subject('Cam_1', [winter, winter + 60], grouped=True,
                                        mail_language='en'),
                         'Trail camera Cam_1 - 2 original photos - 2026-01-15 14:52:05 CET '
                         'to 2026-01-15 14:53:05 CET')
        self.assertEqual(camera_subject('Cam_1', [winter], grouped=True, mail_language='en'),
                         'Trail camera Cam_1 - 1 original photo - 2026-01-15 14:52:05 CET')
        self.assertEqual(mail_catalog('en').utc_time(0), '1970-01-01T00:00:00+00:00')


class MessageTests(unittest.TestCase):
    def setUp(self):
        self.stamp = stamp('2026-01-15T13:52:05+00:00')
        self.data = b'fixture'.ljust(264_116, b'\0')
        self.image = (self.data, 'jpg', 5120, 2880, 'Original Foto.jpg')
        self.event = {
            'itemid': 'sample', 'et_utc': self.stamp, 'type': 1, 'battery': 87,
            'ai_result': {'detected': True, 'nested': {'adult': False}},
            'user_tag': ['Waldrand', 'Nacht'],
        }
        self.observation = CameraObservation('Wiese Süd', 3, self.stamp + 120)

    def build(self, language, **kwargs):
        options = dict(camera_name='Cam_1', observation=self.observation, sd_original=True,
                       mail_language=language)
        options.update(kwargs)
        event = options.pop('event', self.event)
        image = options.pop('image', self.image)
        return build_message('sender@example.invalid', 'recipient@example.invalid',
                             image, event, **options)

    def test_decoded_photo_subjects_bodies_and_attachments_in_both_languages(self):
        expectations = {
            'de': ('Wildkamera - SMTP-Test', 'Aufnahme (UBIA): 15.01.2026, 14:52:05 MEZ',
                   'Dateigröße: 264.116 Bytes (258 KiB)', 'Bildquelle: SD-Original',
                   'Akku bei Aufnahme: 87 %', 'KI-Ergebnis: detected: ja, nested: adult: nein'),
            'en': ('Trail camera - SMTP test', 'Capture (UBIA): 2026-01-15 14:52:05 CET',
                   'File size: 264,116 bytes (258 KiB)', 'Image source: SD original',
                   'Battery at capture: 87 %', 'AI result: detected: yes, nested: adult: no'),
        }
        for language in ('de', 'en', 'de'):
            with self.subTest(language=language):
                message = decoded(self.build(language))
                subject, capture, size, source, battery, ai = expectations[language]
                self.assertEqual(str(message['Subject']), subject)
                body = message.get_body(preferencelist=('plain',)).get_content()
                for line in (capture, size, source, battery, ai,
                             'Markierungen: Waldrand, Nacht' if language == 'de'
                             else 'Tags: Waldrand, Nacht'):
                    self.assertIn(line, body)
                self.assertIn('Wiese Süd', body)
                self.assertIn('Original Foto.jpg', body)
                self.assertIn('sample', body)
                self.assertIn(hashlib.md5(self.data, usedforsecurity=False).hexdigest(), body)
                attachment, = message.iter_attachments()
                self.assertEqual(attachment.get_filename(), 'Original Foto.jpg')
                self.assertEqual(attachment.get_payload(decode=True), self.data)
                self.assertNotIn('X-Trailcam-Source-Kind', message)

    def test_trigger_line_reflects_the_stored_sd_event_code(self):
        for code, german, english in ((4, 'Auslöser: PIR', 'Trigger: PIR'),
                                      (3, 'Auslöser: WAKE', 'Trigger: WAKE'),
                                      (5, 'Auslöser: Code 5', 'Trigger: Code 5'),
                                      (0, 'Auslöser: Code 0', 'Trigger: Code 0')):
            with self.subTest(code=code):
                event = dict(self.event, sd_event_type=code)
                for language, expected in (('de', german), ('en', english)):
                    body = decoded(self.build(language, event=event)).get_body().get_content()
                    self.assertIn(expected, body)
        for event in (self.event, dict(self.event, sd_event_type=None),
                      dict(self.event, sd_event_type=128), dict(self.event, sd_event_type=-1),
                      dict(self.event, sd_event_type=True), dict(self.event, sd_event_type='4')):
            with self.subTest(event=event):
                for language, absent in (('de', 'Auslöser:'), ('en', 'Trigger:')):
                    body = decoded(self.build(language, event=event)).get_body().get_content()
                    self.assertNotIn(absent, body)

    def test_missing_values_nested_booleans_and_sanitizing(self):
        self.assertEqual(tag_text({'outer': [True, {'inner': False}]}, mail_language='de'),
                         'outer: ja, inner: nein')
        self.assertEqual(tag_text({'outer': [True, {'inner': False}]}, mail_language='en'),
                         'outer: yes, inner: no')
        event = {'itemid': ' line\nbreak ', 'et_utc': None, 'type': 4, 'battery': True,
                 'ai_result': {'known': True}, 'user_tag': [' free\ntext ']}
        for language, unknown, yes in (('de', 'unbekannt', 'ja'), ('en', 'unknown', 'yes')):
            with self.subTest(language=language):
                message = self.build(language, event=event, observation=None, camera_name=None)
                body = message.get_body().get_content()
                self.assertIn(unknown, body)
                self.assertIn(f'known: {yes}', body)
                self.assertIn('free text', body)
                self.assertIn('line break', body)
                self.assertNotIn('line\nbreak', body)

    def test_video_value_meanings_sources_and_technical_header(self):
        classifications = {
            'de': {'motion': 'Bewegung', 'no motion': 'Keine Bewegung',
                   'global disturbance': 'Globale Störung'},
            'en': {'motion': 'Motion', 'no motion': 'No motion',
                   'global disturbance': 'Global disturbance'},
        }
        fallbacks = {
            'de': {'no_motion': 'Keine Bewegung', 'global_disturbance': 'Globale Störung',
                   'analysis_error': 'Analysefehler'},
            'en': {'no_motion': 'No motion', 'global_disturbance': 'Global disturbance',
                   'analysis_error': 'Analysis error'},
        }
        for language in ('de', 'en'):
            for classification in CLASSIFICATIONS:
                for fallback in (*FALLBACK_REASONS, None):
                    with self.subTest(language=language, classification=classification, fallback=fallback):
                        event = dict(self.event, type=4)
                        video = {
                            'classification': classification, 'fallback_reason': fallback,
                            'panel_count': 1, 'selected_indices': [4], 'decoded_frames': 20,
                            'quality': 85,
                        }
                        message = decoded(self.build(language, event=event, video_derived=video,
                                                     footer_text=None, sd_original=False))
                        self.assertEqual(message['X-Trailcam-Source-Kind'], 'video-derived')
                        body = message.get_body().get_content()
                        self.assertIn(classifications[language][classification], body)
                        if fallback is None:
                            self.assertNotIn('Fallback reason:', body)
                            self.assertNotIn('Grund der Ersatzbildauswahl:', body)
                        else:
                            self.assertIn(fallbacks[language][fallback], body)
                        self.assertIn('sample', body)
                        self.assertIn('Original Foto.jpg', body)
        labelled = self.build('en', footer_text='Cam_1 | BAT 87% | SIG 3 | 2026-01-15 14:52:05 CET')
        self.assertIn('Image source: Labelled copy of the SD original', labelled.get_body().get_content())

    def test_heading_cache_separates_languages_when_version_is_missing(self):
        mail_heading.cache_clear()
        try:
            with (patch('trailcam_smtp_bridge.mail_message.tomllib.load', return_value={}),
                  patch('trailcam_smtp_bridge.mail_message.version', side_effect=PackageNotFoundError)):
                self.assertEqual(mail_heading('de'), 'trailcam-smtp-bridge - unbekannt')
                self.assertEqual(mail_heading('en'), 'trailcam-smtp-bridge - unknown')
                self.assertEqual(mail_heading('de'), 'trailcam-smtp-bridge - unbekannt')
        finally:
            mail_heading.cache_clear()

    def test_direct_builder_rejects_invalid_language(self):
        with self.assertRaisesRegex(ValueError, 'Invalid mail_language'):
            self.build('DE')


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / 'config.toml'

    def test_default_explicit_and_english_profiles_and_standalone_alerts(self):
        for prefix, expected in (('', 'de'), ('mail_language = "de"\n', 'de'),
                                 ('mail_language = "en"\n', 'en')):
            with self.subTest(prefix=prefix):
                self.config.write_text(prefix + VALID_CONFIG, encoding='utf-8')
                profile, = load_profiles(self.config)
                self.assertEqual(profile.mail_language, expected)
                self.assertEqual(profile.routes[0].mail_language, expected)
                self.assertEqual(load_alerts(self.config).mail_language, expected)
        self.config.write_text('mail_language = "en"\n[alerts]\nenabled = false\n', encoding='utf-8')
        settings = load_alerts(self.config)
        self.assertEqual(settings.mail_language, 'en')
        self.assertFalse(settings.enabled)

    def test_invalid_values_and_misplaced_keys_fail_even_when_disabled(self):
        values = ('""', '"DE"', '" en "', '"de-DE"', '"fr"', 'true', 'false', '1', '1.5',
                  '["de"]', '{ value = "de" }')
        for value in values:
            with self.subTest(value=value):
                self.config.write_text(f'mail_language = {value}\n' + VALID_CONFIG, encoding='utf-8')
                with self.assertRaises((ValueError, DeliveryError)) as caught:
                    load_profiles(self.config)
                self.assertNotIn(value, str(caught.exception))
        misplaced = (
            VALID_CONFIG.replace('enabled = true', 'enabled = false\nmail_language = "en"'),
            VALID_CONFIG.replace('name = "primary"', 'name = "primary"\nmail_language = "en"'),
            VALID_CONFIG.replace('reader = "native"', 'reader = "native"\nmail_language = "en"'),
            VALID_CONFIG.replace('[[cameras.smtp_routes]]',
                                 '[cameras.image_footer]\nmail_language = "en"\n[[cameras.smtp_routes]]'),
            '[alerts]\nmail_language = "en"\n' + VALID_CONFIG,
        )
        for raw in misplaced:
            with self.subTest(raw=raw):
                self.config.write_text(raw, encoding='utf-8')
                with self.assertRaises((ValueError, DeliveryError)):
                    load_profiles(self.config)

    def test_offline_preflight_rejects_language_before_secrets_network_or_output_values(self):
        invalid = 'mail_language = "not-a-registered-language"\n' + VALID_CONFIG
        self.config.write_text(invalid, encoding='utf-8')
        secrets = self.root / 'secrets.env'
        secrets.write_text('UCON_ACCOUNT=REPLACE_WITH_ACCOUNT\nUCON_PASSWORD=REPLACE_WITH_PASSWORD\n',
                           encoding='utf-8')
        secrets.chmod(0o600)
        errors = io.StringIO()
        with (patch('deploy.config_compatibility.os.geteuid', return_value=1000),
              patch('trailcam_smtp_bridge.local_credentials.read_secret_values') as read_secrets,
              patch('smtplib.SMTP') as smtp, patch('smtplib.SMTP_SSL') as smtp_ssl,
              patch('sys.argv', ['config-compatibility', '--config', str(self.config),
                                 '--secrets', str(secrets)]), redirect_stderr(errors)):
            self.assertEqual(config_compatibility.main(), 1)
        self.assertEqual(errors.getvalue(), 'Configuration check failed (ValueError).\n')
        self.assertNotIn('not-a-registered-language', errors.getvalue())
        self.assertNotIn('REPLACE_WITH_', errors.getvalue())
        read_secrets.assert_not_called()
        smtp.assert_not_called()
        smtp_ssl.assert_not_called()


if __name__ == '__main__':
    unittest.main()
