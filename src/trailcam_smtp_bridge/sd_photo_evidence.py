"""Read-only schema-4 evidence checks for conservative SD photo candidates."""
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
    sources: set[str] = field(default_factory=set)
    ubox_time: int | None = None


def _valid_sd_time(value: object) -> bool:
    return type(value) is int and 0 <= value <= MAX_SD_TIME


def _valid_cloud_time(value: object) -> bool:
    return type(value) is int and 0 < value <= MAX_CLOUD_TIME


def _ubox_time(itemid: object) -> int | None:
    if type(itemid) is not str or len(itemid) > 512:
        return None
    match = UBOX_SD_ID.fullmatch(itemid)
    if match is None or len(match.group(1)) > 10:
        return None
    stamp = int(match.group(1))
    return stamp if stamp <= MAX_SD_TIME else None


def _identity(groups: dict, provider: str, table: str, index: int, itemid: object) -> _IdentityEvidence:
    valid_id = type(itemid) is str and bool(itemid.strip()) and len(itemid) <= 512
    key = ('id', itemid) if valid_id else ('row', table, index)
    group = groups.setdefault(key, _IdentityEvidence())
    group.sources.add(table)
    if provider == 'ubox' and group.ubox_time is None:
        group.ubox_time = _ubox_time(itemid)
    return group


def _valid_cleanup(value: object) -> bool:
    return type(value) is int and value >= 0


def _collect_evidence(db: sqlite3.Connection, key: str, provider: str) -> list[_IdentityEvidence]:
    downloads = db.execute('SELECT itemid,sd_time FROM downloads WHERE camera_uid=?', (key,)).fetchall()
    events = db.execute('SELECT itemid,et_utc FROM events WHERE camera_uid=?', (key,)).fetchall()
    marks = db.execute('SELECT itemid,et_utc FROM delivery_marks WHERE camera_uid=?', (key,)).fetchall()
    cleanups = db.execute('SELECT itemid,removed_utc FROM media_cleanup WHERE camera_uid=?', (key,)).fetchall()
    historical = db.execute('SELECT itemid,et_utc FROM historical_deliveries WHERE camera_uid=?',
                            (key,)).fetchall()
    groups: dict = {}
    for index, (itemid, stamp) in enumerate(downloads):
        _identity(groups, provider, 'downloads', index, itemid).downloads.add(stamp)
    for table, rows in (('events', events), ('delivery_marks', marks),
                        ('historical_deliveries', historical)):
        for index, (itemid, stamp) in enumerate(rows):
            _identity(groups, provider, table, index, itemid).cloud_times.add(stamp)
    for index, (itemid, removed) in enumerate(cleanups):
        _identity(groups, provider, 'media_cleanup', index, itemid).cleanups.add(removed)
    return list(groups.values())


def _evidence_times(groups: list[_IdentityEvidence], provider: str) -> tuple[set[int], set[int], set[int]]:
    evidenced: set[int] = set()
    unclear: set[int] = set()
    unclear_cloud_times: set[int] = set()
    for group in groups:
        downloads = {value for value in group.downloads if _valid_sd_time(value)}
        invalid_download = len(downloads) != len(group.downloads)
        invalid_cleanup = any(not _valid_cleanup(value) for value in group.cleanups)
        if provider == 'ubox':
            if group.ubox_time is None:
                if downloads:
                    if invalid_download or invalid_cleanup or len(downloads) != 1:
                        unclear.update(downloads)
                    else:
                        evidenced.update(downloads)
                continue
            if group.sources == {'historical_deliveries'}:
                unclear.add(group.ubox_time)
                continue
            affected = {group.ubox_time, *downloads}
            conflict = (invalid_download or invalid_cleanup or len(downloads) > 1
                        or any(stamp != group.ubox_time for stamp in downloads)
                        or any(type(stamp) is not int or stamp != group.ubox_time
                               for stamp in group.cloud_times))
            if conflict:
                unclear.update(affected)
            else:
                evidenced.add(group.ubox_time)
            continue

        cloud_times = {value for value in group.cloud_times if _valid_cloud_time(value)}
        invalid_cloud = len(cloud_times) != len(group.cloud_times)
        if not downloads:
            unclear_cloud_times.update(cloud_times)
            continue
        conflict = (invalid_download or invalid_cleanup or invalid_cloud
                    or len(downloads) != 1 or len(cloud_times) > 1
                    or any(abs(stamp - cloud) > CLOUD_TOLERANCE
                           for stamp in downloads for cloud in cloud_times))
        if conflict:
            unclear.update(downloads)
            unclear_cloud_times.update(cloud_times)
        else:
            evidenced.update(downloads)
    return evidenced, unclear, unclear_cloud_times


def assess_photo_candidates(db: sqlite3.Connection, key: str,
                            candidates: Iterable[Recording]) -> tuple[PhotoEvidence, ...]:
    """Classify candidates without writes, connection changes or transaction control."""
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
    evidenced, unclear, unclear_cloud_times = _evidence_times(groups, provider)
    decisions = []
    for candidate, stamp in zip(rows, seconds):
        if (stamp in unclear
                or any(abs(stamp - cloud) <= CLOUD_TOLERANCE for cloud in unclear_cloud_times)):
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
