"""Synthetic per-camera media evidence and download-path regression tests."""
import hashlib
import io
import sqlite3
import struct
import tempfile
import tomllib
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from trailcam_smtp_bridge import devices, media_paths
from trailcam_smtp_bridge.camera import CameraError, Original, Recording
from trailcam_smtp_bridge.camera.ubox_relay import ClipOffer, ClipTransfer
from trailcam_smtp_bridge.camera_selection import SelectionError
from trailcam_smtp_bridge.cloud_image import validate_original
from trailcam_smtp_bridge.cloud_intake import init_intake
from trailcam_smtp_bridge.cloud_providers import camera_key
from trailcam_smtp_bridge.event_queue import open_queue
from trailcam_smtp_bridge.media_evidence import (
    CONFIRMED,
    EXCLUDED,
    MODE_FRESH_SECONDS,
    UNKNOWN,
    MediaEvidence,
    select_evidence_device,
)
from trailcam_smtp_bridge.media_paths import (
    download_path,
    legacy_download_mode,
    missing_download_paths,
)

T = 1_767_225_600


def make_profile(provider, uid, mode=None, *, name=None, enabled=True):
    route = SimpleNamespace(route_name='archive', recipient=f'{name or uid}@example.invalid')
    return SimpleNamespace(
        name=name or f'{provider}-{uid}',
        provider=provider,
        uid=uid,
        queue_key=camera_key(provider, uid),
        media_mode=mode,
        enabled=enabled,
        reader='native',
        camera_timezone='UTC',
        selected=lambda: [route] if enabled else [],
    )


def make_device(uid):
    return {'device_uid': uid, 'dynamic_info': {'device_uid': uid}}


def make_original(stamp=T):
    buffer = io.BytesIO()
    Image.new('RGB', (64, 48), 'green').save(buffer, 'JPEG')
    data = buffer.getvalue()
    _, width, height = validate_original(data)
    return Original(
        Recording(stamp, 65535, 4, 4, 1),
        'synthetic.jpg',
        data,
        hashlib.md5(data, usedforsecurity=False).hexdigest(),
        hashlib.sha256(data).hexdigest(),
        width,
        height,
    )


def make_clip(stamp=T):
    data = struct.pack('>I4s4sI', 16, b'ftyp', b'isom', 0) + bytes(32)
    recording = Recording(stamp, 12, 4, 4, 1)
    offer = ClipOffer(len(data), hashlib.md5(data, usedforsecurity=False).digest(), 'synthetic.mp4')
    transfer = ClipTransfer(recording, offer)
    for offset in range(0, len(data), 1200):
        chunk = data[offset:offset + 1200]
        transfer.add(struct.pack('<4xI2xB5xII', stamp, 1, offset, len(chunk)) + chunk)
    return transfer.finish()


class MediaEvidenceTests(unittest.TestCase):
    def test_same_account_order_and_shared_raw_uid_stay_isolated(self):
        for provider in ('ucon', 'ubox'):
            with self.subTest(provider=provider):
                first = make_profile(provider, 'SYNTHETIC-A', name='first')
                second = make_profile(provider, 'SYNTHETIC-B', name='second')
                expected = {}
                for ordered in ((first, second), (second, first)):
                    evidence = MediaEvidence()
                    devices = [make_device(profile.uid) for profile in ordered]
                    for profile in (first, second):
                        device = select_evidence_device(profile, list(reversed(devices)))
                        if profile is first:
                            evidence.observe_original(
                                profile, device, make_original(), source='synthetic_verified_original', observed_utc=T,
                            )
                        else:
                            evidence.observe_clip(
                                profile, device, make_clip(), source='synthetic_verified_clip', observed_utc=T,
                            )
                    actual = {profile.queue_key: evidence.snapshot(profile, T + 1) for profile in (first, second)}
                    if expected:
                        self.assertEqual(actual, expected)
                    expected = actual
                self.assertEqual(expected[first.queue_key].photo, CONFIRMED)
                self.assertEqual(expected[first.queue_key].video, UNKNOWN)
                self.assertEqual(expected[second.queue_key].photo, UNKNOWN)
                self.assertEqual(expected[second.queue_key].video, CONFIRMED)

        shared_ucon = make_profile('ucon', 'SYNTHETIC-SHARED')
        shared_ubox = make_profile('ubox', 'SYNTHETIC-SHARED')
        evidence = MediaEvidence()
        evidence.observe_original(
            shared_ucon,
            select_evidence_device(shared_ucon, [make_device(shared_ucon.uid)]),
            make_original(),
            source='synthetic_verified_original',
            observed_utc=T,
        )
        self.assertEqual(evidence.snapshot(shared_ucon, T).photo, CONFIRMED)
        self.assertEqual(evidence.snapshot(shared_ubox, T).photo, UNKNOWN)
        self.assertEqual(evidence.snapshot(shared_ubox, T).video, UNKNOWN)

    def test_unique_authenticated_device_binding_is_mandatory(self):
        profile = make_profile('ucon', 'SYNTHETIC-A')
        evidence = MediaEvidence()
        for devices in ([], [make_device('SYNTHETIC-A'), make_device('SYNTHETIC-A')],
                        [make_device('SYNTHETIC-B')], 'not-a-list'):
            with self.subTest(devices=devices), self.assertRaises(SelectionError):
                select_evidence_device(profile, devices)
        with self.assertRaises(SelectionError):
            evidence.observe_original(
                profile, make_device('SYNTHETIC-B'), make_original(),
                source='synthetic_verified_original', observed_utc=T,
            )
        self.assertEqual(evidence.snapshot(profile, T).photo, UNKNOWN)

    def test_verified_photo_and_video_accumulate_in_both_orders(self):
        """Synthetic common evaluation point for transports absent from this slice."""
        for provider in ('ucon', 'ubox'):
            for order in (('photo', 'video'), ('video', 'photo')):
                with self.subTest(provider=provider, order=order):
                    profile = make_profile(provider, 'SYNTHETIC-A')
                    device = make_device(profile.uid)
                    evidence = MediaEvidence()
                    for index, medium in enumerate(order):
                        stamp = T + index
                        session = evidence.begin_session(profile)
                        if medium == 'photo':
                            evidence.observe_original(
                                profile, device, make_original(stamp),
                                source='synthetic_verified_original', observed_utc=stamp,
                            )
                            mode = 'photo'
                        else:
                            evidence.observe_clip(
                                profile, device, make_clip(stamp),
                                source='synthetic_verified_clip', observed_utc=stamp,
                            )
                            mode = 'video'
                        evidence.observe_mode(
                            profile, device, mode, source='synthetic_mode',
                            observed_utc=stamp, session=session,
                        )
                    snapshot = evidence.snapshot(profile, T + 2)
                    self.assertEqual(snapshot.photo, CONFIRMED)
                    self.assertEqual(snapshot.video, CONFIRMED)
                    self.assertEqual(snapshot.capture_mode, order[-1])
                    self.assertEqual(snapshot.photo_source, 'synthetic_verified_original')
                    self.assertEqual(snapshot.video_source, 'synthetic_verified_clip')

    def test_unknown_conflicting_and_stale_modes_never_change_capabilities(self):
        profile = make_profile('ubox', 'SYNTHETIC-A')
        device = make_device(profile.uid)
        evidence = MediaEvidence()
        evidence.observe_original(
            profile, device, make_original(), source='synthetic_verified_original', observed_utc=T,
        )
        evidence.observe_clip(
            profile, device, make_clip(), source='synthetic_verified_clip', observed_utc=T,
        )
        first = evidence.begin_session(profile)
        evidence.observe_mode(profile, device, 'photo', source='synthetic_mode', observed_utc=T + 10, session=first)
        evidence.observe_mode(profile, device, 'video', source='synthetic_mode', observed_utc=T + 11, session=first)
        snapshot = evidence.snapshot(profile, T + 12)
        self.assertEqual(snapshot.capture_mode, UNKNOWN)
        self.assertEqual((snapshot.photo, snapshot.video), (CONFIRMED, CONFIRMED))

        second = evidence.begin_session(profile)
        evidence.observe_mode(profile, device, 'video', source='synthetic_mode', observed_utc=T + 20, session=second)
        self.assertEqual(evidence.snapshot(profile, T + 20).capture_mode, 'video')
        third = evidence.begin_session(profile)
        evidence.observe_mode(profile, device, 'photo', source='synthetic_mode', observed_utc=T + 19, session=third)
        self.assertEqual(evidence.snapshot(profile, T + 20).capture_mode, 'video')
        fourth = evidence.begin_session(profile)
        evidence.observe_mode(profile, device, 'unknown', source='synthetic_mode', observed_utc=T + 21, session=fourth)
        self.assertEqual(evidence.snapshot(profile, T + 21).capture_mode, UNKNOWN)
        self.assertEqual(evidence.snapshot(profile, T + 21 + MODE_FRESH_SECONDS).capture_mode, UNKNOWN)
        self.assertEqual(evidence.snapshot(profile, T + 21).photo, CONFIRMED)
        self.assertEqual(evidence.snapshot(profile, T + 21).video, CONFIRMED)

    def test_unproven_sources_and_failed_integrity_checks_leave_unknown(self):
        profile = make_profile('ucon', 'SYNTHETIC-A')
        device = make_device(profile.uid)
        evidence = MediaEvidence()
        session = evidence.begin_session(profile)
        evidence.observe_mode(profile, device, 'video', source='synthetic_mode', observed_utc=T, session=session)
        for source in ('video_companion_jpeg', 'manual_import', 'smtp_receipt', 'rendered_jpeg'):
            with self.subTest(source=source), self.assertRaises(ValueError):
                evidence.observe_original(
                    profile, device, make_original(), source=source, observed_utc=T + 1,
                )
        with self.assertRaises(ValueError):
            evidence.observe_original(
                profile, device, object(), source='synthetic_verified_original', observed_utc=T + 1,
            )
        recording = Recording(T, 12, 4, 4, 1)
        transfer = ClipTransfer(recording, ClipOffer(100, bytes(16), 'incomplete.mp4'))
        with self.assertRaises(CameraError):
            transfer.finish()
        snapshot = evidence.snapshot(profile, T + 2)
        self.assertEqual(snapshot.photo, UNKNOWN)
        self.assertEqual(snapshot.video, UNKNOWN)
        self.assertEqual(snapshot.capture_mode, 'video')

    def test_checksum_empty_idle_and_unavailable_camera_add_no_evidence_or_mode_switch(self):
        profile = make_profile('ubox', 'SYNTHETIC-A')
        device = make_device(profile.uid)
        evidence = MediaEvidence()
        data = struct.pack('>I4s4sI', 16, b'ftyp', b'isom', 0) + bytes(32)
        recording = Recording(T, 12, 4, 4, 1)
        transfer = ClipTransfer(recording, ClipOffer(len(data), bytes(16), 'bad-checksum.mp4'))
        transfer.add(struct.pack('<4xI2xB5xII', T, 1, 0, len(data)) + data)
        with self.assertRaises(CameraError):
            transfer.finish()
        with tempfile.TemporaryDirectory() as tmp:
            with closing(open_queue(Path(tmp) / 'queue.sqlite3')) as db:
                init_intake(db, [profile.queue_key], T)
                self.assertIsNone(legacy_download_mode(db, profile, T + 120))
        with self.assertRaises(SelectionError):
            select_evidence_device(profile, [])
        session = evidence.begin_session(profile)
        evidence.observe_mode(
            profile, device, 'unknown', source='synthetic_mode', observed_utc=T, session=session,
        )
        snapshot = evidence.snapshot(profile, T + 1)
        self.assertEqual((snapshot.photo, snapshot.video, snapshot.capture_mode),
                         (UNKNOWN, UNKNOWN, UNKNOWN))
        self.assertIsNone(profile.media_mode)

    def test_explicit_exclusion_is_separate_and_not_inferred_from_mode(self):
        profile = make_profile('ubox', 'SYNTHETIC-A')
        device = make_device(profile.uid)
        evidence = MediaEvidence()
        evidence.observe_explicit_exclusion(
            profile, device, 'photo', source='synthetic_documented_capability', observed_utc=T,
        )
        session = evidence.begin_session(profile)
        evidence.observe_mode(profile, device, 'video', source='synthetic_mode', observed_utc=T + 1, session=session)
        snapshot = evidence.snapshot(profile, T + 1)
        self.assertEqual(snapshot.photo, EXCLUDED)
        self.assertEqual(snapshot.video, UNKNOWN)
        self.assertEqual(snapshot.capture_mode, 'video')
        evidence.observe_original(
            profile, device, make_original(), source='synthetic_verified_original', observed_utc=T + 2,
        )
        self.assertEqual(evidence.snapshot(profile, T + 2).photo, CONFIRMED)

    def test_devices_reports_only_each_listed_cameras_own_evidence(self):
        first = devices.DeviceRecord(
            uid='SYNTHETIC-A', raw_name='A', display_name='A',
            photo_capability=CONFIRMED, video_capability=UNKNOWN, capture_mode='video',
        )
        second = devices.DeviceRecord(
            uid='SYNTHETIC-B', raw_name='B', display_name='B',
            photo_capability=UNKNOWN, video_capability=CONFIRMED, capture_mode='photo',
        )
        for records in ((first, second), (second, first)):
            with self.subTest(order=[record.uid for record in records]):
                table = devices.format_table(records, provider='ucon', timezone='UTC')
                first_row = next(line for line in table.splitlines() if 'SYNTHETIC-A' in line)
                second_row = next(line for line in table.splitlines() if 'SYNTHETIC-B' in line)
                self.assertEqual(first_row.split()[-3:], ['yes', 'unknown', 'video'])
                self.assertEqual(second_row.split()[-3:], ['unknown', 'yes', 'photo'])
                rendered = devices.format_toml(records, provider='ucon')
                parsed = tomllib.loads(rendered)
                self.assertTrue(all('media_mode' not in camera for camera in parsed['cameras']))
                self.assertTrue(all(camera['enabled'] is False for camera in parsed['cameras']))
                self.assertNotIn('Recommended media_mode', rendered)
                blocks = rendered.split('[[cameras]]')[1:]
                by_uid = {block.split('uid = "', 1)[1].split('"', 1)[0]: block for block in blocks}
                self.assertIn('Photo capability: yes; video capability: unknown; current mode: video.',
                              by_uid['SYNTHETIC-A'])
                self.assertIn('Photo capability: unknown; video capability: yes; current mode: photo.',
                              by_uid['SYNTHETIC-B'])


class DownloadPathTests(unittest.TestCase):
    def test_explicit_wishes_and_legacy_intent_are_distinct_from_path_availability(self):
        for provider in ('ucon', 'ubox'):
            for mode in ('photo', 'video_jpeg'):
                for enabled in (False, True):
                    with self.subTest(provider=provider, mode=mode, enabled=enabled):
                        profile = make_profile(provider, 'SYNTHETIC-A', mode, enabled=enabled)
                        path = download_path(profile, mode)
                        self.assertTrue(path.available)
                        self.assertEqual(missing_download_paths([profile]), [])
                        with patch.dict(media_paths._PATH_DETAILS):
                            del media_paths._PATH_DETAILS[provider, mode]
                            missing = download_path(profile, mode)
                            self.assertEqual((missing.available, missing.reason),
                                             (False, 'path_not_implemented'))
                            self.assertEqual(bool(missing_download_paths([profile])), enabled)
            legacy = make_profile(provider, 'SYNTHETIC-A')
            self.assertIsNone(legacy.media_mode)
            self.assertEqual(missing_download_paths([legacy]), [])

    def test_legacy_mode_requires_due_supported_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / 'queue.sqlite3'
            with closing(open_queue(queue)) as db:
                for provider, expected in (('ucon', 'photo'), ('ubox', 'video_jpeg')):
                    with self.subTest(provider=provider):
                        profile = make_profile(provider, f'SYNTHETIC-{provider}')
                        init_intake(db, [profile.queue_key], T)
                        self.assertIsNone(legacy_download_mode(db, profile, T + 120))
                        if provider == 'ucon':
                            with db:
                                db.execute('UPDATE cloud_cursors SET last_end=? WHERE camera_uid=?',
                                           (T + 120, profile.queue_key))
                                db.execute('INSERT INTO smtp_route_bindings VALUES (?,?,?)',
                                           (profile.queue_key, 'archive', 'owner@example.invalid'))
                                db.execute("INSERT INTO events VALUES (?,?,?,?,'pending','{}')",
                                           (profile.queue_key, 'due', T + 10, '{"type":1}'))
                                db.execute('INSERT INTO event_routes VALUES (?,?,?,?,?,?)',
                                           (profile.queue_key, 'due', 'archive', 'open', None, 0))
                        else:
                            with db:
                                db.execute('UPDATE sd_intake SET pending_active_utc=? WHERE camera_uid=?',
                                           (T + 10, profile.queue_key))
                        self.assertEqual(legacy_download_mode(db, profile, T + 120), expected)
                        self.assertIsNone(profile.media_mode)


if __name__ == '__main__':
    unittest.main()
