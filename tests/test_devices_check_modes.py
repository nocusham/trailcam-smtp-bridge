"""End-to-end `devices --check-modes` CLI tests with synthetic cloud and reader peers."""
import io
import os
import tempfile
import tomllib
import unittest
from ipaddress import IPv4Address
from pathlib import Path
from unittest.mock import AsyncMock, patch

from trailcam_smtp_bridge import devices as devices_mod
from trailcam_smtp_bridge import trailcam_service
from trailcam_smtp_bridge.camera import dl04_relay, dl04_sd, p4p_relay, ubox_relay
from trailcam_smtp_bridge.camera_selection import SelectionError
from trailcam_smtp_bridge.camera_smtp import load_profiles
from trailcam_smtp_bridge.media_evidence import MODE_FRESH_SECONDS

from .test_devices import (
    SECRET_EXTRA,
    devices_ok,
    login_ok,
    mock_ucon_transport,
    ubox_login_ok,
)
from .test_dl04_relay import ADDRESS, CONV, Clock, access_body
from .test_dl04_sd import ListRelay, T
from .test_ubox_relay import FIRST, SECOND, ClipRelay

NOW = T + 100
PASSWORD = 'SynthRelayPwd9'


class _Yield:
    """Awaitable that suspends once; returned by synchronous sleep doubles."""

    def __await__(self):
        yield
        return None
UID_A = 'SYNTHETIC-CHECK-A'
UID_B = 'SYNTHETIC-CHECK-B'


class RecordingStream(io.StringIO):
    def __init__(self, events, tag):
        super().__init__()
        self.events = events
        self.tag = tag

    def write(self, text):
        self.events.append((self.tag, text))
        return super().write(text)


class CheckModesCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        isolated = patch(
            'trailcam_smtp_bridge.local_credentials._default_secret_path',
            return_value=self.root / 'missing-default.env',
        )
        isolated.start()
        self.addCleanup(isolated.stop)
        self.clock = Clock()
        self.events = []
        self.sleeps = []

        def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.clock.now += seconds
            return _Yield()

        self.sleep = fake_sleep
        self.wall = [NOW]

    def write_secrets(self, provider='ucon'):
        path = self.root / f'{provider}.env'
        if provider == 'ucon':
            content = 'UCON_ACCOUNT=synthetic@example.invalid\nUCON_PASSWORD=SyntheticPass1!\n'
        else:
            content = 'UBOX_ACCOUNT=synthetic@example.invalid\nUBOX_PASSWORD=SyntheticPass1!\n'
        path.write_text(content, encoding='utf-8')
        path.chmod(0o600)
        return path

    def infos(self, *uids):
        return [
            {
                'device_uid': uid,
                'device_name': f'Camera {uid}',
                'secret_extra': SECRET_EXTRA,
                'dynamic_info': {'device_uid': uid, 'online_state': '1', 'battery': 80},
            }
            for uid in uids
        ]

    def fake_relay_credentials(self, device):
        return device['device_uid'], PASSWORD, ''

    def run_cli(self, argv, *, transport, peers=(), discover=None, provider='ucon',
                credentials=None):
        args = devices_mod.build_parser().parse_args(argv)
        out = io.StringIO()
        err = RecordingStream(self.events, 'err')
        peers = list(peers)

        async def cloud(account, password):
            return await devices_mod.fetch_devices(
                account, password, provider=provider, transport=transport,
            )

        if discover is None:
            discover = cloud
        if provider == 'ucon':
            patches = (
                patch.object(dl04_relay, 'monotonic', self.clock),
                patch.object(dl04_relay.secrets, 'token_bytes', return_value=CONV),
                patch.object(dl04_relay, 'socket', side_effect=lambda *_: peers.pop(0)),
                patch('trailcam_smtp_bridge.camera.dl04_discovery.discover_relays',
                      new=AsyncMock(side_effect=self._record_discovery(
                          ((ADDRESS, 20001),)))),
            )
        else:
            patches = (
                patch.object(ubox_relay, 'monotonic', self.clock),
                patch.object(ubox_relay.secrets, 'token_bytes', return_value=CONV),
                patch.object(ubox_relay, 'socket', side_effect=lambda *_: peers.pop(0)),
                patch.object(p4p_relay, 'discover_relay_endpoints',
                             new=AsyncMock(side_effect=self._record_discovery((FIRST, SECOND)))),
            )
        for context in patches:
            self.enterContext(context)
        self.enterContext(patch.object(IPv4Address, 'is_global', True))
        self.enterContext(patch(
            'trailcam_smtp_bridge.camera_selection.relay_credentials',
            side_effect=credentials or self.fake_relay_credentials,
        ))
        with patch.dict(os.environ, {}, clear=True):
            code = devices_mod.asyncio.run(devices_mod.run(
                args, out=out, err=err, now=NOW, discover=discover, interactive=False,
                wall_time=lambda: self.wall[0], monotonic_clock=self.clock, sleep=self.sleep,
            ))
        return code, out.getvalue(), err.getvalue()

    def _record_discovery(self, result):
        async def discover(uid, directory):
            self.events.append(('relay', uid))
            return result

        return discover

    def ucon_peer(self, mode=1, pages=None):
        peer = ListRelay(self.clock)
        peer.access_reply = access_body(mode)
        if pages is not None:
            peer.pages = pages
        return peer

    def ubox_peer(self, mode=0, pages=None):
        peer = ClipRelay(self.clock)
        peer.access_reply = access_body(mode)
        if pages is not None:
            peer.pages = pages
        return peer

    def assert_no_secrets(self, *streams):
        combined = '\n'.join(streams)
        for forbidden in (PASSWORD, SECRET_EXTRA, 'SyntheticPass1',
                          'synthetic@example.invalid', UID_A, UID_B):
            self.assertNotIn(forbidden, combined)

    def test_passive_variants_never_start_inspection_or_sockets(self):
        import socket

        real_socket = socket.socket

        def guard_socket(family=socket.AF_INET, *args, **kwargs):
            if family in (socket.AF_INET, socket.AF_INET6):
                raise AssertionError('No network/relay UDP or TCP socket may be opened')
            return real_socket(family, *args, **kwargs)

        for provider, login in (('ucon', login_ok()), ('ubox', ubox_login_ok())):
            for extra in ([], ['--toml']):
                with self.subTest(provider=provider, extra=extra):
                    self.events.clear()
                    self.sleeps.clear()
                    secrets = self.write_secrets(provider)
                    transport = mock_ucon_transport([login, devices_ok(self.infos(UID_A))])
                    with patch('trailcam_smtp_bridge.device_inspection.run_inspection',
                               new=AsyncMock(side_effect=AssertionError('passive run must not inspect'))), \
                            patch('socket.socket', side_effect=guard_socket):
                        code, stdout, stderr = self.run_cli(
                            ['--provider', provider, '--secrets-file', str(secrets), *extra],
                            transport=transport, provider=provider,
                        )
                    self.assertEqual(code, 0)
                    self.assertFalse(any(tag == 'relay' for tag, _ in self.events))
                    self.assertNotIn('WARNING', stderr)
                    self.assertEqual(self.sleeps, [])
                    if extra:
                        self.assertIn('strictly one active client', stderr)
                        parsed = tomllib.loads(stdout)
                        self.assertIs(parsed['cameras'][0]['enabled'], False)
                        self.assertNotIn('media_mode', parsed['cameras'][0])
                    else:
                        self.assertEqual(stderr, '')
                        row = next(line for line in stdout.splitlines() if UID_A in line)
                        self.assertEqual(row.split()[-3:], ['unknown', 'unknown', 'unknown'])

    def test_ucon_active_table_reads_modes_serially_without_media(self):
        secrets = self.write_secrets()
        peers = [self.ucon_peer(mode=1), self.ucon_peer(mode=0)]
        transport = mock_ucon_transport([login_ok(), devices_ok(self.infos(UID_A, UID_B))])
        code, stdout, stderr = self.run_cli(
            ['--secrets-file', str(secrets), '--check-modes'],
            transport=transport, peers=peers,
        )
        self.assertEqual(code, 0, stderr)
        self.assertIn('WARNING: --check-modes', stderr)
        self.assertIn('battery and mobile data', stderr)
        self.assertIn('strictly one active client', stderr)
        self.assertIn('cannot check or clear worker state', stderr)
        self.assertIn('Inspection note:', stdout)
        row_a = next(line for line in stdout.splitlines() if UID_A in line)
        row_b = next(line for line in stdout.splitlines() if UID_B in line)
        self.assertEqual(row_a.split()[-3:], ['unknown', 'unknown', 'photo'])
        self.assertEqual(row_b.split()[-3:], ['unknown', 'unknown', 'video'])
        warning_index = next(i for i, (tag, text) in enumerate(self.events)
                             if tag == 'err' and 'WARNING' in text)
        relay_index = next(i for i, (tag, _) in enumerate(self.events) if tag == 'relay')
        self.assertLess(warning_index, relay_index)
        self.assertEqual([tag for tag, _ in self.events if tag == 'relay'], ['relay', 'relay'])
        self.assertEqual(len(self.sleeps), 1)
        for peer, mode in zip(peers, ('photo', 'video')):
            self.assertEqual(peer.controls, [
                dl04_sd.SETTINGS, dl04_sd.COMPANION, dl04_sd.STOP_LIVE,
                dl04_sd.list_request(NOW - 3600, NOW + 60), dl04_sd.SETTINGS,
            ])
            self.assertEqual(peer.closed, 1)
        self.assertIn('remote release remains unconfirmed', stderr)
        self.assert_no_secrets(stderr)

    def test_ucon_active_toml_roundtrip_and_reversed_order(self):
        secrets = self.write_secrets()
        peers = [self.ucon_peer(mode=0), self.ucon_peer(mode=1)]
        transport = mock_ucon_transport(
            [login_ok(), devices_ok(list(reversed(self.infos(UID_A, UID_B))))],
        )
        code, stdout, stderr = self.run_cli(
            ['--secrets-file', str(secrets), '--check-modes', '--toml'],
            transport=transport, peers=peers,
        )
        self.assertEqual(code, 0, stderr)
        parsed = tomllib.loads(stdout)
        self.assertEqual([c['uid'] for c in parsed['cameras']], [UID_B, UID_A])
        for camera in parsed['cameras']:
            self.assertIs(camera['enabled'], False)
            self.assertNotIn('media_mode', camera)
        self.assertEqual(stdout.count('# media_mode = "photo"'), 2)
        self.assertNotIn('Recommended media_mode', stdout)
        self.assertIn('# Photo capability: unknown; video capability: unknown; current mode: video.',
                      stdout)
        self.assertIn('Inspection note:', stderr)
        self.assertNotIn('Inspection note:', stdout)
        cfg = self.root / 'generated.toml'
        cfg.write_text(stdout, encoding='utf-8')
        profiles = load_profiles(cfg)
        self.assertEqual(len(profiles), 2)
        self.assertTrue(all(not profile.enabled for profile in profiles))
        self.assert_no_secrets(stderr)

    def test_ubox_active_table_and_toml_read_video_mode_without_media(self):
        for extra in ([], ['--toml']):
            with self.subTest(extra=extra):
                self.events.clear()
                self.sleeps.clear()
                secrets = self.write_secrets('ubox')
                peers = [self.ubox_peer(mode=0), self.ubox_peer(mode=1)]
                transport = mock_ucon_transport([ubox_login_ok(), devices_ok(self.infos(UID_A, UID_B))])
                code, stdout, stderr = self.run_cli(
                    ['--provider', 'ubox', '--secrets-file', str(secrets), '--check-modes', *extra],
                    transport=transport, peers=peers, provider='ubox',
                )
                self.assertEqual(code, 0, stderr)
                self.assertIn('close the UBox app', stderr)
                if extra:
                    parsed = tomllib.loads(stdout)
                    self.assertEqual([c['provider'] for c in parsed['cameras']], ['ubox', 'ubox'])
                    self.assertTrue(all(c['enabled'] is False for c in parsed['cameras']))
                    self.assertIn('current mode: video.', stdout)
                    self.assertIn('current mode: photo.', stdout)
                else:
                    row_a = next(line for line in stdout.splitlines() if UID_A in line)
                    row_b = next(line for line in stdout.splitlines() if UID_B in line)
                    self.assertEqual(row_a.split()[-3:], ['unknown', 'unknown', 'video'])
                    self.assertEqual(row_b.split()[-3:], ['unknown', 'unknown', 'photo'])
                for peer in peers:
                    codes = [int.from_bytes(control[12:16], 'little') for control in peer.controls]
                    self.assertEqual(codes, [960, 0, 256, 960])
                    self.assertEqual(peer.closed, 1)
                self.assert_no_secrets(stderr)

    def test_partial_failure_keeps_results_and_returns_nonzero(self):
        for extra in ([], ['--toml']):
            with self.subTest(extra=extra):
                self.events.clear()
                self.sleeps.clear()
                secrets = self.write_secrets()
                offline = self.ucon_peer(mode=1)
                offline.respond_wake = False
                peers = [self.ucon_peer(mode=1), offline]
                transport = mock_ucon_transport([login_ok(), devices_ok(self.infos(UID_A, UID_B))])
                code, stdout, stderr = self.run_cli(
                    ['--secrets-file', str(secrets), '--check-modes', *extra],
                    transport=transport, peers=peers,
                )
                self.assertEqual(code, 1)
                self.assertIn('camera #2 failed (camera_open_timeout)', stderr)
                self.assertNotIn(UID_A, stderr)
                self.assertNotIn(UID_B, stderr)
                self.assert_no_secrets(stderr)
                if extra:
                    parsed = tomllib.loads(stdout)
                    self.assertEqual(len(parsed['cameras']), 2)
                    self.assertIn('current mode: photo.', stdout)
                else:
                    row_a = next(line for line in stdout.splitlines() if UID_A in line)
                    row_b = next(line for line in stdout.splitlines() if UID_B in line)
                    self.assertEqual(row_a.split()[-3:], ['unknown', 'unknown', 'photo'])
                    self.assertEqual(row_b.split()[-3:], ['unknown', 'unknown', 'unknown'])
                self.assertEqual(offline.closed, 1)

    def test_missing_reader_credentials_isolated_per_camera(self):
        secrets = self.write_secrets()
        infos = self.infos(UID_A, UID_B)

        def missing_for_b(device):
            if device['device_uid'] == UID_B:
                raise SelectionError('synthetic missing credentials')
            return self.fake_relay_credentials(device)

        peers = [self.ucon_peer(mode=1)]
        transport = mock_ucon_transport([login_ok(), devices_ok(infos)])
        code, stdout, stderr = self.run_cli(
            ['--secrets-file', str(secrets), '--check-modes'],
            transport=transport, peers=peers, credentials=missing_for_b,
        )
        self.assertEqual(code, 1)
        self.assertIn('camera #2 failed (camera_credentials)', stderr)
        row_a = next(line for line in stdout.splitlines() if UID_A in line)
        self.assertEqual(row_a.split()[-3:], ['unknown', 'unknown', 'photo'])
        self.assertEqual(len(peers), 1)
        self.assertEqual(peers[0].closed, 1)

    def test_blocked_login_20005_never_starts_inspection(self):
        secrets = self.write_secrets()
        transport = mock_ucon_transport([(200, {'code': 20005, 'msg': SECRET_EXTRA}, {})])
        with patch('trailcam_smtp_bridge.device_inspection.run_inspection',
                   new=AsyncMock(side_effect=AssertionError('blocked login must not inspect'))):
            code, stdout, stderr = self.run_cli(
                ['--secrets-file', str(secrets), '--check-modes'], transport=transport,
            )
        self.assertEqual(code, 1)
        self.assertEqual(stdout, '')
        self.assertIn('api_code=20005', stderr)
        self.assertFalse(any(tag == 'relay' for tag, _ in self.events))
        self.assert_no_secrets(stderr)

    def test_invalid_list_rejected_before_any_camera_access(self):
        secrets = self.write_secrets()
        infos = self.infos(UID_A)
        infos.append(dict(infos[0]))
        transport = mock_ucon_transport([login_ok(), devices_ok(infos)])
        with patch('trailcam_smtp_bridge.device_inspection.run_inspection',
                   new=AsyncMock(side_effect=AssertionError('invalid list must not inspect'))):
            code, stdout, stderr = self.run_cli(
                ['--secrets-file', str(secrets), '--check-modes'], transport=transport,
            )
        self.assertEqual(code, 1)
        self.assertEqual(stdout, '')
        self.assertIn('duplicate device UIDs', stderr)
        self.assertFalse(any(tag == 'relay' for tag, _ in self.events))

    def test_mode_freshness_is_checked_at_output_time(self):
        secrets = self.write_secrets()
        peers = [self.ucon_peer(mode=1), self.ucon_peer(mode=0)]
        transport = mock_ucon_transport([login_ok(), devices_ok(self.infos(UID_A, UID_B))])

        def aging_sleep(seconds):
            self.sleeps.append(seconds)
            self.clock.now += seconds
            self.wall[0] += MODE_FRESH_SECONDS + 1
            return _Yield()

        self.sleep = aging_sleep
        code, stdout, stderr = self.run_cli(
            ['--secrets-file', str(secrets), '--check-modes'],
            transport=transport, peers=peers,
        )
        self.assertEqual(code, 0, stderr)
        row_a = next(line for line in stdout.splitlines() if UID_A in line)
        row_b = next(line for line in stdout.splitlines() if UID_B in line)
        self.assertEqual(row_a.split()[-3:], ['unknown', 'unknown', 'unknown'])
        self.assertEqual(row_b.split()[-3:], ['unknown', 'unknown', 'video'])

    def test_keyboard_interrupt_exits_130_after_cleanup(self):
        secrets = self.write_secrets()
        args = devices_mod.build_parser().parse_args(
            ['--secrets-file', str(secrets), '--check-modes'])
        out, err = io.StringIO(), io.StringIO()
        with patch('trailcam_smtp_bridge.device_inspection.run_inspection',
                   new=AsyncMock(side_effect=KeyboardInterrupt)), \
                patch.dict(os.environ, {}, clear=True):
            code = devices_mod.asyncio.run(devices_mod.run(
                args, out=out, err=err, now=NOW,
                discover=AsyncMock(return_value=self.infos(UID_A)), interactive=False,
            ))
        self.assertEqual(code, 130)
        self.assertEqual(out.getvalue(), '')
        self.assertIn('interrupted during camera inspection', err.getvalue())

    def test_abbreviated_option_rejected_and_service_dispatch(self):
        from contextlib import redirect_stderr

        buf = io.StringIO()
        with redirect_stderr(buf):
            with self.assertRaises(SystemExit) as caught:
                devices_mod.main(['--check'])
        self.assertEqual(caught.exception.code, 2)

        with patch('trailcam_smtp_bridge.devices.run', new=AsyncMock(return_value=0)) as run:
            result = trailcam_service.main(['devices', '--check-modes', '--toml', '--provider', 'ubox'])
        self.assertEqual(result, 0)
        args, = run.call_args.args
        self.assertTrue(args.check_modes)
        self.assertTrue(args.toml)
        self.assertEqual(args.provider, 'ubox')

    def test_colliding_aliases_and_no_new_local_files_during_active_run(self):
        secrets = self.write_secrets()
        infos = self.infos(UID_A, UID_B)
        for info in infos:
            info['device_name'] = 'Same Name'
        work = self.root / 'empty-cwd'
        work.mkdir()
        previous = os.getcwd()
        try:
            os.chdir(work)
            peers = [self.ucon_peer(mode=1), self.ucon_peer(mode=0)]
            transport = mock_ucon_transport([login_ok(), devices_ok(infos)])
            code, stdout, stderr = self.run_cli(
                ['--secrets-file', str(secrets), '--check-modes', '--toml'],
                transport=transport, peers=peers,
            )
        finally:
            os.chdir(previous)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(list(work.iterdir()), [])
        parsed = tomllib.loads(stdout)
        aliases = [camera['name'] for camera in parsed['cameras']]
        self.assertEqual(len(aliases), len(set(aliases)))
        self.assertEqual(aliases, ['same-name', 'same-name-2'])

    def test_conflicting_mode_replies_stay_unknown_without_error(self):
        secrets = self.write_secrets()
        peer = self.ucon_peer(mode=1)
        peer.extra_access_replies = (access_body(0),)
        transport = mock_ucon_transport([login_ok(), devices_ok(self.infos(UID_A))])
        code, stdout, stderr = self.run_cli(
            ['--secrets-file', str(secrets), '--check-modes'],
            transport=transport, peers=[peer],
        )
        self.assertEqual(code, 0, stderr)
        row = next(line for line in stdout.splitlines() if UID_A in line)
        self.assertEqual(row.split()[-3:], ['unknown', 'unknown', 'unknown'])
        self.assertEqual(peer.closed, 1)

    def test_synthetic_capability_evidence_maps_only_at_the_output_boundary(self):
        from trailcam_smtp_bridge.device_inspection import InspectionOutcome
        from .test_media_evidence import make_original

        async def synthetic_run(identities, devices, evidence, *, provider, now_utc, clock, sleep):
            outcomes = []
            for index, identity in enumerate(identities, 1):
                device = {'device_uid': identity.uid}
                evidence.observe_original(
                    identity, device, make_original(),
                    source='synthetic_verified_original', observed_utc=int(now_utc()),
                )
                evidence.observe_explicit_exclusion(
                    identity, device, 'video',
                    source='synthetic_documented_capability', observed_utc=int(now_utc()),
                )
                outcomes.append(InspectionOutcome(index, 'inspected'))
            return tuple(outcomes)

        for provider, login, expected_recommendation in (
            ('ucon', login_ok(), '# Recommended media_mode: "photo"'),
            ('ubox', ubox_login_ok(), '# Recommended media_mode: "photo"'),
        ):
            with self.subTest(provider=provider):
                self.events.clear()
                self.sleeps.clear()
                secrets = self.write_secrets(provider)
                transport = mock_ucon_transport([login, devices_ok(self.infos(UID_A))])
                with patch('trailcam_smtp_bridge.device_inspection.run_inspection',
                           new=AsyncMock(side_effect=synthetic_run)):
                    code, stdout, stderr = self.run_cli(
                        ['--provider', provider, '--secrets-file', str(secrets),
                         '--check-modes', '--toml'],
                        transport=transport, provider=provider,
                    )
                self.assertEqual(code, 0, stderr)
                parsed = tomllib.loads(stdout)
                self.assertNotIn('media_mode', parsed['cameras'][0])
                self.assertIs(parsed['cameras'][0]['enabled'], False)
                self.assertIn('# Photo capability: yes; video capability: no; current mode: unknown.',
                              stdout)
                if expected_recommendation is None:
                    self.assertNotIn('Recommended media_mode', stdout)
                else:
                    self.assertIn(expected_recommendation, stdout)
                self.assertNotIn('synthetic_verified_original', stdout + stderr)
                self.assertNotIn('synthetic_documented_capability', stdout + stderr)

    def test_identical_raw_uid_across_providers_stays_isolated(self):
        shared = 'SYNTHETIC-SHARED-UID'
        for provider, login, mode, expected in (
            ('ucon', login_ok(), 1, 'photo'),
            ('ubox', ubox_login_ok(), 0, 'video'),
        ):
            with self.subTest(provider=provider):
                self.events.clear()
                self.sleeps.clear()
                secrets = self.write_secrets(provider)
                peer = self.ucon_peer(mode=mode) if provider == 'ucon' else self.ubox_peer(mode=mode)
                transport = mock_ucon_transport([login, devices_ok(self.infos(shared))])
                code, stdout, stderr = self.run_cli(
                    ['--provider', provider, '--secrets-file', str(secrets), '--check-modes'],
                    transport=transport, peers=[peer], provider=provider,
                )
                self.assertEqual(code, 0, stderr)
                row = next(line for line in stdout.splitlines() if shared in line)
                self.assertEqual(row.split()[-3:], ['unknown', 'unknown', expected])


if __name__ == '__main__':
    unittest.main()
