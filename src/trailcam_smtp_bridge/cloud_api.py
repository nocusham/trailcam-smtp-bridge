"""Account-scoped UBIA REST API (Ucon and UBox), shared by intake and CLI tools."""
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import re
import sys
from types import MappingProxyType
from uuid import uuid4

import httpx
from trailcam_smtp_bridge.camera import ucon_protocol as protocol
from trailcam_smtp_bridge import cloud_transport
from trailcam_smtp_bridge.cloud_providers import (
    DEFAULT_PROVIDER,
    ApiOriginDecision,
    DisallowedApiHostError,
    _resolve_api_decision,
    get_provider,
    is_exact_api_origin,
    match_regional_api_rule,
    resolve_api_origin,
)
from trailcam_smtp_bridge.safe_diagnostics import UNVERIFIED_REGIONAL_API_WARNING, error_kind
from trailcam_smtp_bridge.camera_selection import SelectionError, select_device

_FACTORY_ATTRIBUTE = '_trailcam_regional_transport_factory'
_RESOLVER_ATTRIBUTE = '_trailcam_regional_resolver'
_DIAGNOSTIC_STREAM = ContextVar('trailcam_regional_diagnostic_stream', default=None)


@dataclass(frozen=True)
class _SessionBinding:
    provider: str = field(repr=False)
    headers: Mapping[str, str] = field(repr=False)
    api_origin: str = field(repr=False)
    origin_decision: ApiOriginDecision = field(repr=False)
    regional_transport_factory: object = field(repr=False)
    regional_resolver: object = field(repr=False)


@dataclass(frozen=True)
class ProviderSession:
    provider: str
    headers: Mapping[str, str] = field(repr=False)
    api_origin: str = field(repr=False)
    origin_decision: ApiOriginDecision | None = field(default=None, repr=False, compare=False)
    regional_transport_factory: object = field(default=None, repr=False, compare=False)
    regional_resolver: object = field(default=None, repr=False, compare=False)
    _session_binding: _SessionBinding | None = field(default=None, repr=False, compare=False)


class ApiError(Exception):
    """Contains only a fixed stage label and numeric status, never raw responses."""

    def __init__(self, message, *, stage=None, api_code=None, http_status=None, diagnostic_kind=None):
        super().__init__(message)
        self.stage, self.api_code, self.http_status = stage, api_code, http_status
        self.diagnostic_kind = diagnostic_kind


def _disallowed(stage):
    return ApiError(f'{stage}: disallowed API host', stage=stage, diagnostic_kind='disallowed_host')


def _transport_error(stage, kind):
    return ApiError(f'{stage}: transport failure ({kind})', stage=stage, diagnostic_kind=kind)


def _clear_regional_client(client):
    for attribute in (_FACTORY_ATTRIBUTE, _RESOLVER_ATTRIBUTE):
        if hasattr(client, attribute):
            delattr(client, attribute)


def configure_regional_client(client, *, transport_factory=None, resolver=None, allow_default=False):
    """Bind one complete regional channel without inspecting the client transport type."""
    if transport_factory is None and resolver is None and allow_default:
        transport_factory = cloud_transport.default_regional_transport_factory
        resolver = cloud_transport.resolve_public_addresses_async
    if (transport_factory is None) != (resolver is None):
        _clear_regional_client(client)
        raise ValueError('Incomplete regional client configuration')
    if transport_factory is None:
        _clear_regional_client(client)
        return
    setattr(client, _FACTORY_ATTRIBUTE, transport_factory)
    setattr(client, _RESOLVER_ATTRIBUTE, resolver)


def _session_channel(client, transport_factory, resolver):
    if transport_factory is not None or resolver is not None:
        return transport_factory, resolver
    return (
        getattr(client, _FACTORY_ATTRIBUTE, None),
        getattr(client, _RESOLVER_ATTRIBUTE, None),
    )


@contextmanager
def regional_diagnostics(stream):
    """Route one task's fixed warnings to its own stream and always reset the context."""
    token = _DIAGNOSTIC_STREAM.set(stream)
    try:
        yield
    finally:
        _DIAGNOSTIC_STREAM.reset(token)


def _warn_regional():
    stream = _DIAGNOSTIC_STREAM.get()
    if stream is None:
        stream = sys.stderr
    stream.write(UNVERIFIED_REGIONAL_API_WARNING + '\n')
    stream.flush()


def _validate_provider_session(session, spec, stage='device discovery'):
    target_origin = session.api_origin
    decision = session.origin_decision
    binding = session._session_binding
    if type(target_origin) is not str:
        raise _disallowed(stage)
    if binding is None:
        if decision is not None or target_origin not in spec.allowed_origins:
            raise _disallowed(stage)
        return target_origin, decision
    if (binding.provider != spec.name or binding.api_origin != target_origin
            or binding.origin_decision is not decision
            or session.headers is not binding.headers
            or session.regional_transport_factory is not binding.regional_transport_factory
            or session.regional_resolver is not binding.regional_resolver):
        raise _disallowed(stage)
    if (not isinstance(decision, ApiOriginDecision)
            or decision.provider != spec.name or decision.origin != target_origin):
        raise _disallowed(stage)
    if decision.is_regional:
        if (decision.rule is None
                or not target_origin.startswith('https://')
                or session.regional_transport_factory is None
                or session.regional_resolver is None):
            raise _disallowed(stage)
        try:
            matched = match_regional_api_rule(spec.name, target_origin[len('https://'):])
        except DisallowedApiHostError:
            raise _disallowed(stage) from None
        if matched != decision.rule:
            raise _disallowed(stage)
    elif target_origin not in spec.allowed_origins:
        raise _disallowed(stage)
    return target_origin, decision


async def _post_regional(client, session, spec, origin, path, body, stage):
    logical_url = httpx.URL(origin + path)
    host = logical_url.raw_host.decode('ascii')
    resolver = session.regional_resolver
    factory = session.regional_transport_factory
    try:
        addresses = await resolver(host, 443)
        addresses = cloud_transport.validate_public_addresses(addresses)
    except cloud_transport.RegionalTargetError:
        raise _disallowed(stage) from None
    except cloud_transport.RegionalResolutionError as exc:
        raise _transport_error(stage, exc.diagnostic_kind) from None
    except TimeoutError:
        raise _transport_error(stage, 'timeout') from None
    except OSError:
        raise _transport_error(stage, 'connect_error') from None
    except (TypeError, ValueError):
        raise _disallowed(stage) from None
    try:
        target = logical_url.copy_with(host=str(addresses[0]))
    except (ValueError, TypeError, httpx.InvalidURL):
        raise _disallowed(stage) from None
    request_headers = {key: value for key, value in session.headers.items() if key.lower() != 'cookie'}
    request_headers['Host'] = host
    request_headers['Connection'] = 'close'
    request = httpx.Request(
        'POST', target, headers=request_headers, json=body,
        extensions={'sni_hostname': host},
    )
    async with httpx.AsyncClient(
            transport=factory(), timeout=client.timeout,
            trust_env=False, follow_redirects=False) as regional_client:
        _warn_regional()
        return await regional_client.send(request, auth=None, follow_redirects=False)


def _decode_json_response(response, stage):
    if response.status_code != 200:
        raise ApiError(f'{stage}: HTTP {response.status_code}', stage=stage, http_status=response.status_code)
    try:
        payload = response.json()
    except ValueError:
        raise ApiError(f'{stage}: invalid JSON', stage=stage, diagnostic_kind='invalid_json') from None
    if not isinstance(payload, dict):
        raise ApiError(f'{stage}: unexpected response shape', stage=stage, diagnostic_kind='invalid_schema')
    if type(payload.get('code')) is not int or payload['code'] != 0:
        code = payload.get('code')
        code = code if type(code) is int else 'unavailable'
        raise ApiError(f'{stage}: API code {code}', stage=stage, api_code=code if type(code) is int else None,
                       diagnostic_kind='api_code' if type(code) is int else 'invalid_schema')
    data = payload.get('data')
    if not isinstance(data, dict):
        raise ApiError(f'{stage}: missing data object', stage=stage, diagnostic_kind='invalid_schema')
    return data


async def _post_regional_checked(client, session, spec, path, body, stage):
    origin, decision = _validate_provider_session(session, spec, stage)
    if decision is None or not decision.is_regional:
        raise _disallowed(stage)
    try:
        response = await _post_regional(client, session, spec, origin, path, body, stage)
    except httpx.HTTPError as exc:
        raise _transport_error(stage, error_kind(exc)) from None
    except OSError as exc:
        raise _transport_error(stage, error_kind(exc)) from None
    except (TypeError, ValueError):
        raise _disallowed(stage) from None
    return _decode_json_response(response, stage)


async def _post_regional_devices(client, session, spec):
    return await _post_regional_checked(
        client, session, spec, spec.devices_path, {}, 'device discovery')


async def post_json(client, path, headers, body, stage, *, origin=None, decision=None,
                    regional_transport_factory=None):
    if decision is not None or regional_transport_factory is not None:
        raise _disallowed(stage)
    base = protocol.ORIGIN if origin is None else origin
    if not is_exact_api_origin(base):
        raise _disallowed(stage)
    try:
        response = await client.post(base + path, headers=headers, json=body, follow_redirects=False)
    except httpx.HTTPError as exc:
        raise _transport_error(stage, error_kind(exc)) from None
    except OSError as exc:
        raise _transport_error(stage, error_kind(exc)) from None
    return _decode_json_response(response, stage)


def _post_provider(client, path, headers, body, stage, *, origin):
    if origin == protocol.ORIGIN:
        return post_json(client, path, headers, body, stage)
    return post_json(client, path, headers, body, stage, origin=origin)


def _extract_session(login, fallback_uuid):
    if 'Token' in login and 'token' in login and login['Token'] != login['token']:
        raise ApiError('login: conflicting token fields', stage='login', diagnostic_kind='invalid_schema')
    token = login.get('Token', login.get('token'))
    if not isinstance(token, str) or not re.fullmatch(r'[!-~]+', token):
        raise ApiError('login: missing token', stage='login', diagnostic_kind='invalid_schema')
    raw_uuid = login.get('uuid')
    session_uuid = fallback_uuid if raw_uuid is None else raw_uuid
    if not isinstance(session_uuid, str) or not re.fullmatch(r'[a-zA-Z0-9._-]+', session_uuid):
        raise ApiError('login: invalid session uuid', stage='login', diagnostic_kind='invalid_schema')
    return token, session_uuid


async def open_session(client, account, password, *, provider=DEFAULT_PROVIDER,
                       regional_transport_factory=None, regional_resolver=None) -> tuple[ProviderSession, list]:
    spec = get_provider(provider)
    app_uuid = str(uuid4())
    login = await _post_provider(
        client,
        spec.login_path,
        spec.headers(app_uuid),
        spec.login_body(account, protocol.encode_password(password)),
        'login',
        origin=spec.login_origin,
    )
    token, session_uuid = _extract_session(login, app_uuid)
    try:
        decision = _resolve_api_decision(spec, login)
    except DisallowedApiHostError:
        raise _disallowed('login') from None
    transport_factory, resolver = _session_channel(
        client, regional_transport_factory, regional_resolver,
    )
    if decision.is_regional and (transport_factory is None or resolver is None):
        raise _disallowed('login')
    headers = MappingProxyType(dict(spec.headers(session_uuid, token)))
    binding = _SessionBinding(
        spec.name, headers, decision.origin, decision, transport_factory, resolver,
    )
    session = ProviderSession(
        spec.name, headers, decision.origin,
        origin_decision=decision,
        regional_transport_factory=transport_factory,
        regional_resolver=resolver,
        _session_binding=binding,
    )
    try:
        devices = await list_devices(client, session, provider=spec.name)
    except ApiError as exc:
        if (decision.is_regional and exc.stage == 'device discovery'
                and exc.diagnostic_kind == 'disallowed_host'):
            raise _disallowed('login') from None
        raise
    return session, devices


async def discover_devices(client, account, password, *, provider=DEFAULT_PROVIDER):
    session, devices = await open_session(client, account, password, provider=provider)
    return session.headers, devices


async def list_devices(client, headers, *, provider=None, origin=None):
    if isinstance(headers, ProviderSession):
        if provider is not None and headers.provider != provider:
            raise ApiError('device discovery: provider mismatch', stage='device discovery',
                           diagnostic_kind='disallowed_host')
        try:
            spec = get_provider(headers.provider)
        except ValueError:
            raise _disallowed('device discovery') from None
        target_origin, decision = _validate_provider_session(headers, spec)
        if origin is not None and (type(origin) is not str or origin != target_origin):
            raise _disallowed('device discovery')
        if decision is not None and decision.is_regional:
            result = await _post_regional_devices(client, headers, spec)
        else:
            result = await _post_provider(
                client, spec.devices_path, headers.headers, {}, 'device discovery',
                origin=target_origin,
            )
        return result.get('infos')
    spec = get_provider(DEFAULT_PROVIDER if provider is None else provider)
    target_origin = spec.login_origin if origin is None else origin
    if type(target_origin) is not str or target_origin not in spec.allowed_origins:
        raise _disallowed('device discovery')
    result = await _post_provider(
        client, spec.devices_path, headers, {}, 'device discovery', origin=target_origin,
    )
    return result.get('infos')


async def authenticate(client, account, password, index, *, camera_uid=None):
    headers, devices = await discover_devices(client, account, password)
    try:
        device = select_device(devices, index, uid=camera_uid)
    except SelectionError as exc:
        raise ApiError(str(exc)) from None
    return headers, device['device_uid']


async def list_cloud_events(client, headers, uid, begin, end):
    body = {'device_uids': [uid], 'begin': begin, 'end': end}
    if isinstance(headers, ProviderSession):
        # The cloud event list is a pure Ucon endpoint. Never send another
        # provider's session token to it, even on a matching regional host.
        if headers.provider != 'ucon':
            raise _disallowed('cloud event list')
        spec = get_provider(headers.provider)
        target_origin, decision = _validate_provider_session(headers, spec, 'cloud event list')
        if decision is not None and decision.is_regional:
            result = await _post_regional_checked(
                client, headers, spec, protocol.EVENTS, body, 'cloud event list')
        else:
            result = await _post_provider(
                client, protocol.EVENTS, headers.headers, body, 'cloud event list',
                origin=target_origin,
            )
    else:
        result = await post_json(client, protocol.EVENTS, headers, body, 'cloud event list')
    items = result.get('items')
    if not isinstance(items, list):
        raise ApiError('cloud event list: missing items array', stage='cloud event list', diagnostic_kind='invalid_schema')
    return result
