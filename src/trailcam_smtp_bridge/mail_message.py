"""Build and validate original-image SMTP messages; no CLI or credentials."""
import hashlib
import tomllib
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from functools import cache
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from trailcam_smtp_bridge.camera_telemetry import observed_signal
from trailcam_smtp_bridge.cloud_image import (
    ImageError, MAX_IMAGE_BYTES, MAX_ORIGINAL_BYTES, validate_image, validate_original,
    validate_video_jpeg,
)
from trailcam_smtp_bridge.event_metadata import (
    event_battery, sd_event_code, trigger_label, valid_event_timestamp,
)
from trailcam_smtp_bridge.mail_i18n import DEFAULT_MAIL_LANGUAGE, DEFAULT_TIMEZONE, mail_catalog
from trailcam_smtp_bridge.smtp_transport import transmit

PROJECT = 'trailcam-smtp-bridge'
MIME_SUBTYPE = {'jpg': 'jpeg', 'png': 'png', 'webp': 'webp', 'gif': 'gif',
                'bmp': 'bmp', 'tiff': 'tiff'}


@cache
def mail_heading(mail_language=DEFAULT_MAIL_LANGUAGE):
    catalog = mail_catalog(mail_language)
    source_root = Path(__file__).resolve().parents[1]
    if source_root.name == 'src':
        try:
            with (source_root.parent / 'pyproject.toml').open('rb') as source:
                project = tomllib.load(source).get('project', {})
            if project.get('name') == PROJECT and project.get('version'):
                return f'{PROJECT} - {project["version"]}'
        except (OSError, tomllib.TOMLDecodeError):
            pass
    try:
        return f'{PROJECT} - {version(PROJECT)}'
    except PackageNotFoundError:
        return f'{PROJECT} - {catalog.unknown}'


def load_image(path, *, validate=validate_image, max_bytes=MAX_IMAGE_BYTES):
    with path.open('rb') as source:
        data = source.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ImageError('Image size limit exceeded')
    ext, width, height = validate(data)
    return data, ext, width, height, path.name


def load_original(path):
    return load_image(path, validate=validate_original, max_bytes=MAX_ORIGINAL_BYTES)


def load_video_jpeg(path):
    """Video-derived base JPEGs never gain the higher SD photo pixel limit."""
    return load_image(path, validate=validate_video_jpeg, max_bytes=MAX_ORIGINAL_BYTES)


def one_line(value):
    return ' '.join(value.split()) if isinstance(value, str) else ''


def readable_time(stamp, timezone, *, mail_language=DEFAULT_MAIL_LANGUAGE):
    catalog = mail_catalog(mail_language)
    if not valid_event_timestamp(stamp):
        return catalog.unknown
    return catalog.capture_time(stamp, timezone=timezone, readable=True)


def trigger_text(event, *, mail_language=DEFAULT_MAIL_LANGUAGE):
    """Localized mail line for a stored SD trigger code; None when it is unknown."""
    code = sd_event_code(event)
    if code is None:
        return None
    catalog = mail_catalog(mail_language)
    value = (trigger_label(event) if code in (3, 4)
             else catalog.text('value.trigger_code', code=code))
    return catalog.text('line.trigger', value=value)


def tag_text(value, *, mail_language=DEFAULT_MAIL_LANGUAGE):
    catalog = mail_catalog(mail_language)

    def render(entry):
        if isinstance(entry, dict):
            fields = []
            for key, item in entry.items():
                label, text = one_line(key), render(item)
                if label and text:
                    fields.append(f'{label}: {text}')
            return ', '.join(fields)
        if isinstance(entry, list):
            return ', '.join(filter(None, map(render, entry)))
        if type(entry) is bool:
            return catalog.boolean(entry)
        if type(entry) in (int, float):
            return str(entry)
        return one_line(entry)

    return render(value)


def photo_details(image, event, camera_name, observation, sd_original, timezone, footer_text=None, *,
                  video_derived=None, mail_language=DEFAULT_MAIL_LANGUAGE):
    catalog = mail_catalog(mail_language)
    data, _, width, height, filename = image
    is_video = isinstance(video_derived, dict)
    size = catalog.file_size(len(data))
    lines = []
    if event is not None:
        ubia_name = one_line(observation.device_name) if observation else ''
        if camera_name and not ubia_name:
            lines.append(catalog.text('line.camera_profile', name=one_line(camera_name)))
        else:
            lines.append(catalog.text('line.camera_ubia', name=ubia_name or catalog.unknown))
        lines.append(catalog.text('line.capture_ubia', when=readable_time(
            event.get('et_utc'), timezone, mail_language=mail_language)))
        kind = event.get('type')
        if type(kind) is int:
            if is_video:
                value = catalog.text('value.event_video')
            elif kind == 1 or sd_original or footer_text is not None:
                value = catalog.text('value.event_photo')
            else:
                value = catalog.text('value.event_type', kind=kind)
            lines.append(catalog.text('line.event', value=value))
        trigger = trigger_text(event, mail_language=mail_language)
        if trigger is not None:
            lines.append(trigger)
    lines.extend((catalog.text('line.image', width=width, height=height),
                  catalog.text('line.file_size', size=size),
                  catalog.text('line.filename', filename=one_line(filename))))
    if is_video:
        source = catalog.text('value.source_video_footer' if footer_text is not None
                              else 'value.source_video')
        lines.append(catalog.text('line.source', source=source))
        if footer_text is not None:
            lines.append(catalog.text('line.footer', text=footer_text))
        raw_classification = video_derived.get('classification')
        classification = one_line(str(raw_classification)) if raw_classification is not None else ''
        classification_key = f'value.classification.{classification}'
        classification = catalog.strings.get(classification_key, classification or catalog.unknown)

        def metric(value):
            return '-' if value is None else one_line(str(value))

        panels = metric(video_derived.get('panel_count'))
        frames = video_derived.get('selected_indices')
        frames_text = (', '.join(str(x) for x in frames)
                       if isinstance(frames, (list, tuple)) else metric(frames))
        lines.append(catalog.text(
            'line.video_selection', classification=classification, panels=panels,
            frames=frames_text, decoded=metric(video_derived.get('decoded_frames')),
            quality=metric(video_derived.get('quality')),
        ))
        fallback = video_derived.get('fallback_reason')
        if isinstance(fallback, str) and one_line(fallback):
            reason = one_line(fallback)
            reason = catalog.strings.get(f'value.fallback.{reason}', reason)
            lines.append(catalog.text('line.fallback_reason', reason=reason))
    elif footer_text is not None:
        lines.append(catalog.text('line.source', source=catalog.text('value.source_sd_footer')))
        lines.append(catalog.text('line.footer', text=footer_text))
    elif sd_original:
        lines.append(catalog.text('line.source', source=catalog.text('value.source_sd')))
    if event is not None:
        battery = event_battery(event)
        missing = '-' if footer_text is not None else catalog.unknown
        charge = (catalog.text('format.percent', value=battery)
                  if battery is not None else missing)
        reception = catalog.unknown
        signal = observed_signal(observation)
        if signal is not None:
            observed = readable_time(observation.observed_utc, timezone, mail_language=mail_language)
            reception = catalog.text('value.signal', signal=signal, observed=observed)
        ident = one_line(event.get('itemid')) or catalog.unknown
        id_label = catalog.text('value.clip_id' if is_video else 'value.ubia_image_id')
        lines.extend(('', catalog.text('line.battery', charge=charge),
                      catalog.text('line.reception', value=reception),
                      '', catalog.text('line.identifier', label=id_label, ident=ident)))
    digest = hashlib.md5(data, usedforsecurity=False).hexdigest()
    lines.append(catalog.text('line.md5', digest=digest))
    if event is not None:
        for key, label in (('ai_result', 'line.ai_result'), ('user_tag', 'line.user_tag')):
            value = tag_text(event.get(key), mail_language=mail_language)
            if value:
                lines.append(catalog.text(label, value=value))
    return '\n'.join(lines)


def build_message(sender, recipient, image, event=None, *, camera_name=None,
                  observation=None, sd_original=False, timezone=DEFAULT_TIMEZONE, footer_text=None,
                  video_derived=None, mail_language=DEFAULT_MAIL_LANGUAGE):
    catalog = mail_catalog(mail_language)
    data, ext, _, _, filename = image
    msg = EmailMessage()
    msg['From'] = sender
    msg['To'] = recipient
    msg['Subject'] = catalog.text('subject.smtp_test')
    msg['Date'] = formatdate(usegmt=True)
    msg['Message-ID'] = make_msgid()
    if isinstance(video_derived, dict):
        msg['X-Trailcam-Source-Kind'] = 'video-derived'
    details = photo_details(image, event, camera_name, observation, sd_original, timezone,
                            footer_text, video_derived=video_derived, mail_language=mail_language)
    msg.set_content(f'{mail_heading(mail_language)}\n\n{details}', cte='quoted-printable')
    msg.add_attachment(data, maintype='image', subtype=MIME_SUBTYPE[ext],
                       filename=filename)
    return msg


def send_message(msg, host, port, security, username=None, password=None, *, allow_insecure_auth=False):
    return transmit(msg, host, port, security, username, password, allow_insecure_auth=allow_insecure_auth)
