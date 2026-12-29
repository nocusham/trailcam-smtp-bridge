"""Independent DL04 transfer tests with real KCP and generated JPEGs. No SDK."""
import hashlib
import json
import struct
import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime
from io import BytesIO
from ipaddress import IPv4Address
from unittest.mock import patch
from zoneinfo import ZoneInfo

from PIL import Image

from trailcam_smtp_bridge.camera import (
    CameraError,
    Device,
    ReadSession,
    Reason,
    Recording,
    Stage,
)
from trailcam_smtp_bridge.camera import dl04_original as original
from trailcam_smtp_bridge.camera import dl04_relay as relay
from trailcam_smtp_bridge.camera.dl04 import verify_original

from .test_dl04_relay import ADDRESS, PASSWORD, UID, Clock
from .test_dl04_sd import ListRelay, T, page

STAMP = T + 20
ROW = (STAMP, 65535, 4, 1)
RECORD = Recording(STAMP, 65535, 4, 4, 1)
NAME = '20260101_000020_000_65535_PH.jpg'
EARLY_BAD = STAMP - 10
EARLY_REJECTIONS = (
    ('same_second', ((EARLY_BAD, 65535, 4, 1), (EARLY_BAD, 10, 3, 0)), Reason.IDENTITY),
    ('wake_companion', ((EARLY_BAD, 65535, 4, 1), (EARLY_BAD, 60, 3, 1)), Reason.IDENTITY),
)


def native_name(stamp=STAMP, milliseconds='000', extension='.jpg'):
    second = datetime.fromtimestamp(stamp, UTC).strftime('%Y%m%d_%H%M%S')
    subsecond = f'_{milliseconds}' if milliseconds else ''
    return f'{second}{subsecond}_65535_PH{extension}'


def jpeg(size, color='green'):
    buf = BytesIO()
    Image.new('RGB', size, color).save(buf, 'JPEG')
    return buf.getvalue()


HD = jpeg((480, 240))
PREVIEW = jpeg((32, 16))


def metadata(data=HD, name=NAME, *, declared_length=None):
    encoded = name.encode('ascii') if isinstance(name, str) else name
    length = len(encoded) if declared_length is None else declared_length
    return struct.pack('<6xHI16s', length, len(data), hashlib.md5(data).digest()) + encoded


def blocks(data=HD, stamp=STAMP, file_type=3):
    for i, offset in enumerate(range(0, len(data), 1200)):
        chunk = data[offset:offset + 1200]
        yield (struct.pack('<4xI2xBxHHII', stamp, file_type, (len(data) + 1199) // 1200,
                           i, offset, len(chunk)) + chunk.ljust(1200, b'\0'))


def response(code, body, marker=4):
    return struct.pack('<4I', marker, 0, len(body), code) + body


def data_frames(data=HD, **kwargs):
    return [response(263, b, 0x1000004) for b in blocks(data, **kwargs)]


class OriginalRelay(ListRelay):
    def __init__(self, clock, data=HD):
        super().__init__(clock)
        self.pages = [page(1, ROW)]
        self.meta = [response(261, metadata(data))]
        self.files = data_frames(data)

    def respond(self, messages):
        if messages is self.after:
            code = int.from_bytes(self.controls[-1][12:16], 'little')
            if code == 260:
                messages = self.meta
            if code == 262:
                messages = self.files
        super().respond(messages)

    @property
    def operations(self):
        return [int.from_bytes(c[12:16], 'little') for c in self.controls]


class BlockTests(unittest.TestCase):
    def setup_blocks(self, data=HD):
        return original.OriginalBlocks(RECORD, metadata(data), original.DownloadEvidence())

    def assert_metadata_rejected(self, body, check, reason=Reason.INVALID):
        evidence = original.DownloadEvidence()
        with self.assertRaises(CameraError) as caught:
            original.OriginalBlocks(RECORD, body, evidence)
        self.assertEqual((caught.exception.stage, caught.exception.reason), (Stage.DOWNLOAD, reason))
        self.assertEqual(evidence.rejected_at, check)
        self.assertIsNone(evidence.expected_blocks)

    def test_variable_length_name_forms_and_extension_case_preserve_the_exact_name(self):
        for milliseconds in ('042', ''):
            for extension in ('.jpg', '.JPG', '.jpeg', '.JPEG', '.jPeG'):
                with self.subTest(milliseconds=bool(milliseconds), extension=extension):
                    name = native_name(milliseconds=milliseconds, extension=extension)
                    encoded = name.encode('ascii')
                    body = metadata(name=name)
                    evidence = original.DownloadEvidence()
                    assembly = original.OriginalBlocks(RECORD, body, evidence)
                    expected = (32 if milliseconds else 28) + len(extension) - 4
                    self.assertEqual(len(encoded), expected)
                    self.assertEqual(len(body), 28 + expected)
                    self.assertEqual(evidence.metadata_bytes, len(body))
                    self.assertEqual(assembly.name, name)

    def test_metadata_header_rejects_short_fields_bad_lengths_reserved_bytes_and_surplus(self):
        good = metadata()
        cases = {f'short_{length}': good[:length] for length in (0, 1, 6, 7, 8, 12, 27)}
        for label, length in (('zero', 0), ('one', 1), ('too_small', len(NAME) - 1),
                              ('too_large', len(NAME) + 1), ('unrelated_128', 128), ('limit_129', 129)):
            bad = bytearray(good)
            struct.pack_into('<H', bad, 6, length)
            cases[label] = bytes(bad)
        high_byte = bytearray(good)
        high_byte[7] = 1
        cases['high_byte'] = bytes(high_byte)
        for index in range(6):
            bad = bytearray(good)
            bad[index] = 1
            cases[f'reserved_{index}'] = bytes(bad)
        cases.update(truncated=good[:-1], appended_nul=good + b'\0', appended_data=good + b'x')
        for label, bad in cases.items():
            with self.subTest(case=label):
                self.assert_metadata_rejected(bad, 'metadata_header')

    def test_metadata_size_and_digest_fields_fail_independently_of_the_payload(self):
        good = metadata()
        for label, size in (('missing', 0), ('oversize', original.MAX_ORIGINAL_BYTES + 1)):
            bad = bytearray(good)
            struct.pack_into('<I', bad, 8, size)
            with self.subTest(case=label):
                self.assert_metadata_rejected(bytes(bad), 'metadata_size')
        self.assert_metadata_rejected(good[:12] + bytes(16) + good[28:],
                                      'metadata_digest', Reason.CHECKSUM)

    def test_structural_length_error_precedes_size_and_digest_errors(self):
        good = metadata()
        empty_digest = good[:12] + bytes(16) + good[28:]
        invalid_size = bytearray(good)
        struct.pack_into('<I', invalid_size, 8, 0)
        cases = (
            ('truncated_empty_digest', empty_digest[:-1], 'metadata_header', Reason.INVALID),
            ('surplus_empty_digest', empty_digest + b'\0', 'metadata_header', Reason.INVALID),
            ('truncated_invalid_size', bytes(invalid_size)[:-1], 'metadata_header', Reason.INVALID),
            ('exact_empty_digest', empty_digest, 'metadata_digest', Reason.CHECKSUM),
        )
        for label, body, check, reason in cases:
            with self.subTest(case=label):
                self.assert_metadata_rejected(body, check, reason)

    def test_metadata_accepts_alternative_safe_jpeg_names(self):
        for name in ('IMG_0001.JPG', 'cam_photo.jpeg', 'CAM_42.Jpeg', 'a.jpg',
                     native_name(milliseconds='0'), NAME.replace('_PH', '_NH'),
                     NAME.replace('20260101', '20260229'), NAME + '.jpeg',
                     'x' * 124 + '.jpg'):
            with self.subTest(name=name):
                evidence = original.DownloadEvidence()
                assembly = original.OriginalBlocks(RECORD, metadata(name=name), evidence)
                self.assertEqual(assembly.name, name)
                self.assertIsNone(evidence.rejected_at)

    def test_metadata_rejects_unsafe_names(self):
        cases = {
            'parent_path': '../' + NAME,
            'backslash': NAME.replace('_', '\\', 1),
            'colon': NAME.replace('_', ':', 1),
            'space': NAME.replace('_', ' ', 1),
            'control': NAME + '\n',
            'nul': NAME[:-4] + '\0' + NAME[-4:],
            'other_extension': NAME[:-4] + '.png',
            'trailing_space': NAME + ' ',
            'double_dot': 'a..' + NAME,
            'empty_basename': '.jpg',
        }
        for label, name in cases.items():
            with self.subTest(case=label):
                self.assert_metadata_rejected(metadata(name=name), 'metadata_name', Reason.NOT_ORIGINAL)
        non_ascii = b'\xff' + NAME.encode('ascii')[1:]
        self.assert_metadata_rejected(metadata(name=non_ascii), 'metadata_encoding')

    def test_metadata_keeps_source_flags_and_requests_only_type_three(self):
        for record in (replace(RECORD, src_event=132), replace(RECORD, src_status=0),
                       replace(RECORD, src_status=255), replace(RECORD, event_type=5, src_event=5)):
            with self.subTest(record=record):
                request = original.metadata_request(record)
                self.assertEqual(struct.unpack_from('<4I', request), (3, 0, 16, 260))
                self.assertEqual(request[16:], struct.pack(
                    '<5xB2xIHBB', 3, STAMP, 65535, record.src_event, record.src_status))
        for bad in (replace(RECORD, src_status=True), replace(RECORD, src_event=3),
                    replace(RECORD, event_type=3, src_event=3), replace(RECORD, length=10),
                    replace(RECORD, start_time=2**32), replace(RECORD, start_time=float(STAMP))):
            with self.subTest(record=bad), self.assertRaises(CameraError) as caught:
                original.metadata_request(bad)
            self.assertEqual((caught.exception.stage, caught.exception.reason),
                             (Stage.DOWNLOAD, Reason.IDENTITY))

    def test_refuse_missing_size_oversize_missing_md5_and_unsafe_names(self):
        good = metadata()
        for bad in (good[:27], good[:-1], good + b'x', b'\x01' + good[1:],
                    good[:8] + bytes(4) + good[12:], good[:8] + b'\xff' * 4 + good[12:],
                    good[:12] + bytes(16) + good[28:],
                    good[:28] + b'../' + good[31:], good[:28] + b'\xff' + good[29:]):
            with self.assertRaises(CameraError):
                original.OriginalBlocks(RECORD, bad, original.DownloadEvidence())

    def test_reorder_exact_repeat_short_last_and_multiple_of_chunk(self):
        for size in (1, 1199, 1200, 1201, 2400, 2401):
            data = bytes(n % 251 for n in range(size))
            assembly = self.setup_blocks(data)
            parts = list(blocks(data))
            for part in reversed(parts):
                assembly.add(part)
            assembly.add(parts[-1][:24 + ((size - 1) % 1200) + 1])
            self.assertEqual(b''.join(assembly.transfer().chunks), data)
            self.assertEqual(assembly.evidence.repeats, 1)
            self.assertEqual(assembly.evidence.padded_last, size % 1200 != 0)

    def test_block_counts_and_indices_over_one_byte(self):
        data = bytes(1200 * 256 + 1)
        assembly = self.setup_blocks(data)
        for block in blocks(data):
            assembly.add(block)
        self.assertEqual(assembly.evidence.blocks, 257)
        self.assertEqual(b''.join(assembly.transfer().chunks), data)

    def test_reject_foreign_preview_bad_count_index_offset_length_padding_and_surplus(self):
        first, *_, last = list(blocks())
        for bad in (first[:23], first[:-1], last[:-1], last + b'\0', last[:-1] + b'x',
                    next(blocks(stamp=STAMP + 1)), next(blocks(file_type=2)),
                    *(first[:pos] + bytes([first[pos] ^ 1]) + first[pos + 1:] for pos in (12, 14, 16, 20))):
            with self.assertRaises(CameraError):
                self.setup_blocks().add(bad)

    def test_partial_conflicting_and_corrupt_data_never_produce_a_verified_original(self):
        parts = list(blocks())
        assembly = self.setup_blocks()
        assembly.add(parts[0])
        with self.assertRaises(CameraError) as err:
            assembly.transfer()
        self.assertEqual(err.exception.reason, Reason.INCOMPLETE)
        modified = parts[0][:70] + bytes([parts[0][70] ^ 1]) + parts[0][71:]
        with self.assertRaises(CameraError):
            assembly.add(modified)
        other = self.setup_blocks()
        for part in [modified, *parts[1:]]:
            other.add(part)
        with self.assertRaises(CameraError) as err:
            verify_original(RECORD, other.transfer())
        self.assertEqual(err.exception.reason, Reason.CHECKSUM)


class OriginalTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.enterContext(patch.object(relay, 'socket', side_effect=lambda *_: self.peer))
        self.enterContext(patch.object(relay, 'monotonic', self.clock))
        self.reset()

    def reset(self, *, expected=NAME, zone=None):
        self.peer = OriginalRelay(self.clock)
        identity = {'expected_original': expected} if zone is None else {'camera_zone': zone}
        with patch.object(IPv4Address, 'is_global', True):
            self.reader = relay.DL04Reader(UID, PASSWORD, relay=ADDRESS, listing=True, **identity)
        self.device = Device(UID, lambda: self.reader)

    def prepare_early_rejection(self, mode, rows):
        self.reset(zone=ZoneInfo('UTC') if mode == 'service' else None)
        self.peer.pages = [page(len(rows) + 1, *rows, ROW)]

    def attempt(self, reason, *, others=(), stage=Stage.DOWNLOAD):
        result = None
        with self.assertRaises(CameraError) as caught, ReadSession(self.device) as session:
            session.list_events(T, T + 40)
            result = session.dl04_original(STAMP, other_captures=others)
        self.assertEqual((caught.exception.stage, caught.exception.reason), (stage, reason))
        self.assertTrue(self.reader.evidence.local_closed)
        self.assertEqual(self.peer.closed, 1)
        self.assertEqual(self.reader.inventory, ())
        self.assertIsNone(self.reader._expected_original)
        return result

    def test_complete_reordered_fragmented_with_trailing_duplicate_and_transport_acks(self):
        m, = self.peer.meta
        self.peer.meta = [m[:7], m[7:]]
        first, *rest = self.peer.files
        self.peer.files = [*reversed(rest), first[:17], first[17:], first]
        image = self.attempt(Reason.UNCONFIRMED, stage=Stage.CLOSE)
        self.assertEqual((image.data, image.filename, image.recording), (HD, NAME, RECORD))
        self.assertEqual(image.sha256, hashlib.sha256(HD).hexdigest())
        self.assertEqual((image.width, image.height), (480, 240))
        self.assertEqual(self.peer.operations, [960, 8474, 0, 256, 960, 260, 262])
        self.assertEqual(self.peer.server.get_outbound_packets(), 0)
        stats = self.reader.download
        self.assertTrue(stats.metadata_acked and stats.data_acked and stats.padded_last)
        self.assertEqual((stats.blocks, stats.repeats), (len(rest) + 1, 1))
        summary = json.dumps([asdict(stats), asdict(self.reader.evidence)])
        for hidden in (NAME, str(STAMP), image.sha256, image.md5, PASSWORD, UID):
            self.assertNotIn(hidden, summary)

    def test_short_and_long_name_variants_complete_the_verified_transfer(self):
        for name, name_bytes in ((native_name(milliseconds='', extension='.JPG'), 28),
                                 (native_name(milliseconds='042', extension='.jPeG'), 33)):
            with self.subTest(name_bytes=name_bytes):
                self.reset(expected=name)
                body = metadata(name=name)
                self.peer.meta = [response(261, body)]
                image = self.attempt(Reason.UNCONFIRMED, stage=Stage.CLOSE)
                self.assertEqual((image.data, image.filename, image.recording), (HD, name, RECORD))
                self.assertEqual((len(body), self.reader.download.metadata_bytes),
                                 (28 + name_bytes, 28 + name_bytes))
                self.assertEqual(self.peer.operations, [960, 8474, 0, 256, 960, 260, 262])

    def test_rejected_metadata_and_names_never_send_bulk_request(self):
        cases = (
            ('appended_nul', metadata() + b'\0', Reason.INVALID, 'metadata_header'),
            ('high_byte', metadata(declared_length=256), Reason.INVALID, 'metadata_header'),
            ('parent_path', metadata(name='../x.jpg'), Reason.NOT_ORIGINAL, 'metadata_name'),
            ('non_jpeg', metadata(name='clip.mp4'), Reason.NOT_ORIGINAL, 'metadata_name'),
            ('non_ascii', metadata(name=b'\xff' + NAME.encode('ascii')[1:]),
             Reason.INVALID, 'metadata_encoding'),
        )
        for label, body, reason, check in cases:
            with self.subTest(case=label):
                self.reset()
                self.peer.meta = [response(261, body)]
                self.attempt(reason)
                self.assertNotIn(262, self.peer.operations)
                self.assertEqual(self.reader.download.rejected_at, check)

    def test_card_reference_rejects_extension_case_and_millisecond_differences(self):
        for label, name in (
            ('extension_case', NAME.replace('.jpg', '.JPG')),
            ('milliseconds', NAME.replace('_000_', '_001_')),
            ('missing_milliseconds', native_name(milliseconds='')),
        ):
            with self.subTest(case=label):
                self.reset(expected=NAME)
                self.peer.meta = [response(261, metadata(name=name))]
                self.attempt(Reason.IDENTITY)
                self.assertNotIn(262, self.peer.operations)
                self.assertEqual(self.reader.download.rejected_at, 'card_filename')

    def test_camera_zone_rejects_a_valid_name_for_another_sd_second(self):
        self.reset(zone=ZoneInfo('UTC'))
        name = native_name(stamp=STAMP + 1, milliseconds='', extension='.JPEG')
        self.peer.meta = [response(261, metadata(name=name))]
        self.attempt(Reason.IDENTITY)
        self.assertNotIn(262, self.peer.operations)
        self.assertEqual(self.reader.download.rejected_at, 'capture_second')

    def test_camera_zone_accepts_flagged_source_and_any_status_with_matching_name(self):
        for row in ((STAMP, 65535, 132, 1), (STAMP, 65535, 4, 2), (STAMP, 65535, 5, 0)):
            with self.subTest(row=row):
                self.reset(zone=ZoneInfo('UTC'))
                self.peer.pages = [page(1, row)]
                image = self.attempt(Reason.UNCONFIRMED, stage=Stage.CLOSE)
                self.assertEqual(image.recording.key, row)
                self.assertEqual(image.filename, NAME)
                self.assertEqual(self.peer.operations[-2:], [260, 262])
                request = next(control for control in self.peer.controls
                               if int.from_bytes(control[12:16], 'little') == 260)
                self.assertEqual(request[-2:], bytes((row[2], row[3])))

    def test_card_reference_accepts_flagged_source_and_preserves_the_raw_request(self):
        self.peer.pages = [page(1, (STAMP, 65535, 132, 1))]
        image = self.attempt(Reason.UNCONFIRMED, stage=Stage.CLOSE)
        self.assertEqual(image.recording, replace(RECORD, src_event=132))
        self.assertEqual(image.filename, NAME)
        self.assertEqual(self.peer.operations[-2:], [260, 262])
        request = next(control for control in self.peer.controls
                       if int.from_bytes(control[12:16], 'little') == 260)
        self.assertEqual(request[-2:], bytes((132, 1)))

    def test_one_attempt_per_binding_even_after_success(self):
        with self.assertRaises(CameraError) as err, ReadSession(self.device) as session:
            session.list_events(T, T + 40)
            session.dl04_original(STAMP, other_captures=())
            session.dl04_original(STAMP, other_captures=())
        self.assertEqual(err.exception.reason, Reason.CLOSED)
        self.assertEqual(self.peer.operations.count(260), 1)

    def test_same_second_collision_blocks_metadata_in_both_orders(self):
        collision = (STAMP, 60, 3, 0)
        for rows in ((ROW, collision), (collision, ROW)):
            with self.subTest(rows=rows):
                self.reset()
                self.peer.pages = [page(2, *rows)]
                self.attempt(Reason.IDENTITY)
                self.assertNotIn(260, self.peer.operations)
                self.assertNotIn(262, self.peer.operations)

    def test_reader_inventory_collision_is_independent_and_single_use(self):
        self.peer.pages = [page(2, ROW, (STAMP, 60, 3, 0))]
        with self.assertRaises(CameraError) as closed, ReadSession(self.device) as session:
            session.list_events(T, T + 40)
            for reason in (Reason.IDENTITY, Reason.CLOSED):
                with self.assertRaises(CameraError) as caught:
                    self.reader.original(RECORD)
                self.assertEqual((caught.exception.stage, caught.exception.reason),
                                 (Stage.DOWNLOAD, reason))
        self.assertEqual(closed.exception.reason, Reason.UNCONFIRMED)
        self.assertNotIn(260, self.peer.operations)
        self.assertNotIn(262, self.peer.operations)

    def test_early_session_rejection_closes_binding_before_a_second_read(self):
        for mode in ('card', 'service'):
            for name, rows, reason in EARLY_REJECTIONS:
                with self.subTest(mode=mode, case=name):
                    self.prepare_early_rejection(mode, rows)
                    with ReadSession(self.device) as session:
                        session.list_events(T, T + 40)
                        with self.assertRaises(CameraError) as first:
                            session.dl04_original(EARLY_BAD, other_captures=(STAMP,))
                        self.assertEqual((first.exception.stage, first.exception.reason),
                                         (Stage.DOWNLOAD, reason))
                        self.assertEqual(self.peer.closed, 1)
                        self.assertTrue(self.reader.evidence.local_closed)
                        self.assertEqual(self.reader.inventory, ())
                        with self.assertRaises(CameraError) as second:
                            session.dl04_original(STAMP, other_captures=(EARLY_BAD,))
                        self.assertEqual((second.exception.stage, second.exception.reason),
                                         (Stage.DOWNLOAD, Reason.CLOSED))
                    self.assertEqual((first.exception.stage, first.exception.reason),
                                     (Stage.DOWNLOAD, reason))
                    self.assertEqual(first.exception.__notes__,
                                     ['Camera stage=close reason=unconfirmed'])
                    self.assertEqual(self.peer.closed, 1)
                    self.assertEqual((self.peer.operations.count(260),
                                      self.peer.operations.count(262)), (0, 0))

    def test_early_session_rejection_preserves_primary_error_on_context_exit(self):
        for mode in ('card', 'service'):
            for name, rows, reason in EARLY_REJECTIONS:
                with self.subTest(mode=mode, case=name):
                    self.prepare_early_rejection(mode, rows)
                    with self.assertRaises(CameraError) as caught:
                        with ReadSession(self.device) as session:
                            session.list_events(T, T + 40)
                            session.dl04_original(EARLY_BAD, other_captures=(STAMP,))
                    self.assertEqual((caught.exception.stage, caught.exception.reason),
                                     (Stage.DOWNLOAD, reason))
                    self.assertEqual(caught.exception.__notes__,
                                     ['Camera stage=close reason=unconfirmed'])
                    self.assertTrue(self.reader.evidence.local_closed)
                    self.assertEqual(self.peer.closed, 1)
                    self.assertEqual(self.reader.inventory, ())
                    self.assertEqual((self.peer.operations.count(260),
                                      self.peer.operations.count(262)), (0, 0))

    def test_ambiguous_cloud_match_stops_before_metadata(self):
        self.attempt(Reason.AMBIGUOUS, others=(STAMP + 1,), stage=Stage.MATCH)
        self.assertNotIn(260, self.peer.operations)

    def test_unrelated_native_name_stops_before_bulk(self):
        self.peer.meta = [response(261, metadata(name=NAME.replace('000020', '000021')))]
        self.attempt(Reason.IDENTITY)
        self.assertNotIn(262, self.peer.operations)
        self.assertEqual(self.reader.download.rejected_at, 'card_filename')

    def test_zero_size_never_uses_reference_size(self):
        self.peer.meta = [response(261, metadata(b''))]
        self.attempt(Reason.INVALID)
        self.assertNotIn(262, self.peer.operations)
        self.assertEqual(self.reader.download.rejected_at, 'metadata_size')

    def test_unrequested_file_before_bulk_is_rejected(self):
        self.peer.meta = [self.peer.meta[0] + self.peer.files[0]]
        self.attempt(Reason.INVALID)
        self.assertNotIn(262, self.peer.operations)

    def test_stale_metadata_received_in_list_tail_cannot_authorize_download(self):
        self.peer.tail += self.peer.meta
        self.peer.meta = []
        self.attempt(Reason.TIMEOUT)
        self.assertNotIn(262, self.peer.operations)

    def test_data_timeout_sends_one_request_only(self):
        self.peer.files = []
        self.attempt(Reason.TIMEOUT)
        self.assertEqual(self.peer.operations.count(262), 1)

    def test_missing_final_block_is_incomplete(self):
        self.peer.files.pop()
        self.attempt(Reason.INCOMPLETE)

    def test_conflicting_repeat_after_full_coverage_is_rejected(self):
        first = self.peer.files[0]
        self.peer.files.append(first[:48] + bytes([first[48] ^ 1]) + first[49:])
        self.attempt(Reason.INVALID)

    def test_preview_with_matching_jpeg_and_checksum_is_rejected(self):
        self.peer.meta = [response(261, metadata(PREVIEW))]
        self.peer.files = data_frames(PREVIEW, file_type=2)
        self.attempt(Reason.NOT_ORIGINAL)
