import unittest
from dataclasses import replace

from trailcam_smtp_bridge.camera.contracts import Recording, SDPage
from trailcam_smtp_bridge.sd_photo_selection import (
    MAX_SD_TIME,
    InventoryError,
    InventoryFailure,
    select_photo_candidates,
)

T = 1_767_225_600


def photo(stamp=T, **changes):
    return replace(Recording(stamp, 65535, 4, 4, 1), **changes)


def video(stamp=T, **changes):
    return replace(Recording(stamp, 10, 4, 4, 1), **changes)


def page(total, *records):
    return SDPage(total, tuple(records))


class SelectionTests(unittest.TestCase):
    def assertInventoryError(self, reason, pages, begin=T, end=T + 20):
        with self.assertRaises(InventoryError) as caught:
            select_photo_candidates(pages, begin, end)
        self.assertEqual(caught.exception.reason, reason)
        return caught.exception

    def test_single_and_multiple_seconds_are_stable_for_both_providers(self):
        first, last = photo(T + 2), photo(T)
        pages = [page(3, last, video(T + 1)), page(3, first)]
        for provider in ('ucon', 'ubox'):
            with self.subTest(provider=provider):
                result = select_photo_candidates(reversed(pages), T, T + 3)
                self.assertEqual(result, (last, first))
                self.assertIs(result[0], last)
                self.assertIs(result[1], first)

    def test_non_pir_triggers_high_source_bits_and_statuses_are_photo_candidates(self):
        rows = (
            video(T),
            photo(T + 1, length=65534),
            photo(T + 2, event_type=3, src_event=3),
            photo(T + 3, event_type=4, src_event=132),
            photo(T + 4, src_status=2),
            photo(T + 5, src_event=5, event_type=5),
            photo(T + 6, event_type=5, src_event=0x85, src_status=0),
            photo(T + 7),
        )
        self.assertEqual(select_photo_candidates([page(len(rows), *rows)], T, T + 8),
                         (rows[3], rows[4], rows[5], rows[6], rows[7]))

    def test_pure_video_inventory_is_a_valid_empty_selection(self):
        rows = (video(T), video(T + 1), video(T + 2))
        self.assertEqual(select_photo_candidates([page(3, *rows)], T, T + 3), ())

    def test_photo_video_collision_companion_collision_and_status_conflict(self):
        clean, duplicate = photo(T + 2), photo(T + 3)
        rows = (
            photo(T), video(T),
            photo(T + 1), photo(T + 1, src_status=2),
            clean,
            duplicate, duplicate,
        )
        pages = [page(6, *rows[:4]), page(6, *rows[4:])]
        self.assertEqual(select_photo_candidates(pages, T, T + 4), (clean, duplicate))

    def test_exact_duplicates_across_pages_and_reordering(self):
        still, clip = photo(T), video(T + 1)
        variants = (
            [page(2, still, clip), page(2, still, clip)],
            [page(2, clip, still), page(2, still)],
            [page(2, still), page(2, clip, still)],
        )
        for pages in variants:
            with self.subTest(pages=pages):
                self.assertEqual(select_photo_candidates(pages, T, T + 2), (still,))

    def test_conflicting_decoding_of_one_raw_key_invalidates_inventory(self):
        conflict = photo(T, event_type=3)
        self.assertInventoryError(InventoryFailure.INVALID,
                                  [page(2, photo(T)), page(2, conflict)])

    def test_late_conflict_prevents_an_early_selection(self):
        def pages():
            yield page(3, photo(T))
            yield page(3, photo(T + 1))
            yield page(3, photo(T, src_status=2))

        result = select_photo_candidates(pages(), T, T + 2)
        self.assertEqual([record.start_time for record in result], [T + 1])

    def test_late_invalid_row_returns_no_partial_result(self):
        def pages():
            yield page(2, photo(T))
            yield page(2, photo(T + 1, length=65536))

        self.assertInventoryError(InventoryFailure.INVALID, pages(), T, T + 2)

    def test_total_coverage_precedes_window_and_type_filtering(self):
        rows = (photo(T - 6), photo(T), video(T + 1))
        self.assertEqual(select_photo_candidates([page(3, *rows)], T, T + 1),
                         (rows[1],))

    def test_half_open_window_and_existing_padded_boundaries(self):
        self.assertEqual(select_photo_candidates([page(1, photo(T))], T, T + 1),
                         (photo(T),))
        self.assertEqual(select_photo_candidates([page(1, photo(T + 1))], T, T + 1), ())
        self.assertEqual(select_photo_candidates([page(1, photo(7))], 0, 1), ())
        self.assertInventoryError(InventoryFailure.INVALID, [page(1, photo(8))], 0, 1)
        self.assertEqual(select_photo_candidates(
            [page(1, photo(MAX_SD_TIME))], MAX_SD_TIME - 1, MAX_SD_TIME), ())
        self.assertEqual(select_photo_candidates(
            [page(1, photo(MAX_SD_TIME - 1))], MAX_SD_TIME - 1, MAX_SD_TIME),
            (photo(MAX_SD_TIME - 1),))

    def test_invalid_windows(self):
        for begin, end in ((False, 1), (-1, 1), (1, 1), (2, 1),
                           (0, MAX_SD_TIME + 1), (1.0, 2), (1, 2.0)):
            with self.subTest(begin=begin, end=end):
                self.assertInventoryError(InventoryFailure.INVALID, [page(0)], begin, end)

    def test_explicit_empty_is_valid_but_missing_pages_are_incomplete(self):
        self.assertEqual(select_photo_candidates([page(0)], T, T + 1), ())
        self.assertEqual(select_photo_candidates([page(0), page(0)], T, T + 1), ())
        self.assertInventoryError(InventoryFailure.INCOMPLETE, [], T, T + 1)
        self.assertInventoryError(InventoryFailure.INVALID, None, T, T + 1)
        self.assertInventoryError(InventoryFailure.INCOMPLETE, [page(1)], T, T + 1)
        self.assertInventoryError(InventoryFailure.INVALID, [page(0, photo(T))], T, T + 1)

    def test_changed_totals_missing_identities_and_overcount(self):
        self.assertInventoryError(InventoryFailure.INCOMPLETE,
                                  [page(1, photo(T)), page(2, photo(T + 1))])
        self.assertInventoryError(InventoryFailure.INCOMPLETE,
                                  [page(2, photo(T))])
        self.assertInventoryError(InventoryFailure.INVALID,
                                  [page(1, photo(T), photo(T + 1))])

    def test_page_count_and_page_row_limits(self):
        self.assertInventoryError(InventoryFailure.INCOMPLETE,
                                  [page(0) for _ in range(1025)], T, T + 1)
        self.assertInventoryError(InventoryFailure.INVALID,
                                  [page(1, *([photo(T)] * 256))], T, T + 1)

    def test_invalid_wire_fields_and_integer_types(self):
        changes = (
            {'start_time': True}, {'start_time': float(T)}, {'start_time': -1},
            {'start_time': MAX_SD_TIME + 1},
            {'length': True}, {'length': 1.0}, {'length': -1}, {'length': 65536},
            {'event_type': True}, {'event_type': 4.0}, {'event_type': -1},
            {'event_type': 128}, {'src_event': True}, {'src_event': 4.0},
            {'src_event': -1}, {'src_event': 256}, {'src_status': True},
            {'src_status': 1.0}, {'src_status': -1}, {'src_status': 256},
            {'event_type': 3},
        )
        for change in changes:
            with self.subTest(change=change):
                self.assertInventoryError(InventoryFailure.INVALID,
                                          [page(1, photo(T, **change))], T, T + 1)

    def test_invalid_pages_totals_and_rows(self):
        for total in (True, -1, 65536, 1.0):
            with self.subTest(total=total):
                self.assertInventoryError(InventoryFailure.INVALID,
                                          [SDPage(total, ())], T, T + 1)
        for invalid in (object(), SDPage(1, [photo(T)]), page(1, object())):
            with self.subTest(invalid=type(invalid).__name__):
                self.assertInventoryError(InventoryFailure.INVALID, [invalid], T, T + 1)

    def test_iterator_failure_is_incomplete_and_errors_are_data_sparse(self):
        def broken():
            yield page(1, photo(T))
            raise RuntimeError('sensitive provider text')

        error = self.assertInventoryError(InventoryFailure.INCOMPLETE, broken(), T, T + 1)
        self.assertEqual(str(error), 'SD inventory incomplete')
        self.assertNotIn('sensitive', str(error))
        invalid = self.assertInventoryError(InventoryFailure.INVALID,
                                            [page(1, photo(T, length=65536))], T, T + 1)
        self.assertEqual(str(invalid), 'SD inventory invalid')
        self.assertNotIn(str(T), str(invalid))


if __name__ == '__main__':
    unittest.main()
