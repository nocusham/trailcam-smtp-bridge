"""Read-only UBox traffic between two real KCP endpoints on a synthetic UDP link."""
import hashlib
import json
import struct
import unittest
from dataclasses import asdict, replace
from ipaddress import IPv4Address
from unittest.mock import patch

from trailcam_smtp_bridge.camera import CameraError, Reason, Recording, Stage
from trailcam_smtp_bridge.camera import _p4p as wire
from trailcam_smtp_bridge.camera import dl04_sd, p4p_relay, ubox_relay as relay
from .test_dl04_relay import Clock, CONV, access_body, frame
from .test_dl04_sd import ListRelay, page

UID, PASSWORD = 'synthetic-camera', 'synthetic-pass'
FIRST, SECOND = ('192.0.2.1', 20001), ('198.51.100.2', 22002)
STAMP = 1767225600
ROW = Recording(STAMP, 12, 4, 4, 1)
DATA = struct.pack('>I4s4sI', 16, b'ftyp', b'isom', 0) + bytes(1210)


def offer(data=DATA, *, name=b'example.mp4', size=None, flag=0, digest=None):
    return struct.pack('<6xBBI16s', len(name), flag, len(data) if size is None else size,
                       digest or hashlib.md5(data, usedforsecurity=False).digest()) + name


def chunk(offset, data, *, stamp=STAMP, medium=1, size=None):
    return struct.pack('<4xI2xB5xII', stamp, medium, offset, len(data) if size is None else size) + data


def reply(code, body, kind=4):
    return struct.pack('<4I', kind, 0, len(body), code) + body


PHOTO_ROW = Recording(STAMP, 65535, 4, 4, 1)
PHOTO_NAME = b'20260101_000000_65535_PH.JPG'


def make_jpeg(width=200, height=200, color=(10, 120, 200)):
    import io
    from PIL import Image
    buffer = io.BytesIO()
    Image.new('RGB', (width, height), color).save(buffer, 'JPEG')
    return buffer.getvalue()


def photo_block(number, count, offset, data, *, stamp=STAMP, medium=3, size=None, pad=False):
    length = len(data) if size is None else size
    header = struct.pack('<4xI2xBxHHII', stamp, medium, count, number, offset, length)
    payload = data + (bytes(1200 - len(data)) if pad else b'')
    return header + payload


class ClipRelay(ListRelay):
    def __init__(self, clock):
        super().__init__(clock)
        self.wake_plan = {FIRST: [(1, 3)], SECOND: [(1, 2)]}
        self.access_reply = access_body(0)
        self.pages = [page(4, ROW.key, (STAMP, 8, 4, 1), (STAMP - 1, 4, 4, 1), (STAMP + 1, 65535, 4, 1))]
        self.offer = offer()
        self.blocks = [reply(263, chunk(1200, DATA[1200:]), 0x1000004),
                       reply(263, chunk(0, DATA[:1200])),
                       reply(263, chunk(0, DATA[:1200]))]

    def respond(self, messages):
        if messages is self.after:
            code, = struct.unpack_from('<I', self.controls[-1], 12)
            if code == 260:
                messages = [reply(261, self.offer)]
            elif code == 262:
                messages = self.blocks
        super().respond(messages)


class UBoxReaderTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.peer = ClipRelay(self.clock)
        self.socket = self.enterContext(patch.object(relay, 'socket', return_value=self.peer))
        self.enterContext(patch.object(relay, 'monotonic', self.clock))
        self.enterContext(patch.object(relay.secrets, 'token_bytes', return_value=CONV))
        self.enterContext(patch.object(IPv4Address, 'is_global', True))
        self.reader = relay.UBoxReader(UID, PASSWORD, relay=FIRST, alternatives=(SECOND,))
        self.socket.assert_not_called()
        self.addCleanup(self.reader.close)

    def test_multi_relay_access_listing_clip_and_logout(self):
        with patch.object(p4p_relay, 'wake_multi_relay', wraps=p4p_relay.wake_multi_relay) as wake:
            self.reader.open()
        self.assertEqual(wake.call_args.kwargs['wake_rounds'], 30)
        self.assertIs(wake.call_args.kwargs['abort_on_status_3'], False)
        self.assertEqual(self.peer.contacts, [SECOND])
        self.assertEqual([peer for peer, _ in self.peer.sendto_peers], [FIRST, SECOND])
        self.assertEqual(self.reader.capture_mode, relay.CaptureMode.VIDEO)
        request, = self.peer.sent_for(0x00241205)
        expected = struct.pack('>B11x4sH6x20s16s6xB5x4s16s4s4x', 1, IPv4Address('192.0.2.7').packed,
                               40000, UID.encode(), PASSWORD.encode(), 0, CONV, b'admin', bytes([9, 0, 0, 1]))
        self.assertEqual(request[16:], expected + struct.pack('<I4x', 0x9C2D))
        pages = self.reader.pages(STAMP, STAMP + 10)
        self.assertEqual(len(pages[0].records), 4)
        self.assertEqual(self.reader.inventory, (ROW,))
        result = self.reader.clip(ROW)
        # The single shared grant is consumed; no second clip or photo is possible.
        with self.assertRaises(CameraError) as error:
            self.reader.clip(ROW)
        self.assertEqual(error.exception.reason, Reason.CLOSED)
        with self.assertRaises(CameraError) as error:
            self.reader.photo(PHOTO_ROW)
        self.assertEqual(error.exception.reason, Reason.CLOSED)
        self.assertEqual(self.peer.controls[:4], [dl04_sd.SETTINGS, dl04_sd.STOP_LIVE,
                                                  dl04_sd.list_request(STAMP, STAMP + 10), dl04_sd.SETTINGS])
        self.assertEqual(self.peer.controls[4:], [
            struct.pack('<4I5xB2xIHBB', 3, 0, 16, 260, 1, *ROW.key),
            struct.pack('<4I4xIBB1202xIII', 3, 0, 1224, 262, STAMP, 0, 1, 2, 0, len(DATA))])
        self.assertEqual(result.data, DATA)
        self.assertEqual(result.md5_hex, hashlib.md5(DATA, usedforsecurity=False).hexdigest())
        self.assertEqual(result.sha256_hex, hashlib.sha256(DATA).hexdigest())
        self.assertEqual(result.brand, 'isom')
        self.reader.close()
        self.reader.close()
        self.assertEqual(self.peer.closed, 1)
        self.assertTrue(self.reader.evidence.close_reply)
        self.assertTrue(self.reader.evidence.local_closed)
        self.assertEqual(self.reader.evidence.duplicates, 1)
        self.assertEqual(self.reader._password, b'')
        for sensitive in (UID, PASSWORD, SECOND[0], result.filename, result.sha256_hex):
            self.assertNotIn(sensitive, json.dumps(asdict(self.reader.evidence)))

    def test_second_pages_attempt_invalidates_grant_for_both_retrieval_types(self):
        self.reader.open()
        self.reader.pages(STAMP, STAMP + 10)
        with self.assertRaises(CameraError):
            self.reader.pages(STAMP, STAMP + 10)
        # The failed new list attempt invalidated the earlier grant; neither a clip
        # nor a photo may still be retrieved from the old listing.
        for retrieve in (lambda: self.reader.clip(ROW), lambda: self.reader.photo(PHOTO_ROW)):
            with self.subTest(retrieve=retrieve), self.assertRaises(CameraError) as error:
                retrieve()
            self.assertEqual(error.exception.reason, Reason.CLOSED)

    def test_failed_clip_validation_consumes_grant_before_photo(self):
        self.reader.open()
        self.reader.pages(STAMP, STAMP + 10)
        with self.assertRaises(CameraError) as error:
            self.reader.clip(replace(ROW, length=65535))
        self.assertEqual(error.exception.reason, Reason.IDENTITY)
        # The grant was consumed by the first validation; no further retrieval
        # of either type is possible from this listing.
        with self.assertRaises(CameraError) as error:
            self.reader.clip(ROW)
        self.assertEqual(error.exception.reason, Reason.CLOSED)
        with self.assertRaises(CameraError) as error:
            self.reader.photo(PHOTO_ROW)
        self.assertEqual(error.exception.reason, Reason.CLOSED)

    def test_missing_camera_zone_consumes_grant_before_clip(self):
        self.reader.open()
        self.reader.pages(STAMP, STAMP + 10)
        # Without a camera zone the photo grant is refused and consumed; neither a
        # second photo nor a clip may follow from the same listing.
        with self.assertRaises(CameraError) as error:
            self.reader.photo(PHOTO_ROW)
        self.assertEqual(error.exception.reason, Reason.UNAVAILABLE)
        with self.assertRaises(CameraError) as error:
            self.reader.photo(PHOTO_ROW)
        self.assertEqual(error.exception.reason, Reason.CLOSED)
        with self.assertRaises(CameraError) as error:
            self.reader.clip(ROW)
        self.assertEqual(error.exception.reason, Reason.CLOSED)

    def test_thirty_wake_rounds_without_lock_or_access(self):
        self.peer.respond_wake = False
        self.peer.wake_plan = {SECOND: [(0, 2)]}
        with self.assertRaises(CameraError) as error:
            self.reader.open()
        self.assertEqual(error.exception.reason, Reason.TIMEOUT)
        self.assertEqual(self.reader.evidence.wake_rounds, 30)
        self.assertEqual(self.peer.contacts, [])
        self.assertEqual(self.peer.sent_for(0x00241205), [])
        self.reader.close()
        self.assertEqual(self.peer.closed, 1)

    def test_binding_waits_sixteen_seconds_and_rejects_stale_conversation(self):
        self.peer.respond_alive = False
        start = self.clock()
        with self.assertRaises(CameraError) as error:
            self.reader.open()
        self.assertEqual(error.exception.reason, Reason.TIMEOUT)
        self.assertAlmostEqual(self.clock() - start, 16, places=2)
        self.assertEqual(self.reader.evidence.requests, 16)
        self.assertFalse(self.peer.controls)

    def test_missing_preview_and_close_reply_are_bounded(self):
        self.peer.before = []
        self.peer.logout = None
        start = self.clock()
        self.reader.open()
        self.assertGreaterEqual(self.clock() - start, 1.6)
        start = self.clock()
        self.reader.close()
        self.assertAlmostEqual(self.clock() - start, 1.5)
        self.assertTrue(self.reader.evidence.local_closed)
        self.assertFalse(self.reader.evidence.close_reply)

    def test_wrong_settings_size_and_logout_failure_still_close_locally(self):
        self.peer.initial = [frame(4, 961, 367)]
        with self.assertRaises(CameraError) as error:
            self.reader.open()
        self.assertEqual(error.exception.reason, Reason.INVALID)
        self.peer.fault = 0x00241207
        with self.assertRaises(OSError):
            self.reader.close()
        self.assertEqual(self.reader._password, b'')
        self.assertEqual(self.peer.closed, 1)
        self.assertTrue(self.reader.evidence.local_closed)

    def test_corrupt_late_duplicate_invalidates_complete_transfer(self):
        self.peer.blocks[-1] = reply(263, chunk(0, bytes(1200)))
        self.reader.open()
        self.reader.pages(STAMP, STAMP + 10)
        with self.assertRaises(CameraError) as error:
            self.reader.clip(ROW)
        self.assertEqual((error.exception.stage, error.exception.reason), (Stage.DOWNLOAD, Reason.INVALID))

    def test_incomplete_transfer_times_out(self):
        self.peer.blocks = self.peer.blocks[:1]
        self.reader.open()
        self.reader.pages(STAMP, STAMP + 10)
        start = self.clock()
        with self.assertRaises(CameraError) as error:
            self.reader.clip(ROW)
        self.assertEqual(error.exception.reason, Reason.INCOMPLETE)
        self.assertAlmostEqual(self.clock() - start, 45, places=2)


class ClipValidationTests(unittest.TestCase):
    def test_offer_rejections(self):
        for body in (b'', offer(name=b''), offer(name=b'../clip'), offer(name=b'a/b'),
                     offer(name=b'a\\b'), offer(name=b'bad\x00'), offer(name=b'\xff'), offer()[:-1],
                     offer(size=0), offer(size=relay.MAX_CLIP_BYTES + 1), offer(flag=1), offer(digest=bytes(16))):
            with self.subTest(size=len(body)), self.assertRaises(CameraError):
                relay.parse_clip_offer(body)
        self.assertEqual(relay.parse_clip_offer(offer(size=relay.MAX_CLIP_BYTES)).size, 32 * 1024 * 1024)

    def test_block_identity_offset_and_size(self):
        transfer = relay.ClipTransfer(ROW, relay.parse_clip_offer(offer()))
        for body, reason in ((b'', Reason.INVALID), (chunk(0, DATA[:1200], stamp=STAMP + 1), Reason.IDENTITY),
                             (chunk(0, DATA[:1200], medium=0), Reason.IDENTITY), (chunk(1, DATA[:1200]), Reason.INVALID),
                             (chunk(2400, b''), Reason.INVALID), (chunk(0, b'x', size=1200), Reason.INVALID),
                             (chunk(1200, DATA[1200:], size=1200), Reason.INVALID)):
            with self.subTest(reason=reason), self.assertRaises(CameraError) as error:
                transfer.add(body)
            self.assertEqual(error.exception.reason, reason)
        self.assertEqual(transfer.blocks, {})

    def test_md5_then_ftyp_and_box_size(self):
        for data, reason in ((DATA[:16], Reason.CHECKSUM), (b'bad', Reason.INVALID), (bytes(16), Reason.INVALID),
                             (b'\0\0\0\x0fftyp' + bytes(8), Reason.INVALID),
                             (b'\0\0\0\x11ftyp' + bytes(8), Reason.INVALID)):
            meta = offer(data, digest=b'x' * 16) if reason == Reason.CHECKSUM else offer(data)
            transfer = relay.ClipTransfer(ROW, relay.parse_clip_offer(meta))
            transfer.add(chunk(0, data))
            with self.subTest(reason=reason), self.assertRaises(CameraError) as error:
                transfer.finish()
            self.assertEqual(error.exception.reason, reason)


class PhotoRelay(ClipRelay):
    """Synthetic UBox peer serving one strict type-3 original offer and blocks."""

    def __init__(self, clock, *, data, name=PHOTO_NAME):
        super().__init__(clock)
        self.pages = [page(1, PHOTO_ROW.key)]
        self.photo_data = data
        self.photo_offer_body = offer(data, name=name)
        self.block_medium = 3
        self.set_photo_data(data)

    def set_photo_data(self, data):
        self.photo_data = data
        count = max(1, (len(data) + 1199) // 1200)
        self.photo_blocks = [
            reply(263, photo_block(i, count, i * 1200, data[i * 1200:(i + 1) * 1200],
                                   medium=self.block_medium, pad=(i == count - 1)), 0x1000004)
            for i in range(count)
        ]

    def respond(self, messages):
        if messages is self.after:
            code, = struct.unpack_from('<I', self.controls[-1], 12)
            if code == 260:
                messages = [reply(261, self.photo_offer_body)]
            elif code == 262:
                messages = self.photo_blocks
        super().respond(messages)


class PhotoTransferTests(unittest.TestCase):
    def setUp(self):
        self.data = make_jpeg()
        self.offer = relay.parse_photo_offer(offer(self.data, name=PHOTO_NAME))

    def test_offer_rejections(self):
        good = offer(self.data, name=PHOTO_NAME)
        for body in (b'', offer(self.data, name=b''), offer(self.data, name=b'../x'),
                     offer(self.data, name=b'a/b'), offer(self.data, name=b'bad\x00'),
                     good[:-1], good + b'junk', b'\x01' + good[1:],
                     offer(self.data, name=PHOTO_NAME[:15] + b'_preview.jpg'),
                     offer(self.data, name=b'example.mp4'),
                     offer(self.data, name=PHOTO_NAME, size=0),
                     offer(self.data, name=PHOTO_NAME, size=relay.MAX_ORIGINAL_BYTES + 1),
                     offer(self.data, name=PHOTO_NAME, flag=1),
                     offer(self.data, name=PHOTO_NAME, digest=bytes(16))):
            with self.subTest(size=len(body)), self.assertRaises(CameraError):
                relay.parse_photo_offer(body)
        # Reserved-field and trailing-junk violations are invalid, not originals.
        for body in (b'\x01' + good[1:], good + b'junk'):
            with self.subTest(kind='structure'), self.assertRaises(CameraError) as error:
                relay.parse_photo_offer(body)
            self.assertEqual(error.exception.reason, Reason.INVALID)
        # A non-original name form is refused before any data request.
        with self.assertRaises(CameraError) as error:
            relay.parse_photo_offer(offer(self.data, name=PHOTO_NAME[:15] + b'_preview.jpg'))
        self.assertEqual(error.exception.reason, Reason.NOT_ORIGINAL)
        # Both documented name forms (short and with milliseconds) are accepted.
        self.assertEqual(relay.parse_photo_offer(good).filename, PHOTO_NAME.decode())
        long_name = PHOTO_NAME[:15] + b'_123' + PHOTO_NAME[15:]
        self.assertEqual(relay.parse_photo_offer(
            offer(self.data, name=long_name)).filename, long_name.decode())
        self.assertEqual(relay.parse_photo_offer(
            offer(self.data, name=PHOTO_NAME, size=relay.MAX_ORIGINAL_BYTES)).size,
            relay.MAX_ORIGINAL_BYTES)

    def test_block_identity_count_number_offset_and_padding(self):
        transfer = relay.PhotoTransfer(PHOTO_ROW, self.offer)
        count = transfer.count
        good = photo_block(0, count, 0, self.data[:1200])
        for body, reason in (
            (b'', Reason.INVALID),
            (photo_block(0, count, 0, self.data[:1200], stamp=STAMP + 1), Reason.IDENTITY),
            (photo_block(0, count, 0, self.data[:1200], medium=2), Reason.NOT_ORIGINAL),
            (photo_block(0, count, 0, self.data[:1200], medium=1), Reason.NOT_ORIGINAL),
            (photo_block(0, count + 1, 0, self.data[:1200]), Reason.INVALID),
            (photo_block(count, count, 0, self.data[:1200]), Reason.INVALID),
            (photo_block(0, count, 1200, self.data[:1200]), Reason.INVALID),
            (photo_block(0, count, 0, b'x', size=1200), Reason.INVALID),
            (good + b'x', Reason.INVALID),
        ):
            with self.subTest(reason=reason), self.assertRaises(CameraError) as error:
                transfer.add(body)
            self.assertEqual(error.exception.reason, reason)
        self.assertEqual(transfer.blocks, {})

    def test_nonzero_padding_rejected_and_zero_padding_accepted(self):
        transfer = relay.PhotoTransfer(PHOTO_ROW, self.offer)
        count = transfer.count
        last = count - 1
        chunk = self.data[last * 1200:]
        padded = photo_block(last, count, last * 1200, chunk, pad=True)
        transfer.add(padded)
        self.assertEqual(transfer.blocks[last], chunk)
        bad = bytearray(padded)
        bad[-1] = 1
        other = relay.PhotoTransfer(PHOTO_ROW, self.offer)
        with self.assertRaises(CameraError) as error:
            other.add(bytes(bad))
        self.assertEqual(error.exception.reason, Reason.INVALID)

    def test_reorder_identical_repeat_and_conflicting_repeat(self):
        transfer = relay.PhotoTransfer(PHOTO_ROW, self.offer)
        count = transfer.count
        self.assertGreaterEqual(count, 2)
        order = list(range(count))[::-1]
        for number in order:
            transfer.add(photo_block(number, count, number * 1200,
                                     self.data[number * 1200:(number + 1) * 1200]))
        self.assertTrue(transfer.complete)
        before = transfer.duplicates
        transfer.add(photo_block(0, count, 0, self.data[:1200]))
        self.assertEqual(transfer.duplicates, before + 1)
        with self.assertRaises(CameraError) as error:
            transfer.add(photo_block(0, count, 0, bytes(1200)))
        self.assertEqual(error.exception.reason, Reason.INVALID)

    def test_md5_then_transfer_identity(self):
        transfer = relay.PhotoTransfer(PHOTO_ROW, self.offer)
        count = transfer.count
        for number in range(count):
            transfer.add(photo_block(number, count, number * 1200,
                                     self.data[number * 1200:(number + 1) * 1200]))
        result = transfer.transfer()
        self.assertEqual(result.file_type, 3)
        self.assertEqual(result.recording, PHOTO_ROW)
        self.assertEqual(b''.join(result.chunks), self.data)
        bad_offer = relay.parse_photo_offer(offer(self.data, name=PHOTO_NAME, digest=b'x' * 16))
        other = relay.PhotoTransfer(PHOTO_ROW, bad_offer)
        for number in range(count):
            other.add(photo_block(number, count, number * 1200,
                                  self.data[number * 1200:(number + 1) * 1200]))
        with self.assertRaises(CameraError) as error:
            other.transfer()
        self.assertEqual(error.exception.reason, Reason.CHECKSUM)


class UBoxPhotoReaderTests(unittest.TestCase):
    def setUp(self):
        from zoneinfo import ZoneInfo
        self.zone = ZoneInfo('UTC')
        self.clock = Clock()
        self.data = make_jpeg()
        self.enterContext(patch.object(relay, 'monotonic', self.clock))
        self.enterContext(patch.object(relay.secrets, 'token_bytes', return_value=CONV))
        self.enterContext(patch.object(IPv4Address, 'is_global', True))
        self.readers = []

    def make_reader(self, *, zone='default', data=None, name=PHOTO_NAME, medium=3, abort=False):
        from zoneinfo import ZoneInfo
        data = self.data if data is None else data
        peer = PhotoRelay(self.clock, data=data, name=name)
        peer.block_medium = medium
        peer.set_photo_data(data)
        socket_patch = patch.object(relay, 'socket', return_value=peer)
        socket_patch.start()
        self.addCleanup(socket_patch.stop)
        reader = relay.UBoxReader(
            UID, PASSWORD, relay=FIRST, alternatives=(SECOND,),
            camera_zone=(self.zone if zone == 'default' else zone),
            abort_requested=(lambda: True) if abort else None,
        )
        self.readers.append((reader, peer))
        self.addCleanup(reader.close)
        return reader, peer

    def open_listed(self, reader):
        reader.open()
        reader.pages(STAMP, STAMP + 10)

    def test_valid_type3_original_transfer(self):
        reader, peer = self.make_reader()
        self.open_listed(reader)
        result = reader.photo(PHOTO_ROW)
        self.assertEqual(result.data, self.data)
        self.assertEqual(result.recording, PHOTO_ROW)
        self.assertEqual(result.filename, PHOTO_NAME.decode())
        self.assertEqual(result.sha256, hashlib.sha256(self.data).hexdigest())
        self.assertEqual((result.width, result.height), (200, 200))
        self.assertEqual(reader.evidence.phase, 'transferred')
        # The full SD identity preceded the metadata request; type 3 was requested.
        offer_request, data_request = peer.controls[-2:]
        self.assertEqual(struct.unpack_from('<I', offer_request, 12)[0], 260)
        self.assertEqual(offer_request[21], 3)
        self.assertEqual(struct.unpack_from('<I', offer_request, 24)[0], STAMP)
        self.assertEqual(struct.unpack_from('<H', offer_request, 28)[0], 65535)
        self.assertEqual(struct.unpack_from('<I', data_request, 12)[0], 262)
        self.assertEqual(data_request[25], 3)
        # The one-time grant is consumed: no second photo or clip from this listing.
        with self.assertRaises(CameraError):
            reader.photo(PHOTO_ROW)
        with self.assertRaises(CameraError):
            reader.clip(PHOTO_ROW)
        reader.close()
        self.assertTrue(reader.evidence.local_closed)

    def test_externally_constructed_or_nonphoto_row_never_authorizes(self):
        for bad in (replace(PHOTO_ROW, length=12), replace(PHOTO_ROW, src_event=0x84),
                    replace(PHOTO_ROW, src_status=0), replace(PHOTO_ROW, event_type=3),
                    replace(PHOTO_ROW, start_time=STAMP + 1)):
            with self.subTest(row=bad):
                reader, _ = self.make_reader()
                self.open_listed(reader)
                with self.assertRaises(CameraError) as error:
                    reader.photo(bad)
                self.assertEqual(error.exception.reason, Reason.IDENTITY)
                # The failed attempt consumed the grant; no second retrieval.
                with self.assertRaises(CameraError):
                    reader.photo(PHOTO_ROW)

    def test_type2_companion_and_video_blocks_are_not_originals(self):
        for medium in (2, 1):
            with self.subTest(medium=medium):
                reader, _ = self.make_reader(medium=medium)
                self.open_listed(reader)
                with self.assertRaises(CameraError) as error:
                    reader.photo(PHOTO_ROW)
                self.assertEqual(error.exception.reason, Reason.NOT_ORIGINAL)
                reader.close()
                self.assertTrue(reader.evidence.local_closed)

    def test_wrong_capture_second_in_name_rejected(self):
        reader, peer = self.make_reader(name=b'20260101_000001_65535_PH.JPG')
        self.open_listed(reader)
        with self.assertRaises(CameraError) as error:
            reader.photo(PHOTO_ROW)
        self.assertEqual(error.exception.reason, Reason.IDENTITY)

    def test_invalid_jpeg_and_checksum_fail_closed(self):
        reader, peer = self.make_reader(data=b'not-a-jpeg')
        peer.photo_offer_body = offer(b'not-a-jpeg', name=PHOTO_NAME)
        self.open_listed(reader)
        with self.assertRaises(CameraError):
            reader.photo(PHOTO_ROW)
        reader.close()
        self.assertTrue(reader.evidence.local_closed)

    def test_missing_camera_zone_refuses_photo(self):
        reader, _ = self.make_reader(zone=None)
        self.open_listed(reader)
        with self.assertRaises(CameraError) as error:
            reader.photo(PHOTO_ROW)
        self.assertEqual(error.exception.reason, Reason.UNAVAILABLE)

    def test_sigint_during_listing_closes_session(self):
        reader, peer = self.make_reader(abort=True)
        with self.assertRaises(KeyboardInterrupt):
            reader.open()
            reader.pages(STAMP, STAMP + 10)
        reader.close()
        self.assertTrue(reader.evidence.local_closed)
        self.assertEqual(peer.closed, 1)
