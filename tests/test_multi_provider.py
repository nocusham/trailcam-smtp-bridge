"""Offline multi-provider foundation tests (Schema 5, Ucon + UBox isolation, no network)."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import shutil
import sqlite3
import tempfile
import tomllib
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx

from deploy import config_compatibility, schema_compatibility, state_backup
from tests.test_video_jpeg import _base_frame, _encode_mp4, _fast_codec, _with_blob
from tests.test_regional_api import (
    REGIONAL_HOST,
    REGIONAL_ORIGIN,
    TEST_RULE,
    configure_simulated_regional_client,
    regional_rule,
    simulated_dns,
)
from trailcam_smtp_bridge.safe_diagnostics import UNVERIFIED_REGIONAL_API_WARNING
from trailcam_smtp_bridge import (
    automatic_receipts,
    camera_smtp,
    cloud_api,
    cloud_intake,
    devices,
    health_alerts,
    history,
    mail_message,
    media_paths,
    queue_schema,
    route_state,
    trailcam_service,
    video_delivery,
)
from trailcam_smtp_bridge.camera_smtp import DeliveryError, load_profiles
from trailcam_smtp_bridge.camera_telemetry import (
    REFRESH_SECONDS,
    init_telemetry,
    latest_camera_observation,
    record_history,
    record_snapshot,
)
from trailcam_smtp_bridge.cloud_image import validate_original
from trailcam_smtp_bridge.cloud_intake import Intake, init_intake, login_blocked, resume_login
from trailcam_smtp_bridge.cloud_providers import (
    UBOX_DEVICES_PATH,
    UBOX_LOGIN_PATH,
    camera_key,
    split_camera_key,
)
from trailcam_smtp_bridge.event_queue import ingest_events, open_queue
from trailcam_smtp_bridge.media_retention import cleanup, parse_retention, prune_metadata
from trailcam_smtp_bridge.queue_download import batch_lock, store_download
from trailcam_smtp_bridge.smtp_pacing import NANOSECONDS

SHARED_UID = 'SYNTHETIC-SHARED-01'
UCON_KEY = camera_key('ucon', SHARED_UID)
UBOX_KEY = camera_key('ubox', SHARED_UID)
UCON_ORIGIN = 'https://portal-uni-acc.ubiam.com'
UBOX_LOGIN_ORIGIN = 'https://portal-uni.ubianet.com'
UBOX_ASSIGNED_ORIGIN = 'https://portal-uni-acc.ubiam.com'
DAY = 86400
BASE_NOW = 1_767_225_600

UCON_ROUTE = """[[cameras.smtp_routes]]
name = "ucon_archive"
host = "smtp.example.invalid"
security = "tls"
from = "sender@example.invalid"
to = "ucon-archive@example.invalid"
username = "sender@example.invalid"
password_env = "SMTP_PASSWORD"
mode = "single"
limit = 1
"""

UBOX_ROUTE = """[[cameras.smtp_routes]]
name = "ubox_archive"
host = "smtp.example.invalid"
security = "tls"
from = "sender@example.invalid"
to = "ubox-archive@example.invalid"
username = "sender@example.invalid"
password_env = "SMTP_PASSWORD"
mode = "single"
limit = 1
"""

MIXED_CONFIG = f"""timezone = "UTC"
[retention]
enabled = true
sent_image_hours = 24
[alerts]
enabled = true
login_minutes = 15
api_minutes = 30
camera_hours = 24
repeat_hours = 24
retry_minutes = 60
recovery = true
[alerts.smtp]
host = "alerts.example.invalid"
security = "starttls"
from = "alerts@example.invalid"
to = "operator@example.invalid"
username = "alerts@example.invalid"
password_env = "ALERT_SMTP_PASSWORD"

[[cameras]]
name = "ucon_shared"
provider = "ucon"
uid = "{SHARED_UID}"
enabled = true
inactivity_warning = true
inactivity_days = 7
[cameras.download]
reader = "native"
camera_timezone = "UTC"
{UCON_ROUTE}
[[cameras]]
name = "ubox_shared"
provider = "ubox"
uid = "{SHARED_UID}"
enabled = true
inactivity_warning = true
inactivity_days = 7
[cameras.download]
reader = "native"
camera_timezone = "UTC"
{UBOX_ROUTE}"""

SHARED_PORTAL = (MIXED_CONFIG.replace('ucon-archive@example.invalid', 'portal@example.invalid')
                 .replace('ubox-archive@example.invalid', 'PORTAL@example.invalid'))

EXPLICIT_MIXED_CONFIG = (MIXED_CONFIG
                         .replace('provider = "ucon"', 'provider = "ucon"\nmedia_mode = "photo"')
                         .replace('provider = "ubox"', 'provider = "ubox"\nmedia_mode = "video_jpeg"'))

EXTRA_CAMERA = f"""[[cameras]]
name = "extra"
provider = "ucon"
uid = "synthetic-extra"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
{UCON_ROUTE}"""

CAMERA_TABLES = tuple(
    name for name in queue_schema.DDL
    if name not in ('cloud_runtime', 'smtp_pacing', 'health_incidents', 'alert_deliveries')
)


def _private_file(path: Path, text: str) -> Path:
    path.write_text(text, encoding='utf-8')
    path.chmod(0o600)
    return path


def _make_jpeg_bytes(color: str = 'green') -> bytes:
    from PIL import Image
    buf = io.BytesIO()
    Image.new('RGB', (64, 48), color).save(buf, 'JPEG')
    return buf.getvalue()


def _minimal_row(table: str, camera_uid: str) -> tuple:
    if table == 'events':
        return (camera_uid, 'ev1', 100, '{"type":1}', 'pending', '{}')
    if table == 'event_routes':
        return (camera_uid, 'ev1', 'archive', 'open', None, 0)
    if table == 'downloads':
        return (camera_uid, 'ev1', 100, '/media/a.jpg', 'a' * 64, 12, 64, 48)
    if table == 'download_attempts':
        return ('/media/att1', camera_uid, 'ev1', 100)
    if table == 'download_retries':
        return (camera_uid, 'ev1', 100, 100, 0, None, None, None, None)
    if table == 'deliveries':
        return (camera_uid, 'archive', 'ev1', '<m1@example.invalid>', 100, None)
    if table == 'delivery_routes':
        return (camera_uid, 'archive', 'ev1', '{}')
    if table == 'delivery_marks':
        return (camera_uid, 'ev1', 'r@example.invalid', 100, 100)
    if table == 'smtp_route_bindings':
        return (camera_uid, 'archive', 'r@example.invalid')
    if table == 'smtp_retries':
        return (camera_uid, 'archive', 1, 100, 200)
    if table == 'smtp_size_limits':
        return (camera_uid, 'archive', '{}', 10000, 200)
    if table == 'media_cleanup':
        return (camera_uid, 'ev1', 100, 12)
    if table == 'original_repairs':
        return ('/media/a.jpg', camera_uid, 'ev1', 'a' * 64, 12, 'missing', 100)
    if table == 'sd_intake':
        return (camera_uid, 100, 100, None, None, None, 0, 0, None, None, 0, None)
    if table == 'cloud_cursors':
        return (camera_uid, 100, 100)
    if table == 'historical_deliveries':
        return (camera_uid, 'archive', 'ev1', '<m1@example.invalid>', 100, 100, None, '{}', 'p', 'a' * 64, 12, '{}')
    if table == 'delivery_resolutions':
        return ('automatic', camera_uid, 'archive', '<m1@example.invalid>', 100, 100, 'accepted', None, '[]', 'ref')
    if table == 'camera_telemetry':
        return (camera_uid, 100, 100, 1, 80, 3, '2', 0, 0, None, 'cloud_activity', 100, 'active')
    if table == 'camera_telemetry_history':
        return (camera_uid, 100, 100, 80, 3, '2', 0, 0)
    if table == 'diagnostic_events':
        return (camera_uid, 'ev1', 100, '{}')
    raise AssertionError(f'Unhandled table: {table}')


class MultiProviderSchemaAndBackupTests(unittest.TestCase):
    def test_schema_5_ddl_parity_and_reject_older_schemas(self):
        self.assertEqual(queue_schema.SCHEMA_VERSION, 5)
        self.assertEqual(schema_compatibility.SCHEMA_VERSION, 5)
        self.assertEqual(queue_schema.DDL, schema_compatibility.DDL)
        self.assertEqual(len(queue_schema.DDL), 24)
        self.assertEqual(len(CAMERA_TABLES), 20)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for label, version in (('schema1', 0), ('schema2', 2), ('schema3', 3), ('schema4', 4)):
                db_path = root / f'{label}.sqlite3'
                with closing(sqlite3.connect(db_path)) as db:
                    for ddl in queue_schema.DDL.values():
                        db.execute(ddl)
                    db.execute(f'PRAGMA user_version = {version}')
                    db.commit()
                before = db_path.read_bytes()
                with self.assertRaises(ValueError):
                    open_queue(db_path)
                self.assertEqual(db_path.read_bytes(), before)
                with closing(sqlite3.connect(db_path)) as db:
                    with self.assertRaises(ValueError):
                        schema_compatibility.check_schema(db)
                self.assertEqual(db_path.read_bytes(), before)

    def test_check_constraints_enforce_canonical_keys_and_providers(self):
        invalid_keys = ('raw', 'ucon:', 'ubox:', 'other:cam', 'UCON:cam', '')
        with closing(sqlite3.connect(':memory:')) as db:
            queue_schema.initialize(db)
            db.execute('PRAGMA foreign_keys = OFF')
            for table in CAMERA_TABLES:
                row = _minimal_row(table, 'ucon:valid')
                placeholders = ','.join('?' for _ in row)
                for bad in invalid_keys:
                    with self.subTest(table=table, bad=bad):
                        with self.assertRaises(sqlite3.IntegrityError):
                            db.execute(f'INSERT INTO {table} VALUES ({placeholders})', (bad, *row[1:])) \
                                if table not in ('download_attempts', 'delivery_resolutions', 'original_repairs') else (
                                db.execute(f'INSERT INTO {table} VALUES ({placeholders})',
                                           (row[0], bad, *row[2:])))
            # smtp_pacing permits NULL or canonical keys only.
            db.execute('INSERT INTO smtp_pacing VALUES (1, 100, NULL, NULL)')
            for bad in invalid_keys:
                with self.subTest(table='smtp_pacing', bad=bad):
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute('UPDATE smtp_pacing SET camera_uid=? WHERE id=1', (bad,))
            db.execute('UPDATE smtp_pacing SET camera_uid=? WHERE id=1', (UBOX_KEY,))
            # cloud_runtime permits only 'ucon' and 'ubox'.
            for bad in ('other', '', 1):
                with self.subTest(table='cloud_runtime', bad=bad):
                    with self.assertRaises(sqlite3.IntegrityError):
                        db.execute('INSERT INTO cloud_runtime VALUES (?, 0, 0)', (bad,))
            db.execute("INSERT INTO cloud_runtime VALUES ('ucon', 0, 0)")
            db.execute("INSERT INTO cloud_runtime VALUES ('ubox', 0, 0)")

    def test_backup_check_routes_and_mixed_schema_5_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_dir = root / 'config'
            state_dir = root / 'state'
            media_dir = state_dir / 'media'
            for folder in (cfg_dir, state_dir, media_dir):
                folder.mkdir(mode=0o700)
            cfg_path = _private_file(cfg_dir / 'config.toml', MIXED_CONFIG)
            _private_file(
                cfg_dir / '.env',
                'UCON_ACCOUNT=u@example.invalid\nUCON_PASSWORD=p1\n'
                'UBOX_ACCOUNT=b@example.invalid\nUBOX_PASSWORD=p2\n'
                'SMTP_PASSWORD=s1\nALERT_SMTP_PASSWORD=s2\n',
            )
            queue_path = state_dir / 'events.sqlite3'
            profiles = load_profiles(cfg_path)
            with batch_lock(queue_path, create=True), closing(open_queue(queue_path)) as db:
                init_intake(db, [p.queue_key for p in profiles], BASE_NOW)
                init_telemetry(db)
            jpeg = _make_jpeg_bytes('blue')
            for prov, key, route in (('ucon', UCON_KEY, profiles[0].routes[0]),
                                     ('ubox', UBOX_KEY, profiles[1].routes[0])):
                event = {'uid': SHARED_UID, 'itemid': 'ev-same', 'et_utc': BASE_NOW + 10, 'type': 1}
                ingest_events(queue_path, key, [event], routes=[route])

                def write_img(folder, payload=jpeg):
                    dest = folder / 'orig.jpg'
                    dest.write_bytes(payload)
                    dest.chmod(0o600)
                    return dest

                store_download(
                    queue_path, key, 'ev-same', BASE_NOW + 10, BASE_NOW + 10,
                    media_dir, write_img, validate_original,
                    expected=(hashlib.sha256(jpeg).hexdigest(), len(jpeg), 64, 48),
                )
            backup_dir = root / 'backup'
            self.assertEqual(state_backup.create_backup(cfg_dir, state_dir, backup_dir), {'downloaded': 2})
            state_backup.verify_backup(backup_dir)
            self.assertEqual(schema_compatibility.check_backup_schema(backup_dir),
                             {'schema_contract': 5, 'tables': 24})
            self.assertEqual(state_backup.rehearse(backup_dir, root / 'rehearse'), {'downloaded': 2})

            # Injecting a non-canonical binding that passes SQLite GLOB fails check_routes.
            with closing(sqlite3.connect(':memory:')) as bad_db:
                queue_schema.initialize(bad_db)
                bad_db.execute(
                    'INSERT INTO smtp_route_bindings VALUES (?, ?, ?)',
                    ('ucon: bad\n', 'archive', 'r@example.invalid'),
                )
                with self.assertRaisesRegex(state_backup.BackupError, 'Invalid SMTP binding'):
                    state_backup.check_routes(bad_db)

    def test_shared_recipient_receipts_survive_backup_and_rehearsal(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config, state = root / 'config', root / 'state'
        config.mkdir(mode=0o700)
        state.mkdir(mode=0o700)
        extra = EXTRA_CAMERA.replace('ucon-archive@example.invalid', 'portal@example.invalid')
        profiles = load_profiles(_private_file(config / 'config.toml', SHARED_PORTAL + extra))
        _private_file(config / '.env', '')
        logs = []
        camera_smtp.warn_plaintext(profiles, emit=logs.append)
        self.assertEqual(logs, [])

        # All three cameras use the same event ID, capture second and portal device.
        queue = state / 'events.sqlite3'
        event = {'itemid': 'same', 'et_utc': BASE_NOW, 'type': 1}
        send = Mock()
        with batch_lock(queue, create=True), closing(open_queue(queue)) as db:
            images = [_make_jpeg_bytes(color) for color in ('red', 'green', 'blue')]
            for profile, jpeg in zip(profiles, images, strict=True):
                ingest_events(queue, profile.queue_key, [dict(event, uid=profile.uid)], routes=profile.selected())
                store_download(queue, profile.queue_key, 'same', BASE_NOW, BASE_NOW, state / 'media',
                               lambda folder, data=jpeg: _write_bin(folder / 'orig.jpg', data), validate_original,
                               expected=(hashlib.sha256(jpeg).hexdigest(), len(jpeg), 64, 48))
            for _ in range(2):
                self.assertEqual(camera_smtp.route_batch(
                    db, profiles, BASE_NOW, BASE_NOW + 1, send_enabled=True, emit=logs.append,
                    load_image=mail_message.load_original, build_message=mail_message.build_message,
                    send_message=send, environ={'SMTP_PASSWORD': 'synthetic'}), 0, logs)
                self.assertEqual(send.call_count, 3)
            for call, jpeg in zip(send.call_args_list, images, strict=True):
                message = call.args[0]
                self.assertEqual(str(message['To']).lower(), 'portal@example.invalid')
                attachment, = message.iter_attachments()
                self.assertEqual(attachment.get_payload(decode=True), jpeg)
            keys = sorted(p.queue_key for p in profiles)
            for table in ('smtp_route_bindings', 'delivery_marks'):
                rows = db.execute(f'SELECT camera_uid,recipient_key FROM {table} ORDER BY camera_uid')
                self.assertEqual(rows.fetchall(), [(key, 'portal@example.invalid') for key in keys])
            self.assertEqual(db.execute('SELECT camera_uid FROM deliveries WHERE accepted_utc IS NOT NULL '
                                        'ORDER BY camera_uid').fetchall(), [(key,) for key in keys])
        backup = root / 'backup'
        self.assertEqual(state_backup.create_backup(config, state, backup), {'sent': 3})
        state_backup.verify_backup(backup)
        self.assertEqual(schema_compatibility.check_backup_schema(backup), {'schema_contract': 5, 'tables': 24})
        self.assertEqual(state_backup.rehearse(backup, root / 'rehearse'), {'sent': 3})

    def test_camera_key_helpers(self):
        self.assertEqual(camera_key('ucon', SHARED_UID), UCON_KEY)
        self.assertEqual(split_camera_key(UBOX_KEY), ('ubox', SHARED_UID))
        for bad_prov, bad_uid in (('other', 'x'), ('', 'x'), ('ucon', ''), ('ucon', ' x'), ('ucon', 'x\n')):
            with self.assertRaises(ValueError):
                camera_key(bad_prov, bad_uid)
        for bad_key in ('', 'raw', 'ucon:', 'ubox:', 'UCON:x', 'other:x', 'ucon: x'):
            with self.assertRaises(ValueError):
                split_camera_key(bad_key)


class MultiProviderConfigAndTemplateTests(unittest.TestCase):
    def _write_cfg(self, root: Path, text: str, name: str = 'config.toml') -> Path:
        path = root / name
        path.write_text(text, encoding='utf-8')
        return path

    def test_media_mode_wishes_validation_and_misplaced_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for provider in ('ucon', 'ubox'):
                route = UCON_ROUTE if provider == 'ucon' else UBOX_ROUTE

                def with_mode(text, line, provider=provider):
                    return text.replace(f'provider = "{provider}"',
                                        f'provider = "{provider}"\n{line}', 1)

                for enabled in (False, True):
                    base = (f'timezone = "UTC"\n[[cameras]]\nname = "cam"\nprovider = "{provider}"\n'
                            f'uid = "SYN-1"\nenabled = {str(enabled).lower()}\n[cameras.download]\n'
                            f'reader = "native"\ncamera_timezone = "UTC"\n{route}')
                    for offline in (False, True):
                        with self.subTest(provider=provider, offline=offline, enabled=enabled):
                            profile, = load_profiles(self._write_cfg(root, base), offline=offline)
                            self.assertIsNone(profile.media_mode)
                            self.assertIs(profile.enabled, enabled)
                            self.assertEqual(profile.queue_key, f'{provider}:SYN-1')
                            for mode in ('photo', 'video_jpeg'):
                                explicit = with_mode(base, f'media_mode = "{mode}"')
                                row, = tomllib.loads(explicit)['cameras']
                                self.assertEqual(row['media_mode'], mode)
                                self.assertIs(row['enabled'], enabled)
                                profile, = load_profiles(self._write_cfg(root, explicit), offline=offline)
                                self.assertEqual(profile.media_mode, mode)
                                self.assertIs(profile.enabled, enabled)
                                self.assertEqual(profile.queue_key, f'{provider}:SYN-1')
                            for raw, parsed in (
                                    ('""', ''), ('"auto"', 'auto'), ('" auto"', ' auto'),
                                    ('"photo "', 'photo '), ('"Photo"', 'Photo'),
                                    ('"VIDEO_JPEG"', 'VIDEO_JPEG'), ('"snapshot"', 'snapshot'),
                                    ('123', 123), ('1.5', 1.5), ('true', True),
                                    ('["photo"]', ['photo']), ('{ mode = "photo" }', {'mode': 'photo'})):
                                invalid = with_mode(base, f'media_mode = {raw}')
                                row, = tomllib.loads(invalid)['cameras']
                                self.assertEqual(row['media_mode'], parsed)
                                self.assertIs(row['enabled'], enabled)
                                with self.subTest(provider=provider, offline=offline,
                                                  enabled=enabled, raw=raw):
                                    with self.assertRaises(DeliveryError) as caught:
                                        load_profiles(self._write_cfg(root, invalid), offline=offline)
                                    self.assertEqual(str(caught.exception), 'Invalid camera media mode')
                disabled = (f'timezone = "UTC"\n[[cameras]]\nname = "cam"\nprovider = "{provider}"\n'
                            f'uid = "SYN-1"\nenabled = false\n[cameras.download]\nreader = "native"\n'
                            f'camera_timezone = "UTC"\n{route}')
                misplaced = (
                    ('media_mode = "photo"\n' + disabled, DeliveryError),
                    (disabled.replace('[cameras.download]\n',
                                      '[cameras.download]\nmedia_mode = "photo"\n'), ValueError),
                    (disabled.replace('[cameras.download]',
                                      '[cameras.video_jpeg]\nmedia_mode = "photo"\n\n[cameras.download]'),
                     ValueError),
                    (disabled + 'media_mode = "photo"\n', DeliveryError),
                )
                for text, error in misplaced:
                    with self.subTest(provider=provider, error=error):
                        with self.assertRaises(error):
                            load_profiles(self._write_cfg(root, text), offline=True)

    def test_invalid_second_media_mode_aborts_after_valid_first_profile(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = (f'timezone = "UTC"\n[[cameras]]\nname = "one"\nprovider = "ucon"\nuid = "SYN-1"\n'
                     f'enabled = false\n[cameras.download]\nreader = "native"\ncamera_timezone = "UTC"\n'
                     f'{UCON_ROUTE}')
            second = first.replace('name = "one"', 'name = "two"').replace('uid = "SYN-1"', 'uid = "SYN-2"')
            second = second.replace('timezone = "UTC"\n', '', 1)
            good = second.replace('provider = "ucon"', 'provider = "ucon"\nmedia_mode = "photo"')
            profiles = load_profiles(self._write_cfg(root, first + good))
            self.assertEqual([p.media_mode for p in profiles], [None, 'photo'])
            bad = second.replace('provider = "ucon"', 'provider = "ucon"\nmedia_mode = "auto"')
            with self.assertRaises(DeliveryError) as caught:
                load_profiles(self._write_cfg(root, first + bad))
            self.assertEqual(str(caught.exception), 'Invalid camera media mode')

    def test_camera_profile_resolves_and_validates_media_mode_at_construction(self):
        dest = camera_smtp.Destination(
            'cam', 'SYN-1', True, 'smtp.example.invalid', 587, 'starttls',
            'sender@example.invalid', 'recipient@example.invalid', '', '', 'single', 1, 'primary',
            provider='ubox')
        args = ('cam', 'SYN-1', True, (dest,), False, 7, 3, 'UTC', 'native', 'UTC',
                camera_smtp.ImageFooter())
        profile = camera_smtp.Camera(*args, provider='ubox')
        self.assertIsNone(profile.media_mode)
        self.assertEqual(profile.queue_key, 'ubox:SYN-1')
        for mode in ('photo', 'video_jpeg'):
            explicit = camera_smtp.Camera(*args, provider='ubox', media_mode=mode)
            self.assertEqual(explicit.media_mode, mode)
        for mode, message in (('auto', 'Invalid camera media mode'),
                              ('', 'Invalid camera media mode'),
                              (123, 'Invalid camera media mode')):
            with self.subTest(mode=mode):
                with self.assertRaises(DeliveryError) as caught:
                    camera_smtp.Camera(*args, provider='ubox', media_mode=mode)
                self.assertEqual(str(caught.exception), message)
        # Positional construction without the field keeps the wish undetermined.
        legacy = camera_smtp.Camera('cam', 'SYN-1', True, (dest,), False, 7, 3, 'UTC', 'native', 'UTC',
                                    camera_smtp.ImageFooter())
        self.assertIsNone(legacy.media_mode)
        self.assertEqual(legacy.queue_key, 'ucon:SYN-1')

    def test_provider_required_even_when_disabled_or_offline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for snippet in (
                '',
                'provider = ""\n',
                'provider = "other"\n',
                'provider = " ucon"\n',
                'provider = 123\n',
            ):
                text = (
                    'timezone = "UTC"\n[[cameras]]\nname = "cam"\n'
                    f'{snippet}uid = "SYN-1"\nenabled = false\n{UCON_ROUTE}'
                )
                cfg = self._write_cfg(root, text)
                for offline in (False, True):
                    with self.subTest(snippet=snippet, offline=offline):
                        with self.assertRaises(DeliveryError):
                            load_profiles(cfg, offline=offline)

    def test_same_raw_uid_allowed_across_providers_but_duplicate_key_or_name_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ucon_p, ubox_p = load_profiles(self._write_cfg(root, MIXED_CONFIG))
            self.assertEqual((ucon_p.queue_key, ubox_p.queue_key), (UCON_KEY, UBOX_KEY))
            self.assertNotEqual(ucon_p.queue_key, ubox_p.queue_key)
            dup_name = MIXED_CONFIG.replace('ubox_shared', 'ucon_shared')
            with self.assertRaises(DeliveryError):
                load_profiles(self._write_cfg(root, dup_name))
            dup_pair = MIXED_CONFIG.replace('provider = "ubox"', 'provider = "ucon"')
            with self.assertRaises(DeliveryError):
                load_profiles(self._write_cfg(root, dup_pair))

    def test_config_compatibility_is_provider_selective_without_env_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ucon_only = self._write_cfg(
                root,
                f'timezone="UTC"\n[[cameras]]\nname="u1"\nprovider="ucon"\nuid="U1"\n'
                f'[cameras.download]\nreader="native"\ncamera_timezone="UTC"\n{UCON_ROUTE}',
                'ucon.toml',
            )
            ubox_only = self._write_cfg(
                root,
                f'timezone="UTC"\n[[cameras]]\nname="b1"\nprovider="ubox"\nuid="B1"\n'
                f'[cameras.download]\nreader="native"\ncamera_timezone="UTC"\n{UBOX_ROUTE}',
                'ubox.toml',
            )
            mixed = self._write_cfg(root, MIXED_CONFIG, 'mixed.toml')
            ucon_env = _private_file(root / 'ucon.env', 'UCON_ACCOUNT=u\nUCON_PASSWORD=p\nSMTP_PASSWORD=s\n')
            ubox_env = _private_file(root / 'ubox.env', 'UBOX_ACCOUNT=b\nUBOX_PASSWORD=p\nSMTP_PASSWORD=s\n')
            both_env = _private_file(
                root / 'both.env',
                'UCON_ACCOUNT=u\nUCON_PASSWORD=p\nUBOX_ACCOUNT=b\nUBOX_PASSWORD=p\n'
                'SMTP_PASSWORD=s\nALERT_SMTP_PASSWORD=a\n',
            )
            empty_env = _private_file(root / 'empty.env', 'SMTP_PASSWORD=s\n')

            self.assertEqual(config_compatibility.check_config(ucon_only, ucon_env)['enabled_cameras'], 1)
            self.assertEqual(config_compatibility.check_config(ubox_only, ubox_env)['enabled_cameras'], 1)
            self.assertEqual(config_compatibility.check_config(mixed, both_env)['enabled_cameras'], 2)
            with self.assertRaises(ValueError):
                config_compatibility.check_config(ucon_only, ubox_env)
            with self.assertRaises(ValueError):
                config_compatibility.check_config(ubox_only, ucon_env)
            with self.assertRaises(ValueError):
                config_compatibility.check_config(mixed, ucon_env)
            with patch.dict(os.environ, {'UCON_ACCOUNT': 'u', 'UCON_PASSWORD': 'p',
                                         'UBOX_ACCOUNT': 'b', 'UBOX_PASSWORD': 'p'}):
                with self.assertRaises(ValueError):
                    config_compatibility.check_config(ucon_only, empty_env)
                with self.assertRaises(ValueError):
                    config_compatibility.check_config(ubox_only, empty_env)

            # Disabled UBox block does not require UBOX_* credentials.
            ucon_plus_disabled = self._write_cfg(
                root, MIXED_CONFIG.replace('name = "ubox_shared"\nprovider = "ubox"\nuid = "' + SHARED_UID + '"\nenabled = true',
                                           'name = "ubox_shared"\nprovider = "ubox"\nuid = "' + SHARED_UID + '"\nenabled = false'),
                'ucon_disabled_ubox.toml',
            )
            ucon_plus_disabled.write_text(
                ucon_plus_disabled.read_text(encoding='utf-8').replace('[alerts]\nenabled = true', '[alerts]\nenabled = false'),
                encoding='utf-8',
            )
            self.assertEqual(config_compatibility.check_config(ucon_plus_disabled, ucon_env)['enabled_cameras'], 1)

    def test_config_example_structure_and_format_toml(self):
        example = Path('config/config.example.toml')
        raw = example.read_text(encoding='utf-8')
        marker = '# Reference: Configuration Options'
        self.assertIn(marker, raw)
        top = raw.split('# ===', 1)[0]
        comment_lines = [line.strip() for line in top.splitlines() if line.strip().startswith('#')]
        self.assertEqual(len(comment_lines), 3)
        self.assertTrue(all(line.startswith('# Example ') for line in comment_lines))
        parsed = tomllib.loads(raw)
        self.assertEqual(len(parsed['cameras']), 3)
        self.assertEqual([c['media_mode'] for c in parsed['cameras']], ['photo', 'video_jpeg', 'video_jpeg'])
        profiles = load_profiles(example)
        self.assertEqual([p.name for p in profiles], ['ucon-camera-1', 'ucon-camera-2', 'ubox-camera-1'])
        self.assertEqual([p.provider for p in profiles], ['ucon', 'ucon', 'ubox'])
        self.assertEqual([p.media_mode for p in profiles], ['photo', 'video_jpeg', 'video_jpeg'])
        self.assertEqual([p.enabled for p in profiles], [True, False, False])
        with tempfile.TemporaryDirectory() as tmp:
            env = _private_file(Path(tmp) / '.env', 'UCON_ACCOUNT=u\nUCON_PASSWORD=p\nSMTP_PASSWORD=s\n')
            self.assertEqual(config_compatibility.check_config(example, env)['enabled_cameras'], 1)

        record = devices.DeviceRecord('SYN-1', 'Cam', 'Cam', '2', 80, 3, 0, 0, BASE_NOW)
        ucon_toml = devices.format_toml([record], provider='ucon')
        ubox_toml = devices.format_toml([record], provider='ubox')
        self.assertIn('provider = "ucon"', ucon_toml)
        self.assertIn('provider = "ubox"', ubox_toml)
        for generated in (ucon_toml, ubox_toml):
            self.assertIn('# media_mode = "photo"', generated)
            self.assertIn('# media_mode = "video_jpeg"', generated)
            self.assertNotIn('\nmedia_mode =', generated)
        self.assertNotIn('UBox photo requires type-3 SD originals', ubox_toml)
        self.assertIn('schema-5', devices.format_table([record], provider='ubox'))
        with tempfile.TemporaryDirectory() as tmp:
            for provider in ('ucon', 'ubox'):
                generated = devices.format_toml([record], provider=provider)
                row, = tomllib.loads(generated)['cameras']
                self.assertNotIn('media_mode', row)
                self.assertIs(row['enabled'], False)
                path = _private_file(Path(tmp) / f'{provider}.toml', generated)
                for offline in (False, True):
                    profile, = load_profiles(path, offline=offline)
                    self.assertIsNone(profile.media_mode)
                    self.assertEqual(profile.queue_key, f'{provider}:SYN-1')
                    self.assertFalse(profile.enabled)


class MultiProviderSessionAndTelemetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_ubox_session_persists_api_origin_and_never_polls_cloud_events(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            requests.append((url, dict(request.headers)))
            if url.endswith(UBOX_LOGIN_PATH):
                return httpx.Response(200, json={
                    'code': 0,
                    'data': {'Token': 'tok-ubox', 'uuid': 'sess-1', 'svcloc': {'api_dn': UBOX_ASSIGNED_ORIGIN}},
                })
            if url.endswith(UBOX_DEVICES_PATH):
                return httpx.Response(200, json={
                    'code': 0,
                    'data': {'infos': [{
                        'device_uid': SHARED_UID,
                        'device_name': 'Synthetic UBox',
                        'dynamic_info': {'online_state': 2, 'battery': 77, 'signal': 3, 'latest_active_utc': BASE_NOW},
                    }]},
                })
            raise AssertionError(f'Unexpected request URL: {url}')

        with closing(sqlite3.connect(':memory:')) as db:
            queue_schema.initialize(db)
            init_intake(db, [UBOX_KEY], BASE_NOW)
            init_telemetry(db)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                intake = Intake(
                    db, [UBOX_KEY], provider='ubox',
                    discover=lambda: cloud_api.open_session(client, 'b@example.invalid', 'pw', provider='ubox'),
                    refresh_devices=lambda sess: cloud_api.list_devices(client, sess, provider='ubox'),
                    on_devices=lambda devs, now, _: record_snapshot(db, UBOX_KEY, devs[0], now),
                    api_error=cloud_api.ApiError,
                    query=None,
                    store=None,
                    emit=lambda _: None,
                )
                self.assertEqual(await intake.cycle(BASE_NOW + 10), 'ok')
                self.assertEqual(await intake.cycle(BASE_NOW + 10 + REFRESH_SECONDS), 'ok')
            self.assertEqual([url for url, _ in requests], [
                UBOX_LOGIN_ORIGIN + UBOX_LOGIN_PATH,
                UBOX_ASSIGNED_ORIGIN + UBOX_DEVICES_PATH,
                UBOX_ASSIGNED_ORIGIN + UBOX_DEVICES_PATH,
            ])
            self.assertEqual(db.execute('SELECT count(*) FROM cloud_cursors').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT online_state FROM camera_telemetry WHERE camera_uid=?', (UBOX_KEY,)).fetchone(), ('2',))
            self.assertEqual(db.execute('SELECT online_state FROM camera_telemetry_history WHERE camera_uid=?', (UBOX_KEY,)).fetchone(), ('2',))

    async def test_ubox_refresh_reuses_session_then_relogin_uses_new_allowed_assignment(self):
        requests = []
        login_count = 0
        fail_devices = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal login_count
            url = str(request.url)
            token = request.headers.get('x-ubia-auth-usertoken')
            requests.append((url, token))
            if url.endswith(UBOX_LOGIN_PATH):
                login_count += 1
                assigned = UBOX_ASSIGNED_ORIGIN if login_count == 1 else UBOX_LOGIN_ORIGIN
                return httpx.Response(200, json={'code': 0, 'data': {
                    'Token': f'tok-ubox-{login_count}',
                    'uuid': f'sess-{login_count}',
                    'svcloc': {'api_dn': assigned},
                }})
            if url.endswith(UBOX_DEVICES_PATH):
                if fail_devices:
                    return httpx.Response(401, json={'code': 0, 'data': {'infos': []}})
                return httpx.Response(200, json={'code': 0, 'data': {'infos': [{
                    'device_uid': SHARED_UID,
                    'dynamic_info': {'online_state': 2, 'latest_active_utc': BASE_NOW},
                }]}})
            raise AssertionError('unexpected request URL')

        with closing(sqlite3.connect(':memory:')) as db:
            queue_schema.initialize(db)
            init_intake(db, [UBOX_KEY], BASE_NOW)
            init_telemetry(db)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                         follow_redirects=True, trust_env=False) as client:
                intake = Intake(
                    db, [UBOX_KEY], provider='ubox',
                    discover=lambda: cloud_api.open_session(
                        client, 'b@example.invalid', 'pw', provider='ubox'),
                    refresh_devices=lambda sess: cloud_api.list_devices(client, sess, provider='ubox'),
                    api_error=cloud_api.ApiError,
                    query=None,
                    store=None,
                    emit=lambda _: None,
                )
                self.assertEqual(await intake.cycle(BASE_NOW + 10), 'ok')
                self.assertEqual(await intake.cycle(BASE_NOW + 20), 'ok')
                self.assertEqual(login_count, 1)
                fail_devices = True
                self.assertEqual(await intake.cycle(BASE_NOW + 30), 'error')
                self.assertIsNone(intake.session)
                fail_devices = False
                self.assertEqual(await intake.cycle(BASE_NOW + 149), 'deferred')
                self.assertEqual(await intake.cycle(BASE_NOW + 150), 'ok')
                self.assertEqual(login_count, 2)
                self.assertEqual(intake.session[0].api_origin, UBOX_LOGIN_ORIGIN)
                with patch('time.time', return_value=BASE_NOW + 160):
                    self.assertEqual(len(await intake.refresh_now()), 1)
                self.assertEqual(login_count, 2)

        self.assertEqual(requests, [
            (UBOX_LOGIN_ORIGIN + UBOX_LOGIN_PATH, None),
            (UBOX_ASSIGNED_ORIGIN + UBOX_DEVICES_PATH, 'tok-ubox-1'),
            (UBOX_ASSIGNED_ORIGIN + UBOX_DEVICES_PATH, 'tok-ubox-1'),
            (UBOX_ASSIGNED_ORIGIN + UBOX_DEVICES_PATH, 'tok-ubox-1'),
            (UBOX_LOGIN_ORIGIN + UBOX_LOGIN_PATH, None),
            (UBOX_LOGIN_ORIGIN + UBOX_DEVICES_PATH, 'tok-ubox-2'),
            (UBOX_LOGIN_ORIGIN + UBOX_DEVICES_PATH, 'tok-ubox-2'),
        ])

    async def test_refresh_now_rejects_invalid_session_without_network(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

        with closing(sqlite3.connect(':memory:')) as db:
            queue_schema.initialize(db)
            init_intake(db, [UBOX_KEY], BASE_NOW)
            init_telemetry(db)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                intake = Intake(
                    db, [UBOX_KEY], provider='ubox', discover=lambda: None,
                    refresh_devices=lambda sess: cloud_api.list_devices(client, sess, provider='ubox'),
                    api_error=cloud_api.ApiError, query=None, store=None, emit=lambda _: None,
                )
                session = cloud_api.ProviderSession(
                    'ubox', {'X-Ubia-Auth-UserToken': 'secret-tok'},
                    'https://unverified.example.invalid',
                )
                intake.session = (session, [])
                with self.assertRaises(cloud_api.ApiError) as caught:
                    await intake.refresh_now()
        self.assertEqual(requests, [])
        self.assertEqual(caught.exception.stage, 'device discovery')
        self.assertEqual(caught.exception.diagnostic_kind, 'disallowed_host')
        self.assertNotIn('secret-tok', str(caught.exception))

    async def test_refresh_now_disables_every_redirect_status_and_target(self):
        for status in (301, 302, 303, 307, 308):
            for target_label, target in (
                ('allowed', UBOX_LOGIN_ORIGIN),
                ('unknown', 'https://unverified.example.invalid'),
            ):
                with self.subTest(status=status, target=target_label):
                    requests = []
                    location = target + UBOX_DEVICES_PATH

                    def handler(request: httpx.Request) -> httpx.Response:
                        requests.append(request)
                        return httpx.Response(status, headers={'Location': location},
                                              content=b'private-fixture-response')

                    with closing(sqlite3.connect(':memory:')) as db:
                        queue_schema.initialize(db)
                        init_intake(db, [UBOX_KEY], BASE_NOW)
                        init_telemetry(db)
                        async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                                     follow_redirects=True, trust_env=False) as client:
                            intake = Intake(
                                db, [UBOX_KEY], provider='ubox', discover=lambda: None,
                                refresh_devices=lambda sess: cloud_api.list_devices(
                                    client, sess, provider='ubox'),
                                api_error=cloud_api.ApiError, query=None, store=None, emit=lambda _: None,
                            )
                            session = cloud_api.ProviderSession('ubox', {}, UBOX_ASSIGNED_ORIGIN)
                            intake.session = (session, [])
                            with self.assertRaises(cloud_api.ApiError) as caught:
                                await intake.refresh_now()
                    self.assertEqual(len(requests), 1)
                    self.assertEqual(caught.exception.http_status, status)
                    self.assertEqual(caught.exception.stage, 'device discovery')
                    self.assertEqual(str(caught.exception), f'device discovery: HTTP {status}')
                    self.assertNotIn(location, str(caught.exception))
                    self.assertNotIn('private-fixture-response', str(caught.exception))

    async def test_real_entrypoints_pass_full_session_to_scheduled_refresh(self):
        for entrypoint in ('cloud_intake', 'trailcam_service'):
            with self.subTest(entrypoint=entrypoint), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                config = _private_file(root / 'config.toml', MIXED_CONFIG)
                queue = root / 'events.sqlite3'
                media = root / 'media'
                media.mkdir(mode=0o700)
                logins = []
                refreshes = []
                output = io.StringIO()

                def device_list(provider):
                    return [{
                        'device_uid': SHARED_UID,
                        'device_name': 'Synthetic camera',
                        'dynamic_info': {
                            'online_state': 2,
                            'signal': 4,
                            'latest_active_utc': BASE_NOW + 60,
                        },
                    }]

                async def open_sess(client, account, password, *, provider):
                    logins.append(provider)
                    origin = UCON_ORIGIN if provider == 'ucon' else UBOX_ASSIGNED_ORIGIN
                    session = cloud_api.ProviderSession(
                        provider, {'X-Ubia-Auth-UserToken': f'secret-{provider}'}, origin,
                    )
                    return session, device_list(provider)

                async def refresh(client, session, *, provider):
                    self.assertIsInstance(session, cloud_api.ProviderSession)
                    self.assertEqual(session.provider, provider)
                    self.assertEqual(session.headers, {'X-Ubia-Auth-UserToken': f'secret-{provider}'})
                    expected_origin = UCON_ORIGIN if provider == 'ucon' else UBOX_ASSIGNED_ORIGIN
                    self.assertEqual(session.api_origin, expected_origin)
                    refreshes.append(session)
                    return device_list(provider)

                common = dict(config=config, queue_db=queue, resume_login=None, interval=10, cycles=2)
                if entrypoint == 'cloud_intake':
                    args = SimpleNamespace(**common, evidence=False)
                else:
                    args = SimpleNamespace(
                        **common,
                        output_dir=media,
                        cleanup=False,
                        send=False,
                        send_alerts=False,
                        download=False,
                        loop=False,
                    )
                with (
                    redirect_stdout(output),
                    patch('time.time', return_value=BASE_NOW + 120),
                    patch('time.time_ns', return_value=(BASE_NOW + 120) * NANOSECONDS),
                    patch('asyncio.sleep', new_callable=AsyncMock),
                    patch('httpx.AsyncClient'),
                    patch('trailcam_smtp_bridge.ucon_auth.read_credentials',
                          side_effect=lambda interactive=False, provider='ucon': (provider, f'pw-{provider}')),
                    patch('trailcam_smtp_bridge.camera_smtp.read_secret_values',
                          return_value={'SMTP_PASSWORD': 's1', 'ALERT_SMTP_PASSWORD': 's2'}),
                    patch('trailcam_smtp_bridge.cloud_api.open_session', side_effect=open_sess),
                    patch('trailcam_smtp_bridge.cloud_api.list_devices', side_effect=refresh),
                    patch('trailcam_smtp_bridge.cloud_api.list_cloud_events',
                          new=AsyncMock(return_value={'items': []})),
                ):
                    if entrypoint == 'cloud_intake':
                        rc = await cloud_intake.run(args)
                    else:
                        rc = await trailcam_service.run(args)
                self.assertEqual(rc, 0, output.getvalue())
                self.assertEqual(logins, ['ucon', 'ubox'])
                self.assertEqual(len(refreshes), 1)
                self.assertEqual(refreshes[0].provider, 'ubox')
                self.assertNotIn('secret-ucon', output.getvalue())
                self.assertNotIn('secret-ubox', output.getvalue())

    async def test_disallowed_api_host_fails_closed_without_sending_token(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append((str(request.url), request.headers.get('x-ubia-auth-usertoken')))
            return httpx.Response(200, json={
                'code': 0,
                'data': {'Token': 'secret-tok', 'uuid': 'sess-1', 'svcloc': {'api_dn': 'https://evil.example.invalid'}},
            })

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            with self.assertRaises(cloud_api.ApiError) as caught:
                await cloud_api.open_session(client, 'b@example.invalid', 'pw', provider='ubox')
        self.assertEqual(caught.exception.diagnostic_kind, 'disallowed_host')
        self.assertEqual(seen, [(UBOX_LOGIN_ORIGIN + UBOX_LOGIN_PATH, None)])

        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: (_ for _ in ()).throw(AssertionError('token leaked')))) as client:
            session = cloud_api.ProviderSession('ubox', {'X-Ubia-Auth-UserToken': 'secret-tok'}, 'https://evil.example.invalid')
            with self.assertRaises(cloud_api.ApiError) as caught2:
                await cloud_api.list_devices(client, session, provider='ubox')
        self.assertEqual(caught2.exception.diagnostic_kind, 'disallowed_host')

    async def test_list_devices_rejects_provider_mismatch_without_network(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(str(request.url))
            raise AssertionError('unexpected HTTP request on provider mismatch')

        ubox_session = cloud_api.ProviderSession(
            'ubox', {'X-Ubia-Auth-UserToken': 'secret-ubox'}, UBOX_ASSIGNED_ORIGIN,
        )
        ucon_session = cloud_api.ProviderSession(
            'ucon', {'X-Ubia-Auth-UserToken': 'secret-ucon'}, UCON_ORIGIN,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            for session, wrong_provider in ((ubox_session, 'ucon'), (ucon_session, 'ubox')):
                with self.subTest(session_provider=session.provider, requested=wrong_provider):
                    with self.assertRaises(cloud_api.ApiError) as caught:
                        await cloud_api.list_devices(client, session, provider=wrong_provider)
                    self.assertEqual(caught.exception.diagnostic_kind, 'disallowed_host')
                    self.assertIn('provider mismatch', str(caught.exception))
        self.assertEqual(requests, [])

    async def test_regional_session_warns_on_schedule_and_refresh_now(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path == UBOX_LOGIN_PATH:
                return httpx.Response(200, json={
                    'code': 0,
                    'data': {
                        'Token': 'tok-ubox-regional',
                        'uuid': 'sess-regional',
                        'svcloc': {'api_dn': REGIONAL_ORIGIN},
                    },
                })
            if request.url.path == UBOX_DEVICES_PATH:
                return httpx.Response(200, json={
                    'code': 0,
                    'data': {'infos': [{
                        'device_uid': SHARED_UID,
                        'dynamic_info': {'online_state': 2, 'latest_active_utc': BASE_NOW},
                    }]},
                })
            raise AssertionError('unexpected request path')

        warning = io.StringIO()
        with closing(sqlite3.connect(':memory:')) as db, regional_rule(), simulated_dns(), \
                redirect_stderr(warning):
            queue_schema.initialize(db)
            init_intake(db, [UBOX_KEY], BASE_NOW)
            init_telemetry(db)
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler),
                                         follow_redirects=True, trust_env=False) as client:
                configure_simulated_regional_client(client)
                intake = Intake(
                    db, [UBOX_KEY], provider='ubox',
                    discover=lambda: cloud_api.open_session(
                        client, 'b@example.invalid', 'pw', provider='ubox'),
                    refresh_devices=lambda sess: cloud_api.list_devices(client, sess, provider='ubox'),
                    on_devices=lambda devs, now, _: record_snapshot(db, UBOX_KEY, devs[0], now),
                    api_error=cloud_api.ApiError,
                    query=None,
                    store=None,
                    emit=lambda _: None,
                )
                self.assertEqual(await intake.cycle(BASE_NOW + 10), 'ok')
                self.assertEqual(await intake.cycle(BASE_NOW + 10 + REFRESH_SECONDS), 'ok')
                with patch('time.time', return_value=BASE_NOW + 20):
                    self.assertEqual(len(await intake.refresh_now()), 1)
        self.assertEqual([request.url.path for request in requests], [
            UBOX_LOGIN_PATH, UBOX_DEVICES_PATH, UBOX_DEVICES_PATH, UBOX_DEVICES_PATH,
        ])
        for request in requests[1:]:
            self.assertEqual(request.url.host, '192.0.2.10')
            self.assertEqual(request.headers['Host'], REGIONAL_HOST)
            self.assertEqual(request.extensions['sni_hostname'], REGIONAL_HOST)
            self.assertEqual(request.headers['X-Ubia-Auth-UserToken'], 'tok-ubox-regional')
        self.assertEqual(warning.getvalue().splitlines(), [UNVERIFIED_REGIONAL_API_WARNING] * 3)

    async def test_regional_ubox_and_ucon_with_shared_uid_stay_isolated(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.path == UBOX_LOGIN_PATH:
                return httpx.Response(200, json={'code': 0, 'data': {
                    'Token': 'tok-ubox-regional', 'uuid': 'sess-ubox',
                    'svcloc': {'api_dn': REGIONAL_ORIGIN},
                }})
            if request.url.path == '/api/v3/login':
                return httpx.Response(200, json={'code': 0, 'data': {
                    'Token': 'tok-ucon-regional', 'uuid': 'sess-ucon',
                    'svcloc': {'api_dn': REGIONAL_ORIGIN},
                }})
            return httpx.Response(200, json={'code': 0, 'data': {
                'infos': [{'device_uid': SHARED_UID}],
            }})

        warning = io.StringIO()
        rules = (TEST_RULE, replace(TEST_RULE, provider='ucon'))
        with patch('trailcam_smtp_bridge.cloud_providers.REGIONAL_API_RULES', rules), \
                simulated_dns(), redirect_stderr(warning):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                configure_simulated_regional_client(client)
                ubox, _ = await cloud_api.open_session(
                    client, 'b@example.invalid', 'pw', provider='ubox')
                ucon, _ = await cloud_api.open_session(
                    client, 'a@example.invalid', 'pw', provider='ucon')
                await cloud_api.list_devices(client, ucon, provider='ucon')
                await cloud_api.list_devices(client, ubox, provider='ubox')
        self.assertEqual(ucon.api_origin, REGIONAL_ORIGIN)
        self.assertEqual(ubox.api_origin, REGIONAL_ORIGIN)
        self.assertEqual([request.headers.get('X-Ubia-Auth-UserToken') for request in requests], [
            None, 'tok-ubox-regional', None, 'tok-ucon-regional', 'tok-ucon-regional',
            'tok-ubox-regional',
        ])
        for request in (requests[1], *requests[3:]):
            self.assertEqual(request.url.host, '192.0.2.10')
            self.assertEqual(request.headers['Host'], REGIONAL_HOST)
            self.assertEqual(request.extensions['sni_hostname'], REGIONAL_HOST)
        self.assertEqual(warning.getvalue().splitlines(), [UNVERIFIED_REGIONAL_API_WARNING] * 4)

    def test_numeric_online_state_validation_in_telemetry(self):
        with closing(sqlite3.connect(':memory:')) as db:
            queue_schema.initialize(db)
            init_telemetry(db)
            for idx, (raw_state, expected) in enumerate(((0, '0'), (2, '2'), (999, '999'), (True, None), (False, None), (-1, None), (1000, None))):
                now = BASE_NOW + idx + 1
                device = {'device_uid': SHARED_UID, 'dynamic_info': {'online_state': raw_state, 'signal': 2}}
                record_history(db, [UBOX_KEY], [device], now)
                record_snapshot(db, UBOX_KEY, device, now)
                self.assertEqual(db.execute('SELECT online_state FROM camera_telemetry WHERE camera_uid=?', (UBOX_KEY,)).fetchone(), (expected,))
                self.assertEqual(db.execute('SELECT online_state FROM camera_telemetry_history WHERE camera_uid=? AND observed_utc=?', (UBOX_KEY, now)).fetchone(), (expected,))


class MultiProviderIsolationAndWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        if not shutil.which('ffmpeg'):
            raise unittest.SkipTest('ffmpeg is required for video-derived workflow tests')
        cls.codec = _fast_codec()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.clip = Path(cls.tmp.name) / 'synthetic_clip.mp4'
        base = _base_frame((320, 180))
        frames = [base.copy() for _ in range(10)]
        frames[4] = _with_blob(base, (50, 50, 110, 110), (240, 210, 100))
        _encode_mp4(cls.clip, frames, fps=2, codec=cls.codec)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = _private_file(self.root / 'config.toml', MIXED_CONFIG)
        self.secrets = _private_file(
            self.root / '.env',
            'UCON_ACCOUNT=u@example.invalid\nUCON_PASSWORD=p1\n'
            'UBOX_ACCOUNT=b@example.invalid\nUBOX_PASSWORD=p2\n'
            'SMTP_PASSWORD=s1\nALERT_SMTP_PASSWORD=s2\n',
        )
        self.queue = self.root / 'events.sqlite3'
        self.media = self.root / 'media'
        self.media.mkdir(mode=0o700)
        self.profiles = load_profiles(self.config)
        with closing(open_queue(self.queue)) as db:
            init_intake(db, [p.queue_key for p in self.profiles], BASE_NOW)
            init_telemetry(db)

    def _run_service(self, extra, *, now=BASE_NOW + 120, open_session_fn, list_events_fn=None, send_fn=None, download_fn=None):
        out = io.StringIO()
        list_events = list_events_fn or AsyncMock(return_value={'items': []})
        mail_mock = send_fn or Mock()
        dl_mock = download_fn or AsyncMock(return_value=0)
        with (redirect_stdout(out),
              patch('time.time', return_value=now),
              patch('time.time_ns', return_value=now * NANOSECONDS),
              patch('httpx.AsyncClient'),
              patch('trailcam_smtp_bridge.ucon_auth.read_credentials', side_effect=lambda interactive=False, provider='ucon': (provider, f'pw-{provider}')),
              patch('trailcam_smtp_bridge.camera_smtp.read_secret_values', return_value={'SMTP_PASSWORD': 's1', 'ALERT_SMTP_PASSWORD': 's2'}),
              patch('trailcam_smtp_bridge.cloud_api.open_session', side_effect=open_session_fn),
              patch('trailcam_smtp_bridge.cloud_api.list_cloud_events', side_effect=list_events),
              patch('trailcam_smtp_bridge.mail_message.send_message', mail_mock),
              patch('trailcam_smtp_bridge.native_download.download_pending', dl_mock)):
            rc = trailcam_service.main([
                '--config', str(self.config), '--queue-db', str(self.queue),
                '--output-dir', str(self.media), '--cycles', '1', *extra,
            ])
        return rc, out.getvalue(), mail_mock, dl_mock

    def test_shared_recipient_stays_private_in_worker_and_selected_camera_commands(self):
        self.config.write_text(SHARED_PORTAL + EXTRA_CAMERA)
        profiles = load_profiles(self.config)

        async def open_sess(client, account, password, *, provider):
            origin = UCON_ORIGIN if provider == 'ucon' else UBOX_ASSIGNED_ORIGIN
            devices = [{'device_uid': p.uid} for p in profiles if p.provider == provider]
            return cloud_api.ProviderSession(provider, {}, origin), devices

        def check(output):
            self.assertNotIn('portal@example.invalid', output.lower())
            self.assertNotIn('shared recipient', output.lower())
            self.assertNotIn('Unencrypted SMTP', output)

        rc, output, _, _ = self._run_service([], open_session_fn=open_sess)
        self.assertEqual(rc, 0, output)
        check(output)
        for name in ('ubox_shared', 'extra'):
            args = ['--config', str(self.config), '--queue-db', str(self.queue), '--camera', name]
            out = io.StringIO()
            with redirect_stdout(out), patch('sys.argv', ['camera_smtp', *args, '--day', '2026-01-01']):
                self.assertEqual(camera_smtp.main(), 0, out.getvalue())
            check(out.getvalue())
            lines = []
            rc = video_delivery.main([*args, '--clip', str(self.clip), '--output-dir', str(self.media),
                                      '--capture-utc', str(BASE_NOW + 30)], emit=lines.append)
            self.assertEqual(rc, 0, lines)
            check('\n'.join(lines))

    def test_ubox_20005_block_does_not_block_ucon_worker_history_or_smtp_and_resume_is_scoped(self):
        async def open_sess(client, account, password, *, provider='ucon'):
            self.assertEqual(account, provider)
            if provider == 'ubox':
                raise cloud_api.ApiError('login blocked', stage='login', api_code=20005)
            return cloud_api.ProviderSession('ucon', {'X-Ubia-Auth-UserToken': 'u'}, UCON_ORIGIN), [
                {'device_uid': SHARED_UID, 'device_name': 'UconCam', 'dynamic_info': {'signal': 4, 'latest_active_utc': BASE_NOW + 60}},
            ]

        rc, out, _, _ = self._run_service(['--download'], open_session_fn=open_sess)
        self.assertEqual(rc, 1)
        self.assertIn('UBox', out)
        self.assertNotIn(SHARED_UID, out)
        with closing(open_queue(self.queue)) as db:
            self.assertTrue(login_blocked(db, 'ubox'))
            self.assertFalse(login_blocked(db, 'ucon'))
            # Alert notice uses provider display name 'UBox' once login_minutes elapses.
            notices = health_alerts.due_notices(
                db, health_alerts.AlertSettings(enabled=True, login_minutes=15),
                BASE_NOW + 120 + 15 * 60, {UCON_KEY: 'ucon_shared', UBOX_KEY: 'ubox_shared'},
            )
            self.assertEqual([(n.category, n.scope, n.label) for n in notices], [('login', 'ubox', 'UBox')])

        # History rejects ubox before credential/network access, succeeds for ucon despite blocked ubox.
        hist_out = io.StringIO()
        with (redirect_stdout(hist_out),
              patch('trailcam_smtp_bridge.ucon_auth.read_credentials', side_effect=AssertionError('should not read creds')),
              patch('httpx.AsyncClient', side_effect=AssertionError('should not open client'))):
            rc_ubox = history.main([
                '--config', str(self.config), '--queue-db', str(self.queue),
                '--camera', 'ubox_shared', '--from', '2026-01-01', '--to', '2026-01-01', '--tz', 'UTC',
            ])
        self.assertEqual(rc_ubox, 1)
        self.assertIn('History is supported only for Ucon cameras', hist_out.getvalue())

        hist_ucon = io.StringIO()
        with (redirect_stdout(hist_ucon),
              patch('time.time', return_value=BASE_NOW + 120),
              patch('httpx.AsyncClient'),
              patch('trailcam_smtp_bridge.ucon_auth.read_credentials', return_value=('u', 'pw-ucon')) as creds,
              patch('trailcam_smtp_bridge.cloud_api.open_session', return_value=({}, [{'device_uid': SHARED_UID}])),
              patch('trailcam_smtp_bridge.cloud_api.list_cloud_events', return_value={'items': []})):
            rc_ucon = history.main([
                '--config', str(self.config), '--queue-db', str(self.queue),
                '--camera', 'ucon_shared', '--from', '2026-01-01', '--to', '2026-01-01', '--tz', 'UTC',
            ])
        self.assertEqual(rc_ucon, 0, hist_ucon.getvalue())
        creds.assert_called_once_with(interactive=False, provider='ucon')

        # Scoped --resume-login ucon leaves ubox blocked; --resume-login ubox clears ubox.
        with closing(open_queue(self.queue)) as db:
            health_alerts.observe(db, 'login', 'ucon', healthy=False, now=BASE_NOW + 125, code=20005, blocked=True)
            resume_login(db, 'ucon')
            self.assertFalse(login_blocked(db, 'ucon'))
            self.assertTrue(login_blocked(db, 'ubox'))
        rc2, _, _, _ = self._run_service(['--resume-login', 'ubox'], now=BASE_NOW + 130, open_session_fn=open_sess)
        self.assertEqual(rc2, 1)
        # Re-blocked by 20005 from mock proves ubox was actually resumed and retried.
        with closing(open_queue(self.queue)) as db:
            self.assertTrue(login_blocked(db, 'ubox'))
            self.assertEqual(db.execute("SELECT failures FROM cloud_runtime WHERE provider='ucon'").fetchone(), (0,))

    def test_ucon_20005_block_allows_ubox_telemetry_alerts_and_video_derived_smtp(self):
        # Queue a UBox video_derived clip via video_delivery CLI (no --send).
        ingest_log: list[str] = []
        rc_ing = video_delivery.main([
            '--clip', str(self.clip),
            '--config', str(self.config),
            '--queue-db', str(self.queue),
            '--output-dir', str(self.media),
            '--camera', 'ubox_shared',
            '--capture-utc', str(BASE_NOW + 30),
        ], emit=ingest_log.append)
        self.assertEqual(rc_ing, 0, '\n'.join(ingest_log))

        async def open_sess(client, account, password, *, provider='ucon'):
            if provider == 'ucon':
                raise cloud_api.ApiError('ucon blocked', stage='login', api_code=20005)
            return cloud_api.ProviderSession('ubox', {'X-Ubia-Auth-UserToken': 'b'}, UBOX_ASSIGNED_ORIGIN), [
                {'device_uid': SHARED_UID, 'device_name': 'UBoxCam',
                 'dynamic_info': {'online_state': 2, 'signal': 1, 'latest_active_utc': BASE_NOW - 10 * DAY}},
            ]

        sent_mail = Mock()
        relay = AsyncMock()
        with patch('trailcam_smtp_bridge.ubox_download.p4p_relay.discover_relay_endpoints', new=relay):
            rc, out, _, dl_mock = self._run_service(
                ['--download', '--send'], now=BASE_NOW + 120, open_session_fn=open_sess, send_fn=sent_mail,
            )
            self.assertEqual(rc, 1)
            dl_mock.assert_not_awaited()
            self.assertIn('Camera ubox_shared: no due supported download; no relay.', out)
            self.assertNotIn(SHARED_UID, out)
            self.assertEqual(sent_mail.call_count, 1)
            self.assertEqual(sent_mail.call_args.args[0]['X-Trailcam-Source-Kind'], 'video-derived')

            # Second cycle after login_minutes confirms both Ucon login and UBox inactivity alerts mature.
            self._run_service(['--download'], now=BASE_NOW + 120 + REFRESH_SECONDS, open_session_fn=open_sess, send_fn=sent_mail)
        relay.assert_not_awaited()
        with closing(open_queue(self.queue)) as db:
            self.assertTrue(login_blocked(db, 'ucon'))
            self.assertFalse(login_blocked(db, 'ubox'))
            self.assertEqual(db.execute('SELECT online_state FROM camera_telemetry WHERE camera_uid=?', (UBOX_KEY,)).fetchone(), ('2',))
            notices = health_alerts.due_notices(
                db, health_alerts.AlertSettings(enabled=True, login_minutes=15),
                BASE_NOW + 120 + 15 * 60, {UCON_KEY: 'ucon_shared', UBOX_KEY: 'ubox_shared'},
                inactivity_scopes={UBOX_KEY},
            )
            self.assertEqual(
                {(n.category, n.scope, n.label) for n in notices},
                {('login', 'ucon', 'Ucon'), ('inactivity', UBOX_KEY, 'ubox_shared')},
            )

    def test_identical_raw_uid_isolation_resolve_retention_and_ffmpeg_scrubbing(self):
        # Seed identical raw UID & event ID in both providers, verifying complete isolation.
        ucon_jpeg = _make_jpeg_bytes('red')
        ubox_jpeg = _make_jpeg_bytes('blue')
        for key, route, payload in ((UCON_KEY, self.profiles[0].routes[0], ucon_jpeg),
                                    (UBOX_KEY, self.profiles[1].routes[0], ubox_jpeg)):
            ingest_events(
                self.queue, key,
                [{'uid': SHARED_UID, 'itemid': 'dup-id', 'et_utc': BASE_NOW + 5, 'type': 1}],
                routes=[route],
            )
            store_download(
                self.queue, key, 'dup-id', BASE_NOW + 5, BASE_NOW + 5,
                self.media, lambda folder, b=payload: _write_bin(folder / 'orig.jpg', b),
                validate_original, expected=(hashlib.sha256(payload).hexdigest(), len(payload), 64, 48),
            )
            with closing(open_queue(self.queue)) as db:
                record_history(db, [key], [{'device_uid': SHARED_UID, 'dynamic_info': {'signal': 1 if key == UCON_KEY else 5}}], BASE_NOW + 60)

        # Ingest a UBox video clip, deliver it with uncertain outcome, resolve it, and retain only UBox.
        with closing(open_queue(self.queue)) as db:
            paths = dict(db.execute('SELECT camera_uid, path FROM downloads').fetchall())
            self.assertNotEqual(paths[UCON_KEY], paths[UBOX_KEY])
            self.assertEqual(latest_camera_observation(db, UCON_KEY).signal, 1)
            self.assertEqual(latest_camera_observation(db, UBOX_KEY).signal, 5)
            with db:
                db.execute("UPDATE events SET state='uncertain' WHERE camera_uid=? AND itemid='dup-id'", (UBOX_KEY,))
                db.execute("UPDATE event_routes SET state='uncertain' WHERE camera_uid=? AND itemid='dup-id'", (UBOX_KEY,))
                db.execute(
                    "INSERT INTO deliveries VALUES (?, 'ubox_archive', 'dup-id', '<ubox-m@example.invalid>', ?, NULL)",
                    (UBOX_KEY, BASE_NOW + 20),
                )
                from trailcam_smtp_bridge.history_receipts import snapshot
                db.execute(
                    "INSERT INTO delivery_routes VALUES (?, 'ubox_archive', 'dup-id', ?)",
                    (UBOX_KEY, snapshot(self.profiles[1].routes[0].route(), [('dup-id', BASE_NOW + 5)])),
                )
                db.execute("UPDATE events SET state='sent' WHERE camera_uid=? AND itemid='dup-id'", (UCON_KEY,))
                db.execute("UPDATE event_routes SET state='accepted', accepted_utc=? WHERE camera_uid=? AND itemid='dup-id'", (BASE_NOW + 15, UCON_KEY))
                db.execute(
                    "INSERT INTO deliveries VALUES (?, 'ucon_archive', 'dup-id', '<ucon-m@example.invalid>', ?, ?)",
                    (UCON_KEY, BASE_NOW + 10, BASE_NOW + 15),
                )
                db.execute(
                    "INSERT INTO delivery_routes VALUES (?, 'ucon_archive', 'dup-id', ?)",
                    (UCON_KEY, snapshot(self.profiles[0].routes[0].route(), [('dup-id', BASE_NOW + 5)])),
                )
                db.execute(
                    "INSERT INTO delivery_marks VALUES (?, 'dup-id', 'ucon-archive@example.invalid', ?, ?)",
                    (UCON_KEY, BASE_NOW + 5, BASE_NOW + 15),
                )

        # Resolve UBox uncertain delivery via CLI; Ucon row untouched.
        resolve_out = io.StringIO()
        with (redirect_stdout(resolve_out),
              patch('sys.stdin.isatty', return_value=True),
              patch('builtins.input', side_effect=['accepted <ubox-m@example.invalid>', 'inbox-check']),
              patch('time.time', return_value=BASE_NOW + 30)):
            rc_res = trailcam_service.main([
                'resolve', '--config', str(self.config), '--queue-db', str(self.queue),
                '--camera', 'ubox_shared', '--message-id', '<ubox-m@example.invalid>',
                '--decision', 'accepted', '--kind', 'automatic',
            ])
        self.assertEqual(rc_res, 0, resolve_out.getvalue())
        with closing(open_queue(self.queue)) as db:
            self.assertEqual(db.execute('SELECT camera_uid, accepted_utc FROM deliveries ORDER BY camera_uid').fetchall(),
                             [(UBOX_KEY, BASE_NOW + 30), (UCON_KEY, BASE_NOW + 15)])

        # Retention removes Ucon media at accepted + 24h while keeping UBox media until its later acceptance + 24h.
        policy = parse_retention({'sent_image_hours': 24})
        with batch_lock(self.queue), closing(open_queue(self.queue)) as db:
            removed, _, errors = cleanup(db, self.media, policy, BASE_NOW + 15 + DAY, apply=True, emit=lambda _: None)
            self.assertEqual((removed, errors), (1, 0))
            self.assertFalse(Path(paths[UCON_KEY]).exists())
            self.assertTrue(Path(paths[UBOX_KEY]).exists())
            removed2, _, errors2 = cleanup(db, self.media, policy, BASE_NOW + 30 + DAY, apply=True, emit=lambda _: None)
            self.assertEqual((removed2, errors2), (1, 0))
            self.assertFalse(Path(paths[UBOX_KEY]).exists())
            prune_metadata(db, self.media, policy, BASE_NOW + 30 + 100 * DAY, apply=True, emit=lambda _: None)
            self.assertEqual(db.execute('SELECT count(*) FROM events').fetchone(), (0,))

        # FFmpeg failure diagnostics scrub raw UID, canonical key, and camera alias.
        err_lines: list[str] = []
        with patch('trailcam_smtp_bridge.video_jpeg.subprocess.run', side_effect=OSError(f'boom {SHARED_UID} {UBOX_KEY} ubox_shared')):
            rc_fail = video_delivery.main([
                '--clip', str(self.clip),
                '--config', str(self.config),
                '--queue-db', str(self.queue),
                '--output-dir', str(self.media),
                '--camera', 'ubox_shared',
                '--capture-utc', str(BASE_NOW + 50),
            ], emit=err_lines.append)
        self.assertEqual(rc_fail, 1)
        joined = '\n'.join(err_lines)
        for token in (SHARED_UID, UBOX_KEY, 'ubox_shared'):
            self.assertNotIn(token, joined)


class MediaModeWorkerTests(unittest.TestCase):
    """The real worker dispatches each camera to the reader of its validated media mode."""

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        _private_file(
            self.root / '.env',
            'UCON_ACCOUNT=u@example.invalid\nUCON_PASSWORD=p1\n'
            'UBOX_ACCOUNT=b@example.invalid\nUBOX_PASSWORD=p2\n'
            'SMTP_PASSWORD=s1\nALERT_SMTP_PASSWORD=s2\n',
        )
        self.media = self.root / 'media'
        self.media.mkdir(mode=0o700)

    def _run_service(self, config_text, name, extra, *, now=BASE_NOW + 120, prepare=None,
                     device_uids=None, open_session_fn=None):
        config = _private_file(self.root / f'{name}.toml', config_text)
        queue = self.root / f'{name}.sqlite3'
        if prepare is not None:
            prepare(config, queue)
        out = io.StringIO()
        photo_reader = AsyncMock(return_value=0)
        video_reader = AsyncMock(return_value=0)

        async def open_sess(client, account, password, *, provider):
            origin = UCON_ORIGIN if provider == 'ucon' else UBOX_ASSIGNED_ORIGIN
            uids = (SHARED_UID,) if device_uids is None else device_uids
            return cloud_api.ProviderSession(provider, {}, origin), [{'device_uid': uid} for uid in uids]

        with (redirect_stdout(out),
              patch('time.time', return_value=now),
              patch('time.time_ns', return_value=now * NANOSECONDS),
              patch('httpx.AsyncClient'),
              patch('trailcam_smtp_bridge.ucon_auth.read_credentials',
                    side_effect=lambda interactive=False, provider='ucon': (provider, f'pw-{provider}')),
              patch('trailcam_smtp_bridge.camera_smtp.read_secret_values',
                    return_value={'SMTP_PASSWORD': 's1', 'ALERT_SMTP_PASSWORD': 's2'}),
              patch('trailcam_smtp_bridge.cloud_api.open_session', side_effect=open_session_fn or open_sess),
              patch('trailcam_smtp_bridge.cloud_api.list_cloud_events',
                    side_effect=AsyncMock(return_value={'items': []})),
              patch('trailcam_smtp_bridge.mail_message.send_message', Mock()),
              patch('trailcam_smtp_bridge.trailcam_service.download_one', photo_reader),
              patch('trailcam_smtp_bridge.ubox_download.download_ubox_one', video_reader)):
            rc = trailcam_service.main([
                '--config', str(config), '--queue-db', str(queue),
                '--output-dir', str(self.media), '--cycles', '1', *extra,
            ])
        return rc, out.getvalue(), queue, photo_reader, video_reader

    def _snapshot(self, queue):
        with closing(open_queue(queue)) as db:
            return {table: db.execute(f'SELECT * FROM {table}').fetchall()
                    for table in ('events', 'event_routes', 'downloads', 'cloud_cursors',
                                  'sd_intake', 'cloud_runtime')}

    def test_explicit_wishes_dispatch_to_supported_readers(self):
        rc, out, _, photo_reader, video_reader = self._run_service(
            EXPLICIT_MIXED_CONFIG, 'explicit', ['--download'],
        )
        self.assertEqual(rc, 0, out)
        photo_reader.assert_awaited_once()
        video_reader.assert_awaited_once()
        photo_profile = photo_reader.await_args.args[2]
        video_profile = video_reader.await_args.args[2]
        self.assertEqual((photo_profile.queue_key, photo_profile.media_mode), (UCON_KEY, 'photo'))
        self.assertEqual((video_profile.queue_key, video_profile.media_mode), (UBOX_KEY, 'video_jpeg'))

    def test_missing_mode_dispatches_only_due_legacy_work(self):
        def prepare(config, queue):
            profiles = load_profiles(config)
            with closing(open_queue(queue)) as db:
                init_intake(db, [p.queue_key for p in profiles], BASE_NOW)
                route_state.create_event(
                    db, UCON_KEY, 'due-photo', BASE_NOW + 60, '{"type":1}',
                    [('ucon_archive', 'ucon-archive@example.invalid')],
                )
                db.execute('UPDATE sd_intake SET pending_active_utc=? WHERE camera_uid=?',
                           (BASE_NOW + 60, UBOX_KEY))
                db.commit()

        rc, out, _, photo_reader, video_reader = self._run_service(
            MIXED_CONFIG, 'legacy-due', ['--download'], prepare=prepare,
        )
        self.assertEqual(rc, 0, out)
        photo_reader.assert_awaited_once()
        video_reader.assert_awaited_once()
        self.assertIsNone(photo_reader.await_args.args[2].media_mode)
        self.assertIsNone(video_reader.await_args.args[2].media_mode)

        rc, out, _, photo_reader, video_reader = self._run_service(
            MIXED_CONFIG, 'legacy-idle', ['--download'],
        )
        self.assertEqual(rc, 0, out)
        photo_reader.assert_not_awaited()
        video_reader.assert_not_awaited()

    def _paired_camera_config(self, provider, *, include_working=True):
        # Both UBox paths now exist. Simulate an unavailable reader for the isolation tests.
        if provider == 'ubox':
            self.enterContext(patch.dict(media_paths._PATH_DETAILS))
            del media_paths._PATH_DETAILS['ubox', 'photo']
        blocked_mode = 'video_jpeg' if provider == 'ucon' else 'photo'
        working_mode = 'photo' if provider == 'ucon' else 'video_jpeg'
        route = UCON_ROUTE if provider == 'ucon' else UBOX_ROUTE
        blocked = (f'[[cameras]]\nname = "blocked"\nprovider = "{provider}"\n'
                   f'media_mode = "{blocked_mode}"\nuid = "SYNTHETIC-BLOCKED"\nenabled = true\n'
                   f'[cameras.download]\nreader = "native"\ncamera_timezone = "UTC"\n{route}')
        working = (f'[[cameras]]\nname = "working"\nprovider = "{provider}"\n'
                   f'media_mode = "{working_mode}"\nuid = "SYNTHETIC-WORKING"\nenabled = true\n'
                   f'[cameras.download]\nreader = "native"\ncamera_timezone = "UTC"\n{route}')
        return 'timezone = "UTC"\n' + blocked + (working if include_working else '')

    def test_missing_path_isolated_per_camera_with_local_delivery_and_restart(self):
        for provider in ('ucon', 'ubox'):
            with self.subTest(provider=provider):
                text = self._paired_camera_config(provider)
                state = {}

                def prepare(config, queue):
                    profiles = load_profiles(config)
                    blocked, working = profiles
                    stamp = BASE_NOW - 100
                    with closing(open_queue(queue)) as db:
                        init_intake(db, [p.queue_key for p in profiles], BASE_NOW)
                    ingest_events(queue, blocked.queue_key, [{
                        'uid': blocked.uid, 'itemid': 'already-verified', 'et_utc': stamp, 'type': 1,
                    }], routes=blocked.selected())
                    jpeg = _make_jpeg_bytes('blue')

                    def write(folder):
                        dest = folder / 'already.jpg'
                        dest.write_bytes(jpeg)
                        dest.chmod(0o600)
                        return dest

                    store_download(
                        queue, blocked.queue_key, 'already-verified', stamp, stamp, self.media,
                        write, validate_original,
                        expected=(hashlib.sha256(jpeg).hexdigest(), len(jpeg), 64, 48),
                    )
                    with closing(open_queue(queue)) as db:
                        table = 'cloud_cursors' if provider == 'ucon' else 'sd_intake'
                        state['intake'] = db.execute(
                            f'SELECT * FROM {table} WHERE camera_uid=?', (blocked.queue_key,),
                        ).fetchone()
                        state['ids'] = db.execute(
                            'SELECT camera_uid,itemid FROM events ORDER BY camera_uid,itemid',
                        ).fetchall()

                rc, out, queue, photo_reader, video_reader = self._run_service(
                    text, f'paired-{provider}', ['--download', '--send'], prepare=prepare,
                    device_uids=('SYNTHETIC-BLOCKED', 'SYNTHETIC-WORKING'),
                )
                self.assertEqual(rc, 1, out)
                self.assertIn('reason=path_not_implemented', out)
                self.assertIn('camera capability unchanged', out)
                self.assertNotIn('SYNTHETIC-BLOCKED', out)
                self.assertNotIn('SYNTHETIC-WORKING', out)
                working_reader = photo_reader if provider == 'ucon' else video_reader
                blocked_reader = video_reader if provider == 'ucon' else photo_reader
                working_reader.assert_awaited_once()
                blocked_reader.assert_not_awaited()
                self.assertEqual(working_reader.await_args.args[2].name, 'working')
                if provider == 'ubox':
                    refresh = working_reader.await_args.kwargs['refresh_devices']
                    self.assertEqual(refresh.__self__.provider, 'ubox')
                with closing(open_queue(queue)) as db:
                    blocked_key = camera_key(provider, 'SYNTHETIC-BLOCKED')
                    table = 'cloud_cursors' if provider == 'ucon' else 'sd_intake'
                    self.assertEqual(db.execute(
                        f'SELECT * FROM {table} WHERE camera_uid=?', (blocked_key,),
                    ).fetchone(), state['intake'])
                    self.assertEqual(db.execute(
                        'SELECT camera_uid,itemid FROM events ORDER BY camera_uid,itemid',
                    ).fetchall(), state['ids'])
                    self.assertEqual(db.execute(
                        "SELECT state FROM event_routes WHERE camera_uid=? AND itemid='already-verified'",
                        (blocked_key,),
                    ).fetchone(), ('accepted',), out)
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM deliveries').fetchone(), (1,))

                rc, out, queue, _, _ = self._run_service(
                    text, f'paired-{provider}', ['--download', '--send'], now=BASE_NOW + 180,
                    device_uids=('SYNTHETIC-BLOCKED', 'SYNTHETIC-WORKING'),
                )
                self.assertEqual(rc, 1, out)
                with closing(open_queue(queue)) as db:
                    self.assertEqual(db.execute(
                        f'SELECT * FROM {table} WHERE camera_uid=?', (blocked_key,),
                    ).fetchone(), state['intake'])
                    self.assertEqual(db.execute(
                        'SELECT camera_uid,itemid FROM events ORDER BY camera_uid,itemid',
                    ).fetchall(), state['ids'])
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM deliveries').fetchone(), (1,))

    def test_no_executable_profile_never_logs_in_or_creates_intake_work(self):
        for provider in ('ucon', 'ubox'):
            with self.subTest(provider=provider):
                async def no_login(*args, **kwargs):
                    raise AssertionError('unexpected login')

                rc, out, queue, photo_reader, video_reader = self._run_service(
                    self._paired_camera_config(provider, include_working=False),
                    f'blocked-only-{provider}', ['--download', '--send'], open_session_fn=no_login,
                )
                self.assertEqual(rc, 1, out)
                self.assertIn('Service complete', out)
                self.assertIn('reason=path_not_implemented', out)
                photo_reader.assert_not_awaited()
                video_reader.assert_not_awaited()
                with closing(open_queue(queue)) as db:
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM cloud_cursors').fetchone(), (0,))
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM sd_intake').fetchone(), (0,))
                    self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone(), (0,))

    def test_invalid_media_mode_stops_before_any_network_or_queue_change(self):
        bad = MIXED_CONFIG.replace('provider = "ubox"', 'provider = "ubox"\nmedia_mode = "auto"')
        config = _private_file(self.root / 'bad.toml', bad)
        queue = self.root / 'bad.sqlite3'
        out = io.StringIO()
        with (redirect_stdout(out),
              patch('httpx.AsyncClient', side_effect=AssertionError('no network')),
              patch('trailcam_smtp_bridge.cloud_api.open_session', side_effect=AssertionError('no network'))):
            rc = trailcam_service.main([
                '--config', str(config), '--queue-db', str(queue),
                '--output-dir', str(self.media), '--cycles', '1', '--download',
            ])
        self.assertEqual(rc, 1)
        self.assertIn('Service stopped', out.getvalue())
        self.assertNotIn(SHARED_UID, out.getvalue())
        self.assertFalse(queue.exists())
        self.assertEqual(config.read_text(encoding='utf-8'), bad)

    def test_explicit_default_preserves_existing_queue_and_route_states(self):
        rc, out, queue, _, _ = self._run_service(MIXED_CONFIG, 'stable', ['--download'])
        self.assertEqual(rc, 0, out)
        query = ('SELECT camera_uid,itemid,route_name,state,accepted_utc FROM event_routes '
                 'ORDER BY itemid')
        with closing(open_queue(queue)) as db:
            route_state.create_event(db, UCON_KEY, 'synthetic-confirmed', BASE_NOW + 60,
                                     '{"type":1}', [('ucon_archive', 'ucon-archive@example.invalid')])
            route_state.mark(db, UCON_KEY, 'synthetic-confirmed', BASE_NOW + 60,
                             'ucon_archive', BASE_NOW + 90)
            route_state.create_event(db, UCON_KEY, 'synthetic-open', BASE_NOW + 70,
                                     '{"type":1}', [('ucon_archive', 'ucon-archive@example.invalid')])
            db.commit()
            before = db.execute(query).fetchall()
        self.assertEqual([row[3] for row in before], ['accepted', 'open'])

        # The same queue now loads the explicit default configuration.
        profiles = load_profiles(_private_file(self.root / 'stable.toml', EXPLICIT_MIXED_CONFIG))
        self.assertEqual([p.queue_key for p in profiles], [UCON_KEY, UBOX_KEY])
        self.assertEqual([p.media_mode for p in profiles], ['photo', 'video_jpeg'])
        with closing(open_queue(queue)) as db:
            route_state.check_bindings(db, profiles)
            self.assertEqual(db.execute(query).fetchall(), before)

        rc, out, _, photo_reader, video_reader = self._run_service(
            EXPLICIT_MIXED_CONFIG, 'stable', ['--download'], now=BASE_NOW + 180)
        self.assertEqual(rc, 0, out)
        photo_reader.assert_awaited_once()
        video_reader.assert_awaited_once()
        with closing(open_queue(queue)) as db:
            self.assertEqual(db.execute(query).fetchall(), before)
            self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone(), (2,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM deliveries').fetchone(), (0,))


def _write_bin(path: Path, data: bytes) -> Path:
    path.write_bytes(data)
    path.chmod(0o600)
    return path


if __name__ == '__main__':
    unittest.main()
