"""Shared legacy SMTP settings reader for manual SMTP entrypoints."""
import getpass
from trailcam_smtp_bridge.local_credentials import read_secret_values
from trailcam_smtp_bridge.smtp_transport import require_secure_authentication


def read_smtp_settings():
    values = read_secret_values()
    host = values.get('SMTP_HOST', '').strip()
    sender = values.get('SMTP_FROM', '').strip()
    recipient = values.get('SMTP_TO', '').strip()
    security = values.get('SMTP_SECURITY', 'starttls').lower()
    if security not in ('tls', 'starttls', 'none') or not all((host, sender, recipient)):
        raise ValueError('Set SMTP_HOST, SMTP_FROM, SMTP_TO and SMTP_SECURITY=starttls, tls or none')
    port = int(values.get('SMTP_PORT', {'tls': '465', 'starttls': '587', 'none': '25'}[security]))
    if not 1 <= port <= 65535:
        raise ValueError('Invalid SMTP_PORT')
    username = values.get('SMTP_USERNAME', '').strip()
    password = values.get('SMTP_PASSWORD')
    opt_in = values.get('SMTP_ALLOW_INSECURE_AUTH', '')
    if not isinstance(opt_in, str) or opt_in.lower() not in ('', 'false', 'true'):
        raise ValueError('SMTP_ALLOW_INSECURE_AUTH must be true or false')
    allow_insecure_auth = opt_in.lower() == 'true'
    if allow_insecure_auth and (security != 'none' or not username):
        raise ValueError('SMTP_ALLOW_INSECURE_AUTH requires SMTP_SECURITY=none and SMTP_USERNAME')
    require_secure_authentication(security, username, allow_insecure_auth=allow_insecure_auth)
    if username and not password:
        password = getpass.getpass('SMTP password: ')
    if username and not password:
        raise ValueError('SMTP password is required when username is set')
    if password and not username:
        raise ValueError('SMTP_USERNAME is required when password is set')
    if security == 'none':
        auth = ' Unencrypted authentication is enabled.' if allow_insecure_auth else ''
        print(f'WARNING: SMTP is unencrypted.{auth} Configure certificate-verified TLS or STARTTLS when available.')
    return sender, recipient, host, port, security, username or None, password, allow_insecure_auth
