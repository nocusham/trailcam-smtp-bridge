"""Run-scoped per-camera media evidence bound to canonical authenticated identities."""
from dataclasses import dataclass, field
import re

from trailcam_smtp_bridge.camera.contracts import Original
from trailcam_smtp_bridge.camera_selection import SelectionError
from trailcam_smtp_bridge.cloud_providers import camera_key

CONFIRMED = 'confirmed'
EXCLUDED = 'excluded'
UNKNOWN = 'unknown'
CAPABILITY_STATES = frozenset((CONFIRMED, EXCLUDED, UNKNOWN))
CAPTURE_MODES = frozenset(('photo', 'video', UNKNOWN))
MODE_FRESH_SECONDS = 900
MAX_OBSERVATION_UTC = 4102444800

_MODE_SOURCES = frozenset(('dl04_access_reply', 'ubox_access_reply', 'synthetic_mode'))
_PHOTO_SOURCES = frozenset(('native_original', 'synthetic_verified_original'))
_VIDEO_SOURCES = frozenset(('ucon_verified_clip', 'ubox_verified_clip', 'synthetic_verified_clip'))
_EXCLUSION_SOURCES = frozenset(('synthetic_documented_capability',))
_SOURCE_RE = re.compile(r'[a-z][a-z0-9_]{0,63}', re.ASCII)


@dataclass(frozen=True)
class CameraMediaSnapshot:
    camera_key: str = field(repr=False)
    photo: str = UNKNOWN
    video: str = UNKNOWN
    capture_mode: str = UNKNOWN
    photo_source: str | None = None
    video_source: str | None = None
    mode_source: str | None = None
    photo_observed_utc: int | None = None
    video_observed_utc: int | None = None
    mode_observed_utc: int | None = None


@dataclass
class _CapabilityEvidence:
    state: str = UNKNOWN
    source: str | None = None
    observed_utc: int | None = None
    conflict: bool = False


@dataclass
class _ModeEvidence:
    value: str = UNKNOWN
    source: str | None = None
    observed_utc: int | None = None
    session: int | None = None
    conflict: bool = False


@dataclass
class _CameraEvidence:
    photo: _CapabilityEvidence
    video: _CapabilityEvidence
    mode: _ModeEvidence


def _profile_key(profile):
    try:
        key = camera_key(profile.provider, profile.uid)
        if profile.queue_key != key:
            raise ValueError
        return key
    except (AttributeError, TypeError, ValueError):
        raise SelectionError('Evidence camera identity is invalid') from None


def _validate_device(profile, device):
    key = _profile_key(profile)
    if not isinstance(device, dict) or device.get('device_uid') != profile.uid:
        raise SelectionError('Evidence device does not match the configured camera')
    return key


def select_evidence_device(profile, devices):
    """Select exactly one authenticated raw-UID match, never a list position."""
    _profile_key(profile)
    if not isinstance(devices, list):
        raise SelectionError('Device discovery: invalid list')
    matches = [device for device in devices
               if isinstance(device, dict) and device.get('device_uid') == profile.uid]
    if len(matches) != 1:
        raise SelectionError('Configured camera UID missing or ambiguous in account')
    _validate_device(profile, matches[0])
    return matches[0]


def _observation_time(value):
    if type(value) is not int or not 1 <= value <= MAX_OBSERVATION_UTC:
        raise ValueError('Invalid media evidence observation time')
    return value


def _source(value, allowed):
    if (not isinstance(value, str) or not _SOURCE_RE.fullmatch(value)
            or value not in allowed):
        raise ValueError('Unsupported media evidence source')
    return value


def _medium(value):
    if type(value) is not str or value not in ('photo', 'video'):
        raise ValueError('Invalid media capability')
    return value


class MediaEvidence:
    """Keep independent capability and current-mode observations for one worker run."""

    def __init__(self):
        self._cameras = {}
        self._session_ids = {}

    def _camera(self, key):
        return self._cameras.setdefault(
            key,
            _CameraEvidence(_CapabilityEvidence(), _CapabilityEvidence(), _ModeEvidence()),
        )

    def begin_session(self, profile):
        key = _profile_key(profile)
        session = self._session_ids.get(key, 0) + 1
        self._session_ids[key] = session
        return session

    def observe_mode(self, profile, device, mode, *, source, observed_utc, session):
        key = _validate_device(profile, device)
        if not isinstance(mode, str) or mode not in CAPTURE_MODES:
            raise ValueError('Invalid observed capture mode')
        source = _source(source, _MODE_SOURCES)
        observed_utc = _observation_time(observed_utc)
        if type(session) is not int or session <= 0 or session != self._session_ids.get(key):
            return False
        record = self._camera(key).mode
        if record.session is not None and session < record.session:
            return False
        if record.session == session:
            if record.conflict:
                return False
            if record.value != mode:
                record.value = UNKNOWN
                record.conflict = True
            record.source = source
            record.observed_utc = max(record.observed_utc or 0, observed_utc)
            return True
        if record.observed_utc is not None and observed_utc < record.observed_utc:
            return False
        if record.observed_utc == observed_utc and record.value != mode:
            record.value = UNKNOWN
            record.conflict = True
        else:
            record.value = mode
            record.conflict = False
        record.source = source
        record.observed_utc = observed_utc
        record.session = session
        return True

    def _observe_capability(self, profile, device, medium, state, *, source, observed_utc, allowed):
        key = _validate_device(profile, device)
        medium = _medium(medium)
        if state not in (CONFIRMED, EXCLUDED):
            raise ValueError('Invalid capability observation')
        source = _source(source, allowed)
        observed_utc = _observation_time(observed_utc)
        camera = self._camera(key)
        record = camera.photo if medium == 'photo' else camera.video
        if record.observed_utc is not None and observed_utc < record.observed_utc:
            return False
        if record.state == CONFIRMED and state == EXCLUDED:
            record.conflict = True
            return False
        record.state = state
        record.source = source
        record.observed_utc = observed_utc
        record.conflict = False
        return True

    def observe_original(self, profile, device, original, *, source, observed_utc):
        """Confirm a still only from the reader's integrity-checked Original object."""
        if not isinstance(original, Original):
            raise ValueError('Unverified original photo object')
        return self._observe_capability(
            profile, device, 'photo', CONFIRMED,
            source=source, observed_utc=observed_utc, allowed=_PHOTO_SOURCES,
        )

    def observe_clip(self, profile, device, clip, *, source, observed_utc):
        """Confirm video only from a completely verified ClipTransfer result."""
        from trailcam_smtp_bridge.camera.sd_clip import VerifiedClip
        if not isinstance(clip, VerifiedClip):
            raise ValueError('Unverified video clip object')
        return self._observe_capability(
            profile, device, 'video', CONFIRMED,
            source=source, observed_utc=observed_utc, allowed=_VIDEO_SOURCES,
        )

    def observe_explicit_exclusion(self, profile, device, medium, *, source, observed_utc):
        """Record only an explicitly documented exclusion; no current runtime field qualifies."""
        return self._observe_capability(
            profile, device, medium, EXCLUDED,
            source=source, observed_utc=observed_utc, allowed=_EXCLUSION_SOURCES,
        )

    def snapshot(self, profile, now):
        key = _profile_key(profile)
        _observation_time(now)
        camera = self._cameras.get(key)
        if camera is None:
            return CameraMediaSnapshot(key)
        mode = camera.mode
        fresh = (mode.observed_utc is not None
                 and 0 <= now - mode.observed_utc <= MODE_FRESH_SECONDS)
        current = mode.value if fresh and not mode.conflict else UNKNOWN
        return CameraMediaSnapshot(
            camera_key=key,
            photo=camera.photo.state,
            video=camera.video.state,
            capture_mode=current,
            photo_source=camera.photo.source,
            video_source=camera.video.source,
            mode_source=mode.source if fresh and current != UNKNOWN else None,
            photo_observed_utc=camera.photo.observed_utc,
            video_observed_utc=camera.video.observed_utc,
            mode_observed_utc=mode.observed_utc if fresh and current != UNKNOWN else None,
        )

    def capability(self, profile, medium, now):
        medium = _medium(medium)
        snapshot = self.snapshot(profile, now)
        return snapshot.photo if medium == 'photo' else snapshot.video
