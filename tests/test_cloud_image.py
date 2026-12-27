import struct
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image, ImageFile
from trailcam_smtp_bridge.cloud_image import (
    FORMATS, ImageError, checked_url, fetch_image, public_address, select_latest,
    validate_footer_copy, validate_image, validate_original, validate_video_jpeg,
)


MOCK_ADDRESS = '192.0.2.1'  # TEST-NET-1, used only with mocked DNS and HTTP.


def fixture(fmt='JPEG'):
    buffer = BytesIO()
    Image.new('RGB', (12, 8), 'green').save(buffer, format=fmt)
    return buffer.getvalue()


def simulated_header(width, height):
    """A JPEG header with real dimensions but no scan data for geometry checks."""
    out = BytesIO()
    out.write(b'\xff\xd8')
    app0 = b'JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00'
    out.write(b'\xff\xe0' + struct.pack('>H', len(app0) + 2) + app0)
    sof = struct.pack('>BHHB', 8, height, width, 3) + b'\x01\x11\x00\x02\x11\x00\x03\x11\x00'
    out.write(b'\xff\xc0' + struct.pack('>H', len(sof) + 2) + sof)
    out.write(b'\xff\xd9')
    return out.getvalue()


class CloudImageTests(unittest.IsolatedAsyncioTestCase):
    def test_accept_arbitrary_http_and_https_origins(self):
        for url in ('http://example.invalid/a%2Fb?sig=a%2B',
                    'https://new.example.invalid:8443/image'):
            self.assertEqual(str(checked_url(url)), url)
        for bad in ('file:///tmp/a', 'http://user:secret@example.invalid/a',
                    'https://example.invalid/a#private'):
            with self.assertRaises(ImageError):
                checked_url(bad)

    def test_public_dns_guard(self):
        for addr in ('127.0.0.1', '10.0.0.1', '169.254.169.254', '::1',
                     '::ffff:192.168.1.1', '224.0.0.1'):
            with patch('socket.getaddrinfo', return_value=[(0, 0, 0, '', (addr, 80))]):
                with self.assertRaises(ImageError):
                    public_address('test.invalid', 80)
        with patch('socket.getaddrinfo', return_value=[(0, 0, 0, '', ('8.8.8.8', 80))]):
            self.assertEqual(public_address('test.invalid', 80), '8.8.8.8')

    def test_select_own_latest(self):
        items = [{'uid': 'own', 'et_utc': 1}, {'uid': 'other', 'et_utc': 3},
                 {'uid': 'own', 'et_utc': 2}]
        self.assertEqual(select_latest(items, 'own'), items[2])
        with self.assertRaises(ImageError):
            select_latest(items + [items[2]], 'own')

    def test_actual_image_decode(self):
        for fmt, extension in FORMATS.items():
            with self.subTest(format=fmt):
                self.assertEqual(validate_image(fixture(fmt)), (extension, 12, 8))
        for bad in (b'<html>error</html>', bytes.fromhex('ffd8ffe00002ffd9'), fixture()[:100]):
            with self.assertRaises(ImageError):
                validate_image(bad)
        with patch('trailcam_smtp_bridge.cloud_image.MAX_PIXELS', 10):
            with self.assertRaises(ImageError):
                validate_image(fixture())

    def test_jpeg_only_sends_no_other_format_to_pillow(self):
        with patch.object(Image, 'open', wraps=Image.open) as open_image:
            self.assertEqual(validate_original(fixture()), ('jpg', 12, 8))
            self.assertEqual([call.kwargs['formats'] for call in open_image.call_args_list],
                             [('JPEG',), ('JPEG',)])
        with self.assertRaises(ImageError):
            validate_original(fixture('PNG'))

    def assert_pixel_boundary(self, validate, width, height):
        """The limit is inclusive and enforced on the header before full decoding."""
        # Exactly at the limit the header check passes and verify() is reached.
        with patch.object(ImageFile.ImageFile, 'verify') as verify:
            with self.assertRaises(ImageError):
                validate(simulated_header(width, height))
            verify.assert_called()
        # One row more is rejected at the header check before verify() or load().
        with patch.object(ImageFile.ImageFile, 'verify') as verify, \
                patch.object(ImageFile.ImageFile, 'load') as load:
            with self.assertRaises(ImageError):
                validate(simulated_header(width, height + 1))
            verify.assert_not_called()
            load.assert_not_called()

    def test_split_pixel_limits_are_inclusive_and_checked_before_decode(self):
        # Generic cloud images and video-derived JPEGs keep the 40 MP limit.
        self.assert_pixel_boundary(validate_image, 8000, 5000)
        self.assert_pixel_boundary(validate_video_jpeg, 8000, 5000)
        # Native SD photo originals may reach 60 MP.
        self.assert_pixel_boundary(validate_original, 10000, 6000)
        # Only the internally rendered footer copy may reach 66 MP.
        self.assert_pixel_boundary(validate_footer_copy, 11000, 6000)

    def test_sd_original_above_60mp_is_refused_even_below_66mp(self):
        # 66 MP is never an input limit: the SD original checker refuses it while
        # the footer-copy checker accepts the same geometry.
        data = simulated_header(11000, 6000)
        with patch.object(ImageFile.ImageFile, 'verify') as verify:
            with self.assertRaises(ImageError):
                validate_original(data)
            verify.assert_not_called()
        with patch.object(ImageFile.ImageFile, 'verify') as verify:
            with self.assertRaises(ImageError):
                validate_footer_copy(data)
            verify.assert_called()

    def test_limits_are_inclusive_at_a_small_local_boundary(self):
        # A real 12x8 = 96 pixel image pins the exact comparison for each caller.
        data = fixture()
        for validate, constant in ((validate_image, 'MAX_PIXELS'),
                                   (validate_video_jpeg, 'MAX_PIXELS'),
                                   (validate_original, 'MAX_SD_PIXELS'),
                                   (validate_footer_copy, 'MAX_FOOTER_PIXELS')):
            with self.subTest(validate=validate.__name__):
                with patch(f'trailcam_smtp_bridge.cloud_image.{constant}', 96):
                    self.assertEqual(validate(data)[1:], (12, 8))
                with patch(f'trailcam_smtp_bridge.cloud_image.{constant}', 95):
                    with self.assertRaises(ImageError):
                        validate(data)

    async def test_http_download_valid_content_and_no_overwrite(self):
        item = {'et_utc': 2, 'img_url': 'http://new.example.invalid/a?sig=a%2B'}
        payload = fixture('PNG')
        def respond(request):
            self.assertEqual(request.url.scheme, 'http')
            self.assertEqual(request.url.host, MOCK_ADDRESS)
            self.assertEqual(request.headers['Host'], 'new.example.invalid')
            self.assertEqual(request.url.query, b'sig=a%2B')
            self.assertNotIn('Authorization', request.headers)
            self.assertNotIn('X-Ubia-Auth-Usertoken', request.headers)
            return httpx.Response(200, content=payload, headers={'Content-Type': 'application/octet-stream'})
        with tempfile.TemporaryDirectory() as tmp, patch('trailcam_smtp_bridge.cloud_image.public_address', return_value=MOCK_ADDRESS):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                dest, size, _, w, h = await fetch_image(client, item, Path(tmp))
                self.assertEqual(dest.suffix, '.png')
                self.assertEqual(dest.read_bytes(), payload)
                self.assertEqual((size, w, h), (len(payload), 12, 8))
                with self.assertRaises(ImageError):
                    await fetch_image(client, item, Path(tmp))

    async def test_redirect_and_tls_identity(self):
        item = {'et_utc': 3, 'img_url': 'http://a.example.invalid/a'}
        def respond(request):
            if request.headers['Host'] == 'a.example.invalid':
                return httpx.Response(302, headers={'Location': 'https://b.example.invalid/b'})
            self.assertEqual(request.url.scheme, 'https')
            self.assertEqual(request.extensions['sni_hostname'], 'b.example.invalid')
            return httpx.Response(200, content=fixture())
        with tempfile.TemporaryDirectory() as tmp, patch('trailcam_smtp_bridge.cloud_image.public_address', return_value=MOCK_ADDRESS):
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                dest, *_ = await fetch_image(client, item, Path(tmp))
                self.assertEqual(dest.suffix, '.jpg')

    async def test_reject_fake_image_and_downgrade(self):
        item = {'et_utc': 2, 'img_url': 'https://example.invalid/a'}
        with tempfile.TemporaryDirectory() as tmp, patch('trailcam_smtp_bridge.cloud_image.public_address', return_value=MOCK_ADDRESS):
            for response in (httpx.Response(302, headers={'Location': 'http://example.invalid/b'}),
                             httpx.Response(200, content=b'error', headers={'Content-Type': 'image/jpeg'})):
                async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
                    with self.assertRaises(ImageError):
                        await fetch_image(client, item, Path(tmp))
            self.assertEqual(list(Path(tmp).iterdir()), [])
