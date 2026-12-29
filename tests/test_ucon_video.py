"""Offline Ucon SD clips through KCP, the regular worker and simulated SMTP."""
import json
import shutil
import struct
import tempfile
import unittest
from dataclasses import replace
from ipaddress import IPv4Address
from pathlib import Path
from unittest.mock import AsyncMock, patch

from trailcam_smtp_bridge import cloud_api
from trailcam_smtp_bridge.camera import CameraError, Reason, Recording, Stage, dl04_discovery, dl04_relay
from trailcam_smtp_bridge.camera.dl04_relay import DL04Reader
from trailcam_smtp_bridge.camera.sd_clip import clip_metadata_request
from .test_dl04_relay import ADDRESS, CONV, Clock, access_body
from .test_dl04_sd import page
from .test_multi_provider import (
    BASE_NOW as T, MIXED_CONFIG, SHARED_UID, UBOX_ROUTE, UCON_KEY, UCON_ORIGIN, UCON_ROUTE,
)
from .test_ubox_intake import UBoxWorkerFixture
from .test_ubox_relay import DATA, ROW, STAMP, ClipRelay, chunk, offer, reply
from .test_video_jpeg import _base_frame, _encode_mp4, _fast_codec, _with_blob

PHOTO_UID = 'SYNTHETIC-UCON-PHOTO'
CONFIG = (MIXED_CONFIG.replace(UBOX_ROUTE, UCON_ROUTE)
          .replace('provider = "ucon"', 'provider = "ucon"\nmedia_mode = "photo"', 1)
          .replace('provider = "ubox"', 'provider = "ucon"\nmedia_mode = "video_jpeg"', 1)
          .replace(f'uid = "{SHARED_UID}"', f'uid = "{PHOTO_UID}"', 1)
          .replace('name = "ubox_shared"', 'name = "ucon_video"', 1)
          + '\n[cameras.image_footer]\nenabled = true\n')


def device(uid, active):
    return {'device_uid': uid, 'device_pwd': 'synthetic-only',
            'dynamic_info': {'latest_active_utc': active, 'battery': 82, 'signal': 5}}


def clip(stamp):
    return Recording(stamp, 10, 5, 5, 1)


class DL04ClipTests(unittest.TestCase):
    def reader(self, peer, clock):
        self.enterContext(patch.object(dl04_relay, 'socket', return_value=peer))
        self.enterContext(patch.object(dl04_relay, 'monotonic', clock))
        self.enterContext(patch.object(dl04_relay.secrets, 'token_bytes', return_value=CONV))
        self.enterContext(patch.object(IPv4Address, 'is_global', True))
        reader = DL04Reader('synthetic-camera', 'synthetic-pass', relay=ADDRESS, listing=True)
        self.addCleanup(reader.close)
        return reader

    def peer(self, clock):
        peer = ClipRelay(clock)
        peer.wake_plan = {}
        peer.access_reply = access_body(0)
        return peer

    def test_ucon_access_verified_clip_and_one_shot_guard(self):
        clock = Clock()
        peer = self.peer(clock)
        reader = self.reader(peer, clock)
        reader.open()
        reader.pages(STAMP, STAMP + 10)
        result = reader.clip(ROW)
        request, = peer.sent_for(0x00241205)
        self.assertEqual(request[82], 2)
        self.assertEqual(peer.controls[-2], clip_metadata_request(ROW))
        self.assertEqual(peer.controls[-1], struct.pack(
            '<4I4xIBB1202xIII', 3, 0, 1224, 262, STAMP, 0, 1, 2, 0, len(DATA)))
        self.assertEqual((result.data, reader.evidence.phase), (DATA, 'transferred'))
        with self.assertRaises(CameraError) as error:
            reader.clip(ROW)
        self.assertEqual(error.exception.reason, Reason.CLOSED)

    def test_checksum_and_identity_rejections(self):
        for reason in (Reason.CHECKSUM, Reason.IDENTITY):
            with self.subTest(reason=reason):
                clock = Clock()
                peer = self.peer(clock)
                if reason == Reason.CHECKSUM:
                    peer.offer = offer(DATA, digest=b'x' * 16)
                reader = self.reader(peer, clock)
                reader.open()
                reader.pages(STAMP, STAMP + 10)
                selected = replace(ROW, length=0) if reason == Reason.IDENTITY else ROW
                with self.assertRaises(CameraError) as error:
                    reader.clip(selected)
                self.assertEqual(error.exception.reason, reason)
                if reason == Reason.IDENTITY:
                    with self.assertRaises(CameraError) as error:
                        reader.clip(ROW)
                    self.assertEqual(error.exception.reason, Reason.CLOSED)


class UconWorkerFixture(UBoxWorkerFixture):
    def setUp(self):
        super().setUp()
        self.config.write_text(CONFIG, encoding='utf-8')
        self.ucon_directory = AsyncMock(return_value=(ADDRESS,))
        self.enterContext(patch.object(dl04_discovery, 'discover_relays', self.ucon_directory))
        self.enterContext(patch.object(dl04_relay, 'socket', side_effect=self.link_ucon))
        self.enterContext(patch.object(dl04_relay, 'monotonic', self.clock))

    def devices(self):
        active = self.post if self.post is not None else self.active
        return [device(PHOTO_UID, active), device(SHARED_UID, active)]

    async def open_session(self, client, account, password, *, provider):
        self.assertEqual(provider, 'ucon')
        return cloud_api.ProviderSession(provider, {'scope': provider}, UCON_ORIGIN), self.devices()

    async def list_devices(self, client, session, *, provider):
        self.assertEqual((provider, session.api_origin), ('ucon', UCON_ORIGIN))
        return self.devices()

    def link_ucon(self, *args):
        peer = ClipRelay(self.clock)
        peer.wake_plan = {}
        peer.access_reply = access_body(0)
        peer.pages = [page(len(self.clips), *(clip(stamp).key for stamp in self.clips))]
        peer.offer = offer(self.payload)
        stamp = min(self.clips, default=T)
        peer.blocks = [reply(263, chunk(offset, self.payload[offset:offset + 1200], stamp=stamp))
                       for offset in range(0, len(self.payload), 1200)]
        self.sessions.append(peer)
        return peer

    def render(self, path, *, config, scrub_tokens):
        self.assertEqual(self.sessions[-1].closed, 1)
        self.assertEqual(scrub_tokens, (SHARED_UID, UCON_KEY, 'ucon_video'))
        self.temp_paths.append(path)
        return self.encode(path, config=config, scrub_tokens=scrub_tokens)


@unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required for video delivery')
class UconVideoWorkerTests(UconWorkerFixture):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'fixture.mp4'
            base = _base_frame((320, 180))
            frames = [base.copy() for _ in range(10)]
            frames[4] = _with_blob(base, (50, 50, 110, 110), (240, 210, 100))
            _encode_mp4(source, frames, fps=2, codec=_fast_codec())
            cls.payload = source.read_bytes()

    def test_mixed_account_activity_delivery_and_idle_baseline(self):
        self.worker((T, T - 60), (T + 10, T - 60))
        self.ucon_directory.assert_not_awaited()
        self.events.return_value = {'items': [
            {'uid': PHOTO_UID, 'type': 1, 'itemid': 'synthetic-photo', 'et_utc': T + 15}]}
        self.worker((T + 60, T + 10))
        self.ucon_directory.assert_awaited_once()
        self.native.assert_awaited_once()
        self.assertTrue(all(call.args[2] == PHOTO_UID for call in self.events.await_args_list))
        (ident, raw), = self.rows("SELECT itemid,metadata_json FROM events WHERE itemid LIKE 'ucon-sd-%'")
        self.assertEqual(ident, f'ucon-sd-{T + 10}')
        self.assertEqual(json.loads(raw)['sd_event_type'], 5)
        self.sent.assert_called_once()
        body = self.sent.call_args.args[0].get_body().get_content()
        self.assertIn('Auslöser: Code 5', body)
        self.assertIn('ucon_video | 5 | BAT 82% | SIG 5', body)
        self.worker((T + 120, T + 60))
        self.ucon_directory.assert_awaited_once()
        self.sent.assert_called_once()
        self.assertEqual(self.rows('SELECT pending_active_utc FROM sd_intake'), [(None,)])
        self.worker((T + 160, T + 150))
        self.ucon_directory.assert_awaited_once()
        self.sent.assert_called_once()
        self.assertEqual(self.rows('SELECT pending_active_utc FROM sd_intake'), [(None,)])

    def test_failure_backoff_then_empty_scan_consumes_hint(self):
        self.ucon_directory.side_effect = CameraError(Stage.OPEN, Reason.TIMEOUT)
        self.worker((T, T - 60), (T + 60, T + 10), expected=1)
        due, hint, failures = self.rows('SELECT next_due,pending_active_utc,failures FROM sd_intake')[0]
        self.assertEqual((hint, failures), (T + 10, 1))
        self.worker((due - 1, T + 10))
        self.ucon_directory.assert_awaited_once()
        self.ucon_directory.side_effect = None
        self.clips = []
        self.worker((due, T + 10))
        self.assertEqual(self.rows('SELECT pending_active_utc,failures FROM sd_intake'), [(None, 0)])
        self.sent.assert_not_called()


class UconLegacyTests(UconWorkerFixture):
    def test_unset_mode_keeps_both_ucon_cameras_on_cloud_photo(self):
        self.config.write_text(CONFIG.replace('media_mode = "video_jpeg"\n', ''), encoding='utf-8')
        self.worker((T, T - 60), (T + 60, T + 10))
        self.ucon_directory.assert_not_awaited()
        self.assertEqual(self.rows('SELECT COUNT(*) FROM sd_intake'), [(0,)])
        self.assertEqual(self.rows('SELECT COUNT(*) FROM cloud_cursors'), [(2,)])
        self.assertEqual({call.args[2] for call in self.events.await_args_list}, {PHOTO_UID, SHARED_UID})
