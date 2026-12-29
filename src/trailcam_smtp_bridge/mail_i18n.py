"""Dependency-free, explicit catalogs for readable outbound mail text."""
import datetime as dt
from zoneinfo import ZoneInfo

DEFAULT_TIMEZONE = 'Europe/Berlin'
DEFAULT_MAIL_LANGUAGE = 'de'
_MISSING = object()

CATALOGS = {
    'de': {
        'subject.camera': 'Wildkamera {name} - {when}',
        'subject.grouped': 'Wildkamera {name} - {count} {kind} - {when}',
        'subject.smtp_test': 'Wildkamera - SMTP-Test',
        'subject.fallback': 'Wildkamera - {filename}',
        'subject.fallback_dated': 'Wildkamera - {filename} - {when}',
        'subject.grouped_fallback': 'Wildkamera - {count} {kind}',
        'group.range': 'bis',
        'group.original_photo': {'one': 'Originalbild', 'other': 'Originalbilder'},
        'group.section': 'Bild {index}',
        'format.date': '%d.%m.%Y',
        'format.time': '%H:%M:%S',
        'format.readable_separator': ', ',
        'format.number_separator': '.',
        'format.byte_unit': 'Bytes',
        'format.file_size': '{number} {unit}',
        'format.file_size_kib': '{size} ({kib} KiB)',
        'format.percent': '{value} %',
        'format.utc': '%Y-%m-%dT%H:%M:%S+00:00',
        'zone.CET': 'MEZ',
        'zone.CEST': 'MESZ',
        'value.unknown': 'unbekannt',
        'value.yes': 'ja',
        'value.no': 'nein',
        'value.event_photo': 'Foto',
        'value.event_video': 'Videoaufnahme (aus Video erzeugtes JPEG)',
        'value.event_type': 'Typ {kind}',
        'value.trigger_code': 'Code {code}',
        'value.source_video_footer': 'Aus Video erzeugtes JPEG mit Fußzeile (kein SD-Originalfoto)',
        'value.source_video': 'Aus Video erzeugtes JPEG (kein SD-Originalfoto)',
        'value.source_sd_footer': 'Kopie des SD-Originals mit Fußzeile',
        'value.source_sd': 'SD-Original',
        'value.signal': 'UBIA-Signalwert {signal} · Stand {observed}',
        'value.clip_id': 'Clip-ID',
        'value.ubia_image_id': 'UBIA-Bild-ID',
        'value.classification.motion': 'Bewegung',
        'value.classification.no motion': 'Keine Bewegung',
        'value.classification.global disturbance': 'Globale Störung',
        'value.fallback.no_motion': 'Keine Bewegung',
        'value.fallback.global_disturbance': 'Globale Störung',
        'value.fallback.analysis_error': 'Analysefehler',
        'line.camera_profile': 'Kameraprofil: {name}',
        'line.camera_ubia': 'Kamera (UBIA): {name}',
        'line.capture_ubia': 'Aufnahme (UBIA): {when}',
        'line.event': 'Ereignis: {value}',
        'line.trigger': 'Auslöser: {value}',
        'line.image': 'Bild: {width} × {height} Pixel',
        'line.file_size': 'Dateigröße: {size}',
        'line.filename': 'Dateiname: {filename}',
        'line.source': 'Bildquelle: {source}',
        'line.footer': 'Fußzeile: {text}',
        'line.video_selection': 'Video-Auswahl: {classification} · Bildfelder: {panels} · Einzelbilder: {frames} von {decoded} · JPEG-Qualität: {quality}',
        'line.fallback_reason': 'Grund der Ersatzbildauswahl: {reason}',
        'line.battery': 'Akku bei Aufnahme: {charge}',
        'line.reception': 'Empfang: {value}',
        'line.identifier': '{label}: {ident}',
        'line.md5': 'MD5 des Anhangs: {digest}',
        'line.ai_result': 'KI-Ergebnis: {value}',
        'line.user_tag': 'Markierungen: {value}',
        'alert.test_subject': 'Wildkamera: Test der Fehlerbenachrichtigung',
        'alert.test_body': 'Dies ist ein manueller SMTP-Alarmtest. Keine Kamerastörung festgestellt.',
        'alert.subject': 'Wildkamera: {state} – {label} / {category}',
        'alert.state.failure': 'Störung',
        'alert.state.recovery': 'Entwarnung',
        'alert.category.login': 'Anmeldung',
        'alert.category.api': 'Cloud-API',
        'alert.category.camera': 'Originaldownload',
        'alert.category.inactivity': 'Ausbleibende Aktivität',
        'alert.body_heading': '{state}: {label} / {category}',
        'alert.first_failure': 'Erster Fehler: {when}',
        'alert.last_failure': 'Letzter Fehler: {when}',
        'alert.failed_checks': 'Fehlgeschlagene Prüfungen: {count}',
        'alert.activity_reported': 'Neue Aktivität gemeldet.',
        'alert.activity_missing': 'Keine aktuelle Aktivität gemeldet; dies ist kein Nachweis, dass die Kamera offline ist.',
        'alert.api_code': 'API-Code: {code}',
        'alert.successful_check': 'Erfolgreiche Prüfung: {when}',
    },
    'en': {
        'subject.camera': 'Trail camera {name} - {when}',
        'subject.grouped': 'Trail camera {name} - {count} {kind} - {when}',
        'subject.smtp_test': 'Trail camera - SMTP test',
        'subject.fallback': 'Trail camera - {filename}',
        'subject.fallback_dated': 'Trail camera - {filename} - {when}',
        'subject.grouped_fallback': 'Trail camera - {count} {kind}',
        'group.range': 'to',
        'group.original_photo': {'one': 'original photo', 'other': 'original photos'},
        'group.section': 'Image {index}',
        'format.date': '%Y-%m-%d',
        'format.time': '%H:%M:%S',
        'format.readable_separator': ' ',
        'format.number_separator': ',',
        'format.byte_unit': 'bytes',
        'format.file_size': '{number} {unit}',
        'format.file_size_kib': '{size} ({kib} KiB)',
        'format.percent': '{value} %',
        'format.utc': '%Y-%m-%dT%H:%M:%S+00:00',
        'zone.CET': 'CET',
        'zone.CEST': 'CEST',
        'value.unknown': 'unknown',
        'value.yes': 'yes',
        'value.no': 'no',
        'value.event_photo': 'Photo',
        'value.event_video': 'Video recording (JPEG derived from video)',
        'value.event_type': 'Type {kind}',
        'value.trigger_code': 'Code {code}',
        'value.source_video_footer': 'Video-derived JPEG with footer (not an SD original photo)',
        'value.source_video': 'Video-derived JPEG (not an SD original photo)',
        'value.source_sd_footer': 'Labelled copy of the SD original',
        'value.source_sd': 'SD original',
        'value.signal': 'UBIA signal value {signal} · observed {observed}',
        'value.clip_id': 'Clip ID',
        'value.ubia_image_id': 'UBIA image ID',
        'value.classification.motion': 'Motion',
        'value.classification.no motion': 'No motion',
        'value.classification.global disturbance': 'Global disturbance',
        'value.fallback.no_motion': 'No motion',
        'value.fallback.global_disturbance': 'Global disturbance',
        'value.fallback.analysis_error': 'Analysis error',
        'line.camera_profile': 'Camera profile: {name}',
        'line.camera_ubia': 'Camera (UBIA): {name}',
        'line.capture_ubia': 'Capture (UBIA): {when}',
        'line.event': 'Event: {value}',
        'line.trigger': 'Trigger: {value}',
        'line.image': 'Image: {width} × {height} pixels',
        'line.file_size': 'File size: {size}',
        'line.filename': 'Filename: {filename}',
        'line.source': 'Image source: {source}',
        'line.footer': 'Footer: {text}',
        'line.video_selection': 'Video selection: {classification} · Panels: {panels} · Frames: {frames} of {decoded} · JPEG quality: {quality}',
        'line.fallback_reason': 'Fallback reason: {reason}',
        'line.battery': 'Battery at capture: {charge}',
        'line.reception': 'Reception: {value}',
        'line.identifier': '{label}: {ident}',
        'line.md5': 'Attachment MD5: {digest}',
        'line.ai_result': 'AI result: {value}',
        'line.user_tag': 'Tags: {value}',
        'alert.test_subject': 'Trail camera: Health alert test',
        'alert.test_body': 'This is a manual SMTP health alert test. No camera failure was detected.',
        'alert.subject': 'Trail camera: {state} – {label} / {category}',
        'alert.state.failure': 'Failure',
        'alert.state.recovery': 'Recovery',
        'alert.category.login': 'Login',
        'alert.category.api': 'Cloud API',
        'alert.category.camera': 'Original download',
        'alert.category.inactivity': 'Missing activity',
        'alert.body_heading': '{state}: {label} / {category}',
        'alert.first_failure': 'First failure: {when}',
        'alert.last_failure': 'Last failure: {when}',
        'alert.failed_checks': 'Failed checks: {count}',
        'alert.activity_reported': 'New activity reported.',
        'alert.activity_missing': 'No current activity reported; this alone does not prove that the camera is offline.',
        'alert.api_code': 'API code: {code}',
        'alert.successful_check': 'Successful check: {when}',
    },
}


def parse_mail_language(value=_MISSING):
    if value is _MISSING:
        return DEFAULT_MAIL_LANGUAGE
    if type(value) is not str or value not in CATALOGS:
        raise ValueError('Invalid mail_language configuration')
    return value


def config_mail_language(config):
    pending = [value for key, value in config.items() if key != 'mail_language']
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            for key, nested in value.items():
                if key == 'mail_language':
                    raise ValueError('Invalid mail_language placement')
                pending.append(nested)
        elif isinstance(value, (list, tuple)):
            pending.extend(value)
    return parse_mail_language(config.get('mail_language', _MISSING))


class MailCatalog:
    def __init__(self, language=DEFAULT_MAIL_LANGUAGE):
        self.language = parse_mail_language(language)
        self.strings = CATALOGS[self.language]

    def text(self, key, **values):
        return self.strings[key].format(**values)

    def plural(self, key, count, **values):
        forms = self.strings[key]
        form = forms['one' if count == 1 else 'other']
        return form.format(count=count, **values)

    @property
    def unknown(self):
        return self.strings['value.unknown']

    def boolean(self, value):
        return self.strings['value.yes' if value else 'value.no']

    def number(self, value):
        return f'{value:,}'.replace(',', self.strings['format.number_separator'])

    def file_size(self, size):
        text = self.text('format.file_size', number=self.number(size),
                         unit=self.strings['format.byte_unit'])
        if size >= 1024:
            kib = self.number((size + 512) // 1024)
            text = self.text('format.file_size_kib', size=text, kib=kib)
        return text

    def capture_time(self, stamp, *, timezone=DEFAULT_TIMEZONE, readable=False):
        local = dt.datetime.fromtimestamp(stamp, ZoneInfo(timezone))
        zone = local.tzname()
        zone = self.strings.get(f'zone.{zone}', zone)
        date = local.strftime(self.strings['format.date'])
        clock = local.strftime(self.strings['format.time'])
        separator = self.strings['format.readable_separator'] if readable else ' '
        return f'{date}{separator}{clock} {zone}'

    def utc_time(self, stamp):
        value = dt.datetime.fromtimestamp(stamp, dt.timezone.utc)
        return value.strftime(self.strings['format.utc'])


def mail_catalog(language=DEFAULT_MAIL_LANGUAGE):
    return MailCatalog(language)
