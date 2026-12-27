"""Full-resolution 60 MP SD photo acceptance test with real Pillow decoding.

Run as ``python -B -m tests.check_still_60mp``. The parent spawns one fresh
subprocess per EXIF orientation variant so each peak RSS is measured in a clean
process, then prints a summary. All data is synthetic and local; no camera,
cloud or SMTP network access occurs. Production limits and real decoding are
used throughout: nothing is patched in the full-resolution run.

The generated 10000x6000 JPEG is deliberately well compressible (a light scene
with asymmetric corner markers) and stays far below the 16 MiB original byte
limit. Large images and checksums are never written to Git.
"""
import hashlib
import json
import resource
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path

WIDTH, HEIGHT = 10000, 6000
ORIENTATIONS = (1, 6)
# Expected footer-copy geometry from the shared strip formula.
EXPECTED_COPY = {1: (10000, 6512), 6: (6000, 10308)}
# Scene-corner colors (above the strip) after normalization, as TL, TR, BL, BR.
EXPECTED_CORNERS = {1: ('red', 'blue', 'green', 'yellow'),
                    6: ('green', 'red', 'yellow', 'blue')}
CORNER_RGB = {'red': (255, 0, 0), 'blue': (0, 0, 255), 'green': (0, 128, 0), 'yellow': (255, 255, 0)}
STAMP = 1767225620
FILENAME = '20260101_000020_000_65535_PH.jpg'


def build_jpeg(orientation):
    """A well-compressible asymmetric 10000x6000 JPEG carrying the EXIF orientation."""
    from PIL import Image, ImageDraw
    with Image.new('RGB', (WIDTH, HEIGHT), 'white') as scene:
        draw = ImageDraw.Draw(scene)
        draw.rectangle((0, 0, 999, 599), 'red')
        draw.rectangle((WIDTH - 700, 0, WIDTH - 1, 999), 'blue')
        draw.rectangle((0, HEIGHT - 700, 1299, HEIGHT - 1), 'green')
        draw.rectangle((WIDTH - 999, HEIGHT - 999, WIDTH - 1, HEIGHT - 1), 'yellow')
        exif = Image.Exif()
        exif[274] = orientation
        out = BytesIO()
        scene.save(out, 'JPEG', quality=85, exif=exif)
        return out.getvalue()


def _average(image, box):
    r = g = b = n = 0
    for y in range(box[1], box[3]):
        for x in range(box[0], box[2]):
            pixel = image.getpixel((x, y))
            r, g, b, n = r + pixel[0], g + pixel[1], b + pixel[2], n + 1
    return r // n, g // n, b // n


def scene_corners(decoded, scene_width, scene_height):
    boxes = ((60, 60, 200, 200), (scene_width - 200, 60, scene_width - 60, 200),
             (60, scene_height - 200, 200, scene_height - 60),
             (scene_width - 200, scene_height - 200, scene_width - 60, scene_height - 60))
    names = []
    for box in boxes:
        pixel = _average(decoded, box)
        name = min(CORNER_RGB, key=lambda k: sum((a - b) ** 2 for a, b in zip(pixel, CORNER_RGB[k])))
        if sum((a - b) ** 2 for a, b in zip(pixel, CORNER_RGB[name])) ** .5 > 90:
            raise AssertionError(f'corner {pixel} matches no reference color')
        names.append(name)
    return tuple(names)


def run_chain(orientation):
    """Run one full 60 MP chain in this process and return a result dict."""
    from PIL import Image
    from trailcam_smtp_bridge.camera.contracts import Recording, Transfer
    from trailcam_smtp_bridge.camera.dl04 import verify_original
    from trailcam_smtp_bridge.cloud_image import MAX_ORIGINAL_BYTES, validate_original
    from trailcam_smtp_bridge.event_queue import open_queue
    from trailcam_smtp_bridge.history_download import read_original
    from trailcam_smtp_bridge.image_footer import FooterBatch
    from trailcam_smtp_bridge.mail_message import build_message, load_original
    from trailcam_smtp_bridge.native_download import receipt, write_native
    from trailcam_smtp_bridge.queue_download import store_download

    result = {'orientation': orientation, 'checks': {}}
    data = build_jpeg(orientation)
    result['jpeg_bytes'] = len(data)
    assert len(data) < MAX_ORIGINAL_BYTES, 'synthetic JPEG must stay under 16 MiB'

    # 1. Native original verification through the DL04 checker.
    record = Recording(STAMP, 65535, 4, 4, 1)
    transfer = Transfer(record, 3, FILENAME, len(data), hashlib.md5(data).digest(), [data])
    original = verify_original(record, transfer)
    assert (original.width, original.height) == (WIDTH, HEIGHT)
    result['checks']['native_verify'] = [original.width, original.height]

    event = {'itemid': 'still', 'et_utc': STAMP, 'type': 1, 'battery': 50}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        queue = root / 'queue.sqlite3'
        media = root / 'media'
        with closing(open_queue(queue)):
            pass
        # 2. Private storage with 0600 and a durable SQLite receipt.
        store_download(queue, 'ucon:fixture', 'still', STAMP, STAMP, media,
                       lambda folder: write_native(original, folder), validate_original,
                       expected=receipt(original),
                       new_event=(json.dumps(event), [('primary', 'r@example.invalid')]))
        # Locate the stored original from the receipt table.
        with closing(sqlite3.connect(queue)) as db:
            raw_path, sha, size, w, h = db.execute(
                'SELECT path,sha256,size,width,height FROM downloads').fetchone()
        stored_path = Path(raw_path)
        assert stored_path.stat().st_mode & 0o777 == 0o600, 'original must be mode 0600'
        assert (w, h) == (WIDTH, HEIGHT) and sha == hashlib.sha256(data).hexdigest()
        result['checks']['stored_0600'] = oct(stored_path.stat().st_mode & 0o777)
        # 3. Re-read from disk against the SQLite receipt.
        reread, details = read_original(stored_path)
        assert reread == data and details == (sha, size, w, h)
        result['checks']['reread_matches_receipt'] = True

        image = load_original(stored_path)
        # 4. Route without a footer keeps the byte-identical original.
        plain = build_message('s@example.invalid', 'r@example.invalid', image, event,
                              camera_name='Cam', sd_original=True, timezone='UTC')
        plain_part, = plain.iter_attachments()
        assert plain_part.get_payload(decode=True) == data
        result['checks']['plain_route_byte_identical'] = True

        # 5. Route with a footer produces the oriented, labelled MIME copy.
        batch = FooterBatch('UTC')
        copy, text = batch.render(image, 'Cam', event, None)
        copy_data, _, copy_w, copy_h, copy_name = copy
        assert (copy_w, copy_h) == EXPECTED_COPY[orientation], (copy_w, copy_h)
        assert copy_name == FILENAME
        msg = build_message('s@example.invalid', 'r@example.invalid', copy, event,
                            camera_name='Cam', timezone='UTC', footer_text=text)
        part, = msg.iter_attachments()
        payload = part.get_payload(decode=True)
        assert payload == copy_data and part.get_filename() == FILENAME
        with Image.open(BytesIO(payload)) as decoded:
            assert decoded.size == EXPECTED_COPY[orientation]
            assert decoded.getexif().get(274) is None, 'copy must not keep an orientation tag'
            scene_w = WIDTH if orientation == 1 else HEIGHT
            scene_h = HEIGHT if orientation == 1 else WIDTH
            assert scene_corners(decoded, scene_w, scene_h) == EXPECTED_CORNERS[orientation]
        entry = batch.receipts['still']
        assert entry['sha256'] == hashlib.sha256(payload).hexdigest()
        assert (entry['width'], entry['height']) == EXPECTED_COPY[orientation]
        result['checks']['footer_copy'] = [copy_w, copy_h]
        result['checks']['footer_orientation_corners'] = True
        # The original file is preserved byte-identically.
        assert stored_path.read_bytes() == data
        result['checks']['original_preserved'] = True
        del payload, copy_data, plain_part

        # 6. Historical export and send for at least one 60 MP case.
        if orientation == 1:
            _historical(queue, root, data)
            result['checks']['historical_export_and_send'] = True
    return result


def _historical(queue, root, data):
    """Export the stored original via export_history(), then send it historically.

    Uses the real queue receipt and the real export path; any unexpected camera
    access fails the test. Verifies the manifest and the historical route receipt.
    """
    import asyncio
    from trailcam_smtp_bridge.camera_smtp import Destination, ImageFooter
    from trailcam_smtp_bridge.history_download import export_history
    from trailcam_smtp_bridge.history_send import send_export
    from trailcam_smtp_bridge.smtp_pacing import NANOSECONDS, Pacer
    from PIL import Image

    async def no_camera(*args, **kwargs):
        raise AssertionError('unexpected camera access during historical export')

    exports = root / 'exports'
    exports.mkdir()
    with closing(sqlite3.connect(queue)) as db:
        rc = asyncio.run(export_history(
            db, 'ucon:fixture', {'still': (STAMP, 'downloaded')}, {}, exports, 10,
            native_read=no_camera, emit=lambda _: None))
        assert rc == 0, f'historical export failed: {rc}'
        export_root = next(exports.glob('history-*'))
        record = json.loads((export_root / 'manifest.jsonl').read_text())
        # The manifest describes the real local export of the stored original.
        assert record['source'] == 'local'
        assert Path(record['file']).name == FILENAME
        assert (record['width'], record['height']) == (WIDTH, HEIGHT)
        assert record['size'] == len(data)
        assert record['sha256'] == hashlib.sha256(data).hexdigest()
        exported = export_root / record['file']
        assert exported.read_bytes() == data, 'export must preserve the original bytes'

        profile = Destination('fixture', 'fixture', True, 'smtp.example.invalid', 587, 'starttls',
                              's@example.invalid', 'r@example.invalid', 'user', 'PASS', 'single', 3,
                              'primary', timezone='UTC',
                              image_footer=ImageFooter(enabled=True, timezone='UTC'),
                              provider='ucon')
        sent = []
        now = [STAMP + 100]

        def sleep(seconds):
            now[0] += seconds

        pacer = Pacer(db, 30, clock=lambda: now[0] * NANOSECONDS)
        rc = send_export(db, profile, export_root, pacer, lambda msg, *_: sent.append(msg),
                         sleep=sleep, now=lambda: now[0], emit=lambda _: None)
        assert rc == 0 and len(sent) == 1
        part, = sent[0].iter_attachments()
        payload = part.get_payload(decode=True)
        assert payload != data
        with Image.open(BytesIO(payload)) as decoded:
            assert decoded.size == EXPECTED_COPY[1]
            assert decoded.getexif().get(274) is None
        raw, = db.execute('SELECT route_json FROM historical_deliveries').fetchone()
        entry, = json.loads(raw)['image_footer']['attachments']
        assert entry['sha256'] == hashlib.sha256(payload).hexdigest()
        assert (entry['width'], entry['height']) == EXPECTED_COPY[1]
        # The export original is unchanged by the historical send.
        assert exported.read_bytes() == data


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if '--variant' in argv:
        orientation = int(argv[argv.index('--variant') + 1])
        # Suppress incidental production prints; emit only the JSON result.
        with redirect_stdout(StringIO()):
            result = run_chain(orientation)
        result['ru_maxrss_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        print(json.dumps(result))
        return 0

    failures = 0
    for orientation in ORIENTATIONS:
        proc = subprocess.run(
            [sys.executable, '-B', '-m', 'tests.check_still_60mp', '--variant', str(orientation)],
            capture_output=True, text=True)
        line = proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ''
        if proc.returncode != 0 or not line.startswith('{'):
            print(f'EXIF {orientation}: FAILED (rc={proc.returncode})')
            print(proc.stdout[-2000:])
            print(proc.stderr[-2000:])
            failures += 1
            continue
        result = json.loads(line)
        peak_mib = result['ru_maxrss_kib'] / 1024
        print(f"EXIF {orientation}: ok | jpeg={result['jpeg_bytes']} bytes | "
              f"footer_copy={result['checks']['footer_copy']} | "
              f"peak_rss={result['ru_maxrss_kib']} KiB ({peak_mib:.0f} MiB)")
        for name, value in result['checks'].items():
            print(f'  {name}: {value}')
    if failures:
        print(f'{failures} variant(s) failed')
        return 1
    print('check_still_60mp: all variants passed')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
