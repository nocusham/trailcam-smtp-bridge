"""Use only synthetic JPEGs. Inspect the decoded attachment and the complete scene."""
from dataclasses import replace
from datetime import datetime
from io import BytesIO
import struct
import unittest
from unittest.mock import patch

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat

from trailcam_smtp_bridge.camera_telemetry import CameraObservation
from trailcam_smtp_bridge.cloud_image import validate_original
from trailcam_smtp_bridge.image_footer import FooterLine, _antenna, _battery, delivery_copy, footer_line
from trailcam_smtp_bridge.safe_diagnostics import (
    FooterOrientationError, FooterRenderError, FooterValidationError,
)


EXAMPLE = FooterLine('Cam', None, None, '26.11.2026 14:58:21 MEZ')

CORNER_RGB = {'red': (255, 0, 0), 'blue': (0, 0, 255), 'green': (0, 128, 0), 'yellow': (255, 255, 0)}


def original(size=(640, 480), background='white', orientation=1):
    width, height = size
    with Image.new('RGB', size, background) as scene, BytesIO() as data:
        draw = ImageDraw.Draw(scene)
        # Asymmetric corner markers and a last-row stripe expose a crop or rotation.
        draw.rectangle((0, 0, 47, 31), 'red')
        draw.rectangle((width - 32, 0, width - 1, 47), 'blue')
        draw.rectangle((0, height - 32, 63, height - 1), 'green')
        draw.rectangle((width - 48, height - 48, width - 1, height - 1), 'yellow')
        draw.line((0, height - 1, width - 1, height - 1), fill=(127, 127, 127))
        save_kwargs = {'quality': 95, 'subsampling': 0}
        if orientation is not None:
            exif = Image.Exif()
            exif[274] = orientation
            save_kwargs['exif'] = exif
        scene.save(data, 'JPEG', **save_kwargs)
        return data.getvalue(), 'jpg', width, height, 'capture.jpg'


def simulated_header(width, height, *, orientation=None, tag_type=3):
    """A JPEG header with real dimensions and EXIF orientation but no scan data.

    Geometry checks run before load(), so this exercises them without allocating
    the full pixel buffer. tag_type selects the TIFF field type of tag 274.
    """
    out = BytesIO()
    out.write(b'\xff\xd8')
    app0 = b'JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
    out.write(b'\xff\xe0' + struct.pack('>H', len(app0) + 2) + app0)
    if orientation is not None:
        tiff = b'II' + struct.pack('<H', 42) + struct.pack('<I', 8)
        if tag_type == 3:
            value, count = struct.pack('<H', orientation) + b'\x00\x00', 1
        elif tag_type == 2:
            value, count = orientation, len(orientation)
        else:
            raise ValueError('unsupported tag type')
        entry = struct.pack('<HHI', 274, tag_type, count) + value
        ifd = struct.pack('<H', 1) + entry + struct.pack('<I', 0)
        exif = b'Exif\x00\x00' + tiff + ifd
        out.write(b'\xff\xe1' + struct.pack('>H', len(exif) + 2) + exif)
    sof = struct.pack('>BHHB', 8, height, width, 3) + b'\x01\x11\x00\x02\x11\x00\x03\x11\x00'
    out.write(b'\xff\xc0' + struct.pack('>H', len(sof) + 2) + sof)
    out.write(b'\xff\xd9')
    return out.getvalue()


def _exif_bytes(orientation):
    exif = Image.Exif()
    exif[274] = orientation
    return exif.tobytes()


def ambiguous_exif():
    """One orientation field carrying two values (6 and 3); Pillow warns on read."""
    return b"Exif\0\0II" + struct.pack("<HIHHHIHHI", 42, 8, 1, 274, 3, 2, 6, 3, 0)


def truncated_exif():
    """A valid orientation field with its final bytes cut off; Pillow warns on read."""
    return _exif_bytes(6)[:-7]


def ifd0_exif_block(endian, entries, *, ifd0_offset=8, ifd1_entries=None):
    """Raw EXIF bytes with explicit IFD0 entries for structural orientation tests.

    Each entry is a (tag, type, count, value) tuple stored with its value inline.
    ifd1_entries adds a thumbnail IFD whose orientation must not count as a
    duplicate of the main image. ifd0_offset moves IFD0 away from offset 8.
    """
    order = b'II' if endian == '<' else b'MM'
    header = order + struct.pack(endian + 'HI', 42, ifd0_offset)
    header += b'\x00' * (ifd0_offset - 8)

    def ifd(items, next_offset):
        out = struct.pack(endian + 'H', len(items))
        out += b''.join(struct.pack(endian + 'HHIHH', tag, kind, count, value, 0)
                        for tag, kind, count, value in items)
        return out + struct.pack(endian + 'I', next_offset)

    if ifd1_entries is None:
        body = ifd(entries, 0)
    else:
        ifd1_offset = ifd0_offset + 2 + 12 * len(entries) + 4
        body = ifd(entries, ifd1_offset) + ifd(ifd1_entries, 0)
    return b'Exif\x00\x00' + header + body


def _xmp_packet(orientation):
    return (b'<x:xmpmeta xmlns:x="adobe:ns:meta/">'
            b'<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">'
            b'<rdf:Description xmlns:tiff="http://ns.adobe.com/tiff/1.0/" tiff:Orientation="'
            + str(orientation).encode() + b'"/></rdf:RDF></x:xmpmeta>')


def _with_xmp(jpeg, orientation):
    """Insert an XMP APP1 segment carrying tiff:Orientation right after SOI."""
    segment = b'http://ns.adobe.com/xap/1.0/\x00' + _xmp_packet(orientation)
    return jpeg[:2] + b'\xff\xe1' + struct.pack('>H', len(segment) + 2) + segment + jpeg[2:]


def raw_exif_jpeg(exif_bytes=None, *, xmp_orientation=None, size=(640, 480)):
    """A real, fully decodable JPEG with corner markers, raw EXIF bytes and optional XMP."""
    width, height = size
    with Image.new('RGB', size, 'white') as scene, BytesIO() as data:
        draw = ImageDraw.Draw(scene)
        draw.rectangle((0, 0, 47, 31), 'red')
        draw.rectangle((width - 32, 0, width - 1, 47), 'blue')
        draw.rectangle((0, height - 32, 63, height - 1), 'green')
        draw.rectangle((width - 48, height - 48, width - 1, height - 1), 'yellow')
        save_kwargs = {'quality': 95, 'subsampling': 0}
        if exif_bytes is not None:
            save_kwargs['exif'] = exif_bytes
        scene.save(data, 'JPEG', **save_kwargs)
        jpeg = data.getvalue()
    if xmp_orientation is not None:
        jpeg = _with_xmp(jpeg, xmp_orientation)
    return jpeg, 'jpg', width, height, 'capture.jpg'


def _average(image, box):
    r = g = b = n = 0
    for y in range(box[1], box[3]):
        for x in range(box[0], box[2]):
            pixel = image.getpixel((x, y))
            r, g, b, n = r + pixel[0], g + pixel[1], b + pixel[2], n + 1
    return r // n, g // n, b // n


def scene_corners(decoded, scene_width, scene_height):
    """Classify the four scene corners above the strip by nearest reference color."""
    boxes = ((4, 4, 14, 14), (scene_width - 14, 4, scene_width - 4, 14),
             (4, scene_height - 14, 14, scene_height - 4),
             (scene_width - 14, scene_height - 14, scene_width - 4, scene_height - 4))
    names = []
    for box in boxes:
        pixel = _average(decoded, box)
        name = min(CORNER_RGB, key=lambda k: sum((a - b) ** 2 for a, b in zip(pixel, CORNER_RGB[k])))
        distance = sum((a - b) ** 2 for a, b in zip(pixel, CORNER_RGB[name])) ** .5
        if distance > 90:
            raise AssertionError(f'corner {pixel} matches no reference color')
        names.append(name)
    return tuple(names)


class FooterTests(unittest.TestCase):
    def test_exact_capture_time_and_zone_across_both_clock_changes(self):
        for utc, zone, expected in (
            ('2026-03-29T00:59:59', 'Europe/Berlin', '29.03.2026 01:59:59 MEZ'),
            ('2026-03-29T01:00:00', 'Europe/Berlin', '29.03.2026 03:00:00 MESZ'),
            ('2026-10-25T00:30:00', 'Europe/Berlin', '25.10.2026 02:30:00 MESZ'),
            ('2026-10-25T01:30:00', 'Europe/Berlin', '25.10.2026 02:30:00 MEZ'),
            ('2026-07-14T21:40:00', 'Asia/Kathmandu', '15.07.2026 03:25:00 +0545'),
            ('2026-01-01T04:30:00', 'America/New_York', '31.12.2025 23:30:00 EST'),
        ):
            event = dict(et_utc=int(datetime.fromisoformat(utc + 'Z').timestamp()), battery=87)
            with self.subTest(utc=utc, zone=zone):
                self.assertEqual(footer_line('Cam_1', event, zone).text,
                                 f'Cam_1 | - | BAT 87% | SIG - | {expected}')

    def test_only_integer_event_battery_and_capture_time(self):
        for value in (0, 1, 100, -1, 101, False, True, 83.0, '83', None, [], {}):
            event = {'et_utc': 1, 'battery': value}
            expected = f'{value}%' if type(value) is int and value in (0, 1, 100) else '-'
            with self.subTest(value=value):
                self.assertEqual(footer_line('Test', event, 'UTC').text,
                                 f'Test | - | BAT {expected} | SIG - | 01.01.1970 00:00:01 UTC')
        self.assertIn(' | - | BAT - | ', footer_line('Test', {'et_utc': 1}, 'UTC').text)
        for stamp in (None, 0, True, '1', 4102444801):
            with self.assertRaises(FooterRenderError):
                footer_line('Test', {'et_utc': stamp}, 'UTC')

    def test_trigger_label_comes_from_the_stored_sd_event_code(self):
        stamp = int(datetime.fromisoformat('2026-01-15T13:52:05Z').timestamp())
        for code, expected in ((4, 'PIR'), (3, 'WAKE'), (5, '5'), (0, '0'), (127, '127'),
                               (None, '-'), (128, '-'), (-1, '-'), (True, '-'), ('4', '-'), (4.0, '-')):
            with self.subTest(code=code):
                line = footer_line('Cam_1', {'et_utc': stamp, 'sd_event_type': code}, 'UTC')
                self.assertEqual(line.trigger, expected)
                self.assertEqual(line.text,
                                 f'Cam_1 | {expected} | BAT - | SIG - | 15.01.2026 13:52:05 UTC')
        self.assertEqual(footer_line('Cam_1', {'et_utc': stamp}, 'UTC').trigger, '-')

    def test_device_signal_is_a_dated_raw_code_independent_of_photo_time_and_battery(self):
        event = dict(et_utc=1, battery=56, signal=4)
        for value in (0, 3, 255, -1, 256, True, False, 2.0, '3', [], None):
            with self.subTest(value=value):
                reading = CameraObservation('Cloud name', value, 3600)
                line = footer_line('Test', event, 'UTC', reading)
                code = str(value) if type(value) is int and 0 <= value <= 255 else '-'
                self.assertEqual(line.text, f'Test | - | BAT 56% | SIG {code} | 01.01.1970 00:00:01 UTC')
        for reading in (None, CameraObservation(None, 3, 0), CameraObservation(None, 3, True)):
            self.assertIsNone(footer_line('Test', event, 'UTC', reading).signal)

    def test_battery_outline_terminal_and_proportional_fill(self):
        empty = _battery(100, 0)
        self.assertEqual(_battery(100, None).tobytes(), empty.tobytes())
        self.assertEqual(empty.getpixel((0, 50)), 255)
        self.assertEqual(empty.getpixel((empty.width - 1, 50)), 255)
        self.assertEqual(empty.getpixel((empty.width // 2, 50)), 0)
        full = ImageChops.difference(empty, _battery(100, 100)).getbbox()
        for value in (1, 25, 50, 87, 99):
            delta = ImageChops.difference(empty, _battery(100, value))
            left, top, right, bottom = delta.getbbox()
            self.assertEqual((left, top, bottom), (full[0], full[1], full[3]))
            self.assertAlmostEqual((right - left) / (full[2] - full[0]), value / 100, delta=.01)

    def test_icons_and_numeric_readings_survive_jpeg_encoding(self):
        source = original()

        def strip(battery, signal):
            data = delivery_copy(source, replace(EXAMPLE, battery=battery, signal=signal))[0]
            with Image.open(BytesIO(data)) as decoded:
                return decoded.crop((0, 480, 640, 512)).convert('L')

        one = strip(30, 2)
        other = strip(30, 3)
        # A fixed antenna must look identical for different one-digit signal codes.
        diff = ImageChops.difference(one, other).point(lambda v: 255 if v > 50 else 0)
        left, _, right, _ = diff.getbbox()
        self.assertLess(right - left, 16)
        # Subtract a control with blank icons of the same size. Both symbols
        # must leave independently visible ink in the encoded attachment.
        end = 0
        for symbol in (_battery, _antenna):
            def blank(*args):
                return Image.new('L', symbol(*args).size)

            with patch('trailcam_smtp_bridge.image_footer.' + symbol.__name__, side_effect=blank):
                control = strip(30, 2)
            delta = ImageChops.difference(one, control).point(lambda v: 255 if v > 100 else 0)
            x, y, x1, y1 = delta.getbbox()
            self.assertTrue(end < x < x1 <= left)
            self.assertGreaterEqual(x1 - x, 18)
            self.assertGreaterEqual(y1 - y, 12)
            end = x1
        self.assertNotEqual(strip(None, None).tobytes(), strip(0, 0).tobytes())
        self.assertNotEqual(strip(0, None).tobytes(), strip(0, 0).tobytes())

    def test_day_night_geometry_readability_and_quality(self):
        for size, background, alias in (
            ((640, 480), 'white', 'testkamera'),
            ((640, 480), 'black', 'W' * 64),
            ((1280, 720), 'gray', 'Wm_01234' * 8),
            ((5120, 2880), 'white', 'W' * 64),
            ((5120, 2880), 'black', 'testkamera'),
        ):
            with self.subTest(size=size, background=background, alias_length=len(alias)):
                width, height = size
                source = original(size, background)
                line = replace(EXAMPLE, alias=alias, battery=100, signal=255)
                with patch.object(ImageFont, 'truetype', wraps=ImageFont.truetype) as loader:
                    data, ext, w, h, name = delivery_copy(source, line)
                self.assertIsInstance(loader.call_args.args[0], BytesIO)
                self.assertEqual((ext, w, name), ('jpg', width, source[4]))
                self.assertTrue(width * .04 <= h - height <= width * .06)
                self.assertEqual(validate_original(data), ('jpg', width, h))
                with Image.open(BytesIO(source[0])) as before, Image.open(BytesIO(data)) as after:
                    self.assertIsNone(after.getexif().get(274))
                    scene = after.crop((0, 0, w, height))
                    diff = ImageChops.difference(before, scene)
                    self.assertLess(max(ImageStat.Stat(diff).mean), 1.0)
                    self.assertLess(max(peak for _, peak in diff.getextrema()), 18)
                    strip = after.crop((0, height, w, h)).convert('L')
                    self.assertEqual(strip.getextrema(), (0, 255))
                    x0, y0, x1, y1 = strip.point(lambda v: 255 if v > 100 else 0).getbbox()
                    self.assertGreaterEqual(min(x0, w - x1), width // 60)
                    self.assertGreaterEqual(min(y0, h - height - y1), width // 120)
                    self.assertGreaterEqual(y1 - y0, width // 48)
                    self.assertGreater(x1 - x0, width * .65)
                    self.assertAlmostEqual(x0, w - x1, delta=width // 100)

    def test_grayscale_night_image_includes_partial_edge_blocks(self):
        size = (641, 481)
        with Image.linear_gradient('L').resize(size) as scene, BytesIO() as data:
            scene.save(data, 'JPEG')
            src = data.getvalue(), 'jpg', *size, 'night.jpg'
        copy = delivery_copy(src, EXAMPLE)
        self.assertEqual(validate_original(copy[0]), ('jpg', 641, 513))
        with Image.open(BytesIO(copy[0])) as jpeg:
            self.assertLess(max(jpeg.getpixel((0, 0))), 5)
            self.assertGreater(min(jpeg.getpixel((640, 480))), 250)

    def test_exif_orientation_corner_matrix_and_upright_strip(self):
        # Independently fixed expectations, not derived from the production transpose map.
        # Corners refer to the scene above the footer strip.
        expectations = {
            None: ((640, 512), ('red', 'blue', 'green', 'yellow')),
            1: ((640, 512), ('red', 'blue', 'green', 'yellow')),
            2: ((640, 512), ('blue', 'red', 'yellow', 'green')),
            3: ((640, 512), ('yellow', 'green', 'blue', 'red')),
            4: ((640, 512), ('green', 'yellow', 'red', 'blue')),
            5: ((480, 665), ('red', 'green', 'blue', 'yellow')),
            6: ((480, 665), ('green', 'red', 'yellow', 'blue')),
            7: ((480, 665), ('yellow', 'blue', 'green', 'red')),
            8: ((480, 665), ('blue', 'yellow', 'red', 'green')),
        }
        for orientation, ((width, height), corners) in expectations.items():
            with self.subTest(orientation=orientation):
                data, ext, w, h, name = delivery_copy(original(orientation=orientation), EXAMPLE)
                self.assertEqual((ext, w, h, name), ('jpg', width, height, 'capture.jpg'))
                with Image.open(BytesIO(data)) as decoded:
                    self.assertEqual(decoded.size, (width, height))
                    # No orientation tag and no synthetic private EXIF fields survive.
                    self.assertIsNone(decoded.getexif().get(274))
                    self.assertEqual(len(decoded.getexif()), 0)
                    scene_width = 640 if width == 640 else 480
                    scene_height = 480 if width == 640 else 640
                    self.assertEqual(scene_corners(decoded, scene_width, scene_height), corners)
                    # The full scene is preserved and the strip sits upright below it.
                    strip = decoded.crop((0, scene_height, width, height)).convert('L')
                    self.assertEqual(strip.getextrema(), (0, 255))

    def test_rotated_grayscale_image_with_odd_dimensions(self):
        size = (641, 481)
        with Image.linear_gradient('L').resize(size) as scene, BytesIO() as data:
            exif = Image.Exif()
            exif[274] = 6
            scene.save(data, 'JPEG', exif=exif)
            src = data.getvalue(), 'jpg', *size, 'night.jpg'
        copy = delivery_copy(src, EXAMPLE)
        # Orientation 6 swaps the odd dimensions; the strip follows the oriented width.
        self.assertEqual(validate_original(copy[0]), ('jpg', 481, 666))
        with Image.open(BytesIO(copy[0])) as jpeg:
            self.assertIsNone(jpeg.getexif().get(274))
            self.assertEqual(jpeg.mode, 'RGB')

    def test_orientation_conflicts_stop_before_encoding(self):
        # Valid orientations 1..8 are accepted and normalized.
        for value in range(1, 9):
            with self.subTest(valid=value):
                data, ext, _, _, _ = delivery_copy(original(orientation=value), EXAMPLE)
                self.assertEqual(ext, 'jpg')
        # Out-of-range integers are rejected before any encoding.
        for value in (0, 9, 300):
            with self.subTest(value=value), \
                    patch('trailcam_smtp_bridge.image_footer._encode') as encode:
                with self.assertRaises(FooterOrientationError):
                    delivery_copy(original(orientation=value), EXAMPLE)
                encode.assert_not_called()
        # A single field with two values is ambiguous and refused before encoding.
        with patch('trailcam_smtp_bridge.image_footer._encode') as encode:
            with self.assertRaises(FooterOrientationError):
                delivery_copy(raw_exif_jpeg(ambiguous_exif()), EXAMPLE)
            encode.assert_not_called()
        # A truncated EXIF entry is a recognizable read error, refused before encoding.
        with patch('trailcam_smtp_bridge.image_footer._encode') as encode:
            with self.assertRaises(FooterOrientationError):
                delivery_copy(raw_exif_jpeg(truncated_exif()), EXAMPLE)
            encode.assert_not_called()
        # A non-integer EXIF field type read from a real header is also refused.
        with patch('trailcam_smtp_bridge.image_footer._encode') as encode:
            with self.assertRaises(FooterOrientationError):
                delivery_copy((simulated_header(640, 480, orientation=b'6\x00', tag_type=2),
                               'jpg', 640, 480, 'capture.jpg'), EXAMPLE)
            encode.assert_not_called()
        # Unsuitable value types (string, float, bool) are never coerced to an int.
        for bad in ('6', 6.0, True, False):
            with self.subTest(value=bad), \
                    patch.object(Image.Exif, 'get', return_value=bad), \
                    patch('trailcam_smtp_bridge.image_footer._encode') as encode:
                with self.assertRaises(FooterOrientationError):
                    delivery_copy(original(), EXAMPLE)
                encode.assert_not_called()
        # A simulated EXIF read error surfaces as a clean orientation failure.
        with patch.object(Image.Exif, 'load', side_effect=ValueError('private')), \
                patch('trailcam_smtp_bridge.image_footer._encode') as encode:
            with self.assertRaises(FooterOrientationError) as context:
                delivery_copy(original(), EXAMPLE)
            encode.assert_not_called()
            self.assertNotIn('private', str(context.exception))

    def test_duplicate_and_unreadable_ifd0_orientation_entries_stop_before_encoding(self):
        # Pillow keeps only the first of two separate tag-274 entries in IFD0 and
        # silently skips entries with count=0 or an unknown type. All of these must
        # fail before any transposition or encoding, in both byte orders.
        cases = (
            ((274, 3, 1, 6), (274, 3, 1, 3)),
            ((274, 3, 1, 3), (274, 3, 1, 6)),
            ((274, 3, 1, 6), (274, 3, 1, 9)),
            ((274, 3, 0, 0),),
            ((274, 42, 1, 6),),
            # A non-scalar IFD-pointer type that Pillow would misread as int 6.
            ((274, 13, 1, 6),),
        )
        for endian in ('<', '>'):
            for entries in cases:
                with self.subTest(endian=endian, entries=entries), \
                        patch('trailcam_smtp_bridge.image_footer._encode') as encode, \
                        patch.object(Image.Image, 'transpose') as transpose:
                    with self.assertRaises(FooterOrientationError):
                        delivery_copy(raw_exif_jpeg(ifd0_exif_block(endian, entries)), EXAMPLE)
                    encode.assert_not_called()
                    transpose.assert_not_called()
        # A genuinely missing tag stays allowed and leaves the scene unchanged.
        missing = ifd0_exif_block('<', ((271, 2, 2, 0),))
        data, _, w, h, _ = delivery_copy(raw_exif_jpeg(missing), EXAMPLE)
        self.assertEqual((w, h), (640, 512))
        with Image.open(BytesIO(data)) as decoded:
            self.assertEqual(scene_corners(decoded, 640, 480),
                             ('red', 'blue', 'green', 'yellow'))
        # A valid main image with a separately oriented IFD1 thumbnail is not a duplicate.
        preview = ifd0_exif_block('<', ((274, 3, 1, 6),), ifd1_entries=((274, 3, 1, 3),))
        data, _, w, h, _ = delivery_copy(raw_exif_jpeg(preview), EXAMPLE)
        self.assertEqual((w, h), (480, 665))
        with Image.open(BytesIO(data)) as decoded:
            self.assertEqual(scene_corners(decoded, 480, 640),
                             ('green', 'red', 'yellow', 'blue'))
        # A real IFD0 offset other than 8 is honoured in both byte orders.
        for endian, value, corners in (('<', 6, ('green', 'red', 'yellow', 'blue')),
                                       ('>', 8, ('blue', 'yellow', 'red', 'green'))):
            with self.subTest(endian=endian, offset=16):
                shifted = ifd0_exif_block(endian, ((274, 3, 1, value),), ifd0_offset=16)
                data, _, w, h, _ = delivery_copy(raw_exif_jpeg(shifted), EXAMPLE)
                self.assertEqual((w, h), (480, 665))
                with Image.open(BytesIO(data)) as decoded:
                    self.assertEqual(scene_corners(decoded, 480, 640), corners)

    def test_xmp_orientation_is_ignored_and_real_exif_tag_decides(self):
        # XMP alone never rotates or blocks the copy when the EXIF tag is absent.
        for xmp_value in (6, 0):
            with self.subTest(xmp_only=xmp_value):
                data, _, w, h, _ = delivery_copy(
                    raw_exif_jpeg(None, xmp_orientation=xmp_value), EXAMPLE)
                self.assertEqual((w, h), (640, 512))
        # A present, valid EXIF tag decides alone, even against a conflicting XMP value.
        data, _, w, h, _ = delivery_copy(
            raw_exif_jpeg(_exif_bytes(3), xmp_orientation=6), EXAMPLE)
        self.assertEqual((w, h), (640, 512))
        with Image.open(BytesIO(data)) as decoded:
            self.assertEqual(scene_corners(decoded, 640, 480),
                             ('yellow', 'green', 'blue', 'red'))
        # Other EXIF fields beside a valid orientation do not change the outcome.
        exif = Image.Exif()
        exif[274] = 6
        exif[271] = 'SyntheticMake'
        exif[272] = 'SyntheticModel'
        data, _, w, h, _ = delivery_copy(raw_exif_jpeg(exif.tobytes()), EXAMPLE)
        self.assertEqual((w, h), (480, 665))

    def test_copy_carries_no_exif_or_xmp_and_original_is_unchanged(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[271] = 'SyntheticMake'
        source = raw_exif_jpeg(exif.tobytes(), xmp_orientation=6)
        before = source[0]
        data, _, w, h, _ = delivery_copy(source, EXAMPLE)
        self.assertEqual((w, h), (480, 665))
        with Image.open(BytesIO(data)) as decoded:
            self.assertEqual(len(decoded.getexif()), 0)
            self.assertIsNone(decoded.info.get('exif'))
            self.assertIsNone(decoded.info.get('XML:com.adobe.xmp'))
            self.assertIsNone(decoded.info.get('xmp'))
        self.assertEqual(source[0], before)

    def test_canvas_limit_and_unreadably_narrow_image_stop_before_allocation(self):
        # 12000x5000 at orientation 1 needs 12000x5615 = 67.38 MP > 66 MP, so the
        # footer route fails on a valid header before any large canvas exists.
        wide = simulated_header(12000, 5000, orientation=1)
        with patch.object(Image, 'new') as allocate:
            with self.assertRaises(FooterRenderError):
                delivery_copy((wide, 'jpg', 12000, 5000, 'test.jpg'), EXAMPLE)
            allocate.assert_not_called()
        # Unreadably narrow images stay refused before allocation.
        for w, h in ((60000, 50), (100, 80)):
            with self.subTest(width=w), patch.object(Image, 'new') as allocate:
                with self.assertRaises(FooterRenderError):
                    delivery_copy((simulated_header(w, h), 'jpg', w, h, 'test.jpg'), EXAMPLE)
                allocate.assert_not_called()

    def test_footer_copy_pixel_limit_exact_boundary_before_transpose(self):
        # 640x480 at orientation 6 yields a 480x665 = 319200 pixel copy.
        source = original(orientation=6)
        with patch('trailcam_smtp_bridge.image_footer.MAX_FOOTER_PIXELS', 319200):
            data, _, w, h, _ = delivery_copy(source, EXAMPLE)
            self.assertEqual((w, h), (480, 665))
        # One pixel less must fail before transposition or canvas allocation.
        with patch('trailcam_smtp_bridge.image_footer.MAX_FOOTER_PIXELS', 319199), \
                patch.object(Image.Image, 'transpose') as transpose, \
                patch.object(Image, 'new') as allocate:
            with self.assertRaises(FooterRenderError):
                delivery_copy(source, EXAMPLE)
            transpose.assert_not_called()
            allocate.assert_not_called()
        # The reverse direction: a raw portrait rotates to a wider oriented scene.
        # 480x640 at orientation 6 yields a 640x512 = 327680 pixel copy.
        portrait = original(size=(480, 640), orientation=6)
        with patch('trailcam_smtp_bridge.image_footer.MAX_FOOTER_PIXELS', 327680):
            data, _, w, h, _ = delivery_copy(portrait, EXAMPLE)
            self.assertEqual((w, h), (640, 512))
        with patch('trailcam_smtp_bridge.image_footer.MAX_FOOTER_PIXELS', 327679), \
                patch.object(Image.Image, 'transpose') as transpose:
            with self.assertRaises(FooterRenderError):
                delivery_copy(portrait, EXAMPLE)
            transpose.assert_not_called()

    def test_footer_copy_limit_rechecked_when_decoding_the_encoded_copy(self):
        # The pre-allocation geometry passes at the real 66 MP limit, but the
        # independent re-decode of the encoded copy enforces its own boundary.
        source = original(orientation=6)  # 480x665 = 319200 pixel copy
        with patch('trailcam_smtp_bridge.cloud_image.MAX_FOOTER_PIXELS', 319199):
            with self.assertRaises(FooterValidationError):
                delivery_copy(source, EXAMPLE)
        with patch('trailcam_smtp_bridge.cloud_image.MAX_FOOTER_PIXELS', 319200):
            data, _, w, h, _ = delivery_copy(source, EXAMPLE)
            self.assertEqual((w, h), (480, 665))

    def test_wrong_bytes_dimensions_scene_or_strip_are_rejected_after_encoding(self):
        source = original()
        other_scene = delivery_copy(original(background='black'), EXAMPLE)[0]
        other_strip = delivery_copy(source, replace(EXAMPLE, alias='Bar'))[0]
        for invalid in (b'not a JPEG', source[0], original((639, 512))[0], other_scene, other_strip):
            with patch('trailcam_smtp_bridge.image_footer._encode', return_value=invalid):
                with self.assertRaises(FooterValidationError):
                    delivery_copy(source, EXAMPLE)

    def test_english_capture_time_preserves_compact_markers_and_missing_values(self):
        event = {'et_utc': int(datetime.fromisoformat('2026-01-15T13:52:05Z').timestamp()), 'battery': 87}
        observation = CameraObservation('Cloud name', 3, event['et_utc'] + 60)
        line = footer_line('Cam_1', event, 'Europe/Berlin', observation, mail_language='en')
        self.assertEqual(line.text, 'Cam_1 | - | BAT 87% | SIG 3 | 2026-01-15 14:52:05 CET')
        summer = dict(event, et_utc=int(datetime.fromisoformat('2026-07-15T13:52:05Z').timestamp()))
        self.assertTrue(footer_line('Cam_1', summer, 'Europe/Berlin', mail_language='en').text.endswith(
            '2026-07-15 15:52:05 CEST'))
        missing = footer_line('Cam_1', {'et_utc': event['et_utc']}, 'UTC', mail_language='en')
        self.assertEqual(missing.text, 'Cam_1 | - | BAT - | SIG - | 2026-01-15 13:52:05 UTC')
