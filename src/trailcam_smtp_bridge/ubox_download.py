"""Passive UBox activity hints and sequential, verified SD clip/photo delivery."""
import hashlib
import json
import sqlite3
import tempfile
import time
from pathlib import Path
from zoneinfo import ZoneInfo

from . import route_state
from .camera import CameraError, Reason, Stage, p4p_relay
from .camera.ubox_relay import UBoxReader, unique_videos
from .camera_selection import SelectionError, relay_credentials, select_device
from .camera_telemetry import device_info, integer
from .cloud_image import validate_original, validate_video_jpeg
from .cloud_providers import split_camera_key
from .download_retry import FAILURE_REASONS, record_camera_incident
from .event_metadata import event_battery
from .health_alerts import observe
from .media_evidence import select_evidence_device
from .media_retention import capture_cutoff
from .native_download import receipt, retry_reason, write_native
from .queue_download import store_download
from .queue_smtp import DeliveryError
from .safe_diagnostics import VideoDecodeError, VideoValidationError
from .sd_photo_evidence import new_photo_candidates
from .sd_photo_selection import InventoryError, select_photo_candidates
from .video_delivery import _encode_base_jpeg, _save_private_new
from .video_jpeg import render_clip_scene, video_attachment_filename

UBOX_OVERLAP_S = 15 * 60
MIN_SESSION_GAP_S = 30
SELF_ACTIVITY_GRACE_S = 30
EMPTY_SESSION_GRACE_S = 120  # After an empty scan, absorb delayed own-session echo (~90 s).
SESSION_BLOCK_UTC = 4102444800  # 2100-01-01: effectively permanent session block.
FUTURE_TOLERANCE_S = 300  # Hints more than 5 min ahead are implausible; never baseline them.
RECHECK_DELAY_S = 120  # Wait between bounded rechecks of an empty inventory.
MAX_RECHECK_WINDOW_S = 180  # Recheck anchored to the hint, never extended by own sessions.
MAX_PHOTO_ATTEMPTS = 3  # Permanent data/identity failures per candidate before skipping.
UBOX_FAILURE_REASONS = (*FAILURE_REASONS, 'video_decode')
PHOTO_FAILURE_PREFIX = 'photo_'

# Photo transfer errors that indicate a permanently unsuitable candidate rather
# than a transient transport problem. These are bounded per candidate.
_PERMANENT_PHOTO_REASONS = frozenset({
    Reason.IDENTITY, Reason.INVALID, Reason.NOT_ORIGINAL, Reason.CHECKSUM,
})

# Process-wide block after an uncertain local UDP close. An OSError from the
# local close() leaves the port state uncertain; opening any new relay session
# in the same worker run could collide with the old binding. The block covers
# every camera (not just the affected one) and lasts for the rest of the run.
# A restart clears it: process exit releases all sockets, so a fresh run starts
# from a known-clean local state. The per-camera reason marker keeps the event
# visible in the queue and is cleared by the next successful session.
_close_uncertain = False


def _reset_close_uncertain():
    """Clear the process-wide uncertain-close block (test hook and restart path)."""
    global _close_uncertain
    _close_uncertain = False


def close_uncertain():
    """Return True when an uncertain local close blocks all further relay openings.

    Checked centrally by the worker before any provider's relay reservation,
    discovery, or opening, so one camera's uncertain UDP close() also stops
    Ucon retrievals in the same process run. A process restart clears the block.
    """
    return _close_uncertain


def _block_sessions(db, key, now):
    """Mark the camera and set the process-wide block after an uncertain close.

    A missing remote CLOSE_REPLY is harmless (the local socket is closed), but an
    OSError from the local UDP close() leaves the port state uncertain. The
    process-wide flag blocks every further relay opening in this worker run; a
    restart is the documented resume path. The per-camera marker applies only the
    normal session gap so no manual SQL change is ever needed.
    """
    global _close_uncertain
    _close_uncertain = True
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''UPDATE ubox_intake SET next_due=?,reason='local_close_uncertain',
                      last_failure=?,failures=failures+1 WHERE camera_uid=?''',
                   (now + MIN_SESSION_GAP_S, now, key))


def _activity(device, uid):
    info = device_info(device, uid) or {}
    return integer(info.get('latest_active_utc'), 1, 4102444800)


def _apply_hint(db, key, stamp, now):
    """Apply one activity hint: baseline it, absorb it as echo, or set mode flags.

    Shared by the cloud poll path (sync_ubox_activity) and the post-session
    refresh path (_complete/_complete_photo) so both treat hints identically.

    Photo due-ness uses pending_active_utc; video due-ness uses more_clips. On
    genuinely new activity BOTH flags are set independently: the hint alone cannot
    distinguish photo from video work, and new activity must reach the configured
    mode even when the other mode still has open work. A mode clears only its own
    flag on completion.

    Hints implausibly far in the future are ignored without poisoning the baseline.
    After an unproductive session (reason='empty_scan') a longer grace absorbs the
    documented delayed own-session echo. After a productive session a short grace
    applies, but hints inside it are NOT silently absorbed: they set the mode flags
    so a bounded recheck can distinguish a genuine follow-up capture from an echo.
    The other mode's backlog flag is never a reason to absorb a hint — it marks
    open work, not covered activity. Ambiguous hints preserve an existing anchor;
    a genuinely newer hint moves it monotonically so the current recheck starts at
    the current hint. Own-session echoes inside either grace period cannot extend it.
    """
    if type(stamp) is not int or type(now) is not int or now <= 0:
        raise ValueError('Invalid UBox activity hint')
    if stamp > now + FUTURE_TOLERANCE_S:
        # Implausible future hint (clock skew or corrupt data). Do not baseline it
        # and do not wake; a future anchor would also never expire a recheck window.
        return
    with db:
        db.execute('BEGIN IMMEDIATE')
        baseline, last, pending, more, reason = db.execute(
            'SELECT baseline_active_utc,last_session_utc,pending_active_utc,more_clips,reason '
            'FROM ubox_intake WHERE camera_uid=?', (key,)).fetchone()
        if baseline is not None and stamp <= baseline:
            return
        if baseline is None:
            db.execute('UPDATE ubox_intake SET baseline_active_utc=? WHERE camera_uid=?', (stamp, key))
            return
        ambiguous = last is not None and stamp <= last + (
            EMPTY_SESSION_GRACE_S if reason == 'empty_scan' else SELF_ACTIVITY_GRACE_S)
        if ambiguous and reason == 'empty_scan':
            db.execute('UPDATE ubox_intake SET baseline_active_utc=? WHERE camera_uid=?',
                       (stamp, key))
            return
        db.execute('''UPDATE ubox_intake SET
                      pending_active_utc=CASE WHEN ?=1 THEN COALESCE(pending_active_utc,?)
                      ELSE MAX(COALESCE(pending_active_utc,0),?) END,
                      more_clips=1 WHERE camera_uid=?''',
                   (int(ambiguous), stamp, stamp, key))


def sync_ubox_activity(db, key, device, now):
    """Validate the device observation and apply its activity hint via _apply_hint."""
    provider, uid = split_camera_key(key)
    if provider != 'ubox' or device.get('device_uid') != uid or type(now) is not int or now <= 0:
        raise ValueError('Invalid UBox observation')
    stamp = _activity(device, uid)
    if stamp is None:
        return
    _apply_hint(db, key, stamp, now)


def ubox_due(db, key, now, *, routes=None):
    """Video due-ness: clip-series flag, plus legacy paths for pre-separation state.

    Rows written before the mode separation carry pending_active_utc with
    more_clips=0 (the old shared hint). The first legacy path treats a pending
    hint newer than the baseline as potential video work so existing installations
    keep draining after the update. The second legacy path covers error retries:
    the old code let an echo raise the baseline above the pending hint during the
    error backoff, so a failed video job with failures>0 must still wake. New-code
    photo handoff and recheck states always have failures=0 and never match either
    legacy path. New photo failures carry the explicit `photo_` reason prefix and
    are excluded from the legacy video error path; unqualified reasons remain
    compatible with genuine schema-4 video retries.
    """
    if _close_uncertain:
        # Process-wide block after an uncertain local close: no relay opening.
        return False
    if not db.execute('''SELECT 1 FROM ubox_intake WHERE camera_uid=?
            AND (more_clips=1 OR (pending_active_utc IS NOT NULL AND (
                 pending_active_utc>COALESCE(baseline_active_utc,0)
                 OR (failures>0 AND reason NOT IN ('empty_scan','local_close_uncertain')
                     AND substr(reason,1,?)<>?))))
            AND next_due<=?
            AND (last_session_utc IS NULL OR last_session_utc<=?)''',
                      (key, len(PHOTO_FAILURE_PREFIX), PHOTO_FAILURE_PREFIX,
                       now, now - MIN_SESSION_GAP_S)).fetchone():
        return False
    if routes is None:
        # Without a current profile, defer conservatively on any uncertain route.
        return not route_state.blocked(db, key)
    return any(not route_state.blocked(db, key, r.recipient.lower()) for r in routes)


def _itemid(stamp):
    return f'ubox-sd-{stamp}'


def _photo_itemid(stamp):
    return f'ubox-photo-{stamp}'


def select_unprocessed_clips(db, key, records, *, start_utc, now, automatic_days=90):
    """Deduplicate by camera and SD second even after media or event pruning.

    Both automatic identity forms are matched so a retained photo receipt also
    blocks the later clip path for the same capture second (and vice versa).
    """
    begin = max(start_utc, capture_cutoff(now, automatic_days))
    candidates = unique_videos(records, begin, now + 60)
    known = '''SELECT 1 FROM downloads WHERE camera_uid=:key AND sd_time=:stamp
               UNION ALL SELECT 1 FROM downloads WHERE camera_uid=:key AND itemid IN (:id,:photo_id)
               UNION ALL SELECT 1 FROM events WHERE camera_uid=:key AND itemid IN (:id,:photo_id)
               UNION ALL SELECT 1 FROM delivery_marks WHERE camera_uid=:key AND itemid IN (:id,:photo_id)
               UNION ALL SELECT 1 FROM media_cleanup WHERE camera_uid=:key AND itemid IN (:id,:photo_id) LIMIT 1'''
    return [r for r in candidates if not db.execute(
        known, {'key': key, 'stamp': r.start_time, 'id': _itemid(r.start_time),
                'photo_id': _photo_itemid(r.start_time)}).fetchone()]


def _scan_begin(db, key, now, automatic_days):
    """Full eligible window; last_scan_utc never excludes potentially open work.

    Mode switches must not move the window past unprocessed seconds of the other
    mode, so the window always starts at the intake start or retention cutoff.
    Deduplication against durable evidence makes re-scanning safe.
    """
    start, = db.execute('SELECT start_utc FROM ubox_intake WHERE camera_uid=?', (key,)).fetchone()
    return max(start, capture_cutoff(now, automatic_days))


async def _read_one(db, profile, device, now, automatic_days, *, evidence=None):
    """Scan the full window; return (clip, clips_left, photos_pending, clip_rows_empty, closed)."""
    key = profile.queue_key
    begin = _scan_begin(db, key, now, automatic_days)
    uid, password, _ = relay_credentials(device)
    if (profile.provider != 'ubox' or uid != profile.uid or profile.reader != 'native'
            or not profile.camera_timezone or begin >= now + 60):
        raise CameraError(Stage.SELECT, Reason.IDENTITY)
    directory = p4p_relay.DirectoryEvidence()
    peers = await p4p_relay.discover_relay_endpoints(uid, directory)
    if not peers:
        timeout = directory.dns_timeouts or directory.query_timeouts
        raise CameraError(Stage.OPEN, Reason.TIMEOUT if timeout else Reason.UNAVAILABLE)
    reader = UBoxReader(uid, password, relay=peers[0], alternatives=peers[1:])
    session_id = evidence.begin_session(profile) if evidence is not None else None
    try:
        reader.open()
        pages = reader.pages(begin, now + 60)
        rows = tuple(row for page in pages for row in page.records)
        all_clips = unique_videos(rows, begin, now + 60)
        clip_rows_empty = not all_clips
        clips = select_unprocessed_clips(db, key, rows, start_utc=begin, now=now, automatic_days=automatic_days)
        clip = reader.clip(clips[0]) if clips else None
        if clips and clip.recording != clips[0]:
            raise CameraError(Stage.DOWNLOAD, Reason.IDENTITY)
        clips_left = max(0, len(clips) - 1)
        # Count unprocessed photo candidates for cross-mode handoff.
        try:
            photo_candidates = select_photo_candidates(pages, begin, now + 60)
            photos_pending = len(new_photo_candidates(db, key, photo_candidates))
        except InventoryError:
            photos_pending = 0
    finally:
        try:
            reader.close()
        finally:
            # Even a failed session may produce a delayed cloud activity echo.
            closed = int(time.time())
            with db:
                db.execute('UPDATE ubox_intake SET last_session_utc=? WHERE camera_uid=?', (closed, key))
            if evidence is not None:
                evidence.observe_mode(
                    profile, device, reader.capture_mode, source='ubox_access_reply',
                    observed_utc=closed, session=session_id,
                )
    return clip, clips_left, photos_pending, clip_rows_empty, closed


def _store_clip(args, profile, routes, device, clip):
    """Decode only after logout. Neither the offer name nor a temporary path enters the queue."""
    key = profile.queue_key
    stamp = clip.recording.start_time
    ident = _itemid(stamp)
    cfg = profile.video_jpeg.to_config()
    filename = video_attachment_filename(stamp, timezone=profile.camera_timezone, camera_name=profile.name)
    with tempfile.TemporaryDirectory() as folder:
        source = Path(folder) / 'clip.mp4'
        _save_private_new(clip.data, source)
        scene, diagnostics = render_clip_scene(source, config=cfg, scrub_tokens=(profile.uid, key, profile.name))
        try:
            if diagnostics.clip_sha256 != clip.sha256_hex or diagnostics.clip_bytes != len(clip.data):
                raise VideoValidationError('Unexpected source clip identity')
            data, width, height = _encode_base_jpeg(scene, filename)
        finally:
            scene.close()

    meta = {
        'itemid': ident, 'et_utc': stamp, 'type': 4, 'source_kind': 'video_derived',
        'battery': event_battery(device_info(device, profile.uid) or {}),
        'video_derived': {
            **diagnostics.to_metadata_dict(quality=cfg.initial_quality, jpeg_bytes=len(data)),
            'initial_quality': cfg.initial_quality, 'min_quality': cfg.min_quality,
            'quality_step': cfg.quality_step, 'target_mime_bytes': cfg.target_mime_bytes,
        },
    }

    def write_base(attempt):
        dest = attempt / filename
        _save_private_new(data, dest)
        return dest

    expected = hashlib.sha256(data).hexdigest(), len(data), width, height
    targets = [(r.route_name, r.recipient) for r in routes]
    store_download(args.queue_db, key, ident, stamp, stamp, args.output_dir, write_base, validate_video_jpeg,
                   expected=expected, new_event=(json.dumps(meta, allow_nan=False), targets))


def _failure(db, key, now, reason, policy, settings, *, photo=False):
    if reason not in UBOX_FAILURE_REASONS:
        raise ValueError('Invalid UBox retry reason')
    stored_reason = f'{PHOTO_FAILURE_PREFIX}{reason}' if photo else reason
    with db:
        db.execute('BEGIN IMMEDIATE')
        failures, first = db.execute('SELECT failures,first_failure FROM ubox_intake WHERE camera_uid=?',
                                     (key,)).fetchone()
        first = first if first is not None else now
        failures += 1
        db.execute('''UPDATE ubox_intake SET failures=?,first_failure=?,last_failure=?,next_due=?,reason=?
                      WHERE camera_uid=?''',
                   (failures, first, now, now + policy.delay(failures), stored_reason, key))
        if failures >= 2 and now - first >= settings.threshold('camera'):
            record_camera_incident(db, key, first, now, failures)


async def _complete(db, profile, opened, closed, stamp, clips_left, photos_pending,
                    clip_rows_empty, refresh_devices):
    """Video completion: hand off to photo mode, bound rechecks for ambiguous hints.

    Video due-ness (more_clips) and photo due-ness (pending_active_utc) are
    independent. This session clears only more_clips when no clips remain; it sets
    or preserves pending_active_utc when unprocessed photo candidates exist OR a
    bounded recheck is running. Unproductive is judged by the SELECTED mode only:
    the other mode's backlog is neither evidence of a productive scan nor a reason
    to skip the recheck. A session that found no new video work may reflect delayed
    SD visibility or an ambiguous activity hint, so a recheck anchored to the
    original hint keeps the flags until the window expires. The anchor never moves:
    pending_active_utc is preserved during the recheck and own sessions cannot
    extend the deadline. Unproductive sessions set reason='empty_scan' so the next
    hint inside the longer grace is absorbed as a likely own-session echo. A
    post-refresh hint is applied through _apply_hint exactly like a poll hint, so
    activity reported only by the refresh is never silently absorbed. The refresh
    defers this camera's poll-side hint until completion while telemetry and other
    cameras continue. Without open work the baseline starts at `opened - 2` and may
    advance to `stamp` only when that exact pre-listing hint was processed. It never
    advances to `closed` or to an arbitrary refresh/media timestamp.
    """
    key = profile.queue_key
    post_active = None
    if not clips_left and not photos_pending and refresh_devices is not None:
        try:
            devices = await refresh_devices(defer_activity_for=key)
            post_active = _activity(select_device(devices, uid=profile.uid), profile.uid)
        except sqlite3.Error:
            raise
        except Exception:
            # A cloud refresh is best effort. Never retry a committed clip because it failed.
            print(f'Camera {profile.name}: post-session activity refresh unavailable.')
    with db:
        db.execute('BEGIN IMMEDIATE')
        baseline, pending = db.execute(
            'SELECT baseline_active_utc,pending_active_utc FROM ubox_intake WHERE camera_uid=?',
            (key,)).fetchone()
        anchor = pending if pending is not None else (baseline or closed)
        unproductive = stamp is None and not clips_left
        recheck = unproductive and closed < anchor + MAX_RECHECK_WINDOW_S
        # Video flag: stays set while unprocessed clips remain or a bounded recheck runs.
        more_clips = int(clips_left > 0 or recheck)
        # Photo flag: set when photo work is pending OR a recheck needs the anchor.
        # Preserving pending_active_utc during a recheck keeps the deadline fixed.
        if photos_pending or recheck:
            new_pending = pending if pending is not None else anchor
        else:
            new_pending = None
        next_due = (closed + MIN_SESSION_GAP_S if clips_left
                    else closed + RECHECK_DELAY_S if recheck else 0)
        covered = stamp if new_pending is None and stamp is not None and stamp == pending else 0
        hint = max(new_pending or 0, opened - 2 if new_pending is None else 0, covered)
        db.execute('''UPDATE ubox_intake SET last_session_utc=?,
                      last_scan_utc=MAX(last_scan_utc,start_utc,?),more_clips=?,
                      pending_active_utc=?,next_due=?,baseline_active_utc=?,
                      failures=0,first_failure=NULL,last_failure=NULL,reason=?
                      WHERE camera_uid=?''',
                   (closed, stamp or opened - 2, more_clips, new_pending, next_due,
                    max(baseline or 0, hint), 'empty_scan' if unproductive else None, key))
    if post_active is not None:
        # Same plausibility bound and grace logic as the poll path; a refresh hint
        # newer than the baseline sets the mode flags for a bounded recheck instead
        # of being absorbed into the baseline.
        _apply_hint(db, key, post_active, closed)
    observe(db, 'camera', key, healthy=True, now=closed)


async def download_ubox_one(db, args, profile, devices, policy, settings, *, automatic_days=90,
                            refresh_devices=None, evidence=None):
    """Caller holds the queue lock. A burst drains one verified video per eligible cycle."""
    key = profile.queue_key
    routes = profile.selected()
    now = int(time.time())
    if not ubox_due(db, key, now, routes=routes):
        print(f'Camera {profile.name}: no due UBox activity; no relay.')
        return 0
    # Reserve the gap before network I/O, including across worker interruption.
    with db:
        db.execute('UPDATE ubox_intake SET next_due=? WHERE camera_uid=?', (now + MIN_SESSION_GAP_S, key))
    try:
        device = select_evidence_device(profile, devices)
        clip, clips_left, photos_pending, clip_rows_empty, closed = await _read_one(
            db, profile, device, now, automatic_days, evidence=evidence,
        )
    except CameraError as error:
        if error.stage == Stage.CLOSE:
            _block_sessions(db, key, int(time.time()))
            print(f'Camera {profile.name}: uncertain local close; relay sessions blocked.')
            return 1
        reason = retry_reason(error) or 'relay_unavailable'
    except TimeoutError:
        reason = 'relay_timeout'
    except (OSError, SelectionError):
        reason = 'relay_unavailable'
    else:
        try:
            if clip is not None:
                if evidence is not None:
                    evidence.observe_clip(
                        profile, device, clip, source='ubox_verified_clip', observed_utc=closed,
                    )
                _store_clip(args, profile, routes, device, clip)
        except (VideoDecodeError, VideoValidationError, DeliveryError, OSError):
            reason = 'video_decode'
        else:
            await _complete(db, profile, now, closed, clip.recording.start_time if clip else None,
                            clips_left, photos_pending, clip_rows_empty, refresh_devices)
            print(f'Camera {profile.name}: UBox clips downloaded={int(clip is not None)}, '
                  f'remaining={clips_left}.')
            return 0
    _failure(db, key, int(time.time()), reason, policy, settings)
    print(f'Camera {profile.name}: UBox retry scheduled; reason={reason}.')
    return 1


def ubox_photo_due(db, key, now, *, routes=None):
    """Photo due-ness uses only the shared activity hint, never the clip series flag."""
    if _close_uncertain:
        # Process-wide block after an uncertain local close: no relay opening.
        return False
    if not db.execute('''SELECT 1 FROM ubox_intake WHERE camera_uid=?
            AND pending_active_utc IS NOT NULL AND next_due<=?
            AND (last_session_utc IS NULL OR last_session_utc<=?)''',
                      (key, now, now - MIN_SESSION_GAP_S)).fetchone():
        return False
    if routes is None:
        return not route_state.blocked(db, key)
    return any(not route_state.blocked(db, key, r.recipient.lower()) for r in routes)


def _exhausted_photo_seconds(db, key):
    """SD seconds whose candidate exhausted its permanent-failure attempt budget."""
    rows = db.execute('''SELECT itemid FROM download_retries WHERE camera_uid=?
                         AND failures>=? AND reason IN ('download_identity','download_invalid',
                         'not_original','download_checksum')''',
                      (key, MAX_PHOTO_ATTEMPTS)).fetchall()
    seconds = set()
    for (ident,) in rows:
        if type(ident) is str and ident.startswith('ubox-photo-'):
            try:
                seconds.add(int(ident.removeprefix('ubox-photo-')))
            except ValueError:
                continue
    return seconds


async def _read_one_photo(db, profile, device, now, automatic_days, *, evidence=None):
    """Scan the full window; return (original, photos_left, clips_pending, photo_rows_empty, closed)."""
    key = profile.queue_key
    begin = _scan_begin(db, key, now, automatic_days)
    uid, password, _ = relay_credentials(device)
    if (profile.provider != 'ubox' or uid != profile.uid or profile.reader != 'native'
            or not profile.camera_timezone or begin >= now + 60):
        raise CameraError(Stage.SELECT, Reason.IDENTITY)
    zone = ZoneInfo(profile.camera_timezone)
    directory = p4p_relay.DirectoryEvidence()
    peers = await p4p_relay.discover_relay_endpoints(uid, directory)
    if not peers:
        timeout = directory.dns_timeouts or directory.query_timeouts
        raise CameraError(Stage.OPEN, Reason.TIMEOUT if timeout else Reason.UNAVAILABLE)
    reader = UBoxReader(uid, password, relay=peers[0], alternatives=peers[1:], camera_zone=zone)
    session_id = evidence.begin_session(profile) if evidence is not None else None
    try:
        reader.open()
        pages = reader.pages(begin, now + 60)
        try:
            candidates = select_photo_candidates(pages, begin, now + 60)
        except InventoryError as error:
            reason = Reason.INCOMPLETE if error.reason.value == 'incomplete' else Reason.INVALID
            raise CameraError(Stage.LIST, reason) from None
        exhausted = _exhausted_photo_seconds(db, key)
        fresh = tuple(row for row in new_photo_candidates(db, key, candidates)
                      if row.start_time not in exhausted)
        original = None
        if fresh:
            try:
                original = reader.photo(fresh[0])
            except CameraError as error:
                if error.reason in _PERMANENT_PHOTO_REASONS:
                    _record_candidate_failure(db, key, fresh[0].start_time, int(time.time()),
                                              retry_reason(error) or 'download_invalid')
                raise
            if original.recording != fresh[0]:
                raise CameraError(Stage.DOWNLOAD, Reason.IDENTITY)
        photos_left = max(0, len(fresh) - 1)
        # Count unprocessed clips for cross-mode handoff.
        rows = tuple(row for page in pages for row in page.records)
        clips_pending = len(select_unprocessed_clips(
            db, key, rows, start_utc=begin, now=now, automatic_days=automatic_days))
    finally:
        try:
            reader.close()
        finally:
            # Even a failed session may produce a delayed cloud activity echo.
            closed = int(time.time())
            with db:
                db.execute('UPDATE ubox_intake SET last_session_utc=? WHERE camera_uid=?', (closed, key))
            if evidence is not None:
                evidence.observe_mode(
                    profile, device, reader.capture_mode, source='ubox_access_reply',
                    observed_utc=closed, session=session_id,
                )
    return original, photos_left, clips_pending, not candidates, closed


def _record_candidate_failure(db, key, stamp, now, reason):
    """Record a permanent per-candidate failure in download_retries for attempt bounding."""
    ident = _photo_itemid(stamp)
    with db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('''INSERT INTO download_retries
                      (camera_uid,itemid,last_attempt,next_due,failures,first_failure,last_failure,reason)
                      VALUES (?,?,?,?,1,?,?,?)
                      ON CONFLICT(camera_uid,itemid) DO UPDATE SET
                      last_attempt=excluded.last_attempt,failures=failures+1,
                      last_failure=excluded.last_failure,reason=excluded.reason''',
                   (key, ident, now, SESSION_BLOCK_UTC, now, now, reason))


def _store_photo(args, profile, routes, device, original):
    """Store only the verified original bytes; the offer name never enters the queue."""
    key = profile.queue_key
    stamp = original.recording.start_time
    ident = _photo_itemid(stamp)
    meta = {
        'itemid': ident, 'et_utc': stamp, 'type': 4,
        'battery': event_battery(device_info(device, profile.uid) or {}),
    }

    def write_base(attempt):
        return write_native(original, attempt)

    targets = [(r.route_name, r.recipient) for r in routes]
    store_download(args.queue_db, key, ident, stamp, stamp, args.output_dir,
                   write_base, validate_original, expected=receipt(original),
                   new_event=(json.dumps(meta, allow_nan=False), targets))


async def _complete_photo(db, profile, opened, closed, stamp, photos_left, clips_pending,
                          photo_rows_empty, refresh_devices):
    """Photo completion: hand off to video mode, bound rechecks for ambiguous hints.

    Symmetric to _complete: photo due-ness (pending_active_utc) and video due-ness
    (more_clips) are independent. Unproductive is judged by the SELECTED mode only:
    the other mode's backlog is neither evidence of a productive scan nor a reason
    to skip the recheck. This session clears only the photo flag when no photo work
    remains and no recheck is running; it sets more_clips only when unprocessed
    clips exist. A session that found no new photo work may reflect delayed SD
    visibility or an ambiguous activity hint, so a bounded recheck anchored to the
    original hint keeps the photo flag until the window expires. The anchor never
    moves: pending_active_utc is preserved during the recheck and own sessions
    cannot extend the deadline. Unproductive sessions set reason='empty_scan' so
    the next hint inside the longer grace is absorbed as a likely own-session echo.
    A post-refresh hint is applied through _apply_hint exactly like a poll hint.
    The refresh defers this camera's poll-side hint until completion while telemetry
    and other cameras continue. Without open work the baseline starts at
    `opened - 2` and may advance to `stamp` only when that exact pre-listing hint
    was processed. It never advances to `closed` or an arbitrary refresh/media
    timestamp.
    """
    key = profile.queue_key
    post_active = None
    if not photos_left and not clips_pending and refresh_devices is not None:
        try:
            devices = await refresh_devices(defer_activity_for=key)
            post_active = _activity(select_device(devices, uid=profile.uid), profile.uid)
        except sqlite3.Error:
            raise
        except Exception:
            # A cloud refresh is best effort. Never retry a stored photo because it failed.
            print(f'Camera {profile.name}: post-session activity refresh unavailable.')
    with db:
        db.execute('BEGIN IMMEDIATE')
        baseline, pending = db.execute(
            'SELECT baseline_active_utc,pending_active_utc FROM ubox_intake WHERE camera_uid=?',
            (key,)).fetchone()
        anchor = pending if pending is not None else (baseline or closed)
        unproductive = stamp is None and not photos_left
        recheck = unproductive and closed < anchor + MAX_RECHECK_WINDOW_S
        # Photo flag: stays set while photo work remains or a bounded recheck runs.
        if photos_left or recheck:
            new_pending = pending if pending is not None else anchor
        else:
            new_pending = None
        # Video flag: set only when unprocessed clips were found in this inventory.
        more_clips = int(clips_pending > 0)
        next_due = (closed + MIN_SESSION_GAP_S if photos_left
                    else closed + RECHECK_DELAY_S if recheck else 0)
        covered = stamp if new_pending is None and stamp is not None and stamp == pending else 0
        hint = max(new_pending or 0, opened - 2 if new_pending is None else 0, covered)
        db.execute('''UPDATE ubox_intake SET last_session_utc=?,
                      last_scan_utc=MAX(last_scan_utc,start_utc,?),more_clips=?,
                      pending_active_utc=?,next_due=?,baseline_active_utc=?,
                      failures=0,first_failure=NULL,last_failure=NULL,reason=?
                      WHERE camera_uid=?''',
                   (closed, stamp or opened - 2, more_clips, new_pending, next_due,
                    max(baseline or 0, hint), 'empty_scan' if unproductive else None, key))
    if post_active is not None:
        _apply_hint(db, key, post_active, closed)
    observe(db, 'camera', key, healthy=True, now=closed)


async def download_ubox_photo_one(db, args, profile, devices, policy, settings, *, automatic_days=90,
                                  refresh_devices=None, evidence=None):
    """Caller holds the queue lock. At most one verified original per eligible cycle."""
    key = profile.queue_key
    routes = profile.selected()
    now = int(time.time())
    if not ubox_photo_due(db, key, now, routes=routes):
        print(f'Camera {profile.name}: no due UBox photo activity; no relay.')
        return 0
    # Reserve the gap before network I/O, including across worker interruption.
    with db:
        db.execute('UPDATE ubox_intake SET next_due=? WHERE camera_uid=?', (now + MIN_SESSION_GAP_S, key))
    try:
        device = select_evidence_device(profile, devices)
        original, photos_left, clips_pending, photo_rows_empty, closed = await _read_one_photo(
            db, profile, device, now, automatic_days, evidence=evidence,
        )
    except CameraError as error:
        if error.stage == Stage.CLOSE:
            _block_sessions(db, key, int(time.time()))
            print(f'Camera {profile.name}: uncertain local close; relay sessions blocked.')
            return 1
        reason = retry_reason(error) or 'relay_unavailable'
        if error.stage == Stage.DOWNLOAD and error.reason in _PERMANENT_PHOTO_REASONS:
            # A permanently unsuitable candidate was already recorded against its
            # own budget in _read_one_photo. Do not apply the growing camera
            # backoff; schedule the next session after the minimum gap so other
            # eligible seconds are processed instead of retrying this one forever.
            with db:
                db.execute('UPDATE ubox_intake SET next_due=? WHERE camera_uid=?',
                           (int(time.time()) + MIN_SESSION_GAP_S, key))
            print(f'Camera {profile.name}: permanent candidate failure ({reason}); '
                  f'next candidate after session gap.')
            return 1
    except TimeoutError:
        reason = 'relay_timeout'
    except (OSError, SelectionError):
        reason = 'relay_unavailable'
    else:
        try:
            if original is not None:
                # Re-check the durable evidence immediately before publishing.
                if not new_photo_candidates(db, key, [original.recording]):
                    raise CameraError(Stage.DOWNLOAD, Reason.IDENTITY)
                _store_photo(args, profile, routes, device, original)
                if evidence is not None:
                    evidence.observe_original(
                        profile, device, original, source='native_original', observed_utc=closed,
                    )
        except CameraError as error:
            reason = retry_reason(error) or 'download_invalid'
        except (DeliveryError, OSError, ValueError):
            reason = 'download_invalid'
        else:
            await _complete_photo(db, profile, now, closed,
                                  original.recording.start_time if original else None,
                                  photos_left, clips_pending, photo_rows_empty, refresh_devices)
            print(f'Camera {profile.name}: UBox photos downloaded={int(original is not None)}, '
                  f'remaining={photos_left}.')
            return 0
    _failure(db, key, int(time.time()), reason, policy, settings, photo=True)
    print(f'Camera {profile.name}: UBox photo retry scheduled; reason={reason}.')
    return 1
