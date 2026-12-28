"""Optional read-only per-camera inspection behind `devices --check-modes`.

The CLI (`devices`), the result evaluation (`media_evidence`) and the two
reader bindings stay separate. This module owns the serial, bounded session
orchestration and the provider reader bindings. It never changes camera
settings, never requests media and never writes to any queue or database.

SESSION_GAP_S mirrors ubox_download.MIN_SESSION_GAP_S and is applied
conservatively to both providers between consecutive session attempts.

MAX_SESSION_S is the traceable conservative upper bound for one session
including cleanup, derived from the reader constants: directory search about
6 s (2 s DNS plus 2 s query, gathered in parallel, with margin), wake at most
15 s (UBox 30 x 0.5 s, Ucon 20 x 0.5 s), bind at most 16 s, media and settings
at most 35 s, one inventory list at most 21 s and close at most 2 s. The sum
is below 90 s for both providers and is rounded up to 120 s. A session only
starts when this bound still fits into the remaining total budget, and the
bound is re-checked after relay discovery before the wake, because discovery
itself consumes budget. This guarantees the absolute monotonic deadline even
though the synchronous readers cannot be preempted mid-call; no threads or
background readers are used.

Operator abort: pauses use an interruptible asyncio sleep, and the synchronous
reader path checks a pending task cancellation (first SIGINT under
asyncio.run) at phase boundaries - before the wake, before the inventory
request and before adopting an observation. Cleanup (reader close) always runs
first and always takes priority; no regular result output follows an abort.
"""
import asyncio
import time
from dataclasses import dataclass

from trailcam_smtp_bridge import camera_selection
from trailcam_smtp_bridge.camera.contracts import CameraError, Reason, Stage
from trailcam_smtp_bridge.cloud_providers import camera_key, get_provider
from trailcam_smtp_bridge.media_evidence import (
    MAX_OBSERVATION_UTC,
    MediaEvidence,
    select_evidence_device,
)

SD_WINDOW_S = 60 * 60
SD_END_GRACE_S = 60
SESSION_GAP_S = 30
TOTAL_BUDGET_S = 30 * 60
MAX_SESSION_S = 120
MAX_UINT32 = 0xFFFFFFFF

OUTCOME_STATUSES = frozenset(('inspected', 'failed', 'deferred'))

_ERROR_LABELS = frozenset((
    'camera_credentials',
    'camera_identity',
    'camera_unexpected',
    'camera_close_failed',
    'camera_budget_exhausted',
    'camera_close_uncertain',
    *(f'camera_{stage}_{reason}'
      for stage in ('select', 'open', 'list', 'close')
      for reason in ('unavailable', 'missing', 'ambiguous', 'timeout', 'incomplete',
                     'invalid', 'identity_mismatch', 'unconfirmed', 'closed', 'failed')),
))


def _error_label(error):
    """Map a camera error to a fixed sanitized label; never replay its text."""
    if isinstance(error, CameraError):
        label = f'camera_{error.stage.value}_{error.reason.value}'
        if label in _ERROR_LABELS:
            return label
    return 'camera_unexpected'


def _never_abort():
    return False


def default_abort_requested():
    """True when the running asyncio task has a pending cancellation (first SIGINT)."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return False
    return task is not None and task.cancelling() > 0


def _identity_broken(failure):
    return failure is not None and failure.reason == Reason.IDENTITY


def _budget_exhausted(deadline, clock):
    return deadline is not None and clock is not None and clock() + MAX_SESSION_S > deadline


@dataclass(frozen=True)
class CameraIdentity:
    """Typed provider, UID and canonical key carrier. Never holds credentials."""

    provider: str
    uid: str
    queue_key: str

    @classmethod
    def create(cls, provider, uid):
        spec = get_provider(provider)
        return cls(spec.name, uid, camera_key(spec.name, uid))


@dataclass(frozen=True)
class InspectionOutcome:
    """One camera's result using only a running number and fixed labels."""

    index: int
    status: str
    error: str | None = None
    local_closed: bool = True
    inventory_records: int | None = None
    close_unconfirmed: bool = False

    def __post_init__(self):
        if (type(self.index) is not int or self.index < 1
                or self.status not in OUTCOME_STATUSES
                or (self.error is not None and self.error not in _ERROR_LABELS)):
            raise ValueError('Invalid inspection outcome')


@dataclass(frozen=True)
class _SessionResult:
    error: str | None = None
    local_closed: bool = True
    attempted: bool = True
    inventory_records: int | None = None
    close_unconfirmed: bool = False


def _sd_window(now):
    """One narrow half-open UTC inventory window around the current time."""
    now = int(now)
    begin = max(0, now - SD_WINDOW_S)
    end = min(max(now + SD_END_GRACE_S, begin + 1), MAX_UINT32)
    return begin, end


def _observe_mode(evidence, identity, device, mode, *, source, observed_utc, session):
    observed = int(observed_utc)
    if not 1 <= observed <= MAX_OBSERVATION_UTC:
        return
    evidence.observe_mode(
        identity, device, mode, source=source, observed_utc=observed, session=session,
    )


def _local_closed(reader):
    """True when no reader exists or its local socket close is proven."""
    return reader is None or reader.evidence.local_closed is True


async def inspect_ucon_camera(identity, device, evidence, *, now_utc, begin, end,
                              directory=None, deadline=None, clock=None, abort_requested=None):
    """One bounded DL04 listing session via ReadSession; never requests media.

    The observation timestamp is the session open time, captured before the
    inventory request, so the list cannot rejuvenate an older observation.
    The observed value is the reader's final consistent result, adopted only
    after the listing attempt; a pure list error keeps a valid mode, while an
    identity break adopts nothing. The DL04 logout echo cannot confirm remote
    release; only that exact known case (completed listing plus proven local
    socket close) is absorbed, and cleanup always runs before any abort.
    """
    from trailcam_smtp_bridge.camera import Device, ReadSession
    from trailcam_smtp_bridge.camera.dl04_discovery import DirectoryEvidence, discover_relays
    from trailcam_smtp_bridge.camera.dl04_relay import DL04Reader

    abort = abort_requested or _never_abort
    try:
        uid, password, _ = camera_selection.relay_credentials(device)
    except camera_selection.SelectionError:
        return _SessionResult(error='camera_credentials', attempted=False)
    if uid != identity.uid or identity.provider != 'ucon':
        return _SessionResult(error='camera_identity', attempted=False)
    reader = None
    try:
        directory = directory if directory is not None else DirectoryEvidence()
        targets = await discover_relays(identity.uid, directory)
        if not targets:
            timeout = directory.dns_timeouts or directory.query_timeouts
            return _SessionResult(
                error='camera_open_timeout' if timeout else 'camera_open_unavailable',
            )
        if abort():
            raise KeyboardInterrupt
        if _budget_exhausted(deadline, clock):
            return _SessionResult(error='camera_budget_exhausted')
        reader = DL04Reader(uid, password, relay=targets[0],
                            alternatives=tuple(targets[1:]), listing=True,
                            abort_requested=abort_requested)
        session_id = evidence.begin_session(identity)
        records = None
        failure = None
        entered = False
        opened_at = None
        try:
            with ReadSession(Device(identity.uid, lambda: reader)) as session:
                entered = True
                opened_at = now_utc()
                if abort():
                    raise KeyboardInterrupt
                records = session.list_events(begin, end)
        except CameraError as error:
            failure = error
        if entered and opened_at is not None and not _identity_broken(failure):
            if abort():
                raise KeyboardInterrupt
            _observe_mode(evidence, identity, device, reader.capture_mode,
                          source='dl04_access_reply', observed_utc=opened_at, session=session_id)
        if failure is None:
            return _SessionResult(inventory_records=len(records),
                                  local_closed=reader.evidence.local_closed is True)
        if (failure.stage == Stage.CLOSE and failure.reason == Reason.UNCONFIRMED
                and records is not None and reader.evidence.local_closed is True):
            return _SessionResult(inventory_records=len(records), close_unconfirmed=True)
        return _SessionResult(error=_error_label(failure),
                              local_closed=reader.evidence.local_closed is True)
    except CameraError as error:
        return _SessionResult(error=_error_label(error), local_closed=_local_closed(reader))
    except Exception:
        return _SessionResult(error='camera_unexpected', local_closed=_local_closed(reader))


async def inspect_ubox_camera(identity, device, evidence, *, now_utc, begin, end,
                              directory=None, deadline=None, clock=None, abort_requested=None):
    """One bounded UBox open/pages/close session; never requests media.

    Access replies can still arrive during the inventory query, so the observed
    value is the reader's final consistent result, adopted only after the
    listing attempt; its timestamp is the session open time so the list cannot
    rejuvenate older observations. A pure list error keeps a valid mode, while
    an identity break adopts nothing. close() is guaranteed in a finally block
    and always takes priority over any abort or deadline.
    """
    from trailcam_smtp_bridge.camera import p4p_relay
    from trailcam_smtp_bridge.camera.ubox_relay import UBoxReader

    abort = abort_requested or _never_abort
    try:
        uid, password, _ = camera_selection.relay_credentials(device)
    except camera_selection.SelectionError:
        return _SessionResult(error='camera_credentials', attempted=False)
    if uid != identity.uid or identity.provider != 'ubox':
        return _SessionResult(error='camera_identity', attempted=False)
    reader = None
    try:
        directory = directory if directory is not None else p4p_relay.DirectoryEvidence()
        peers = await p4p_relay.discover_relay_endpoints(identity.uid, directory)
        if not peers:
            timeout = directory.dns_timeouts or directory.query_timeouts
            return _SessionResult(
                error='camera_open_timeout' if timeout else 'camera_open_unavailable',
            )
        if abort():
            raise KeyboardInterrupt
        if _budget_exhausted(deadline, clock):
            return _SessionResult(error='camera_budget_exhausted')
        reader = UBoxReader(uid, password, relay=peers[0], alternatives=tuple(peers[1:]),
                            abort_requested=abort_requested)
        session_id = evidence.begin_session(identity)
        records = None
        error_label = None
        identity_broken = False
        opened = False
        opened_at = None
        try:
            try:
                reader.open()
                opened = True
                opened_at = now_utc()
                if abort():
                    raise KeyboardInterrupt
                pages = reader.pages(begin, end)
                records = tuple(row for page in pages for row in page.records)
            except CameraError as error:
                error_label = _error_label(error)
                identity_broken = error.reason == Reason.IDENTITY
            if abort():
                raise KeyboardInterrupt
            if opened and not identity_broken:
                _observe_mode(evidence, identity, device, reader.capture_mode,
                              source='ubox_access_reply', observed_utc=opened_at, session=session_id)
        finally:
            try:
                reader.close()
            except Exception:
                if error_label is None:
                    error_label = 'camera_close_failed'
        return _SessionResult(
            error=error_label,
            local_closed=reader.evidence.local_closed is True,
            inventory_records=len(records) if records is not None else None,
        )
    except CameraError as error:
        return _SessionResult(error=_error_label(error), local_closed=_local_closed(reader))
    except Exception:
        return _SessionResult(error='camera_unexpected', local_closed=_local_closed(reader))


async def run_inspection(identities, devices, evidence, *, provider, now_utc,
                         clock=time.monotonic, sleep=None,
                         total_budget_s=TOTAL_BUDGET_S, session_gap_s=SESSION_GAP_S,
                         max_session_s=MAX_SESSION_S,
                         ucon_session=None, ubox_session=None, abort_requested=None):
    """Inspect each uniquely bound camera serially with one bounded session each.

    An absolute monotonic deadline (start plus total_budget_s) is checked before
    the first access, after every pause and before each session start; a session
    only starts when the conservative per-session bound still fits into the
    remaining budget, and the adapters re-check it after relay discovery before
    the wake. Pauses use an interruptible sleep, and a pending task cancellation
    (operator abort) raises KeyboardInterrupt at every phase boundary: before
    each camera (including deferred ones), after every adapter call including
    its cleanup, and once more before returning, so no regular result output
    can follow an abort. Sessions never run in parallel; an uncertain local
    close stops any further session. Remaining cameras are reported deferred
    with a fixed label.
    """
    spec = get_provider(provider)
    if not isinstance(devices, list) or not isinstance(evidence, MediaEvidence):
        raise ValueError('Invalid inspection input')
    identities = tuple(identities)
    for identity in identities:
        if not isinstance(identity, CameraIdentity) or identity.provider != spec.name:
            raise ValueError('Invalid inspection identity')
    if sleep is None:
        sleep = asyncio.sleep
    if abort_requested is None:
        abort_requested = default_abort_requested
    if spec.name == 'ucon':
        session_fn = ucon_session if ucon_session is not None else inspect_ucon_camera
    elif spec.name == 'ubox':
        session_fn = ubox_session if ubox_session is not None else inspect_ubox_camera
    else:
        raise ValueError('Unsupported inspection provider')
    deadline = clock() + total_budget_s
    outcomes = []
    last_end = None
    stop_label = None
    for index, identity in enumerate(identities, 1):
        if abort_requested():
            raise KeyboardInterrupt
        if stop_label is not None:
            outcomes.append(InspectionOutcome(index, 'deferred', error=stop_label))
            continue
        if last_end is not None:
            wait = max(0.0, session_gap_s - (clock() - last_end))
            if clock() + wait + max_session_s > deadline:
                stop_label = 'camera_budget_exhausted'
                outcomes.append(InspectionOutcome(index, 'deferred', error=stop_label))
                continue
            if wait > 0:
                await sleep(wait)
            if abort_requested():
                raise KeyboardInterrupt
        if clock() + max_session_s > deadline:
            stop_label = 'camera_budget_exhausted'
            outcomes.append(InspectionOutcome(index, 'deferred', error=stop_label))
            continue
        try:
            device = select_evidence_device(identity, devices)
        except camera_selection.SelectionError:
            outcomes.append(InspectionOutcome(index, 'failed', error='camera_identity'))
            continue
        begin, end = _sd_window(now_utc())
        result = await session_fn(identity, device, evidence, now_utc=now_utc,
                                  begin=begin, end=end, deadline=deadline, clock=clock,
                                  abort_requested=abort_requested)
        if abort_requested():
            raise KeyboardInterrupt
        if result.error == 'camera_budget_exhausted':
            stop_label = 'camera_budget_exhausted'
            outcomes.append(InspectionOutcome(index, 'deferred', error=stop_label))
            continue
        outcomes.append(InspectionOutcome(
            index,
            'failed' if result.error is not None else 'inspected',
            error=result.error,
            local_closed=result.local_closed,
            inventory_records=result.inventory_records,
            close_unconfirmed=result.close_unconfirmed,
        ))
        if result.attempted:
            last_end = clock()
        if not result.local_closed:
            stop_label = 'camera_close_uncertain'
    if abort_requested():
        raise KeyboardInterrupt
    return tuple(outcomes)
