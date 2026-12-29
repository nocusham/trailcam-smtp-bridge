import hashlib
import json
import re
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from unittest.mock import patch

from trailcam_smtp_bridge import queue_schema
from trailcam_smtp_bridge.camera.contracts import Recording, SDPage
from trailcam_smtp_bridge.cloud_providers import camera_key
from trailcam_smtp_bridge.sd_photo_evidence import (
    EvidenceStatus,
    assess_photo_candidates,
    new_photo_candidates,
)
from trailcam_smtp_bridge.sd_photo_selection import select_photo_candidates

T = 1_767_225_600
NEW = EvidenceStatus.NO_RELEVANT_EVIDENCE
KNOWN = EvidenceStatus.ALREADY_EVIDENCED
UNCLEAR = EvidenceStatus.UNCLEAR_OR_CONFLICTING
TABLES = ('downloads', 'events', 'delivery_marks', 'media_cleanup', 'historical_deliveries')


def photo(stamp=T, **changes):
    values = {'start_time': stamp, 'length': 65535, 'event_type': 4,
              'src_event': 4, 'src_status': 1}
    values.update(changes)
    return Recording(**values)


def metadata(itemid, stamp, *, kind=1, **extra):
    return json.dumps({'itemid': itemid, 'et_utc': stamp, 'type': kind, **extra},
                      allow_nan=False)


def add_download(db, key, itemid, sd_time):
    db.execute('INSERT INTO downloads VALUES (?,?,?,?,?,?,?,?)',
               (key, itemid, sd_time, 'synthetic-media', '0' * 64, 1, 1, 1))


def add_event(db, key, itemid, stamp, raw=None):
    if raw is None:
        match = re.fullmatch(r'ubox-(?:sd|photo)-(0|[1-9][0-9]*)', itemid)
        automatic = (key.startswith('ubox:') and match is not None
                     and int(match.group(1)) <= 0xffffffff)
        raw = metadata(itemid, stamp, kind=4 if automatic else 1)
    db.execute("INSERT INTO events VALUES (?,?,?,?,'pending','{}')",
               (key, itemid, stamp, raw))


def add_mark(db, key, itemid, stamp, recipient='one@example.invalid', accepted=2):
    db.execute('INSERT INTO delivery_marks VALUES (?,?,?,?,?)',
               (key, itemid, recipient, stamp, accepted))


def add_cleanup(db, key, itemid, removed):
    db.execute('INSERT INTO media_cleanup VALUES (?,?,?,1)', (key, itemid, removed))


def add_historical(db, key, itemid, stamp, *, message='message', raw=None,
                   started=1, accepted=2):
    db.execute('INSERT INTO historical_deliveries VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
               (key, 'route', itemid, message, stamp, started, accepted,
                raw or metadata(itemid, stamp), 'synthetic-media', '0' * 64, 1, '{}'))


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / 'queue.sqlite3'
        with closing(sqlite3.connect(self.path)) as db:
            queue_schema.initialize(db)
        self.shared_uid = 'SYNTHETIC-SHARED-01'
        self.other_uid = 'SYNTHETIC-OTHER-01'
        self.ucon = camera_key('ucon', self.shared_uid)
        self.ubox = camera_key('ubox', self.shared_uid)
        self.other_ubox = camera_key('ubox', self.other_uid)

    def write(self, operation):
        with closing(sqlite3.connect(self.path)) as db:
            with db:
                operation(db)

    def read(self):
        db = sqlite3.connect(self.path.resolve().as_uri() + '?mode=ro', uri=True)
        self.addCleanup(db.close)
        return db

    def reset(self):
        def operation(db):
            for table in TABLES:
                db.execute(f'DELETE FROM {table}')
        self.write(operation)

    def assess(self, db, key, *stamps):
        candidates = [photo(stamp) for stamp in stamps]
        decisions = assess_photo_candidates(db, key, candidates)
        self.assertEqual([row.candidate for row in decisions], candidates)
        return [row.status for row in decisions]

    def snapshot(self, db):
        rows = {table: db.execute(f'SELECT * FROM {table} ORDER BY rowid').fetchall()
                for table in TABLES}
        return (rows, db.execute('PRAGMA user_version').fetchone(),
                db.execute('PRAGMA application_id').fetchone(),
                db.in_transaction, db.total_changes)

    def test_empty_queue_is_new_and_preserves_candidate_order(self):
        db = self.read()
        decisions = assess_photo_candidates(db, self.ucon, [photo(T + 1), photo(T)])
        self.assertEqual([row.status for row in decisions], [NEW, NEW])
        self.assertEqual([row.candidate.start_time for row in decisions], [T + 1, T])
        self.assertTrue(all(row.is_new for row in decisions))

    def test_new_candidate_filter_returns_only_the_no_evidence_case(self):
        def operation(db):
            add_download(db, self.ucon, 'known', T)
            add_event(db, self.ucon, 'possible', T + 10)
        self.write(operation)
        candidates = [photo(T), photo(T + 10), photo(T + 20)]
        self.assertEqual(new_photo_candidates(self.read(), self.ucon, candidates),
                         (candidates[2],))

    def test_download_sd_time_is_exact_for_any_item_and_media(self):
        def operation(db):
            add_download(db, self.ucon, 'synthetic-photo', T)
            add_download(db, self.ubox, 'synthetic-clip', T)
        self.write(operation)
        db = self.read()
        for key in (self.ucon, self.ubox):
            with self.subTest(key=key.split(':', 1)[0]):
                self.assertEqual(self.assess(db, key, T, T + 1), [KNOWN, NEW])

    def test_manual_download_conflicts_with_retained_capture(self):
        ident = 'manual-custom'
        def operation(db):
            add_download(db, self.ubox, ident, T + 30)
            add_event(db, self.ubox, ident, T, metadata(ident, T, kind=4))
            add_mark(db, self.ubox, ident, T)
        self.write(operation)
        db = self.read()
        candidates = [photo(T), photo(T + 1), photo(T + 30)]
        self.assertEqual(self.assess(db, self.ubox, T, T + 1, T + 30),
                         [UNCLEAR, NEW, UNCLEAR])
        self.assertEqual(new_photo_candidates(db, self.ubox, candidates),
                         (candidates[1],))

    def test_manual_download_conflict_variants(self):
        cases = ('event_only', 'mark_only', 'multiple_marks', 'consistent',
                 'standalone', 'foreign_event', 'foreign_event_alone', 'invalid_metadata')
        for label, ident in (('default', f'video-{T}-0123456789abcdef'),
                             ('custom', 'manual-custom')):
            for case in cases:
                with self.subTest(label=label, case=case):
                    self.reset()
                    def operation(db):
                        if case != 'foreign_event_alone':
                            add_download(db, self.ubox, ident,
                                         T if case == 'consistent' else T + 30)
                        if case in ('event_only', 'multiple_marks', 'consistent'):
                            add_event(db, self.ubox, ident, T, metadata(ident, T, kind=4))
                        elif case == 'foreign_event':
                            add_event(db, self.ubox, ident, T, metadata(ident, T, kind=1))
                        elif case == 'foreign_event_alone':
                            add_event(db, self.ubox, ident, T, metadata(ident, T, kind=1))
                        elif case == 'invalid_metadata':
                            add_event(db, self.ubox, ident, T, metadata(ident, T + 1, kind=4))
                        if case == 'mark_only':
                            add_mark(db, self.ubox, ident, T)
                        elif case == 'multiple_marks':
                            add_mark(db, self.ubox, ident, T, 'one@example.invalid')
                            add_mark(db, self.ubox, ident, T + 40, 'two@example.invalid')
                        elif case == 'consistent':
                            add_mark(db, self.ubox, ident, T, 'one@example.invalid')
                            add_mark(db, self.ubox, ident, T, 'two@example.invalid')
                    self.write(operation)
                    stamps = (T, T + 1, T + 30, T + 40) if case == 'multiple_marks' else (T, T + 1, T + 30)
                    expected = {
                        'event_only': [UNCLEAR, NEW, UNCLEAR],
                        'mark_only': [UNCLEAR, NEW, UNCLEAR],
                        'multiple_marks': [UNCLEAR, NEW, UNCLEAR, UNCLEAR],
                        'consistent': [KNOWN, NEW, NEW],
                        'standalone': [NEW, NEW, KNOWN],
                        'foreign_event': [NEW, NEW, KNOWN],
                        'foreign_event_alone': [NEW, NEW, NEW],
                        'invalid_metadata': [UNCLEAR, NEW, UNCLEAR],
                    }[case]
                    candidates = [photo(stamp) for stamp in stamps]
                    db = self.read()
                    self.assertEqual(self.assess(db, self.ubox, *stamps), expected)
                    db.close()
                    reopened = self.read()
                    self.assertEqual(self.assess(reopened, self.ubox, *stamps), expected)
                    self.assertEqual(new_photo_candidates(reopened, self.ubox, candidates),
                                     tuple(candidate for candidate, status in zip(candidates, expected)
                                           if status is NEW))

    def test_manual_download_conflict_preserves_provider_and_camera_scope(self):
        ident = 'manual-custom'
        def operation(db):
            add_download(db, self.ubox, ident, T + 2)
            add_event(db, self.ubox, ident, T, metadata(ident, T, kind=4))
            add_mark(db, self.ubox, ident, T)
            add_download(db, self.ucon, ident, T + 2)
            add_event(db, self.ucon, ident, T, metadata(ident, T, kind=1))
            add_mark(db, self.ucon, ident, T)
        self.write(operation)
        db = self.read()
        self.assertEqual(self.assess(db, self.ubox, T, T + 1, T + 2),
                         [UNCLEAR, NEW, UNCLEAR])
        self.assertEqual(self.assess(db, self.ucon, T, T + 1, T + 2),
                         [NEW, NEW, KNOWN])
        self.assertEqual(self.assess(db, self.other_ubox, T, T + 1, T + 2),
                         [NEW, NEW, NEW])

    def test_ucon_cloud_event_only_derives_the_existing_pm2_range(self):
        self.write(lambda db: add_event(db, self.ucon, 'cloud-event', T))
        self.assertEqual(self.assess(self.read(), self.ucon, T - 3, T - 2, T, T + 2, T + 3),
                         [NEW, UNCLEAR, UNCLEAR, UNCLEAR, NEW])

    def test_ubox_sd_namespace_is_exact_and_not_shared_with_ucon(self):
        itemid = f'ubox-sd-{T}'
        def operation(db):
            add_event(db, self.ubox, itemid, T)
            add_event(db, self.ucon, itemid, T)
        self.write(operation)
        db = self.read()
        self.assertEqual(self.assess(db, self.ubox, T - 1, T, T + 1), [NEW, KNOWN, NEW])
        self.assertEqual(self.assess(db, self.ucon, T, T + 3), [UNCLEAR, NEW])

    def test_ubox_event_time_conflict_blocks_both_plausible_times(self):
        self.write(lambda db: add_event(db, self.ubox, f'ubox-sd-{T}', T + 20))
        self.assertEqual(self.assess(self.read(), self.ubox, T, T + 1, T + 20),
                         [UNCLEAR, NEW, UNCLEAR])

    def test_multiple_recipients_collapse_but_acceptance_time_is_not_capture_time(self):
        def operation(db):
            itemid = f'ubox-sd-{T}'
            add_mark(db, self.ubox, itemid, T, 'one@example.invalid', T + 50)
            add_mark(db, self.ubox, itemid, T, 'two@example.invalid', T + 60)
            add_mark(db, self.ucon, 'cloud-mark', T, 'one@example.invalid', T + 50)
            add_mark(db, self.ucon, 'cloud-mark', T, 'two@example.invalid', T + 60)
        self.write(operation)
        db = self.read()
        self.assertEqual(self.assess(db, self.ubox, T, T + 50), [KNOWN, NEW])
        self.assertEqual(self.assess(db, self.ucon, T - 2, T, T + 2, T + 3, T + 50),
                         [UNCLEAR, UNCLEAR, UNCLEAR, NEW, NEW])

    def test_conflicting_recipient_times_are_unclear(self):
        itemid = f'ubox-sd-{T}'
        def operation(db):
            add_mark(db, self.ubox, itemid, T, 'one@example.invalid')
            add_mark(db, self.ubox, itemid, T + 1, 'two@example.invalid')
        self.write(operation)
        self.assertEqual(self.assess(self.read(), self.ubox, T, T + 1), [UNCLEAR, UNCLEAR])

    def test_cleanup_intent_and_completion_use_identity_not_removal_time(self):
        def operation(db):
            for index, removed in enumerate((0, T + 100)):
                stamp = T + index * 10
                add_cleanup(db, self.ubox, f'ubox-sd-{stamp}', removed)
                add_cleanup(db, self.ucon, f'cleanup-{index}', stamp)
        self.write(operation)
        db = self.read()
        for index, removed in enumerate((0, T + 100)):
            stamp = T + index * 10
            with self.subTest(removed=removed):
                self.assertEqual(self.assess(db, self.ubox, stamp, removed), [UNCLEAR, NEW])
                self.assertEqual(self.assess(db, self.ucon, stamp), [NEW])

    def test_historical_receipts_survive_compaction_without_metadata_heuristics(self):
        raw = metadata('history', T, sd_time=T + 50, filename='companion.jpg')
        def operation(db):
            add_historical(db, self.ucon, 'history', T, raw=raw,
                           started=T + 100, accepted=T + 100)
            add_historical(db, self.ubox, f'ubox-sd-{T + 10}', T + 10,
                           raw=metadata(f'ubox-sd-{T + 10}', T + 10))
        self.write(operation)
        db = self.read()
        expected = [UNCLEAR, NEW, NEW]
        self.assertEqual(self.assess(db, self.ucon, T, T + 50, T + 100), expected)
        self.assertEqual(self.assess(db, self.ubox, T + 9, T + 10, T + 11),
                         [NEW, UNCLEAR, NEW])
        self.write(lambda db: db.execute('UPDATE historical_deliveries SET metadata_json=?',
                                         (metadata('history', T),)))
        self.assertEqual(self.assess(db, self.ucon, T, T + 50, T + 100), expected)
        self.write(lambda db: add_mark(db, self.ubox, f'ubox-sd-{T + 10}', T + 10))
        self.assertEqual(self.assess(db, self.ubox, T + 10), [KNOWN])

    def test_same_raw_uid_and_simultaneous_seconds_stay_camera_scoped(self):
        self.write(lambda db: add_event(db, self.ubox, f'ubox-sd-{T}', T))
        db = self.read()
        self.assertEqual(self.assess(db, self.ucon, T), [NEW])
        self.assertEqual(self.assess(db, self.ubox, T), [KNOWN])
        self.assertEqual(self.assess(db, self.other_ubox, T), [NEW])
        self.write(lambda db: add_event(db, self.ucon, 'other-cloud-event', T))
        self.assertEqual(self.assess(db, self.ucon, T), [UNCLEAR])
        self.assertEqual(self.assess(db, self.other_ubox, T), [NEW])

    def test_invalid_and_foreign_item_ids_do_not_create_ubox_matches(self):
        itemids = (
            f'ubox-sd-0{T}', 'ubox-sd--1', 'ubox-sd-1.0', 'ubox-sd-',
            f'ubox-sd-{0x100000000}', f'other-sd-{T}', ' ubox-sd-' + str(T),
        )
        def operation(db):
            for index, itemid in enumerate(itemids):
                add_event(db, self.ubox, itemid, T + index)
        self.write(operation)
        db = self.read()
        self.assertEqual(self.assess(db, self.ubox, *(T + i for i in range(len(itemids)))),
                         [NEW] * len(itemids))
        self.write(lambda db: add_event(db, self.ucon, f'ubox-sd-{T}', T))
        self.assertEqual(self.assess(db, self.ucon, T), [UNCLEAR])

    def test_invalid_canonical_camera_keys_are_rejected(self):
        db = self.read()
        for key in ('', 'ucon', 'ucon:', ':uid', 'unknown:uid', 'UCON:uid',
                    'ucon: uid ', None, True):
            with self.subTest(key=key), self.assertRaises(ValueError):
                assess_photo_candidates(db, key, [photo(T)])

    def test_direct_download_resolves_its_cloud_identity_without_neighbor_block(self):
        def operation(db):
            add_download(db, self.ucon, 'cloud-event', T)
            add_event(db, self.ucon, 'cloud-event', T + 2)
            add_mark(db, self.ucon, 'cloud-event', T + 2)
        self.write(operation)
        self.assertEqual(self.assess(self.read(), self.ucon, T - 1, T, T + 1, T + 2, T + 3),
                         [NEW, KNOWN, NEW, NEW, NEW])

    def test_excessive_cloud_sd_difference_is_a_scoped_conflict(self):
        def operation(db):
            add_download(db, self.ucon, 'cloud-event', T)
            add_event(db, self.ucon, 'cloud-event', T + 3)
        self.write(operation)
        self.assertEqual(self.assess(self.read(), self.ucon, T, T + 1, T + 3, T + 5, T + 6),
                         [UNCLEAR, UNCLEAR, UNCLEAR, UNCLEAR, NEW])

    def test_combined_possible_identity_takes_precedence_over_exact_hit(self):
        def operation(db):
            add_download(db, self.ucon, 'downloaded-event', T)
            add_event(db, self.ucon, 'downloaded-event', T)
            add_mark(db, self.ucon, 'remaining-event', T)
        self.write(operation)
        self.assertEqual(self.assess(self.read(), self.ucon, T, T + 2, T + 3),
                         [UNCLEAR, UNCLEAR, NEW])

    def test_ubox_download_and_itemid_conflict_blocks_both_identities(self):
        self.write(lambda db: add_download(db, self.ubox, f'ubox-sd-{T}', T + 1))
        self.assertEqual(self.assess(self.read(), self.ubox, T, T + 1, T + 2),
                         [UNCLEAR, UNCLEAR, NEW])

    def test_ucon_retention_lifecycle_keeps_only_derivable_residual_evidence(self):
        itemid = 'cloud-history'
        def initial(db):
            add_download(db, self.ucon, itemid, T + 2)
            add_event(db, self.ucon, itemid, T)
            add_mark(db, self.ucon, itemid, T)
            add_cleanup(db, self.ucon, itemid, 0)
        self.write(initial)
        db = self.read()
        self.assertEqual(self.assess(db, self.ucon, T, T + 2), [NEW, KNOWN])

        def cleaned(db):
            db.execute('DELETE FROM downloads WHERE camera_uid=?', (self.ucon,))
            db.execute('DELETE FROM events WHERE camera_uid=?', (self.ucon,))
            db.execute('UPDATE media_cleanup SET removed_utc=? WHERE camera_uid=?', (T + 50, self.ucon))
        self.write(cleaned)
        self.assertEqual(self.assess(db, self.ucon, T, T + 2, T + 3, T + 50),
                         [UNCLEAR, UNCLEAR, NEW, NEW])
        self.write(lambda db: db.execute('DELETE FROM delivery_marks WHERE camera_uid=?', (self.ucon,)))
        self.assertEqual(self.assess(db, self.ucon, T, T + 2), [NEW, NEW])

    def test_ubox_exact_identity_survives_media_and_metadata_cleanup(self):
        itemid = f'ubox-sd-{T}'
        def initial(db):
            add_download(db, self.ubox, itemid, T)
            add_event(db, self.ubox, itemid, T)
            add_mark(db, self.ubox, itemid, T)
            add_cleanup(db, self.ubox, itemid, 0)
        self.write(initial)
        db = self.read()
        self.assertEqual(self.assess(db, self.ubox, T), [KNOWN])
        def cleaned(db):
            db.execute('DELETE FROM downloads WHERE camera_uid=?', (self.ubox,))
            db.execute('DELETE FROM events WHERE camera_uid=?', (self.ubox,))
            db.execute('UPDATE media_cleanup SET removed_utc=? WHERE camera_uid=?', (T + 50, self.ubox))
        self.write(cleaned)
        self.assertEqual(self.assess(db, self.ubox, T, T + 50), [KNOWN, NEW])
        self.write(lambda db: db.execute('DELETE FROM delivery_marks WHERE camera_uid=?', (self.ubox,)))
        self.assertEqual(self.assess(db, self.ubox, T), [UNCLEAR])
        self.write(lambda db: db.execute('DELETE FROM media_cleanup WHERE camera_uid=?', (self.ubox,)))
        self.assertEqual(self.assess(db, self.ubox, T), [NEW])

    def test_companion_metadata_filename_and_export_sd_field_are_not_identity(self):
        raw = metadata('companion', T, source_kind='video_derived',
                       video_derived={'filename': 'companion.jpg'})
        def operation(db):
            add_event(db, self.ubox, 'companion', T, raw)
            add_historical(db, self.ucon, 'export', T + 100,
                           raw=metadata('export', T + 100, sd_time=T))
        self.write(operation)
        db = self.read()
        self.assertEqual(self.assess(db, self.ubox, T), [NEW])
        self.assertEqual(self.assess(db, self.ucon, T, T + 100), [NEW, UNCLEAR])

    def test_invalid_candidates_and_duplicate_seconds_are_rejected(self):
        db = self.read()
        invalid = (object(), photo(T, length=1), photo(T, event_type=3, src_event=3),
                   photo(True), Recording(T, 10, 4, 4, 1))
        for candidate in invalid:
            with self.subTest(candidate=type(candidate).__name__), self.assertRaises(ValueError):
                assess_photo_candidates(db, self.ucon, [candidate])
        with self.assertRaises(ValueError):
            assess_photo_candidates(db, self.ucon, [photo(T), photo(T)])
        def broken():
            yield photo(T)
            raise RuntimeError('sensitive candidate text')
        with self.assertRaises(ValueError) as caught:
            assess_photo_candidates(db, self.ucon, broken())
        self.assertNotIn('sensitive', str(caught.exception))

    def test_wrong_schema_missing_table_and_closed_database_fail_closed(self):
        self.write(lambda db: db.execute('PRAGMA user_version=4'))
        with self.assertRaises(ValueError):
            self.assess(self.read(), self.ucon, T)
        self.write(lambda db: db.execute('PRAGMA user_version=5'))
        self.write(lambda db: db.execute('DROP TABLE delivery_marks'))
        with self.assertRaises(sqlite3.Error):
            self.assess(self.read(), self.ucon, T)
        db = self.read()
        db.close()
        with self.assertRaises(sqlite3.Error):
            assess_photo_candidates(db, self.ucon, [photo(T)])

    def test_readonly_authorizer_and_before_after_file_and_transaction_state(self):
        def operation(db):
            add_download(db, self.ubox, f'ubox-sd-{T}', T)
            add_event(db, self.ubox, f'ubox-sd-{T}', T)
            add_mark(db, self.ubox, f'ubox-sd-{T}', T)
            add_cleanup(db, self.ubox, f'ubox-sd-{T}', 0)
            add_historical(db, self.ucon, 'history', T + 10)
        self.write(operation)
        db = self.read()
        denied = {getattr(sqlite3, name) for name in (
            'SQLITE_INSERT', 'SQLITE_UPDATE', 'SQLITE_DELETE', 'SQLITE_TRANSACTION',
            'SQLITE_CREATE_INDEX', 'SQLITE_CREATE_TABLE', 'SQLITE_CREATE_TEMP_INDEX',
            'SQLITE_CREATE_TEMP_TABLE', 'SQLITE_CREATE_TEMP_TRIGGER',
            'SQLITE_CREATE_TEMP_VIEW', 'SQLITE_CREATE_TRIGGER', 'SQLITE_CREATE_VIEW',
            'SQLITE_DROP_INDEX', 'SQLITE_DROP_TABLE', 'SQLITE_DROP_TEMP_INDEX',
            'SQLITE_DROP_TEMP_TABLE', 'SQLITE_DROP_TEMP_TRIGGER', 'SQLITE_DROP_TEMP_VIEW',
            'SQLITE_DROP_TRIGGER', 'SQLITE_DROP_VIEW', 'SQLITE_ALTER_TABLE',
            'SQLITE_REINDEX', 'SQLITE_ANALYZE', 'SQLITE_CREATE_VTABLE', 'SQLITE_DROP_VTABLE',
        ) if hasattr(sqlite3, name)}
        def authorizer(action, arg1, arg2, database, source):
            if action in denied or (action == sqlite3.SQLITE_PRAGMA and arg2 is not None):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        db.set_authorizer(authorizer)
        before = self.snapshot(db)
        digest = hashlib.sha256(self.path.read_bytes()).digest()
        self.assertEqual(self.assess(db, self.ubox, T), [KNOWN])
        self.assertEqual(self.assess(db, self.ucon, T + 10), [UNCLEAR])
        self.assertEqual(self.snapshot(db), before)
        self.assertFalse(db.in_transaction)
        self.assertEqual(hashlib.sha256(self.path.read_bytes()).digest(), digest)

    def test_existing_transaction_is_not_committed_or_rolled_back(self):
        db = sqlite3.connect(self.path)
        self.addCleanup(db.close)
        db.execute('BEGIN')
        before = self.snapshot(db)
        def authorizer(action, arg1, arg2, database, source):
            if action in (sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_INSERT,
                          sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        db.set_authorizer(authorizer)
        self.assertEqual(self.assess(db, self.ucon, T), [NEW])
        self.assertTrue(db.in_transaction)
        self.assertEqual(self.snapshot(db), before)
        db.set_authorizer(None)
        db.rollback()

    def test_authorizer_read_failure_never_becomes_a_free_second(self):
        db = self.read()
        def authorizer(action, arg1, arg2, database, source):
            if action == sqlite3.SQLITE_READ and arg1 == 'delivery_marks':
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        db.set_authorizer(authorizer)
        with self.assertRaises(sqlite3.Error):
            assess_photo_candidates(db, self.ucon, [photo(T)])

    def test_network_media_process_and_smtp_doubles_stay_unused(self):
        db = self.read()
        targets = (
            'socket.socket', 'socket.create_connection', 'subprocess.Popen',
            'subprocess.run', 'smtplib.SMTP', 'smtplib.SMTP_SSL',
            'pathlib.Path.open', 'os.open',
        )
        with ExitStack() as stack:
            mocks = [stack.enter_context(patch(target, side_effect=AssertionError(target)))
                     for target in targets]
            selected = select_photo_candidates([SDPage(1, (photo(T),))], T, T + 1)
            self.assertEqual(selected, (photo(T),))
            self.assertEqual(self.assess(db, self.ucon, T), [NEW])
            for mock in mocks:
                mock.assert_not_called()


if __name__ == '__main__':
    unittest.main()
