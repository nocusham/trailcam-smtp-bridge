import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from tests.test_video_jpeg import _base_frame, _encode_mp4, _fast_codec
from trailcam_smtp_bridge import queue_schema, video_delivery
from trailcam_smtp_bridge import sd_photo_evidence as evidence_module
from trailcam_smtp_bridge.camera.contracts import Recording, SDPage
from trailcam_smtp_bridge.cloud_providers import camera_key
from trailcam_smtp_bridge.media_retention import cleanup, parse_retention, prune_metadata
from trailcam_smtp_bridge.queue_download import batch_lock
from trailcam_smtp_bridge.sd_photo_evidence import (
    EvidenceStatus,
    assess_photo_candidates,
    new_photo_candidates,
)
from trailcam_smtp_bridge.sd_photo_selection import (
    InventoryError,
    InventoryFailure,
    select_photo_candidates,
)

S = 1_700_000_000
DAY = 86400
NEW = EvidenceStatus.NO_RELEVANT_EVIDENCE
KNOWN = EvidenceStatus.ALREADY_EVIDENCED
UNCLEAR = EvidenceStatus.UNCLEAR_OR_CONFLICTING
UID = 'SYNTHETIC-MANUAL-CLIP-01'
KEY = camera_key('ubox', UID)
CONFIG = """timezone = "UTC"

[[cameras]]
name = "synthetic_camera"
provider = "ubox"
uid = "SYNTHETIC-MANUAL-CLIP-01"
[cameras.download]
reader = "native"
camera_timezone = "UTC"
[[cameras.smtp_routes]]
name = "primary"
host = "smtp.example.invalid"
from = "sender@example.invalid"
to = "recipient@example.invalid"
mode = "single"
limit = 1
"""


def photo(stamp):
    return Recording(stamp, 65535, 4, 4, 1)


def read_decisions(path, stamps=(S, S + 1, S + 30)):
    uri = path.resolve().as_uri() + '?mode=ro'
    with closing(sqlite3.connect(uri, uri=True)) as db:
        candidates = [photo(stamp) for stamp in stamps]
        decisions = assess_photo_candidates(db, KEY, candidates)
        new_seconds = {row.start_time for row in new_photo_candidates(db, KEY, candidates)}
    return [row.status for row in decisions], new_seconds


class ManualClipRetentionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which('ffmpeg'):
            raise unittest.SkipTest('ffmpeg is required for manual clip retention tests')
        cls.temporary = tempfile.TemporaryDirectory()
        cls.clip = Path(cls.temporary.name) / 'synthetic.mp4'
        _encode_mp4(cls.clip, [_base_frame((64, 64)) for _ in range(4)],
                    fps=2, codec=_fast_codec())

    @classmethod
    def tearDownClass(cls):
        cls.temporary.cleanup()

    def test_manual_clip_ids_remain_blocked_after_media_and_metadata_retention(self):
        for label, clip_id in (('default', None), ('custom', 'manual-custom-clip'),
                               ('contradictory', f'ubox-sd-{S + 30}')):
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                queue = root / 'queue.sqlite3'
                media = root / 'media'
                config = root / 'config.toml'
                config.write_text(CONFIG, encoding='utf-8')
                args = [
                    '--clip', str(self.clip), '--config', str(config),
                    '--queue-db', str(queue), '--output-dir', str(media),
                    '--camera', 'synthetic_camera', '--capture-utc', str(S),
                    '--max-panels', '1', '--send',
                ]
                if clip_id is not None:
                    args.extend(('--clip-id', clip_id))
                send = Mock()
                log = []
                with (patch('trailcam_smtp_bridge.video_delivery.send_message', send),
                      patch('trailcam_smtp_bridge.video_delivery.read_secret_values', return_value={}),
                      patch('trailcam_smtp_bridge.queue_smtp.time.time', return_value=S + 60),
                      patch('trailcam_smtp_bridge.camera_smtp.time.time', return_value=S + 60),
                      patch('trailcam_smtp_bridge.smtp_pacing.time.time_ns',
                            return_value=(S + 60) * 1_000_000_000)):
                    rc = video_delivery.main(args, emit=log.append)
                self.assertEqual(rc, 0, '\n'.join(log))
                send.assert_called_once()

                uri = queue.resolve().as_uri() + '?mode=ro'
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    itemid, event_time, sd_time, raw = db.execute(
                        'SELECT e.itemid,e.et_utc,d.sd_time,e.metadata_json FROM events e '
                        'JOIN downloads d USING(camera_uid,itemid)').fetchone()
                self.assertEqual((event_time, sd_time), (S, S))
                event = json.loads(raw)
                self.assertEqual(event['type'], 4)
                self.assertEqual(event['source_kind'], 'video_derived')
                self.assertIn('clip_path', event['video_derived'])
                if clip_id is None:
                    self.assertRegex(itemid, rf'^video-{S}-[0-9a-f]{{16}}$')
                else:
                    self.assertEqual(itemid, clip_id)

                initial = [KNOWN, NEW, NEW] if label != 'contradictory' else [UNCLEAR, NEW, UNCLEAR]
                self.assertEqual(read_decisions(queue)[0], initial)
                policy = parse_retention({
                    'metadata_days': 7,
                    'delivery_receipt_days': 30,
                    'automatic_days': 90,
                })
                now = S + 40 * DAY
                with batch_lock(queue), closing(sqlite3.connect(queue)) as db:
                    queue_schema.validate(db)
                    removed, _, skipped = cleanup(db, media, policy, now,
                                                  apply=True, emit=lambda _: None)
                self.assertEqual((removed, skipped), (1, 0))
                self.assertEqual(read_decisions(queue)[0], initial)

                with batch_lock(queue), closing(sqlite3.connect(queue)) as db:
                    queue_schema.validate(db)
                    prune_metadata(db, media, policy, now, apply=True, emit=lambda _: None)
                with closing(sqlite3.connect(uri, uri=True)) as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM downloads').fetchone(), (0,))
                    self.assertEqual(db.execute('SELECT count(*) FROM media_cleanup').fetchone(), (0,))
                    state, compacted = db.execute(
                        'SELECT state,metadata_json FROM events WHERE camera_uid=? AND itemid=?',
                        (KEY, itemid)).fetchone()
                    mark_time, = db.execute(
                        'SELECT et_utc FROM delivery_marks WHERE camera_uid=? AND itemid=?',
                        (KEY, itemid)).fetchone()
                self.assertEqual(state, 'sent_history')
                self.assertEqual(json.loads(compacted), {'itemid': itemid, 'et_utc': S, 'type': 4})
                self.assertEqual(mark_time, S)

                statuses, new_seconds = read_decisions(queue)
                expected = [UNCLEAR, NEW, NEW] if label != 'contradictory' else [UNCLEAR, NEW, UNCLEAR]
                self.assertEqual(statuses, expected)
                self.assertNotIn(S, new_seconds)
                if label == 'contradictory':
                    self.assertNotIn(S + 30, new_seconds)


class SelectionRegressionTests(unittest.TestCase):
    def test_nonempty_total_rejects_empty_pages_and_excess_page_rows(self):
        record = photo(S)
        cases = (
            ([SDPage(1, ()), SDPage(1, (record,))], InventoryFailure.INCOMPLETE),
            ([SDPage(1, (record,)), SDPage(1, ())], InventoryFailure.INCOMPLETE),
            ([SDPage(1, (record, record))], InventoryFailure.INVALID),
        )
        for pages, reason in cases:
            with self.subTest(reason=reason, pages=pages):
                with self.assertRaises(InventoryError) as caught:
                    select_photo_candidates(pages, S, S + 1)
                self.assertEqual(caught.exception.reason, reason)

    def test_valid_duplicates_and_explicit_empty_remain_accepted(self):
        first, second = photo(S), photo(S + 1)
        self.assertEqual(select_photo_candidates(
            [SDPage(2, (first, first)), SDPage(2, (second,))], S, S + 2),
            (first, second))
        self.assertEqual(select_photo_candidates(
            [SDPage(1, (first,)), SDPage(1, (first,))], S, S + 1), (first,))
        self.assertEqual(select_photo_candidates([SDPage(0, ())], S, S + 1), ())

    def test_page_source_is_consumed_only_through_overflow_probe(self):
        consumed = 0
        def pages():
            nonlocal consumed
            for _ in range(5000):
                consumed += 1
                yield SDPage(0, ())
        with self.assertRaises(InventoryError) as caught:
            select_photo_candidates(pages(), S, S + 1)
        self.assertEqual(caught.exception.reason, InventoryFailure.INCOMPLETE)
        self.assertEqual(consumed, 1025)


class CountingSet(set):
    def __init__(self, values=()):
        super().__init__(values)
        self.lookups = 0
        self.iterations = 0

    def __contains__(self, value):
        self.lookups += 1
        return super().__contains__(value)

    def __iter__(self):
        self.iterations += 1
        return super().__iter__()


class EvidenceRegressionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'queue.sqlite3'
        with closing(sqlite3.connect(self.path)) as db:
            queue_schema.initialize(db)
        self.ucon = camera_key('ucon', UID)
        self.other = camera_key('ubox', 'SYNTHETIC-OTHER-CAMERA-01')

    def write(self, operation):
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                operation(db)

    def read(self, factory=None):
        db = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)
        if factory is not None:
            db.text_factory = factory
        self.addCleanup(db.close)
        return db

    def clear(self):
        def operation(db):
            for table in ('downloads', 'events', 'delivery_marks', 'media_cleanup',
                          'historical_deliveries'):
                db.execute(f'DELETE FROM {table}')
        self.write(operation)

    def statuses(self, db, key, *stamps):
        decisions = assess_photo_candidates(db, key, [photo(stamp) for stamp in stamps])
        return [row.status for row in decisions]

    def add_event(self, db, key, itemid, stamp, raw):
        db.execute("INSERT INTO events VALUES (?,?,?,?,'sent_history','{}')",
                   (key, itemid, stamp, raw))

    def add_mark(self, db, key, itemid, stamp):
        db.execute('INSERT INTO delivery_marks VALUES (?,?,?,?,?)',
                   (key, itemid, 'recipient@example.invalid', stamp, S + 60))

    def add_cleanup(self, db, key, itemid, removed=0):
        db.execute('INSERT INTO media_cleanup VALUES (?,?,?,1)', (key, itemid, removed))

    def seed_automatic_residues(self):
        def operation(db):
            self.add_event(db, KEY, f'ubox-sd-{S}', S,
                           json.dumps({'itemid': f'ubox-sd-{S}', 'et_utc': S, 'type': 4}))
            self.add_mark(db, KEY, f'ubox-sd-{S + 1}', S + 1)
            self.add_cleanup(db, KEY, f'ubox-sd-{S + 2}')
        self.write(operation)

    def test_standard_text_and_bytes_factory_contract(self):
        self.seed_automatic_residues()
        db = self.read()
        before = (db.text_factory, db.in_transaction, db.total_changes)
        self.assertEqual(self.statuses(db, KEY, S, S + 1, S + 2, S + 3),
                         [KNOWN, KNOWN, UNCLEAR, NEW])
        self.assertEqual((db.text_factory, db.in_transaction, db.total_changes), before)

        for active in (False, True):
            with self.subTest(active=active):
                db = self.read(bytes)
                if active:
                    db.execute('BEGIN')
                before = (db.text_factory, db.in_transaction, db.total_changes)
                with self.assertRaisesRegex(ValueError, '^Unsupported SQLite text factory$'):
                    assess_photo_candidates(db, KEY, [photo(S)])
                self.assertEqual((db.text_factory, db.in_transaction, db.total_changes), before)
                if active:
                    db.rollback()

    def test_bytes_factory_is_rejected_before_any_sql(self):
        db = self.read(bytes)
        calls = []
        def authorizer(*args):
            calls.append(args)
            return sqlite3.SQLITE_OK
        db.set_authorizer(authorizer)
        with self.assertRaisesRegex(ValueError, '^Unsupported SQLite text factory$'):
            assess_photo_candidates(db, KEY, [photo(S)])
        self.assertEqual(calls, [])

    def test_foreign_id_numbers_are_not_times_and_other_scopes_are_unchanged(self):
        itemid = f'other-sd-{S + 30}'
        def operation(db):
            self.add_mark(db, KEY, itemid, S)
            self.add_mark(db, self.ucon, itemid, S)
        self.write(operation)
        db = self.read()
        self.assertEqual(self.statuses(db, KEY, S, S + 1, S + 30), [UNCLEAR, NEW, NEW])
        self.assertEqual(self.statuses(db, self.ucon, S, S + 2, S + 3, S + 30),
                         [UNCLEAR, UNCLEAR, NEW, NEW])
        self.assertEqual(self.statuses(db, self.other, S, S + 1, S + 30), [NEW, NEW, NEW])

    def test_event_metadata_must_be_consistent_without_trusting_asserted_times(self):
        valid4 = json.dumps({'itemid': 'manual-custom', 'et_utc': S, 'type': 4})
        valid1 = json.dumps({'itemid': 'manual-custom', 'et_utc': S, 'type': 1})
        mismatch = json.dumps({'itemid': 'manual-custom', 'et_utc': S + 1, 'type': 4})
        wrong_id = json.dumps({'itemid': 'other', 'et_utc': S, 'type': 4})
        boolean_type = json.dumps({'itemid': 'manual-custom', 'et_utc': S, 'type': True})
        cases = (
            ('compact-manual', valid4, UNCLEAR),
            ('foreign-type', valid1, NEW),
            ('invalid-json', '{', UNCLEAR),
            ('conflicting-time', mismatch, UNCLEAR),
            ('conflicting-id', wrong_id, UNCLEAR),
            ('boolean-type', boolean_type, UNCLEAR),
        )
        for label, raw, expected in cases:
            with self.subTest(label=label):
                self.clear()
                self.write(lambda db: self.add_event(db, KEY, 'manual-custom', S, raw))
                self.assertEqual(self.statuses(self.read(), KEY, S, S + 1), [expected, NEW])

    def test_contradictory_automatic_id_and_invalid_metadata_block_both_times(self):
        itemid = f'ubox-sd-{S + 30}'
        raw = json.dumps({'itemid': itemid, 'et_utc': S + 1, 'type': 4})
        self.write(lambda db: self.add_event(db, KEY, itemid, S, raw))
        self.assertEqual(self.statuses(self.read(), KEY, S, S + 1, S + 30),
                         [UNCLEAR, NEW, UNCLEAR])

    def test_isolated_cleanup_and_complete_deletion_limits(self):
        self.write(lambda db: self.add_cleanup(db, KEY, 'manual-custom', S))
        self.assertEqual(self.statuses(self.read(), KEY, S), [NEW])
        self.clear()
        self.write(lambda db: self.add_cleanup(db, KEY, f'ubox-sd-{S}'))
        self.assertEqual(self.statuses(self.read(), KEY, S), [UNCLEAR])
        self.clear()
        self.assertEqual(self.statuses(self.read(), KEY, S), [NEW])

    def test_ucon_range_boundaries_include_zero(self):
        raw = json.dumps({'itemid': 'cloud', 'et_utc': 1, 'type': 1})
        self.write(lambda db: self.add_event(db, self.ucon, 'cloud', 1, raw))
        self.assertEqual(self.statuses(self.read(), self.ucon, 0, 3, 4),
                         [UNCLEAR, UNCLEAR, NEW])

    def test_cloud_range_lookup_does_not_iterate_all_residual_times(self):
        real = evidence_module._evidence_times
        for count in (1000, 4000, 8000):
            with self.subTest(count=count):
                groups = [evidence_module._IdentityEvidence(cloud_times={S + index * 10})
                          for index in range(count)]
                candidates = [photo(S + index * 10) for index in range(count)]
                wrapped = []
                def counted(groups, provider):
                    result = tuple(CountingSet(values) for values in real(groups, provider))
                    wrapped.extend(result)
                    return result
                with (patch.object(evidence_module, '_collect_evidence', return_value=groups),
                      patch.object(evidence_module, '_evidence_times', side_effect=counted)):
                    decisions = assess_photo_candidates(self.read(), self.ucon, candidates)
                self.assertEqual([row.status for row in decisions], [UNCLEAR] * count)
                self.assertLessEqual(sum(values.lookups for values in wrapped), 5 * count)
                self.assertEqual(sum(values.iterations for values in wrapped), 0)


if __name__ == '__main__':
    unittest.main()
