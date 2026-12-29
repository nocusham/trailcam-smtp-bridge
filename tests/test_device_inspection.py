"""Optional `devices --check-modes` inspection: identity, bounds, runner and real readers."""
import struct
import unittest
from ipaddress import IPv4Address
from unittest.mock import AsyncMock, patch

from trailcam_smtp_bridge import device_inspection as inspection
from trailcam_smtp_bridge import devices as devices_mod
from trailcam_smtp_bridge import media_paths, ubox_download
from trailcam_smtp_bridge.camera import CameraError, Reason, Stage
from trailcam_smtp_bridge.camera_selection import SelectionError
from trailcam_smtp_bridge.camera import dl04_relay, dl04_sd, p4p_relay, ubox_relay
from trailcam_smtp_bridge.media_evidence import (
    CONFIRMED,
    EXCLUDED,
    UNKNOWN,
    MediaEvidence,
)
from trailcam_smtp_bridge.device_inspection import CameraIdentity, InspectionOutcome

from .test_dl04_relay import ADDRESS, CONV, Clock, access_body
from .test_dl04_sd import ListRelay, T, page
from .test_ubox_relay import FIRST, SECOND, ClipRelay

PASSWORD = 'synthetic-relay'
NOW = T + 100


class _Yield:
    """Awaitable that suspends once; returned by synchronous sleep doubles."""

    def __await__(self):
        yield
        return None
WINDOW = (NOW - inspection.SD_WINDOW_S, NOW + inspection.SD_END_GRACE_S)


def make_identity(provider, uid):
    return CameraIdentity.create(provider, uid)


def make_device(uid):
    return {'device_uid': uid, 'device_name': 'Synthetic'}


def fake_relay_credentials(device):
    """Synthetic double at the existing credential-reading boundary."""
    return device['device_uid'], PASSWORD, ''


def patch_credentials(test_case, side_effect=None):
    return test_case.enterContext(patch(
        'trailcam_smtp_bridge.camera_selection.relay_credentials',
        side_effect=side_effect or fake_relay_credentials,
    ))


class IdentityTests(unittest.TestCase):
    def test_canonical_identity_validation(self):
        identity = make_identity('ucon', 'SYNTHETIC-UID-1')
        self.assertEqual(identity.queue_key, 'ucon:SYNTHETIC-UID-1')
        self.assertEqual(identity.provider, 'ucon')
        self.assertEqual(make_identity('ubox', 'SYNTHETIC-UID-1').queue_key, 'ubox:SYNTHETIC-UID-1')
        for provider, uid in (('other', 'SYNTHETIC-UID-1'), ('ucon', ''), ('ucon', ' UID '),
                              ('ucon', 'UID\nINJECT'), ('ucon', None), (None, 'SYNTHETIC-UID-1')):
            with self.subTest(provider=provider, uid=uid), self.assertRaises(ValueError):
                make_identity(provider, uid)

    def test_outcome_allowlists_status_and_labels(self):
        outcome = InspectionOutcome(1, 'inspected')
        self.assertIsNone(outcome.error)
        for args in ((0, 'inspected'), (1, 'unknown-status'), (1, 'failed', 'not-a-label')):
            with self.subTest(args=args), self.assertRaises(ValueError):
                InspectionOutcome(*args)

    def test_error_labels_are_fixed_and_sanitized(self):
        self.assertEqual(inspection._error_label(CameraError(Stage.OPEN, Reason.TIMEOUT)),
                         'camera_open_timeout')
        self.assertEqual(inspection._error_label(CameraError(Stage.LIST, Reason.INCOMPLETE)),
                         'camera_list_incomplete')
        self.assertEqual(inspection._error_label(CameraError(Stage.DOWNLOAD, Reason.CHECKSUM)),
                         'camera_unexpected')
        self.assertEqual(inspection._error_label(OSError('private transport detail')),
                         'camera_unexpected')
        self.assertNotIn('private', inspection._error_label(OSError('private transport detail')))

    def test_sd_window_is_narrow_and_clamped(self):
        self.assertEqual(inspection._sd_window(NOW), WINDOW)
        self.assertEqual(inspection._sd_window(10), (0, 70))
        begin, end = inspection._sd_window(inspection.MAX_UINT32)
        self.assertEqual(end, inspection.MAX_UINT32)
        self.assertLess(begin, end)

    def test_session_gap_mirrors_the_ubox_worker_minimum(self):
        self.assertEqual(inspection.SESSION_GAP_S, ubox_download.MIN_SESSION_GAP_S)


class OutputBoundaryTests(unittest.TestCase):
    def test_capability_labels_map_only_at_the_output_boundary(self):
        self.assertEqual(devices_mod.capability_label(CONFIRMED), 'yes')
        self.assertEqual(devices_mod.capability_label(EXCLUDED), 'no')
        self.assertEqual(devices_mod.capability_label(UNKNOWN), 'unknown')
        self.assertEqual(devices_mod.capability_label('confirmed-ish'), 'unknown')

    def record(self, photo, video, mode=UNKNOWN):
        return devices_mod.DeviceRecord(
            uid='SYNTHETIC-UID-1', raw_name='Cam', display_name='Cam',
            photo_capability=photo, video_capability=video, capture_mode=mode,
        )

    def test_recommendation_requires_unambiguous_evidence_and_a_path(self):
        cases = (
            (CONFIRMED, EXCLUDED, 'ucon', 'photo'),
            (CONFIRMED, EXCLUDED, 'ubox', 'photo'),
            (EXCLUDED, CONFIRMED, 'ubox', 'video_jpeg'),
            (EXCLUDED, CONFIRMED, 'ucon', 'video_jpeg'),
            (CONFIRMED, CONFIRMED, 'ucon', None),
            (CONFIRMED, UNKNOWN, 'ucon', None),
            (UNKNOWN, UNKNOWN, 'ucon', None),
        )
        for photo, video, provider, expected in cases:
            with self.subTest(photo=photo, video=video, provider=provider):
                record = self.record(photo, video, mode='video')
                self.assertEqual(devices_mod._recommend_media_mode(record, provider), expected)
        record = self.record(EXCLUDED, CONFIRMED, mode='video')
        with patch.dict(media_paths._PATH_DETAILS):
            del media_paths._PATH_DETAILS['ucon', 'video_jpeg']
            self.assertIsNone(devices_mod._recommend_media_mode(record, 'ucon'))

    def test_mode_alone_never_recommends_and_toml_stays_commented(self):
        import tomllib

        record = self.record(UNKNOWN, UNKNOWN, mode='video')
        rendered = devices_mod.format_toml([record], provider='ubox')
        self.assertNotIn('Recommended media_mode', rendered)
        self.assertEqual(rendered.count('# media_mode = "photo"'), 1)
        self.assertEqual(rendered.count('# media_mode = "video_jpeg"'), 1)
        self.assertNotIn('media_mode', tomllib.loads(rendered)['cameras'][0])

    def test_unambiguous_evidence_with_path_adds_one_commented_recommendation(self):
        import tomllib

        record = self.record(CONFIRMED, EXCLUDED, mode='photo')
        rendered = devices_mod.format_toml([record], provider='ucon')
        self.assertIn('# Recommended media_mode: "photo"', rendered)
        self.assertIn('# media_mode = "video_jpeg"', rendered)
        row, = tomllib.loads(rendered)['cameras']
        self.assertNotIn('media_mode', row)
        self.assertIs(row['enabled'], False)


class RunnerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.sleeps = []

        def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.clock.now += seconds
            return _Yield()

        self.sleep = fake_sleep
        self.calls = []

        async def fake_session(identity, device, evidence, *, now_utc, begin, end, **kwargs):
            self.calls.append((identity.uid, begin, end, device['device_uid']))
            return inspection._SessionResult(inventory_records=1)

        self.session = fake_session
        self.identities = [make_identity('ucon', uid) for uid in ('SYN-A', 'SYN-B', 'SYN-C')]
        self.devices = [make_device(identity.uid) for identity in self.identities]

    async def run_runner(self, **kwargs):
        options = dict(provider='ucon', now_utc=lambda: NOW, clock=self.clock, sleep=self.sleep,
                       ucon_session=self.session)
        options.update(kwargs)
        return await inspection.run_inspection(
            self.identities, self.devices, MediaEvidence(), **options,
        )

    async def test_serial_order_one_session_each_and_gap(self):
        outcomes = await self.run_runner()
        self.assertEqual([call[0] for call in self.calls], ['SYN-A', 'SYN-B', 'SYN-C'])
        self.assertTrue(all(call[1:3] == WINDOW for call in self.calls))
        self.assertEqual(len(self.sleeps), 2)
        self.assertTrue(all(abs(gap - inspection.SESSION_GAP_S) < 1e-9 for gap in self.sleeps))
        self.assertEqual([o.status for o in outcomes], ['inspected'] * 3)
        self.assertEqual([o.inventory_records for o in outcomes], [1, 1, 1])

    async def test_reversed_list_order_binds_results_by_uid_not_position(self):
        self.devices.reverse()
        outcomes = await self.run_runner()
        self.assertEqual([call[0] for call in self.calls], ['SYN-A', 'SYN-B', 'SYN-C'])
        self.assertEqual([call[3] for call in self.calls], ['SYN-A', 'SYN-B', 'SYN-C'])
        self.assertEqual([o.index for o in outcomes], [1, 2, 3])

    async def test_budget_defers_remaining_cameras_without_sleeping(self):
        outcomes = await self.run_runner(total_budget_s=130)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(outcomes[0].status, 'inspected')
        for outcome in outcomes[1:]:
            self.assertEqual(outcome.status, 'deferred')
            self.assertEqual(outcome.error, 'camera_budget_exhausted')

    async def test_uncertain_local_close_stops_further_sessions(self):
        async def failing(identity, device, evidence, *, now_utc, begin, end, **kwargs):
            self.calls.append(identity.uid)
            return inspection._SessionResult(error='camera_open_timeout', local_closed=False)

        outcomes = await self.run_runner(ucon_session=failing)
        self.assertEqual(self.calls, ['SYN-A'])
        self.assertEqual(outcomes[0].status, 'failed')
        for outcome in outcomes[1:]:
            self.assertEqual(outcome.status, 'deferred')
            self.assertEqual(outcome.error, 'camera_close_uncertain')

    async def test_safe_close_with_device_fault_continues(self):
        async def flaky(identity, device, evidence, *, now_utc, begin, end, **kwargs):
            self.calls.append(identity.uid)
            if identity.uid == 'SYN-A':
                return inspection._SessionResult(error='camera_open_timeout', local_closed=True)
            return inspection._SessionResult(inventory_records=0)

        outcomes = await self.run_runner(ucon_session=flaky)
        self.assertEqual(self.calls, ['SYN-A', 'SYN-B', 'SYN-C'])
        self.assertEqual([o.status for o in outcomes], ['failed', 'inspected', 'inspected'])
        self.assertEqual(outcomes[0].error, 'camera_open_timeout')

    async def test_ambiguous_or_missing_uid_fails_without_a_session(self):
        self.devices.append(make_device('SYN-A'))
        outcomes = await self.run_runner()
        self.assertEqual(self.calls, [('SYN-B', *WINDOW, 'SYN-B'), ('SYN-C', *WINDOW, 'SYN-C')])
        self.assertEqual(outcomes[0].status, 'failed')
        self.assertEqual(outcomes[0].error, 'camera_identity')
        self.assertEqual(self.sleeps, [inspection.SESSION_GAP_S])

    async def test_invalid_inputs_fail_closed(self):
        for identities, devices, evidence in (
            (self.identities, 'not-a-list', MediaEvidence()),
            (self.identities, self.devices, object()),
            ([object()], self.devices, MediaEvidence()),
            ([make_identity('ubox', 'SYN-A')], self.devices, MediaEvidence()),
        ):
            with self.subTest(identities=identities, devices=devices):
                with self.assertRaises(ValueError):
                    await inspection.run_inspection(
                        identities, devices, evidence, provider='ucon', now_utc=lambda: NOW,
                    )


class UconSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.peers = []
        patch_credentials(self)
        self.enterContext(patch.object(dl04_relay, 'monotonic', self.clock))
        self.enterContext(patch.object(dl04_relay.secrets, 'token_bytes', return_value=CONV))
        self.enterContext(patch.object(IPv4Address, 'is_global', True))
        self.enterContext(patch.object(
            dl04_relay, 'socket', side_effect=lambda *_: self.peers.pop(0)))
        self.discover = self.enterContext(patch(
            'trailcam_smtp_bridge.camera.dl04_discovery.discover_relays',
            new=AsyncMock(return_value=((ADDRESS, 20001),)),
        ))
        self.enterContext(patch.object(
            dl04_relay.DL04Reader, 'original',
            side_effect=AssertionError('no media may be requested'),
        ))

    def peer(self, mode=1, pages=None):
        peer = ListRelay(self.clock)
        peer.access_reply = access_body(mode)
        if pages is not None:
            peer.pages = pages
        self.peers.append(peer)
        return peer

    async def inspect(self, uid='SYN-UCON-1', device=None, identity=None):
        identity = identity or make_identity('ucon', uid)
        evidence = MediaEvidence()
        result = await inspection.inspect_ucon_camera(
            identity, device or make_device(uid), evidence,
            now_utc=lambda: NOW, begin=WINDOW[0], end=WINDOW[1],
        )
        return result, evidence, identity

    async def test_real_listing_session_reads_mode_and_bounded_window_only(self):
        peer = self.peer(mode=1)
        result, evidence, identity = await self.inspect()
        self.assertIsNone(result.error)
        self.assertTrue(result.close_unconfirmed)
        self.assertTrue(result.local_closed)
        self.assertEqual(result.inventory_records, 2)
        snapshot = evidence.snapshot(identity, NOW)
        self.assertEqual(snapshot.capture_mode, 'photo')
        self.assertEqual(snapshot.photo, UNKNOWN)
        self.assertEqual(snapshot.video, UNKNOWN)
        self.assertEqual(peer.controls, [
            dl04_sd.SETTINGS, dl04_sd.COMPANION, dl04_sd.STOP_LIVE,
            dl04_sd.list_request(*WINDOW), dl04_sd.SETTINGS,
        ])
        self.assertEqual(peer.closed, 1)
        self.discover.assert_awaited_once()

    async def test_video_mode_and_empty_inventory_are_not_errors(self):
        self.peer(mode=0, pages=[page(0)])
        result, evidence, identity = await self.inspect()
        self.assertIsNone(result.error)
        self.assertEqual(result.inventory_records, 0)
        self.assertEqual(evidence.snapshot(identity, NOW).capture_mode, 'video')

    async def test_unknown_mode_byte_is_not_a_technical_error(self):
        self.peer(mode=2)
        result, evidence, identity = await self.inspect()
        self.assertIsNone(result.error)
        self.assertEqual(evidence.snapshot(identity, NOW).capture_mode, UNKNOWN)

    async def test_list_failure_keeps_the_independent_mode_observation(self):
        self.peer(mode=1, pages=[page(2, (T, 65535, 4, 1))])
        result, evidence, identity = await self.inspect()
        self.assertEqual(result.error, 'camera_list_incomplete')
        self.assertTrue(result.local_closed)
        self.assertEqual(evidence.snapshot(identity, NOW).capture_mode, 'photo')

    async def test_identity_break_adopts_no_observation_and_continues(self):
        peer = self.peer(mode=1)
        real_open = dl04_relay.DL04Reader.open

        def wrong_open(reader):
            real_open(reader)
            return 'someone-else'

        with patch.object(dl04_relay.DL04Reader, 'open', wrong_open):
            result, evidence, identity = await self.inspect()
        self.assertEqual(result.error, 'camera_open_identity_mismatch')
        self.assertTrue(result.local_closed)
        self.assertEqual(evidence.snapshot(identity, NOW).capture_mode, UNKNOWN)
        self.assertEqual(peer.closed, 1)

    async def test_missing_relay_credentials_fail_without_network(self):
        with patch('trailcam_smtp_bridge.camera_selection.relay_credentials',
                   side_effect=SelectionError('synthetic missing credentials')):
            result, evidence, identity = await self.inspect(device=make_device('SYN-UCON-1'))
        self.assertEqual(result.error, 'camera_credentials')
        self.assertFalse(result.attempted)
        self.discover.assert_not_awaited()
        self.assertEqual(self.peers, [])

    async def test_uid_mismatch_fails_without_network(self):
        result, _, _ = await self.inspect(device=make_device('SYN-OTHER'))
        self.assertEqual(result.error, 'camera_identity')
        self.assertFalse(result.attempted)
        self.discover.assert_not_awaited()

    async def test_offline_camera_times_out_and_closes_locally(self):
        peer = self.peer()
        peer.respond_wake = False
        result, evidence, identity = await self.inspect()
        self.assertEqual(result.error, 'camera_open_timeout')
        self.assertTrue(result.local_closed)
        self.assertEqual(peer.closed, 1)
        self.assertEqual(evidence.snapshot(identity, NOW).capture_mode, UNKNOWN)

    async def test_no_relay_available_is_sanitized(self):
        self.discover.return_value = ()
        result, _, _ = await self.inspect()
        self.assertIn(result.error, ('camera_open_timeout', 'camera_open_unavailable'))
        self.assertEqual(self.peers, [])

    async def test_uncertain_local_close_is_reported(self):
        peer = self.peer()

        def broken_close():
            peer.closed += 1
            raise OSError('private close detail')

        peer.close = broken_close
        result, _, _ = await self.inspect()
        self.assertFalse(result.local_closed)
        self.assertEqual(result.error, 'camera_close_failed')
        self.assertNotIn('private', str(result))

    async def test_keyboard_interrupt_still_closes_the_session(self):
        peer = self.peer()

        def interrupted(reader, begin, end):
            raise KeyboardInterrupt

        with patch.object(dl04_relay.DL04Reader, 'pages', interrupted):
            with self.assertRaises(KeyboardInterrupt):
                await self.inspect()
        self.assertEqual(peer.closed, 1)


class UBoxSessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.peers = []
        patch_credentials(self)
        self.enterContext(patch.object(ubox_relay, 'monotonic', self.clock))
        self.enterContext(patch.object(ubox_relay.secrets, 'token_bytes', return_value=CONV))
        self.enterContext(patch.object(IPv4Address, 'is_global', True))
        self.enterContext(patch.object(
            ubox_relay, 'socket', side_effect=lambda *_: self.peers.pop(0)))
        self.discover = self.enterContext(patch.object(
            p4p_relay, 'discover_relay_endpoints',
            new=AsyncMock(return_value=(FIRST, SECOND)),
        ))
        self.enterContext(patch.object(
            ubox_relay.UBoxReader, 'clip',
            side_effect=AssertionError('no media may be requested'),
        ))

    def peer(self, mode=0, pages=None):
        peer = ClipRelay(self.clock)
        peer.access_reply = access_body(mode)
        if pages is not None:
            peer.pages = pages
        self.peers.append(peer)
        return peer

    async def inspect(self, uid='SYN-UBOX-1', device=None):
        identity = make_identity('ubox', uid)
        evidence = MediaEvidence()
        result = await inspection.inspect_ubox_camera(
            identity, device or make_device(uid), evidence,
            now_utc=lambda: NOW, begin=WINDOW[0], end=WINDOW[1],
        )
        return result, evidence, identity

    async def test_real_open_pages_and_close_read_mode_without_media(self):
        peer = self.peer(mode=0)
        result, evidence, identity = await self.inspect()
        self.assertIsNone(result.error)
        self.assertTrue(result.local_closed)
        self.assertEqual(result.inventory_records, 4)
        snapshot = evidence.snapshot(identity, NOW)
        self.assertEqual(snapshot.capture_mode, 'video')
        self.assertEqual(snapshot.photo, UNKNOWN)
        self.assertEqual(snapshot.video, UNKNOWN)
        codes = [struct.unpack_from('<I', control, 12)[0] for control in peer.controls]
        self.assertEqual(codes, [960, 0, 256, 960])
        self.assertNotIn(260, codes)
        self.assertNotIn(262, codes)
        self.assertEqual(peer.controls[2], dl04_sd.list_request(*WINDOW))
        self.assertEqual(peer.closed, 1)
        self.assertTrue(peer.contacts)

    async def test_photo_mode_and_companion_rows_prove_no_capability(self):
        self.peer(mode=1)
        result, evidence, identity = await self.inspect()
        self.assertIsNone(result.error)
        snapshot = evidence.snapshot(identity, NOW)
        self.assertEqual(snapshot.capture_mode, 'photo')
        self.assertEqual(snapshot.photo, UNKNOWN)
        self.assertEqual(snapshot.video, UNKNOWN)

    async def test_list_failure_keeps_mode_and_close_is_guaranteed(self):
        peer = self.peer(mode=0, pages=[page(2, (T, 65535, 4, 1))])
        result, evidence, identity = await self.inspect()
        self.assertEqual(result.error, 'camera_list_incomplete')
        self.assertTrue(result.local_closed)
        self.assertEqual(peer.closed, 1)
        self.assertEqual(evidence.snapshot(identity, NOW).capture_mode, 'video')

    async def test_open_failure_still_closes_and_reports(self):
        peer = self.peer()
        peer.respond_wake = False
        peer.wake_plan = {SECOND: [(0, 2)]}
        result, evidence, identity = await self.inspect()
        self.assertEqual(result.error, 'camera_open_timeout')
        self.assertTrue(result.local_closed)
        self.assertEqual(peer.closed, 1)
        self.assertEqual(evidence.snapshot(identity, NOW).capture_mode, UNKNOWN)

    async def test_missing_credentials_and_uid_mismatch_skip_network(self):
        with patch('trailcam_smtp_bridge.camera_selection.relay_credentials',
                   side_effect=SelectionError('synthetic missing credentials')):
            result, _, _ = await self.inspect(device=make_device('SYN-UBOX-1'))
        self.assertEqual(result.error, 'camera_credentials')
        self.assertFalse(result.attempted)
        result, _, _ = await self.inspect(device=make_device('SYN-OTHER'))
        self.assertEqual(result.error, 'camera_identity')
        self.discover.assert_not_awaited()
        self.assertEqual(self.peers, [])

    async def test_no_relay_available_is_sanitized(self):
        self.discover.return_value = ()
        result, _, _ = await self.inspect()
        self.assertIn(result.error, ('camera_open_timeout', 'camera_open_unavailable'))

    async def test_close_failure_is_reported_with_local_close_state(self):
        peer = self.peer()

        def broken_close():
            peer.closed += 1
            raise OSError('private close detail')

        peer.close = broken_close
        result, _, _ = await self.inspect()
        self.assertEqual(result.error, 'camera_close_failed')
        self.assertFalse(result.local_closed)

    async def test_keyboard_interrupt_during_pages_still_closes(self):
        peer = self.peer()

        def interrupted(reader, begin, end):
            raise KeyboardInterrupt

        with patch.object(ubox_relay.UBoxReader, 'pages', interrupted):
            with self.assertRaises(KeyboardInterrupt):
                await self.inspect()
        self.assertEqual(peer.closed, 1)


class RunnerWithRealReadersTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_ucon_cameras_serial_sessions_and_isolated_results(self):
        clock = Clock()
        peers = []

        def make_peer(mode):
            peer = ListRelay(clock)
            peer.access_reply = access_body(mode)
            peers.append(peer)
            return peer

        first, second = make_peer(1), make_peer(0)
        sleeps = []

        def fake_sleep(seconds):
            sleeps.append(seconds)
            clock.now += seconds
            return _Yield()

        identities = [make_identity('ucon', 'SYN-A'), make_identity('ucon', 'SYN-B')]
        devices = [make_device('SYN-B'), make_device('SYN-A')]
        evidence = MediaEvidence()
        with patch.object(dl04_relay, 'monotonic', clock), \
                patch.object(dl04_relay.secrets, 'token_bytes', return_value=CONV), \
                patch.object(IPv4Address, 'is_global', True), \
                patch.object(dl04_relay, 'socket', side_effect=lambda *_: peers.pop(0)), \
                patch('trailcam_smtp_bridge.camera_selection.relay_credentials',
                      side_effect=fake_relay_credentials), \
                patch('trailcam_smtp_bridge.camera.dl04_discovery.discover_relays',
                      new=AsyncMock(return_value=((ADDRESS, 20001),))) as discover:
            outcomes = await inspection.run_inspection(
                identities, devices, evidence, provider='ucon', now_utc=lambda: NOW,
                clock=clock, sleep=fake_sleep,
            )
        self.assertEqual([o.status for o in outcomes], ['inspected', 'inspected'])
        self.assertEqual(len(sleeps), 1)
        self.assertEqual(discover.await_count, 2)
        self.assertEqual(evidence.snapshot(identities[0], NOW).capture_mode, 'photo')
        self.assertEqual(evidence.snapshot(identities[1], NOW).capture_mode, 'video')
        self.assertEqual(first.closed, 1)
        self.assertEqual(second.closed, 1)
        self.assertEqual(peers, [])


if __name__ == '__main__':
    unittest.main()
