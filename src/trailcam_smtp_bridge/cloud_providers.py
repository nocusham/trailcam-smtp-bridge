"""Explicit UBIA cloud provider specifications (Ucon and UBox) without cross-portal fallback."""
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import ipaddress
import re
import unicodedata

from trailcam_smtp_bridge.camera import ucon_protocol

DEFAULT_PROVIDER = 'ucon'
PROVIDERS = ('ucon', 'ubox')
MAX_CAMERA_UID_LENGTH = 512

MEDIA_MODE_PHOTO = 'photo'
MEDIA_MODE_VIDEO_JPEG = 'video_jpeg'
MEDIA_MODES = (MEDIA_MODE_PHOTO, MEDIA_MODE_VIDEO_JPEG)
INVALID_MEDIA_MODE_MESSAGE = 'Invalid camera media mode'

UBOX_LOGIN_ORIGIN = 'https://portal-uni.ubianet.com'
UBOX_LOGIN_PATH = '/api/pub/account/login/v3'
UBOX_DEVICES_PATH = '/api/user/qry/device/list/v2'
UBOX_VERSION = '1.1.372'

# Exact verified HTTPS portal hosts for server-assigned svcloc.api_dn values.
# Additional regional UBIA portal subdomains are matched by REGIONAL_API_RULES below.
UBOX_ALLOWED_API_HOSTS = frozenset((
    'portal-uni.ubianet.com',
    'portal-uni-acc.ubiam.com',
))

_HOSTNAME_RE = re.compile(
    r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
    r'(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+'
)


class DisallowedApiHostError(ValueError):
    """Fixed sanitized error raised when a server-assigned API host fails validation."""

    def __init__(self):
        super().__init__('Disallowed cloud API host')


@dataclass(frozen=True)
class RegionalApiRule:
    provider: str
    domain_family: str
    label_count: int
    host_pattern: str
    excluded_hosts: frozenset[str] = frozenset()


# Regional UBIA portal subdomains that a login response may assign via svcloc.api_dn.
# The fixed label count and host pattern admit portal subdomains only; non-API hosts
# such as log.ubianet.com or pay.ubiam.com never match and stay blocked.
REGIONAL_API_RULES: frozenset[RegionalApiRule] = frozenset(
    RegionalApiRule(provider, family, 3, pattern)
    for provider in PROVIDERS
    for family, pattern in (
        ('ubianet.com', r'portal(?:-[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?\.ubianet\.com'),
        ('ubiam.com', r'portal(?:-[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)?\.ubiam\.com'),
    )
)

_DECISION_KEY = object()


@dataclass(frozen=True)
class ApiOriginDecision:
    provider: str
    origin: str
    rule: RegionalApiRule | None = None
    _key: object = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if self._key is not _DECISION_KEY:
            raise ValueError('Invalid API origin decision')

    @classmethod
    def _create(cls, provider, origin, rule=None):
        return cls(provider, origin, rule, _DECISION_KEY)

    @property
    def is_regional(self):
        return self.rule is not None


def ubox_headers(uuid: str, token: str | None = None) -> dict[str, str]:
    result = {
        'Content-Type': 'application/json; charset=utf-8',
        'User-Agent': f'ubox/{UBOX_VERSION}',
        'X-UbiaAPI-CallContext': (
            f'source=app&app=ubox&os=android&ver={UBOX_VERSION}&uuid={uuid}&lang=en'
        ),
    }
    if token is not None:
        result['X-Ubia-Auth-UserToken'] = token
    return result


def ubox_login_body(account: str, encoded: str) -> dict[str, object]:
    return {
        'app': 'ubox',
        'app_version': UBOX_VERSION,
        'lang': 'en',
        'device_type': 1,
        'brand': 'Android',
        'account': account,
        'password': encoded,
    }


@dataclass(frozen=True)
class CloudProvider:
    name: str
    display_name: str
    account_env: str
    password_env: str
    login_origin: str
    login_path: str
    devices_path: str
    allowed_api_hosts: frozenset[str]
    allows_assigned_host: bool
    headers_builder: Callable[[str, str | None], dict[str, str]]
    login_body_builder: Callable[[str, str], dict[str, object]]

    @property
    def allowed_origins(self) -> frozenset[str]:
        return frozenset(f'https://{host}' for host in self.allowed_api_hosts) | {self.login_origin}

    def headers(self, uuid: str, token: str | None = None) -> dict[str, str]:
        return self.headers_builder(uuid, token)

    def login_body(self, account: str, encoded: str) -> dict[str, object]:
        return self.login_body_builder(account, encoded)


UCON_PROVIDER = CloudProvider(
    name='ucon',
    display_name='Ucon',
    account_env='UCON_ACCOUNT',
    password_env='UCON_PASSWORD',
    login_origin=ucon_protocol.ORIGIN,
    login_path=ucon_protocol.LOGIN,
    devices_path=ucon_protocol.DEVICES,
    allowed_api_hosts=frozenset(('portal-uni-acc.ubiam.com',)),
    allows_assigned_host=True,
    headers_builder=ucon_protocol.headers,
    login_body_builder=ucon_protocol.login_body,
)

UBOX_PROVIDER = CloudProvider(
    name='ubox',
    display_name='UBox',
    account_env='UBOX_ACCOUNT',
    password_env='UBOX_PASSWORD',
    login_origin=UBOX_LOGIN_ORIGIN,
    login_path=UBOX_LOGIN_PATH,
    devices_path=UBOX_DEVICES_PATH,
    allowed_api_hosts=UBOX_ALLOWED_API_HOSTS,
    allows_assigned_host=True,
    headers_builder=ubox_headers,
    login_body_builder=ubox_login_body,
)

_REGISTRY: dict[str, CloudProvider] = {
    UCON_PROVIDER.name: UCON_PROVIDER,
    UBOX_PROVIDER.name: UBOX_PROVIDER,
}


def get_provider(name: str = DEFAULT_PROVIDER) -> CloudProvider:
    if type(name) is not str or name not in _REGISTRY:
        raise ValueError('Unsupported cloud provider')
    return _REGISTRY[name]


def is_exact_api_origin(value: object) -> bool:
    return type(value) is str and any(
        value in spec.allowed_origins for spec in _REGISTRY.values()
    )


def resolve_media_mode(provider: str, value: object = None) -> str | None:
    """Validate an explicit processing wish without inferring hardware capability.

    A missing value remains undetermined for the legacy due-work workflow. Both
    documented wishes are syntactically valid for either provider; executable path
    availability is assessed separately before dispatch.
    """
    get_provider(provider)
    if value is None:
        return None
    if type(value) is not str or value not in MEDIA_MODES:
        raise ValueError(INVALID_MEDIA_MODE_MESSAGE)
    return value


def normalize_api_host(host: object) -> str:
    """Validate one bare ASCII DNS name and normalize only its letter case."""
    if (type(host) is not str or not host or len(host) > 253
            or not host.isascii() or host != host.strip()
            or any(ord(char) < 33 or ord(char) == 127 for char in host)
            or not _HOSTNAME_RE.fullmatch(host)):
        raise DisallowedApiHostError()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise DisallowedApiHostError()
    if all(re.fullmatch(r'(?:[0-9]+|0[xX][0-9A-Fa-f]+)', label)
           for label in host.split('.')):
        raise DisallowedApiHostError()
    return host.lower()


def validate_api_host(host: object, allowed_hosts: frozenset[str]) -> str:
    """Validate a bare ASCII hostname against a fixed allowlist; fail closed on any other value."""
    normalized = normalize_api_host(host)
    if normalized not in allowed_hosts:
        raise DisallowedApiHostError()
    return normalized


def normalize_api_origin(value: object) -> str:
    """Return a canonical HTTPS origin after strict assigned-host syntax validation."""
    if type(value) is not str or not value or value != value.strip():
        raise DisallowedApiHostError()
    candidate = value[len('https://'):] if value.startswith('https://') else value
    return f'https://{normalize_api_host(candidate)}'


def validate_api_origin(value: object, allowed_hosts: frozenset[str]) -> str:
    """Validate an assigned HTTPS origin or bare ASCII hostname against a fixed allowlist."""
    origin = normalize_api_origin(value)
    if origin[len('https://'):] not in allowed_hosts:
        raise DisallowedApiHostError()
    return origin


def match_regional_api_rule(provider: str, host: object, *, rules=None):
    """Match all family labels, the exact label count, exclusions and the full host pattern."""
    normalized = normalize_api_host(host)
    active_rules = REGIONAL_API_RULES if rules is None else rules
    for rule in active_rules:
        try:
            if (not isinstance(rule, RegionalApiRule) or rule.provider != provider
                    or type(rule.label_count) is not int
                    or type(rule.host_pattern) is not str
                    or not isinstance(rule.excluded_hosts, frozenset)):
                continue
            family = normalize_api_host(rule.domain_family)
            excluded_hosts = frozenset(normalize_api_host(value) for value in rule.excluded_hosts)
            if excluded_hosts != rule.excluded_hosts:
                continue
        except (DisallowedApiHostError, TypeError, ValueError):
            continue
        labels = normalized.split('.')
        family_labels = family.split('.')
        if (rule.label_count != len(labels) or len(labels) <= len(family_labels)
                or labels[-len(family_labels):] != family_labels
                or normalized in excluded_hosts):
            continue
        try:
            matched = re.fullmatch(rule.host_pattern, normalized, flags=re.ASCII)
        except (re.error, TypeError):
            continue
        if matched is not None:
            return rule
    return None


def resolve_api_origin(provider: CloudProvider, login_data: Mapping[str, object]) -> str:
    """Return an exact validated HTTPS API origin without regional approval."""
    if not provider.allows_assigned_host:
        return provider.login_origin
    if 'svcloc' not in login_data:
        return provider.login_origin
    svcloc = login_data['svcloc']
    if not isinstance(svcloc, dict):
        raise DisallowedApiHostError()
    if 'api_dn' not in svcloc:
        return provider.login_origin
    return validate_api_origin(svcloc['api_dn'], provider.allowed_api_hosts)


def _resolve_api_decision(provider: CloudProvider, login_data: Mapping[str, object]) -> ApiOriginDecision:
    if not provider.allows_assigned_host or 'svcloc' not in login_data:
        return ApiOriginDecision._create(provider.name, provider.login_origin)
    svcloc = login_data['svcloc']
    if not isinstance(svcloc, dict):
        raise DisallowedApiHostError()
    if 'api_dn' not in svcloc:
        return ApiOriginDecision._create(provider.name, provider.login_origin)
    origin = normalize_api_origin(svcloc['api_dn'])
    host = origin[len('https://'):]
    if host in provider.allowed_api_hosts:
        return ApiOriginDecision._create(provider.name, origin)
    rule = match_regional_api_rule(provider.name, host)
    if rule is None:
        raise DisallowedApiHostError()
    return ApiOriginDecision._create(provider.name, origin, rule)


def _valid_raw_uid(uid: object) -> str:
    if (type(uid) is not str or not uid or uid != uid.strip()
            or len(uid) > MAX_CAMERA_UID_LENGTH
            or any(ord(c) < 32 or ord(c) == 127 or c in ('\u2028', '\u2029')
                   or unicodedata.category(c).startswith('C') for c in uid)):
        raise ValueError('Invalid camera UID')
    return uid


def camera_key(provider: str, uid: str) -> str:
    """Return canonical '{provider}:{uid}' queue identity after strict validation."""
    spec = get_provider(provider)
    return f'{spec.name}:{_valid_raw_uid(uid)}'


def split_camera_key(key: str) -> tuple[str, str]:
    """Split a canonical '{provider}:{uid}' queue identity strictly on the first colon."""
    if type(key) is not str or ':' not in key:
        raise ValueError('Invalid canonical camera key')
    provider, uid = key.split(':', 1)
    spec = get_provider(provider)
    return spec.name, _valid_raw_uid(uid)
