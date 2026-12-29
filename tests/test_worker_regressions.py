"""Regression tests for worker queue guards and legacy idle health reconciliation."""
import hashlib
import io
import stat
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from PIL import Image

from trailcam_smtp_bridge import cloud_api, media_paths, queue_schema, route_state, trailcam_service
from trailcam_smtp_bridge.camera_smtp import load_profiles
from trailcam_smtp_bridge.cloud_image import validate_original
from trailcam_smtp_bridge.cloud_intake import init_intake
from trailcam_smtp_bridge.cloud_providers import camera_key, get_provider
from trailcam_smtp_bridge.download_retry import (
    RetryPolicy,
    record_failure,
    reserve,
    sync_download_health,
)
from trailcam_smtp_bridge.event_queue import ingest_events, open_queue
from trailcam_smtp_bridge.health_alerts import AlertSettings, due_notices
from trailcam_smtp_bridge.queue_download import store_download

T = 1_767_225_600
DAY = 86400
UID = 'SYNTHETIC-WORKER'
KEY = camera_key('ucon', UID)
NOW = T + DAY + 120


def config_text(mode, routes=(('archive', 'recipient@example.invalid'),), *, provider='ucon', uid=UID):
    mode_line = '' if mode is None else f'media_mode = "{mode}"\n'
    route_text = []
    for name, recipient in routes:
        route_text.append(f'''[[cameras.smtp_routes]]
name = "{name}"
enabled = true
host = "smtp.example.invalid"
port = 465
security = "tls"
from = "sender@example.invalid"
to = "{recipient}"
username = "sender@example.invalid"
password_env = "SMTP_PASSWORD"
mode = "single"
limit = 1
''')
    return f'''timezone = "UTC"
[[cameras]]
name = "worker"
provider = "{provider}"
{mode_line}uid = "{uid}"
enabled = true
[cameras.download]
reader = "native"
camera_timezone = "UTC"
{'\n'.join(route_text)}'''


def write_config(root, text):
    path = root / 'config.toml'
    path.write_text(text, encoding='utf-8')
    path.chmod(0o600)
    return path


def jpeg_bytes():
    buffer = io.BytesIO()
    Image.new('RGB', (64, 48), 'green').save(buffer, 'JPEG')
    return buffer.getvalue()


def ingest_photo(queue, profile, ident, stamp, routes=None):
    ingest_events(queue, profile.queue_key, [{
        'uid': profile.uid,
        'itemid': ident,
        'et_utc': stamp,
        'type': 1,
    }], routes=profile.selected() if routes is None else routes)


def store_photo(queue, profile, ident, stamp, media):
    payload = jpeg_bytes()

    def write(folder):
        path = folder / f'{ident}.jpg'
        path.write_bytes(payload)
        path.chmod(0o600)
        return path

    store_download(
        queue,
        profile.queue_key,
        ident,
        stamp,
        stamp,
        media,
        write,
        validate_original,
        expected=(hashlib.sha256(payload).hexdigest(), len(payload), 64, 48),
    )


def database_state(db):
    return {
        table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
        for table in queue_schema.DDL
    }


def media_state(media):
    return {
        str(path.relative_to(media)): (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
        for path in media.rglob('*') if path.is_file()
    }


def run_worker(config, queue, media, now, *, init_check=None, healthy_cloud=False, uid=UID,
               missing_path=False):
    output = io.StringIO()
    send = Mock()
    cleanup = Mock(return_value=(0, 0, 0))
    prune_metadata = Mock()
    cleanup_attempts = Mock(return_value=(0, 0))
    prune_history = Mock(return_value=0)
    notices = Mock(return_value=[])
    discover_relays = AsyncMock(side_effect=AssertionError('unexpected relay'))
    download_pending = AsyncMock(side_effect=AssertionError('unexpected reader'))
    if healthy_cloud:
        async def open_session(client, account, password, *, provider):
            return cloud_api.ProviderSession(
                provider, {}, get_provider(provider).login_origin,
            ), [{'device_uid': uid}]

        open_mock = AsyncMock(side_effect=open_session)
        events_mock = AsyncMock(return_value={'items': []})
    else:
        open_mock = AsyncMock(side_effect=AssertionError('unexpected cloud login'))
        events_mock = AsyncMock(side_effect=AssertionError('unexpected cloud events'))
    patches = [
        patch('time.time', return_value=now),
        patch('time.time_ns', return_value=now * 1_000_000_000),
        patch('httpx.AsyncClient'),
        patch('trailcam_smtp_bridge.cloud_api.open_session', new=open_mock),
        patch('trailcam_smtp_bridge.cloud_api.list_cloud_events', new=events_mock),
        patch('trailcam_smtp_bridge.ucon_auth.read_credentials',
              return_value=('synthetic@example.invalid', 'synthetic-only')),
        patch('trailcam_smtp_bridge.camera_smtp.read_secret_values',
              return_value={'SMTP_PASSWORD': 'synthetic-only'}),
        patch('trailcam_smtp_bridge.mail_message.send_message', new=send),
        patch('trailcam_smtp_bridge.native_download.discover_relays', new=discover_relays),
        patch('trailcam_smtp_bridge.native_download.download_pending', new=download_pending),
        patch('trailcam_smtp_bridge.ubox_download.p4p_relay.discover_relay_endpoints',
              new=discover_relays),
        patch('socket.create_connection', side_effect=AssertionError('unexpected network')),
        patch('trailcam_smtp_bridge.trailcam_service.cleanup', new=cleanup),
        patch('trailcam_smtp_bridge.trailcam_service.prune_metadata', new=prune_metadata),
        patch('trailcam_smtp_bridge.trailcam_service.cleanup_attempts', new=cleanup_attempts),
        patch('trailcam_smtp_bridge.trailcam_service.prune_history', new=prune_history),
        patch('trailcam_smtp_bridge.trailcam_service.due_notices', new=notices),
    ]
    if init_check is not None:
        patches.append(patch('trailcam_smtp_bridge.trailcam_service.init_intake', new=init_check))
    for patcher in patches:
        patcher.start()
    if missing_path:
        patcher = patch.dict(media_paths._PATH_DETAILS)
        patcher.start()
        del media_paths._PATH_DETAILS['ucon', 'video_jpeg']
        patches.append(patcher)
    try:
        with redirect_stdout(output), redirect_stderr(output):
            rc = trailcam_service.main([
                '--config', str(config),
                '--queue-db', str(queue),
                '--output-dir', str(media),
                '--cycles', '1',
                '--download',
                '--send',
            ])
    finally:
        for patcher in reversed(patches):
            patcher.stop()
    return SimpleNamespace(
        rc=rc,
        output=output.getvalue(),
        send=send,
        cleanup=cleanup,
        prune_metadata=prune_metadata,
        cleanup_attempts=cleanup_attempts,
        prune_history=prune_history,
        notices=notices,
        discover_relays=discover_relays,
        download_pending=download_pending,
        open_mock=open_mock,
        events_mock=events_mock,
    )


class WorkerRegressionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.media = self.root / 'media'
        self.media.mkdir(mode=0o700)
        self.queue = self.root / 'queue.sqlite3'

    def assert_rejected_without_side_effects(self, result, before_db, before_media):
        self.assertEqual(result.rc, 1, result.output)
        result.send.assert_not_called()
        result.cleanup.assert_not_called()
        result.prune_metadata.assert_not_called()
        result.cleanup_attempts.assert_not_called()
        result.prune_history.assert_not_called()
        result.notices.assert_not_called()
        result.discover_relays.assert_not_awaited()
        result.download_pending.assert_not_awaited()
        result.open_mock.assert_not_awaited()
        result.events_mock.assert_not_awaited()
        self.assertNotIn('Service cycle', result.output)
        with closing(open_queue(self.queue)) as db:
            self.assertEqual(database_state(db), before_db)
        self.assertEqual(media_state(self.media), before_media)

    def test_historical_queue_is_rejected_before_delivery_with_blocked_profile(self):
        config = write_config(self.root, config_text('video_jpeg'))
        profile = load_profiles(config)[0]
        with closing(open_queue(self.queue)) as db:
            self.assertIsNone(db.execute('SELECT 1 FROM cloud_runtime').fetchone())
        ingest_photo(self.queue, profile, 'local', T - 100)
        store_photo(self.queue, profile, 'local', T - 100, self.media)
        with closing(open_queue(self.queue)) as db:
            before_db = database_state(db)
        before_media = media_state(self.media)
        calls = []
        errors = []

        def checking_init(db, keys, now):
            calls.append(list(keys))
            try:
                init_intake(db, keys, now)
            except ValueError as exc:
                errors.append(str(exc))
                raise

        result = run_worker(config, self.queue, self.media, NOW, init_check=checking_init,
                            missing_path=True)
        self.assert_rejected_without_side_effects(result, before_db, before_media)
        self.assertEqual(calls, [[]])
        self.assertEqual(errors, ['Use a new intake database, not a historical test queue'])

    def test_diagnostic_queue_is_rejected_independently_of_missing_path(self):
        config = write_config(self.root, config_text('video_jpeg'))
        with closing(open_queue(self.queue)) as db:
            with db:
                db.execute('INSERT INTO diagnostic_events VALUES (?,?,?,?)',
                           (KEY, 'diagnostic', T, '{}'))
            before_db = database_state(db)
        before_media = media_state(self.media)
        calls = []
        errors = []

        def checking_init(db, keys, now):
            calls.append(list(keys))
            try:
                init_intake(db, keys, now)
            except ValueError as exc:
                errors.append(str(exc))
                raise

        result = run_worker(config, self.queue, self.media, NOW, init_check=checking_init,
                            missing_path=True)
        self.assert_rejected_without_side_effects(result, before_db, before_media)
        self.assertEqual(calls, [[]])
        self.assertEqual(errors, ['Diagnostic queue cannot be used for managed intake'])
        self.assertIn('reason=path_not_implemented', result.output)

    def test_managed_blocked_profile_delivers_once_and_preserves_holds_across_restart(self):
        routes = (
            ('ready', 'ready@example.invalid'),
            ('held', 'held@example.invalid'),
        )
        config = write_config(self.root, config_text('photo', routes))
        profile = load_profiles(config)[0]
        with closing(open_queue(self.queue)) as db:
            init_intake(db, [KEY], T - 1000)
        ready_route, held_route = profile.selected()
        ingest_photo(self.queue, profile, 'ready-item', T - 100, [ready_route])
        store_photo(self.queue, profile, 'ready-item', T - 100, self.media)
        ingest_photo(self.queue, profile, 'held-item', T - 90, [held_route])
        store_photo(self.queue, profile, 'held-item', T - 90, self.media)
        with closing(open_queue(self.queue)) as db:
            with db:
                db.execute("UPDATE events SET state='uncertain' WHERE camera_uid=? AND itemid='held-item'",
                           (KEY,))
                db.execute("UPDATE event_routes SET state='uncertain' WHERE camera_uid=? AND itemid='held-item'",
                           (KEY,))
                db.execute('INSERT INTO deliveries VALUES (?,?,?,?,?,?)',
                           (KEY, 'held', 'held-item', '<held@example.invalid>', T, None))
                route_state.refresh(db, KEY, 'held-item')
                db.execute('UPDATE cloud_cursors SET last_end=? WHERE camera_uid=?', (T + DAY, KEY))
            before_intake = {
                table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                for table in ('cloud_runtime', 'cloud_cursors', 'sd_intake')
            }
        config = write_config(self.root, config_text('video_jpeg', routes))
        first = run_worker(config, self.queue, self.media, NOW, missing_path=True)
        self.assertEqual(first.rc, 1, first.output)
        self.assertEqual(first.send.call_count, 1, first.output)
        self.assertEqual(first.send.call_args.args[0]['To'], 'ready@example.invalid')
        second = run_worker(config, self.queue, self.media, NOW + 60, missing_path=True)
        self.assertEqual(second.rc, 1, second.output)
        self.assertEqual(second.send.call_count, 0, second.output)
        with closing(open_queue(self.queue)) as db:
            self.assertEqual(db.execute(
                "SELECT state FROM event_routes WHERE camera_uid=? AND itemid='ready-item'",
                (KEY,),
            ).fetchone(), ('accepted',))
            self.assertEqual(db.execute(
                "SELECT state FROM event_routes WHERE camera_uid=? AND itemid='held-item'",
                (KEY,),
            ).fetchone(), ('uncertain',))
            self.assertEqual(db.execute(
                "SELECT accepted_utc FROM deliveries WHERE camera_uid=? AND itemid='held-item'",
                (KEY,),
            ).fetchone(), (None,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM deliveries').fetchone(), (2,))
            for table, expected in before_intake.items():
                self.assertEqual(db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall(), expected)

    def test_fresh_empty_queue_with_only_blocked_profile_has_no_intake_rows(self):
        config = write_config(self.root, config_text('video_jpeg'))
        with closing(open_queue(self.queue)):
            pass
        result = run_worker(config, self.queue, self.media, NOW, missing_path=True)
        self.assertEqual(result.rc, 1, result.output)
        result.send.assert_not_called()
        result.open_mock.assert_not_awaited()
        result.events_mock.assert_not_awaited()
        with closing(open_queue(self.queue)) as db:
            for table in ('cloud_runtime', 'cloud_cursors', 'sd_intake', 'events', 'deliveries'):
                self.assertEqual(db.execute(f'SELECT COUNT(*) FROM {table}').fetchone(), (0,))

    def test_ubox_legacy_idle_has_no_relay_or_reader_without_ffmpeg(self):
        uid = 'SYNTHETIC-UBOX-IDLE'
        key = camera_key('ubox', uid)
        config = write_config(self.root, config_text(None, provider='ubox', uid=uid))
        with closing(open_queue(self.queue)) as db:
            init_intake(db, [key], T - 1000)
        result = run_worker(
            config, self.queue, self.media, NOW, healthy_cloud=True, uid=uid,
        )
        self.assertEqual(result.rc, 0, result.output)
        self.assertIn('Camera worker: no due supported download; no relay.', result.output)
        self.assertEqual(result.open_mock.await_count, 1)
        result.events_mock.assert_not_awaited()
        result.discover_relays.assert_not_awaited()
        result.download_pending.assert_not_awaited()
        result.send.assert_not_called()
        with closing(open_queue(self.queue)) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM cloud_cursors').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM events').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM deliveries').fetchone(), (0,))
            self.assertEqual(db.execute(
                'SELECT pending_active_utc FROM sd_intake WHERE camera_uid=?', (key,),
            ).fetchone(), (None,))

    def prepare_health_queue(self, mode, unresolved):
        config = write_config(self.root, config_text(mode))
        profile = load_profiles(config)[0]
        with closing(open_queue(self.queue)) as db:
            init_intake(db, [KEY], T - 1000)
        ingest_photo(self.queue, profile, 'resolved', T - 500)
        if unresolved:
            ingest_photo(self.queue, profile, 'unresolved', T - 400)
        policy = RetryPolicy()
        with closing(open_queue(self.queue)) as db:
            for ident in ('resolved', 'unresolved') if unresolved else ('resolved',):
                reserve(db, KEY, [ident], T, policy, active=['archive'])
                record_failure(db, KEY, ident, T, 'download_timeout', policy)
                reserve(db, KEY, [ident], T + DAY, policy, active=['archive'])
                record_failure(db, KEY, ident, T + DAY, 'missing', policy)
            sync_download_health(db, KEY, T + DAY, DAY, active=['archive'])
            with db:
                db.execute("UPDATE health_incidents SET last_notice=? WHERE category='camera' AND scope=?",
                           (T + DAY, KEY))
            self.assertIsNone(db.execute(
                "SELECT recovered_at FROM health_incidents WHERE category='camera' AND scope=?",
                (KEY,),
            ).fetchone()[0])
        store_photo(self.queue, profile, 'resolved', T - 500, self.media)
        with closing(open_queue(self.queue)) as db:
            with db:
                db.execute('UPDATE cloud_cursors SET last_end=? WHERE camera_uid=?', (T + DAY, KEY))
        return config

    def test_legacy_idle_health_matches_explicit_photo_without_extra_reader(self):
        for mode in (None, 'photo'):
            for unresolved in (False, True):
                with self.subTest(mode=mode, unresolved=unresolved):
                    with tempfile.TemporaryDirectory() as tmp:
                        self.root = Path(tmp)
                        self.media = self.root / 'media'
                        self.media.mkdir(mode=0o700)
                        self.queue = self.root / 'queue.sqlite3'
                        config = self.prepare_health_queue(mode, unresolved)
                        result = run_worker(
                            config, self.queue, self.media, NOW, healthy_cloud=True,
                        )
                        self.assertEqual(result.rc, 0, result.output)
                        self.assertEqual(result.send.call_count, 1, result.output)
                        self.assertEqual(result.events_mock.await_count, 1)
                        result.discover_relays.assert_not_awaited()
                        result.download_pending.assert_not_awaited()
                        with closing(open_queue(self.queue)) as db:
                            self.assertEqual(db.execute(
                                "SELECT state FROM event_routes WHERE camera_uid=? AND itemid='resolved'",
                                (KEY,),
                            ).fetchone(), ('accepted',))
                            recovered = db.execute(
                                "SELECT recovered_at FROM health_incidents WHERE category='camera' AND scope=?",
                                (KEY,),
                            ).fetchone()[0]
                            notices = due_notices(
                                db,
                                AlertSettings(enabled=True, camera_hours=24, recovery=True),
                                NOW,
                                {KEY: 'worker'},
                            )
                        if unresolved:
                            self.assertIsNone(recovered)
                            self.assertFalse([n for n in notices if n.recovered_at is not None])
                        else:
                            self.assertEqual(recovered, NOW)
                            self.assertEqual(
                                [(n.category, n.scope, n.recovered_at) for n in notices],
                                [('camera', KEY, NOW)],
                            )


if __name__ == '__main__':
    unittest.main()
