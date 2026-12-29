"""Separate requested media processing from the executable per-camera download path."""
from dataclasses import dataclass, replace

from trailcam_smtp_bridge.cloud_providers import (
    INVALID_MEDIA_MODE_MESSAGE,
    MEDIA_MODE_PHOTO,
    MEDIA_MODE_VIDEO_JPEG,
    MEDIA_MODES,
    get_provider,
    split_camera_key,
)


class MissingDownloadPathError(ValueError):
    """Safe per-camera guidance for an enabled explicit wish without a bridge path."""


@dataclass(frozen=True)
class DownloadPath:
    provider: str
    mode: str
    available: bool
    reason: str | None = None
    event_source: str | None = None
    reader: str | None = None
    queue: str | None = None
    refresh: str | None = None


_PATH_DETAILS = {
    ('ucon', MEDIA_MODE_PHOTO): (
        'ucon_cloud_photo', 'native_original', 'cloud_cursors+events', 'ucon_session',
    ),
    ('ucon', MEDIA_MODE_VIDEO_JPEG): (
        'ucon_passive_activity', 'ucon_sd_clip', 'sd_intake', 'ucon_session_refresh',
    ),
    ('ubox', MEDIA_MODE_VIDEO_JPEG): (
        'ubox_passive_activity', 'ubox_sd_clip', 'sd_intake', 'ubox_session_refresh',
    ),
    ('ubox', MEDIA_MODE_PHOTO): (
        'ubox_passive_activity', 'ubox_sd_original', 'sd_intake', 'ubox_session_refresh',
    ),
}


def download_path(profile, mode):
    """Describe one explicit candidate without consulting or changing camera state."""
    provider = get_provider(profile.provider).name
    if type(mode) is not str or mode not in MEDIA_MODES:
        raise ValueError(INVALID_MEDIA_MODE_MESSAGE)
    details = _PATH_DETAILS.get((provider, mode))
    if details is None:
        return DownloadPath(provider, mode, False, 'path_not_implemented')
    event_source, reader, queue, refresh = details
    reason = None
    if profile.reader != 'native':
        reason = 'native_reader_required'
    elif not profile.camera_timezone:
        reason = 'camera_timezone_required'
    elif profile.enabled and not profile.selected():
        reason = 'enabled_smtp_route_required'
    return DownloadPath(
        provider, mode, reason is None, reason,
        event_source, reader, queue, refresh,
    )


def missing_download_paths(profiles):
    """Return enabled explicit wishes whose bridge path is not executable."""
    blocked = []
    for profile in profiles:
        if not profile.enabled or profile.media_mode is None:
            continue
        path = download_path(profile, profile.media_mode)
        if not path.available:
            blocked.append((profile, path))
    return blocked


def format_path_error(profile, path):
    return (f'Camera {profile.name}: download path unavailable; provider={path.provider} '
            f'requested={path.mode} reason={path.reason}; camera capability unchanged.')


def require_download_paths(profiles):
    blocked = missing_download_paths(profiles)
    if blocked:
        profile, path = blocked[0]
        raise MissingDownloadPathError(format_path_error(profile, path))


def assess_download_path(db, profile, mode, intake):
    """Recheck session, event source, reader, queue and refresh without any writes."""
    path = download_path(profile, mode)
    if not path.available:
        return path
    reason = None
    try:
        provider, _ = split_camera_key(profile.queue_key)
    except (AttributeError, TypeError, ValueError):
        provider = None
    if provider != path.provider or intake.provider != path.provider:
        reason = 'provider_session_mismatch'
    elif profile.queue_key not in intake.uids or intake.session is None:
        reason = 'authenticated_session_unavailable'
    else:
        session_ref, _ = intake.session
        if getattr(session_ref, 'provider', path.provider) != path.provider:
            reason = 'provider_session_mismatch'
    if reason is None and path.queue == 'cloud_cursors+events':
        if not callable(intake.query) or not callable(intake.store):
            reason = 'event_source_unavailable'
        elif not db.execute('SELECT 1 FROM cloud_cursors WHERE camera_uid=?',
                            (profile.queue_key,)).fetchone():
            reason = 'cloud_cursor_unavailable'
    if reason is None and path.queue == 'sd_intake':
        if path.provider == 'ubox' and (intake.query is not None or intake.store is not None):
            reason = 'event_source_mismatch'
        elif not callable(intake.refresh_devices):
            reason = 'refresh_unavailable'
        elif not db.execute('SELECT 1 FROM sd_intake WHERE camera_uid=?',
                            (profile.queue_key,)).fetchone():
            reason = 'sd_intake_unavailable'
        elif path.provider == 'ucon' and profile.queue_key not in getattr(intake, 'sd_uids', ()):
            reason = 'sd_intake_unavailable'
    return replace(path, available=reason is None, reason=reason) if reason else path


def legacy_download_mode(db, profile, now, *, automatic_days=90):
    """Select only an actually due, already supported workflow for an unset wish."""
    if profile.media_mode is not None:
        raise ValueError('Legacy path resolution requires an unset media mode')
    candidates = []
    if profile.provider == 'ucon' and download_path(profile, 'photo').available:
        from trailcam_smtp_bridge.service_download import plan_download
        active = [route.route_name for route in profile.selected()]
        if plan_download(db, profile.queue_key, now, 1,
                         automatic_days=automatic_days, active=active) is not None:
            candidates.append('photo')
    elif profile.provider == 'ubox' and download_path(profile, 'video_jpeg').available:
        from trailcam_smtp_bridge.ubox_download import ubox_due
        if ubox_due(db, profile.queue_key, now, routes=profile.selected()):
            candidates.append('video_jpeg')
    if len(candidates) > 1:
        raise ValueError('Ambiguous legacy camera download path')
    return candidates[0] if candidates else None
