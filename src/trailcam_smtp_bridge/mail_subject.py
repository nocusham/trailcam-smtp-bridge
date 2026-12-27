"""Readable configured-camera subjects using capture time, not delivery time."""
import re

from trailcam_smtp_bridge.mail_i18n import (
    DEFAULT_MAIL_LANGUAGE, DEFAULT_TIMEZONE, mail_catalog,
)


def capture_time(stamp, *, timezone=DEFAULT_TIMEZONE, mail_language=DEFAULT_MAIL_LANGUAGE):
    return mail_catalog(mail_language).capture_time(stamp, timezone=timezone)


def camera_subject(name, stamps, *, grouped=False, timezone=DEFAULT_TIMEZONE,
                   mail_language=DEFAULT_MAIL_LANGUAGE):
    if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name):
        raise ValueError('Invalid configured camera name')
    stamps = sorted(stamps)
    if not stamps or (not grouped and len(stamps) != 1):
        raise ValueError('Invalid subject capture times')
    catalog = mail_catalog(mail_language)
    when = catalog.capture_time(stamps[0], timezone=timezone)
    if grouped:
        count = len(stamps)
        if stamps[-1] != stamps[0]:
            when += ' ' + catalog.text('group.range') + ' ' + catalog.capture_time(
                stamps[-1], timezone=timezone)
        kind = catalog.plural('group.original_photo', count)
        return catalog.text('subject.grouped', name=name, count=count, kind=kind, when=when)
    return catalog.text('subject.camera', name=name, when=when)
