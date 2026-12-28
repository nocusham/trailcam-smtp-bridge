"""Read-only schema-4 evidence checks for conservative SD photo candidates."""
import json
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass, field
from enum import StrEnum

from .camera.contracts import Recording
from .cloud_providers import camera_key, split_camera_key
from .sd_photo_selection import MAX_SD_TIME, _is_photo_candidate

MAX_CLOUD_TIME = 4102444800
CLOUD_TOLERANCE = 2
UBOX_SD_ID = re.compile(r'ubox-sd-(0|[1-9][0-9]*)', re.ASCII)
UBOX_PHOTO_ID = re.compile(r'ubox-photo-(0|[1-9][0-9]*)', re.ASCII)


class EvidenceStatus(StrEnum):
    NO_RELEVANT_EVIDENCE = 'no_relevant_evidence'
    ALREADY_EVIDENCED = 'already_evidenced'
    UNCLEAR_OR_CONFLICTING = 'unclear_or_conflicting'


@dataclass(frozen=True)
class PhotoEvidence:
    candidate: Recording
    status: EvidenceStatus

    @property
    def is_new(self) -> bool:
        return self.status is EvidenceStatus.NO_RELEVANT_EVIDENCE


@dataclass
class _IdentityEvidence:
    downloads: set[object] = field(default_factory=set)
    cloud_times: set[object] = field(default_factory=set)
    cleanups: set[object] = field(default_factory=set)
    itemid: object = None
    event_records: list[tuple[object, object]] = field(default_factory=list)
    mark_times: set[object] = field(default_factory=set)
    ubox_time: int | None = None


def _valid_sd_time(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_SD_TIME


def _valid_cloud_time(value: object) -> bool:
    return type(value) is int and 0 < value <= MAX_CLOUD_TIME


def _ubox_time(itemid: object) -> int | None:
    """Exact SD second for an automatic UBox clip or original-photo identity."""
    if type(itemid) is not str or len(itemid) > 512:
        return None
    match = UBOX_SD_ID.fullmatch(itemid) or UBOX_PHOTO_ID.fullmatch(itemid)
    if match is None or len(match.group(1)) > 10:
        return None
    stamp = int(match.group(1))
    return stamp if stamp <= MAX_SD_TIME else None


def _identity(groups: dict, provider: str, table: str, index: int, itemid: object) -> _IdentityEvidence:
    valid_id = type(itemid) is str and bool(itemid.strip()) and len(itemid) <= 512
    key = ('id', itemid) if valid_id else ('row', table, index)
    group = groups.setdefault(key, _IdentityEvidence())
    group.itemid = itemid
    if provider == 'ubox' and group.ubox_time is None:
        group.ubox_time = _ubox_time(itemid)
    return group


def _valid_cleanup(value: object) -> bool:
    return type(value) is int and value >= 0


def _invalid_json_constant(value: object) -> None:
    raise ValueError('Invalid JSON constant')


def _event_kind(itemid: object, stamp: object, raw: object) -> str:
    if type(raw) is not str:
        return 'invalid'
    try:
        metadata = json.loads(raw, parse_constant=_invalid_json_constant)
    except (TypeError, ValueError, RecursionError):
        return 'invalid'
    if not isinstance(metadata, dict):
        return 'invalid'
    if type(metadata.get('itemid')) is not str or metadata['itemid'] != itemid:
        return 'invalid'
    if (type(metadata.get('et_utc')) is not int or type(stamp) is not int
            or metadata['et_utc'] != stamp):
        return 'invalid'
    kind = metadata.get('type')
    if type(kind) is not int:
        return 'invalid'
    if kind != 4:
        return 'other'
    if 'source_kind' in metadata and metadata['source_kind'] != 'video_derived':
        return 'invalid'
    if 'video_derived' in metadata and not isinstance(metadata['video_derived'], dict):
        return 'invalid'
    return 'manual'


def _collect_evidence(db: sqlite3.Connection, key: str, provider: str) -> list[_IdentityEvidence]:
    downloads = db.execute('SELECT itemid,sd_time FROM downloads WHERE camera_uid=?', (key,)).fetchall()
    if provider == 'ubox':
        events = db.execute('SELECT itemid,et_utc,metadata_json FROM events WHERE camera_uid=?',
                            (key,)).fetchall()
    else:
        events = db.execute('SELECT itemid,et_utc FROM events WHERE camera_uid=?', (key,)).fetchall()
    marks = db.execute('SELECT itemid,et_utc FROM delivery_marks WHERE camera_uid=?', (key,)).fetchall()
    cleanups = db.execute('SELECT itemid,removed_utc FROM media_cleanup WHERE camera_uid=?', (key,)).fetchall()
    historical = db.execute('SELECT itemid,et_utc FROM historical_deliveries WHERE camera_uid=?',
                            (key,)).fetchall()
    groups: dict = {}
    for index, (itemid, stamp) in enumerate(downloads):
        _identity(groups, provider, 'downloads', index, itemid).downloads.add(stamp)
    for index, row in enumerate(events):
        itemid, stamp = row[:2]
        group = _identity(groups, provider, 'events', index, itemid)
        group.cloud_times.add(stamp)
        if provider == 'ubox':
            group.event_records.append((stamp, row[2]))
    for index, (itemid, stamp) in enumerate(marks):
        group = _identity(groups, provider, 'delivery_marks', index, itemid)
        group.cloud_times.add(stamp)
        group.mark_times.add(stamp)
    for index, (itemid, removed) in enumerate(cleanups):
        _identity(groups, provider, 'media_cleanup', index, itemid).cleanups.add(removed)
    for index, (itemid, stamp) in enumerate(historical):
        _identity(groups, provider, 'historical_deliveries', index, itemid).cloud_times.add(stamp)
    return list(groups.values())


def _residual_times(group: _IdentityEvidence) -> set[int]:
    marks = {value for value in group.mark_times if _valid_sd_time(value)}
    events = {stamp for stamp, _ in group.event_records if _valid_sd_time(stamp)}
    return marks | events


def _manual_residual_times(group: _IdentityEvidence) -> tuple[set[int], bool]:
    times = {value for value in group.mark_times if _valid_sd_time(value)}
    invalid_metadata = False
    for stamp, raw in group.event_records:
        kind = _event_kind(group.itemid, stamp, raw)
        if kind == 'invalid':
            invalid_metadata = True
        if kind in ('manual', 'invalid') and _valid_sd_time(stamp):
            times.add(stamp)
    return times, invalid_metadata


def _block_cloud_ranges(unclear: set[int], cloud_times: set[int]) -> None:
    for cloud in cloud_times:
        for offset in range(-CLOUD_TOLERANCE, CLOUD_TOLERANCE + 1):
            stamp = cloud + offset
            if 0 <= stamp <= MAX_SD_TIME:
                unclear.add(stamp)


def _evidence_times(groups: list[_IdentityEvidence], provider: str) -> tuple[set[int], set[int]]:
    evidenced: set[int] = set()
    unclear: set[int] = set()
    for group in groups:
        downloads = {value for value in group.downloads if _valid_sd_time(value)}
        invalid_download = len(downloads) != len(group.downloads)
        invalid_cleanup = any(not _valid_cleanup(value) for value in group.cleanups)
        if provider == 'ubox':
            if group.ubox_time is None:
                manual_times, invalid_metadata = _manual_residual_times(group)
                if downloads:
                    conflict = (invalid_download or invalid_cleanup or invalid_metadata
                                or len(downloads) != 1
                                or any(stamp not in downloads for stamp in manual_times))
                    if conflict:
                        unclear.update(downloads)
                        unclear.update(manual_times)
                    else:
                        evidenced.update(downloads)
                    continue
                unclear.update(manual_times)
                continue
            if not downloads and not group.event_records and not group.mark_times:
                unclear.add(group.ubox_time)
                continue
            residual_times = _residual_times(group)
            invalid_metadata = any(_event_kind(group.itemid, stamp, raw) != 'manual'
                                   for stamp, raw in group.event_records)
            affected = {group.ubox_time, *downloads}
            conflict = (invalid_download or invalid_cleanup or invalid_metadata
                        or len(downloads) > 1
                        or any(stamp != group.ubox_time for stamp in downloads)
                        or any(type(stamp) is not int or stamp != group.ubox_time
                               for stamp in group.cloud_times))
            if conflict:
                unclear.update(affected)
                unclear.update(residual_times)
            else:
                evidenced.add(group.ubox_time)
            continue

        cloud_times = {value for value in group.cloud_times if _valid_cloud_time(value)}
        invalid_cloud = len(cloud_times) != len(group.cloud_times)
        if not downloads:
            _block_cloud_ranges(unclear, cloud_times)
            continue
        conflict = (invalid_download or invalid_cleanup or invalid_cloud
                    or len(downloads) != 1 or len(cloud_times) > 1
                    or any(abs(stamp - cloud) > CLOUD_TOLERANCE
                           for stamp in downloads for cloud in cloud_times))
        if conflict:
            unclear.update(downloads)
            _block_cloud_ranges(unclear, cloud_times)
        else:
            evidenced.update(downloads)
    return evidenced, unclear


def assess_photo_candidates(db: sqlite3.Connection, key: str,
                            candidates: Iterable[Recording]) -> tuple[PhotoEvidence, ...]:
    """Classify candidates without writes, connection changes or transaction control."""
    if db.text_factory is not str:
        raise ValueError('Unsupported SQLite text factory')
    try:
        provider, uid = split_camera_key(key)
        if camera_key(provider, uid) != key:
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError('Invalid canonical camera key') from None
    try:
        rows = tuple(candidates)
    except Exception:
        raise ValueError('Invalid SD photo candidates') from None
    seconds = []
    for candidate in rows:
        if not _is_photo_candidate(candidate):
            raise ValueError('Invalid SD photo candidate')
        seconds.append(candidate.start_time)
    if len(set(seconds)) != len(seconds):
        raise ValueError('Duplicate SD photo candidate second')
    if (db.execute('PRAGMA user_version').fetchone() != (4,)
            or db.execute('PRAGMA application_id').fetchone() != (0,)):
        raise ValueError('Unsupported queue schema')

    groups = _collect_evidence(db, key, provider)
    evidenced, unclear = _evidence_times(groups, provider)
    decisions = []
    for candidate, stamp in zip(rows, seconds):
        if stamp in unclear:
            status = EvidenceStatus.UNCLEAR_OR_CONFLICTING
        elif stamp in evidenced:
            status = EvidenceStatus.ALREADY_EVIDENCED
        else:
            status = EvidenceStatus.NO_RELEVANT_EVIDENCE
        decisions.append(PhotoEvidence(candidate, status))
    return tuple(decisions)


def new_photo_candidates(db: sqlite3.Connection, key: str,
                         candidates: Iterable[Recording]) -> tuple[Recording, ...]:
    """Return only candidates without relevant evidence, without granting read access."""
    return tuple(row.candidate for row in assess_photo_candidates(db, key, candidates)
                 if row.is_new)
