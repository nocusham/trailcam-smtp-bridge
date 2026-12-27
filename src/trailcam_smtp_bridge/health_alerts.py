"""Persistent, optional health notifications (service integration is separate)."""
import argparse
import re
import tomllib
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from trailcam_smtp_bridge.cloud_providers import PROVIDERS, get_provider, split_camera_key
from trailcam_smtp_bridge.mail_i18n import (
    DEFAULT_MAIL_LANGUAGE, config_mail_language, mail_catalog, parse_mail_language,
)
from trailcam_smtp_bridge.queue_schema import DDL
from trailcam_smtp_bridge.smtp_retry import table_exists
from trailcam_smtp_bridge.smtp_transport import SafeSMTPFailure, definitely_rejected, smtp_failure_fields


@dataclass(frozen=True)
class AlertSettings:
    enabled: bool = False
    login_minutes: int = 15
    api_minutes: int = 30
    camera_hours: int = 24
    repeat_hours: int = 24
    retry_minutes: int = 60
    recovery: bool = True
    host: str = ''
    port: int = 587
    security: str = 'starttls'
    sender: str = ''
    recipient: str = ''
    username: str = ''
    password_env: str = ''
    mail_language: str = DEFAULT_MAIL_LANGUAGE

    def threshold(self, category):
        return {'login': self.login_minutes * 60, 'api': self.api_minutes * 60,
                'camera': self.camera_hours * 3600, 'inactivity': 0}[category]


def parse_alerts(raw, *, mail_language=DEFAULT_MAIL_LANGUAGE):
    mail_language = parse_mail_language(mail_language)
    if raw is None:
        return AlertSettings(mail_language=mail_language)
    if not isinstance(raw, dict) or set(raw) - {
            'enabled', 'login_minutes', 'api_minutes', 'camera_hours',
            'repeat_hours', 'retry_minutes', 'recovery', 'smtp'}:
        raise ValueError('Invalid alerts configuration')
    defaults = AlertSettings(mail_language=mail_language)
    opts = {}
    for key in ('enabled', 'recovery'):
        value = raw.get(key, getattr(defaults, key))
        if type(value) is not bool:
            raise ValueError('Invalid alerts boolean')
        opts[key] = value
    for key in ('login_minutes', 'api_minutes', 'camera_hours', 'repeat_hours', 'retry_minutes'):
        value = raw.get(key, getattr(defaults, key))
        if type(value) is not int or not 1 <= value <= (720 if key.endswith('_hours') else 10080):
            raise ValueError('Invalid alert interval')
        opts[key] = value
    smtp = raw.get('smtp')
    if smtp is None and not opts['enabled']:
        return AlertSettings(**opts, mail_language=mail_language)
    if not isinstance(smtp, dict) or set(smtp) - {
            'host', 'port', 'security', 'from', 'to', 'username', 'password_env'}:
        raise ValueError('Invalid alert SMTP configuration')
    def value(key, optional=False):
        text = smtp.get(key, '' if optional else None)
        if (not isinstance(text, str) or text != text.strip() or (not optional and not text)
                or any(ord(c) < 32 or ord(c) == 127 for c in text)):
            raise ValueError('Invalid alert SMTP string')
        return text
    host = value('host')
    sender, recipient = value('from'), value('to')
    for address in (sender, recipient):
        if not re.fullmatch(r'[A-Za-z0-9.!#$%&*+/=?^_~\-]+@[A-Za-z0-9.-]+\.[A-Za-z0-9-]+', address):
            raise ValueError('Alert SMTP requires one bare email address')
    if not re.fullmatch(r'[A-Za-z0-9.:-]+', host):
        raise ValueError('Invalid alert SMTP host')
    security = smtp.get('security', 'starttls')
    if security not in ('starttls', 'tls'):
        raise ValueError('Alert SMTP requires TLS')
    port = smtp.get('port', 465 if security == 'tls' else 587)
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError('Invalid alert SMTP port')
    username, password_env = value('username', True), value('password_env', True)
    if bool(username) != bool(password_env) or (password_env and not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', password_env)):
        raise ValueError('Alert SMTP authentication requires a password reference')
    return AlertSettings(**opts, host=host, port=port, security=security, sender=sender,
                         recipient=recipient, username=username, password_env=password_env,
                         mail_language=mail_language)


def load_alerts(path):
    with Path(path).open('rb') as source:
        data = tomllib.load(source)
    return parse_alerts(data.get('alerts'), mail_language=config_mail_language(data))


def init_health(db):
    with db:
        db.execute(DDL['health_incidents'])


def observe(db, category, scope, *, healthy, now, code=None, blocked=False):
    """Record actual checks only. A blocked login is a confirmed rejected credential."""
    if (category not in ('login', 'api', 'camera', 'inactivity') or not isinstance(scope, str) or not scope
            or (category in ('login', 'api') and scope not in PROVIDERS) or type(healthy) is not bool
            or type(now) is not int or now < 0 or (code is not None and type(code) is not int)
            or (blocked and (healthy or category != 'login' or code != 20005))):
        raise ValueError('Invalid health observation')
    if category in ('camera', 'inactivity'):
        try:
            split_camera_key(scope)
        except ValueError:
            raise ValueError('Invalid health observation') from None
    with db:
        db.execute('BEGIN IMMEDIATE')
        old = db.execute('SELECT first_failure,last_failure,recovered_at,last_notice FROM health_incidents '
                         'WHERE category=? AND scope=?', (category, scope)).fetchone()
        if old is not None and now < max(old[1], old[2] or 0):
            raise ValueError('Health observation is out of order')
        if healthy:
            if old is None or old[2] is not None:
                return
            if old[3] is None:
                db.execute('DELETE FROM health_incidents WHERE category=? AND scope=?', (category, scope))
            else:
                db.execute('UPDATE health_incidents SET recovered_at=?,last_attempt=NULL '
                           'WHERE category=? AND scope=?', (now, category, scope))
        elif old is None or old[2] is not None:
            db.execute('INSERT OR REPLACE INTO health_incidents VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL)',
                       (category, scope, now, now, 1, code, int(blocked)))
        else:
            db.execute('UPDATE health_incidents SET last_failure=?,failures=failures+1,code=?,blocked=? '
                       'WHERE category=? AND scope=?', (now, code, int(blocked), category, scope))


@dataclass(frozen=True)
class Notice:
    category: str
    scope: str
    label: str
    first_failure: int
    last_failure: int
    failures: int
    code: int | None
    recovered_at: int | None


def due_notices(db, settings, now, cameras, *, inactivity_scopes=()):
    """Camera map contains enabled canonical camera_key -> safe local alias only."""
    if not settings.enabled:
        return []
    rows = db.execute('SELECT category,scope,first_failure,last_failure,failures,code,blocked,'
                      'recovered_at,last_attempt,last_notice FROM health_incidents ORDER BY first_failure,category,scope')
    result = []
    has_delivery_evidence = table_exists(db, 'alert_deliveries')
    for cat, scope, first, last, count, code, blocked, recovery, attempt, notice in rows:
        if cat in ('camera', 'inactivity') and scope not in cameras:
            continue
        if cat in ('login', 'api') and scope not in PROVIDERS:
            raise ValueError('Invalid health incident scope')
        if cat == 'inactivity' and scope not in inactivity_scopes:
            continue
        if attempt is not None and (recovery is not None or notice is None or attempt > notice):
            evidence = db.execute('SELECT outcome FROM alert_deliveries WHERE category=? AND scope=? '
                                  'AND first_failure=? AND started_utc=? AND recovered_utc IS ? '
                                  'ORDER BY message_id DESC LIMIT 1',
                                  (cat, scope, first, attempt, recovery)).fetchone() if has_delivery_evidence else None
            if evidence == ('not_submitted',):
                if now - attempt < settings.retry_minutes * 60:
                    continue
            elif recovery is not None or now - attempt < settings.repeat_hours * 3600:
                # This includes a pre-upgrade attempt whose outcome was not recorded.
                continue
        if recovery is not None:
            if not settings.recovery or notice is None:
                continue
        else:
            # Time passing or a process reboot alone is not evidence of failure.
            # Only a confirmed rejected login can mature without another check.
            if (now - first < settings.threshold(cat) or
                    (not blocked and (count < 2 or last - first < settings.threshold(cat)))):
                continue
            if notice is not None and now - notice < settings.repeat_hours * 3600:
                continue
        label = (cameras[scope] if cat in ('camera', 'inactivity')
                 else get_provider(scope).display_name)
        result.append(Notice(cat, scope, label, first, last, count, code, recovery))
    return result


def utc(stamp, *, mail_language=DEFAULT_MAIL_LANGUAGE):
    return mail_catalog(mail_language).utc_time(stamp)


def build_alert(settings, notice=None):
    language = getattr(settings, 'mail_language', DEFAULT_MAIL_LANGUAGE)
    catalog = mail_catalog(language)
    msg = EmailMessage()
    msg['From'] = settings.sender
    msg['To'] = settings.recipient
    msg['Date'] = formatdate(usegmt=True)
    msg['Message-ID'] = make_msgid()
    if notice is None:
        msg['Subject'] = catalog.text('alert.test_subject')
        msg.set_content(catalog.text('alert.test_body'))
    else:
        state = catalog.text('alert.state.recovery' if notice.recovered_at is not None
                             else 'alert.state.failure')
        category = catalog.text(f'alert.category.{notice.category}')
        subject_values = {'state': state, 'label': notice.label, 'category': category}
        msg['Subject'] = catalog.text('alert.subject', **subject_values)
        lines = [
            catalog.text('alert.body_heading', **subject_values),
            catalog.text('alert.first_failure', when=utc(notice.first_failure,
                                                         mail_language=language)),
            catalog.text('alert.last_failure', when=utc(notice.last_failure,
                                                        mail_language=language)),
            catalog.text('alert.failed_checks', count=notice.failures),
        ]
        if notice.category == 'inactivity':
            lines.append(catalog.text('alert.activity_reported' if notice.recovered_at is not None
                                      else 'alert.activity_missing'))
        if notice.code is not None:
            lines.append(catalog.text('alert.api_code', code=notice.code))
        if notice.recovered_at is not None:
            lines.append(catalog.text('alert.successful_check', when=utc(
                notice.recovered_at, mail_language=language)))
        msg.set_content('\n'.join(lines) + '\n')
    return msg


def dispatch_due(db, settings, now, cameras, send, *, emit=print, inactivity_scopes=(), pacer=None):
    """Single service worker under its DB lock; commit attempt before network I/O."""
    parse_mail_language(getattr(settings, 'mail_language', DEFAULT_MAIL_LANGUAGE))
    accepted = failed = 0
    for n in due_notices(db, settings, now, cameras, inactivity_scopes=inactivity_scopes):
        if pacer is not None and not pacer.reserve():
            emit('SMTP interval not elapsed; alarm deferred.')
            break
        message = build_alert(settings, n)
        message_id = str(message['Message-ID'])
        with db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(DDL['alert_deliveries'])
            db.execute('UPDATE health_incidents SET last_attempt=? WHERE category=? AND scope=?',
                       (now, n.category, n.scope))
            db.execute("INSERT INTO alert_deliveries VALUES (?,?,?,?,?,?,'uncertain')",
                       (n.category, n.scope, n.first_failure, now, n.recovered_at, message_id))
        key = (n.category, n.scope, n.first_failure, now, message_id)
        try:
            send(message)
        except Exception as exc:
            failed += 1
            if definitely_rejected(exc):
                with db:
                    record_outcome(db, key, 'not_submitted')
                emit(f'Alert SMTP not accepted; {smtp_failure_fields(exc)}; retry throttled.')
            else:
                emit(f'Alert SMTP outcome uncertain; {smtp_failure_fields(exc)}; regular notice schedule applies.')
            continue
        with db:
            record_outcome(db, key, 'accepted')
            if n.recovered_at is not None:
                db.execute('DELETE FROM health_incidents WHERE category=? AND scope=?', (n.category, n.scope))
            else:
                db.execute('UPDATE health_incidents SET last_notice=? WHERE category=? AND scope=?',
                           (now, n.category, n.scope))
        accepted += 1
    return accepted, failed


def record_outcome(db, key, outcome):
    updated = db.execute('UPDATE alert_deliveries SET outcome=? WHERE category=? AND scope=? '
                         "AND first_failure=? AND started_utc=? AND message_id=? AND outcome='uncertain'",
                         (outcome, *key))
    if updated.rowcount != 1:
        raise ValueError('Alert delivery evidence changed before completion')


def smtp_sender(settings, environ=None):
    from trailcam_smtp_bridge.local_credentials import read_secret_values
    from trailcam_smtp_bridge.mail_message import send_message
    try:
        values = read_secret_values() if environ is None else environ
    except (OSError, ValueError):
        raise SafeSMTPFailure('Alert credentials unavailable', stage='auth') from None
    password = values.get(settings.password_env) if settings.username else None
    if settings.username and not password:
        raise SafeSMTPFailure('Missing alert SMTP password', stage='auth')
    return lambda msg: send_message(msg, settings.host, settings.port, settings.security,
                                    settings.username or None, password)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path)
    parser.add_argument('--send-test', action='store_true', help='Send exactly one explicit alert test')
    args = parser.parse_args()
    try:
        settings = load_alerts(args.config)
        if not settings.enabled:
            print('Alert SMTP disabled; no message sent.')
            return int(args.send_test)
        print(f'Alerts enabled: login={settings.login_minutes}m, API={settings.api_minutes}m, '
              f'camera={settings.camera_hours}h, repeat={settings.repeat_hours}h, '
              f'retry={settings.retry_minutes}m, recovery={settings.recovery}')
        if args.send_test:
            smtp_sender(settings)(build_alert(settings))
            print('Alert SMTP test accepted; check inbox.')
        else:
            print('Configuration valid; no SMTP connection or database changes.')
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        print(f'Alert test failed; {smtp_failure_fields(exc)}.')
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
