"""Regression tests for the review corrections to `devices --check-modes`.

Each test pins a reviewed defect and its correction with synthetic
counterparts and controlled clocks: the running wall clock for windows,
observations and the final snapshot (1), session-final mode adoption with
identity-break protection (2), the enforced absolute monotonic deadline (3)
and real operator abort with interruptible pauses (4).
"""
import asyncio
import io
import os
import tempfile
import unittest
from ipaddress import IPv4Address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from trailcam_smtp_bridge import device_inspection as inspection
from trailcam_smtp_bridge import devices as devices_mod
from trailcam_smtp_bridge.camera import CameraError, Reason, Stage
from trailcam_smtp_bridge.camera import _p4p as wire
from trailcam_smtp_bridge.camera import dl04_relay, p4p_relay, ubox_relay
from trailcam_smtp_bridge.media_evidence import UNKNOWN, MediaEvidence

from .test_device_inspection import (
    NOW,
    WINDOW,
    fake_relay_credentials,
    make_device,
    make_identity,
)
from .test_dl04_relay import ADDRESS, CONV, Clock, access_body
from .test_dl04_sd import ListRelay
from .test_ubox_relay import FIRST, SECOND, ClipRelay

T0 = NOW


class WallClock:
    def __init__(self, now):
        self.now = float(now)

    def __call__(self):
        return self.now


class _Yield:
    """Awaitable that suspends once so a pending task cancel is delivered."""

    def __await__(self):
        yield
        return None


class AdvancingSleep:
    """Sleep double: advances clocks synchronously and returns an awaitable.

    The synchronous advance lets the same double drive the previous synchronous
    runner (demonstrating the defect) and the corrected awaiting runner.
    """

    def __init__(self, *clocks, extra=0.0, log=None):
        self.clocks = clocks
        self.extra = extra
        self.log = log

    def __call__(self, seconds):
        for clock in self.clocks:
            clock.now += seconds + self.extra
        if self.log is not None:
            self.log.append(seconds)
        return _Yield()


class RunningClockTests(unittest.TestCase):
    """Issue 1: windows, observations and the output snapshot need a running clock."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.wall = WallClock(T0)
        self.mono = Clock()
        self.windows = []
        self.observed = []

    def write_secrets(self):
        path = self.root / 'ucon.env'
        path.write_text(
            'UCON_ACCOUNT=synthetic@example.invalid\nUCON_PASSWORD=SyntheticPass1!\n',
            encoding='utf-8',
        )
        path.chmod(0o600)
        return path

    def make_session(self, advance_wall=None):
        wall, mono = self.wall, self.mono
        windows, observed = self.windows, self.observed

        async def session(identity, device, evidence, *, now_utc, begin, end, **kwargs):
            windows.append((begin, end))
            started = now_utc()
            observed.append((identity.uid, int(started)))
            session_id = evidence.begin_session(identity)
            evidence.observe_mode(identity, device, 'photo', source='synthetic_mode',
                                  observed_utc=int(started), session=session_id)
            wall.now += 30.0
            mono.now += 30.0
            if advance_wall is not None:
                wall.now = advance_wall(started)
            return inspection._SessionResult(inventory_records=0)

        return session

    def fake_sleep(self):
        return AdvancingSleep(self.wall, self.mono)

    def run_cli(self, argv, infos, session):
        secrets = self.write_secrets()
        args = devices_mod.build_parser().parse_args([*argv, '--secrets-file', str(secrets)])
        out, err = io.StringIO(), io.StringIO()
        module_time = SimpleNamespace(time=self.wall, monotonic=self.mono)
        with patch('trailcam_smtp_bridge.devices.time', module_time), \
             patch('trailcam_smtp_bridge.device_inspection.inspect_ucon_camera', new=session), \
             patch('trailcam_smtp_bridge.camera_selection.relay_credentials',
                   side_effect=fake_relay_credentials), \
             patch.dict(os.environ, {}, clear=True):
            code = asyncio.run(devices_mod.run(
                args, out=out, err=err, discover=AsyncMock(return_value=infos),
                interactive=False, sleep=self.fake_sleep(),
            ))
        return code, out.getvalue(), err.getvalue()

    def reset(self):
        self.wall.now = float(T0)
        self.mono.now = 10.0
        self.windows.clear()
        self.observed.clear()

    def test_seventeen_cameras_use_a_running_clock_for_windows_and_freshness(self):
        infos = [{'device_uid': f'SYN-CAM-{i:02d}', 'device_name': f'Cam {i}'}
                 for i in range(1, 18)]
        for extra in ([], ['--toml']):
            with self.subTest(extra=extra):
                self.reset()
                code, stdout, stderr = self.run_cli(
                    ['--check-modes', *extra], infos, self.make_session())
                self.assertEqual(code, 0, stderr)
                self.assertEqual(len(self.windows), 17)
                begins = [window[0] for window in self.windows]
                self.assertEqual(len(set(begins)), 17)
                self.assertEqual(begins[-1] - begins[0], 16 * 60)
                first_uid, last_uid = infos[0]['device_uid'], infos[-1]['device_uid']
                if extra:
                    blocks = stdout.split('[[cameras]]')[1:]
                    by_uid = {b.split('uid = "', 1)[1].split('"', 1)[0]: b for b in blocks}
                    self.assertIn('current mode: unknown.', by_uid[first_uid])
                    self.assertIn('current mode: photo.', by_uid[last_uid])
                else:
                    first_row = next(l for l in stdout.splitlines() if first_uid in l)
                    last_row = next(l for l in stdout.splitlines() if last_uid in l)
                    self.assertEqual(first_row.split()[-1], 'unknown')
                    self.assertEqual(last_row.split()[-1], 'photo')

    def test_freshness_boundary_exactly_900_901_and_backward_jump(self):
        infos = [{'device_uid': 'SYN-CAM-01', 'device_name': 'Cam 1'}]
        for delta, expected in ((900, 'photo'), (901, 'unknown'), (-10, 'unknown')):
            with self.subTest(delta=delta):
                self.reset()

                def advance(started, delta=delta):
                    return started + delta

                code, stdout, stderr = self.run_cli(
                    ['--check-modes'], infos, self.make_session(advance_wall=advance))
                self.assertEqual(code, 0, stderr)
                row = next(l for l in stdout.splitlines() if 'SYN-CAM-01' in l)
                self.assertEqual(row.split()[-1], expected)


class SessionFinalModeTests(unittest.IsolatedAsyncioTestCase):
    """Issue 2: adopt the session-final consistent mode; never after identity break."""

    def setUp(self):
        self.clock = Clock()
        self.peers = []
        self.enterContext(patch('trailcam_smtp_bridge.camera_selection.relay_credentials',
                                side_effect=fake_relay_credentials))
        self.enterContext(patch.object(IPv4Address, 'is_global', True))

    def ubox_contexts(self, peer):
        self.peers.append(peer)
        return (
            patch.object(ubox_relay, 'monotonic', self.clock),
            patch.object(ubox_relay.secrets, 'token_bytes', return_value=CONV),
            patch.object(ubox_relay, 'socket', side_effect=lambda *_: self.peers.pop(0)),
            patch.object(p4p_relay, 'discover_relay_endpoints',
                         new=AsyncMock(return_value=(FIRST, SECOND))),
        )

    def ucon_contexts(self, peer):
        self.peers.append(peer)
        return (
            patch.object(dl04_relay, 'monotonic', self.clock),
            patch.object(dl04_relay.secrets, 'token_bytes', return_value=CONV),
            patch.object(dl04_relay, 'socket', side_effect=lambda *_: self.peers.pop(0)),
            patch('trailcam_smtp_bridge.camera.dl04_discovery.discover_relays',
                  new=AsyncMock(return_value=((ADDRESS, 20001),))),
        )

    async def test_ubox_late_conflict_during_list_adopts_final_unknown(self):
        peer = ClipRelay(self.clock)
        peer.access_reply = access_body(0)
        original_respond = peer.respond
        injected = []

        def respond(messages):
            if (messages is peer.after and peer.controls and not injected
                    and int.from_bytes(peer.controls[-1][12:16], 'little') == 256):
                injected.append(True)
                peer.queue.append(wire.encode(wire.ACCESS_REPLY, access_body(1)))
            return original_respond(messages)

        peer.respond = respond
        for context in self.ubox_contexts(peer):
            self.enterContext(context)
        identity = make_identity('ubox', 'SYN-UBOX-LATE')
        evidence = MediaEvidence()
        result = await inspection.inspect_ubox_camera(
            identity, make_device(identity.uid), evidence,
            now_utc=lambda: T0, begin=WINDOW[0], end=WINDOW[1],
        )
        self.assertTrue(injected)
        self.assertIsNone(result.error)
        self.assertEqual(result.inventory_records, 4)
        self.assertEqual(peer.closed, 1)
        codes = [int.from_bytes(c[12:16], 'little') for c in peer.controls]
        self.assertEqual(codes, [960, 0, 256, 960])
        self.assertEqual(evidence.snapshot(identity, T0).capture_mode, UNKNOWN)

    async def test_ubox_list_identity_break_adopts_no_observation(self):
        peer = ClipRelay(self.clock)
        peer.access_reply = access_body(0)
        for context in self.ubox_contexts(peer):
            self.enterContext(context)

        def raising_pages(reader, begin, end):
            raise CameraError(Stage.LIST, Reason.IDENTITY)

        identity = make_identity('ubox', 'SYN-UBOX-ID')
        evidence = MediaEvidence()
        with patch.object(ubox_relay.UBoxReader, 'pages', raising_pages):
            result = await inspection.inspect_ubox_camera(
                identity, make_device(identity.uid), evidence,
                now_utc=lambda: T0, begin=WINDOW[0], end=WINDOW[1],
            )
        self.assertEqual(result.error, 'camera_list_identity_mismatch')
        self.assertEqual(peer.closed, 1)
        self.assertEqual(evidence.snapshot(identity, T0).capture_mode, UNKNOWN)

    async def test_ucon_list_identity_break_adopts_no_observation(self):
        peer = ListRelay(self.clock)
        peer.access_reply = access_body(1)
        for context in self.ucon_contexts(peer):
            self.enterContext(context)

        def raising_pages(reader, begin, end):
            raise CameraError(Stage.LIST, Reason.IDENTITY)

        identity = make_identity('ucon', 'SYN-UCON-ID')
        evidence = MediaEvidence()
        with patch.object(dl04_relay.DL04Reader, 'pages', raising_pages):
            result = await inspection.inspect_ucon_camera(
                identity, make_device(identity.uid), evidence,
                now_utc=lambda: T0, begin=WINDOW[0], end=WINDOW[1],
            )
        self.assertEqual(result.error, 'camera_list_identity_mismatch')
        self.assertTrue(result.local_closed)
        self.assertEqual(peer.closed, 1)
        self.assertEqual(evidence.snapshot(identity, T0).capture_mode, UNKNOWN)


class DeadlineTests(unittest.IsolatedAsyncioTestCase):
    """Issue 3: an absolute monotonic deadline bounds every session start."""

    def setUp(self):
        self.clock = Clock()
        self.calls = []
        self.sleeps = []

    def make_session(self, seconds=29.0):
        clock, calls = self.clock, self.calls

        async def session(identity, device, evidence, *, now_utc, begin, end, **kwargs):
            calls.append((identity.uid, clock.now))
            clock.now += seconds
            return inspection._SessionResult(inventory_records=0)

        return session

    def make_sleep(self, extra=0.0):
        return AdvancingSleep(self.clock, extra=extra, log=self.sleeps)

    def identities(self, *uids):
        return [make_identity('ucon', uid) for uid in uids]

    async def run_runner(self, identities, **kwargs):
        options = dict(provider='ucon', now_utc=lambda: T0, clock=self.clock,
                       sleep=self.make_sleep(), ucon_session=self.make_session(),
                       total_budget_s=1000)
        options.update(kwargs)
        devices = [make_device(identity.uid) for identity in identities]
        return await inspection.run_inspection(
            identities, devices, MediaEvidence(), **options)

    async def test_repro_budget_60_never_starts_a_session_that_could_overrun(self):
        outcomes = await self.run_runner(self.identities('SYN-A', 'SYN-B'), total_budget_s=60)
        self.assertEqual(self.calls, [])
        self.assertEqual(len(outcomes), 2)
        for outcome in outcomes:
            self.assertEqual(outcome.status, 'deferred')
            self.assertEqual(outcome.error, 'camera_budget_exhausted')

    async def test_tight_remaining_budget_preserves_first_result_and_defers_second(self):
        outcomes = await self.run_runner(self.identities('SYN-A', 'SYN-B'), total_budget_s=150)
        self.assertEqual([call[0] for call in self.calls], ['SYN-A'])
        self.assertEqual(self.sleeps, [])
        self.assertEqual(outcomes[0].status, 'inspected')
        self.assertEqual(outcomes[1].status, 'deferred')
        self.assertEqual(outcomes[1].error, 'camera_budget_exhausted')
        self.assertLessEqual(self.clock.now, 10.0 + 150)

    async def test_empty_budget_defers_everything_before_first_access(self):
        outcomes = await self.run_runner(self.identities('SYN-A'), total_budget_s=0)
        self.assertEqual(self.calls, [])
        self.assertEqual(outcomes[0].status, 'deferred')
        self.assertEqual(outcomes[0].error, 'camera_budget_exhausted')

    async def test_oversleeping_is_rechecked_after_the_pause(self):
        outcomes = await self.run_runner(
            self.identities('SYN-A', 'SYN-B'), total_budget_s=200,
            sleep=self.make_sleep(extra=50.0),
        )
        self.assertEqual([call[0] for call in self.calls], ['SYN-A'])
        self.assertEqual(len(self.sleeps), 1)
        self.assertEqual(outcomes[1].status, 'deferred')
        self.assertEqual(outcomes[1].error, 'camera_budget_exhausted')

    async def test_slow_directory_search_defers_before_the_wake(self):
        peer = ListRelay(self.clock)
        peer.access_reply = access_body(1)
        peers = [peer]

        async def slow_discovery(uid, directory):
            self.clock.now += 100.0
            return ((ADDRESS, 20001),)

        identities = self.identities('SYN-A')
        devices = [make_device('SYN-A')]
        with patch('trailcam_smtp_bridge.camera_selection.relay_credentials',
                   side_effect=fake_relay_credentials), \
             patch.object(IPv4Address, 'is_global', True), \
             patch.object(dl04_relay, 'monotonic', self.clock), \
             patch.object(dl04_relay.secrets, 'token_bytes', return_value=CONV), \
             patch.object(dl04_relay, 'socket', side_effect=lambda *_: peers.pop(0)) as socket, \
             patch('trailcam_smtp_bridge.camera.dl04_discovery.discover_relays',
                   new=AsyncMock(side_effect=slow_discovery)):
            outcomes = await inspection.run_inspection(
                identities, devices, MediaEvidence(), provider='ucon',
                now_utc=lambda: T0, clock=self.clock, sleep=self.make_sleep(),
                total_budget_s=200,
            )
        socket.assert_not_called()
        self.assertEqual(peers, [peer])
        self.assertEqual(peer.closed, 0)
        self.assertEqual(outcomes[0].status, 'deferred')
        self.assertEqual(outcomes[0].error, 'camera_budget_exhausted')

    async def test_last_camera_bound_is_inclusive_and_enforced(self):
        allowed = await self.run_runner(self.identities('SYN-A'), total_budget_s=120)
        self.assertEqual([call[0] for call in self.calls], ['SYN-A'])
        self.assertEqual(allowed[0].status, 'inspected')
        self.clock.now = 10.0
        self.calls.clear()
        self.sleeps.clear()
        refused = await self.run_runner(self.identities('SYN-A'), total_budget_s=119)
        self.assertEqual(self.calls, [])
        self.assertEqual(refused[0].status, 'deferred')
        self.assertEqual(refused[0].error, 'camera_budget_exhausted')

    async def test_sufficient_budget_runs_all_cameras(self):
        outcomes = await self.run_runner(self.identities('SYN-A', 'SYN-B', 'SYN-C'))
        self.assertEqual([call[0] for call in self.calls], ['SYN-A', 'SYN-B', 'SYN-C'])
        self.assertTrue(all(o.status == 'inspected' for o in outcomes))


class AbortTests(unittest.IsolatedAsyncioTestCase):
    """Issue 4: interruptible pauses and phase-boundary abort checks."""

    def setUp(self):
        self.clock = Clock()
        self.calls = []

    def make_session(self):
        clock, calls = self.clock, self.calls

        async def session(identity, device, evidence, *, now_utc, begin, end, **kwargs):
            calls.append(identity.uid)
            clock.now += 1.0
            return inspection._SessionResult(inventory_records=0)

        return session

    def identities(self):
        return [make_identity('ucon', 'SYN-A'), make_identity('ucon', 'SYN-B')]

    async def run_runner(self, **kwargs):
        options = dict(provider='ucon', now_utc=lambda: T0, clock=self.clock,
                       ucon_session=self.make_session(), total_budget_s=1000)
        options.update(kwargs)
        devices = [make_device(identity.uid) for identity in self.identities()]
        return await inspection.run_inspection(
            self.identities(), devices, MediaEvidence(), **options)

    async def test_cancel_during_pause_prevents_the_next_session(self):
        class CancellingSleep:
            def __call__(self, seconds):
                asyncio.current_task().cancel()
                return _Yield()

        with self.assertRaises(asyncio.CancelledError):
            await self.run_runner(sleep=CancellingSleep())
        self.assertEqual(self.calls, ['SYN-A'])

    async def test_abort_request_at_loop_top_prevents_any_session(self):
        with self.assertRaises(KeyboardInterrupt):
            await self.run_runner(sleep=self._never_sleep, abort_requested=lambda: True)
        self.assertEqual(self.calls, [])

    async def _never_sleep(self, seconds):
        raise AssertionError('no pause may happen before the abort check')

    async def test_abort_pending_after_last_adapter_call_raises_before_return(self):
        state = {'aborted': False}
        calls = []

        async def session(identity, device, evidence, *, now_utc, begin, end, **kwargs):
            calls.append(identity.uid)
            state['aborted'] = True
            return inspection._SessionResult(inventory_records=0)

        with self.assertRaises(KeyboardInterrupt):
            await inspection.run_inspection(
                [make_identity('ucon', 'SYN-A')], [make_device('SYN-A')], MediaEvidence(),
                provider='ucon', now_utc=lambda: T0, clock=self.clock,
                ucon_session=session, total_budget_s=1000,
                abort_requested=lambda: state['aborted'])
        self.assertEqual(calls, ['SYN-A'])

    async def test_abort_check_precedes_the_deferred_branch(self):
        abort_calls = []

        def abort_requested():
            abort_calls.append(1)
            return len(abort_calls) >= 4

        identities = [make_identity('ucon', uid) for uid in ('SYN-A', 'SYN-B', 'SYN-C')]
        with self.assertRaises(KeyboardInterrupt):
            await inspection.run_inspection(
                identities, [make_device(identity.uid) for identity in identities],
                MediaEvidence(), provider='ucon', now_utc=lambda: T0, clock=self.clock,
                ucon_session=self.make_session(), total_budget_s=130,
                sleep=self._never_sleep, abort_requested=abort_requested)
        self.assertEqual(self.calls, ['SYN-A'])

    async def test_abort_on_early_error_path_raises_before_return(self):
        abort_calls = []

        def abort_requested():
            abort_calls.append(1)
            return len(abort_calls) >= 2

        with self.assertRaises(KeyboardInterrupt):
            await inspection.run_inspection(
                [make_identity('ucon', 'SYN-A')], [], MediaEvidence(),
                provider='ucon', now_utc=lambda: T0, clock=self.clock,
                ucon_session=self.make_session(), total_budget_s=1000,
                abort_requested=abort_requested)
        self.assertEqual(self.calls, [])


class RunCancellationMappingTests(unittest.TestCase):
    """Issue 4: devices.run maps task cancellation to exit 130 without output."""

    def test_run_maps_cancellation_to_exit_130_without_regular_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / 'ucon.env'
            secrets.write_text(
                'UCON_ACCOUNT=synthetic@example.invalid\nUCON_PASSWORD=SyntheticPass1!\n',
                encoding='utf-8')
            secrets.chmod(0o600)
            args = devices_mod.build_parser().parse_args(
                ['--secrets-file', str(secrets), '--check-modes', '--toml'])
            out, err = io.StringIO(), io.StringIO()
            with patch('trailcam_smtp_bridge.device_inspection.run_inspection',
                       new=AsyncMock(side_effect=asyncio.CancelledError())), \
                 patch.dict(os.environ, {}, clear=True):
                code = asyncio.run(devices_mod.run(
                    args, out=out, err=err,
                    discover=AsyncMock(return_value=[make_device('SYN-A')]),
                    interactive=False,
                ))
        self.assertEqual(code, 130)
        self.assertEqual(out.getvalue(), '')
        self.assertIn('interrupted during camera inspection', err.getvalue())

    def test_run_checks_pending_abort_immediately_before_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets = Path(tmp) / 'ucon.env'
            secrets.write_text(
                'UCON_ACCOUNT=synthetic@example.invalid\nUCON_PASSWORD=SyntheticPass1!\n',
                encoding='utf-8')
            secrets.chmod(0o600)
            args = devices_mod.build_parser().parse_args(
                ['--secrets-file', str(secrets), '--check-modes', '--toml'])
            out, err = io.StringIO(), io.StringIO()
            with patch('trailcam_smtp_bridge.device_inspection.run_inspection',
                       new=AsyncMock(return_value=(
                           inspection.InspectionOutcome(1, 'inspected'),))), \
                 patch('trailcam_smtp_bridge.device_inspection.default_abort_requested',
                       return_value=True), \
                 patch.dict(os.environ, {}, clear=True):
                code = asyncio.run(devices_mod.run(
                    args, out=out, err=err,
                    discover=AsyncMock(return_value=[make_device('SYN-A')]),
                    interactive=False,
                ))
        self.assertEqual(code, 130)
        self.assertEqual(out.getvalue(), '')
        self.assertIn('interrupted during camera inspection', err.getvalue())


if __name__ == '__main__':
    unittest.main()
