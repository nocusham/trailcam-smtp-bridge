"""Conservative, provider-independent photo selection from complete SD pages."""
from collections.abc import Iterable
from enum import StrEnum
from itertools import islice

from .camera.contracts import CameraError, Recording, SDPage
from .camera.dl04_sd import query_bounds

MAX_SD_TIME = 0xffffffff
MAX_SD_LENGTH = 0xffff
MAX_INVENTORY_TOTAL = 0xffff
MAX_PAGE_RECORDS = 0xff
MAX_PAGES = 1024
PHOTO_LENGTH = 65535
PHOTO_EVENT = 4
PHOTO_STATUS = 1


class InventoryFailure(StrEnum):
    INVALID = 'invalid'
    INCOMPLETE = 'incomplete'


class InventoryError(ValueError):
    """A fixed diagnostic that never includes inventory values."""

    def __init__(self, reason: InventoryFailure):
        self.reason = InventoryFailure(reason)
        super().__init__(f'SD inventory {self.reason.value}')


def _valid_wire_record(record: object) -> bool:
    if not isinstance(record, Recording):
        return False
    values = (record.start_time, record.length, record.event_type,
              record.src_event, record.src_status)
    return (all(type(value) is int for value in values)
            and 0 <= record.start_time <= MAX_SD_TIME
            and 0 <= record.length <= MAX_SD_LENGTH
            and 0 <= record.event_type <= 0x7f
            and 0 <= record.src_event <= 0xff
            and 0 <= record.src_status <= 0xff
            and record.event_type == (record.src_event & 0x7f))


def _is_photo_candidate(record: object) -> bool:
    return (_valid_wire_record(record)
            and record.length == PHOTO_LENGTH
            and record.event_type == PHOTO_EVENT
            and record.src_event == PHOTO_EVENT
            and record.src_status == PHOTO_STATUS)


def select_photo_candidates(pages: Iterable[SDPage], begin: int, end: int) -> tuple[Recording, ...]:
    """Return at most one strict photo candidate per second in [begin, end)."""
    try:
        first, last = query_bounds(begin, end)
    except CameraError:
        raise InventoryError(InventoryFailure.INVALID) from None
    if not isinstance(pages, Iterable):
        raise InventoryError(InventoryFailure.INVALID)
    try:
        inventory = tuple(islice(pages, MAX_PAGES + 1))
    except Exception:
        raise InventoryError(InventoryFailure.INCOMPLETE) from None
    if not inventory or len(inventory) > MAX_PAGES:
        raise InventoryError(InventoryFailure.INCOMPLETE)

    expected = None
    unique: dict[tuple[int, int, int, int], Recording] = {}
    for page in inventory:
        if (not isinstance(page, SDPage) or type(page.total) is not int
                or not 0 <= page.total <= MAX_INVENTORY_TOTAL
                or type(page.records) is not tuple or len(page.records) > MAX_PAGE_RECORDS):
            raise InventoryError(InventoryFailure.INVALID)
        if page.total and not page.records:
            raise InventoryError(InventoryFailure.INCOMPLETE)
        if len(page.records) > page.total:
            raise InventoryError(InventoryFailure.INVALID)
        if expected is None:
            expected = page.total
        elif page.total != expected:
            raise InventoryError(InventoryFailure.INCOMPLETE)
        for record in page.records:
            if not _valid_wire_record(record) or not first <= record.start_time <= last:
                raise InventoryError(InventoryFailure.INVALID)
            previous = unique.setdefault(record.key, record)
            if previous != record:
                raise InventoryError(InventoryFailure.INVALID)
            if len(unique) > expected:
                raise InventoryError(InventoryFailure.INVALID)
    if len(unique) != expected:
        raise InventoryError(InventoryFailure.INCOMPLETE)

    by_second: dict[int, list[Recording]] = {}
    for record in unique.values():
        by_second.setdefault(record.start_time, []).append(record)
    selected = []
    for stamp in sorted(by_second):
        rows = by_second[stamp]
        if begin <= stamp < end and len(rows) == 1 and _is_photo_candidate(rows[0]):
            selected.append(rows[0])
    return tuple(selected)
