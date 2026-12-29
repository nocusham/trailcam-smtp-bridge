import asyncio
import contextlib
import io
import ipaddress
import json
import socket
import ssl
import sys
import unittest
from dataclasses import FrozenInstanceError, replace
from unittest.mock import AsyncMock, patch

import httpx
import httpcore

from trailcam_smtp_bridge.camera import ucon_protocol
from trailcam_smtp_bridge.cloud_api import (
    ApiError,
    ProviderSession,
    configure_regional_client,
    list_cloud_events,
    list_devices,
    open_session as _open_session,
    post_json,
)
from trailcam_smtp_bridge.cloud_providers import (
    DisallowedApiHostError,
    REGIONAL_API_RULES,
    RegionalApiRule,
    UBOX_PROVIDER,
    UCON_PROVIDER,
    resolve_api_origin,
)
from trailcam_smtp_bridge.cloud_transport import (
    RegionalResolutionError,
    RegionalTargetError,
    default_regional_transport_factory,
    resolve_public_addresses,
    resolve_public_addresses_async,
)
from trailcam_smtp_bridge.safe_diagnostics import UNVERIFIED_REGIONAL_API_WARNING

REGIONAL_HOST = 'api-test.example.invalid'
REGIONAL_ORIGIN = f'https://{REGIONAL_HOST}'
OTHER_REGIONAL_ORIGIN = 'https://api-two.example.invalid'
SYNTHETIC_PUBLIC_IPV4 = '192.0.2.10'
SYNTHETIC_PUBLIC_IPV6 = '2001:db8::10'
TEST_RULE = RegionalApiRule(
    provider='ubox',
    domain_family='example.invalid',
    label_count=3,
    host_pattern=r'(?:api|pay|log|dir)-[a-z0-9]+\.example\.invalid',
    excluded_hosts=frozenset((
        'pay-test.example.invalid',
        'log-test.example.invalid',
        'dir-test.example.invalid',
    )),
)


@contextlib.contextmanager
def regional_rule():
    with patch('trailcam_smtp_bridge.cloud_providers.REGIONAL_API_RULES', (TEST_RULE,)):
        yield


def dns_answer(address):
    ip = ipaddress.ip_address(address)
    if ip.version == 6:
        return socket.AF_INET6, socket.SOCK_STREAM, 6, '', (address, 443, 0, 0)
    return socket.AF_INET, socket.SOCK_STREAM, 6, '', (address, 443)


@contextlib.contextmanager
def simulated_dns(addresses=(SYNTHETIC_PUBLIC_IPV4,), *, public=True):
    answers = [dns_answer(address) for address in addresses]
    with patch('trailcam_smtp_bridge.cloud_transport.socket.getaddrinfo', return_value=answers) as resolver, \
            patch('trailcam_smtp_bridge.cloud_transport._is_public_address', return_value=public):
        yield resolver


def simulated_regional_channel(client):
    transport = getattr(client, '_transport', client)
    return lambda: transport, resolve_public_addresses_async


def configure_simulated_regional_client(client):
    from trailcam_smtp_bridge.cloud_api import configure_regional_client

    factory, resolver = simulated_regional_channel(client)
    configure_regional_client(client, transport_factory=factory, resolver=resolver)


async def open_session(client, *args, **kwargs):
    if kwargs.get('regional_transport_factory') is None:
        kwargs['regional_transport_factory'] = simulated_regional_channel(client)[0]
    if kwargs.get('regional_resolver') is None:
        kwargs['regional_resolver'] = resolve_public_addresses_async
    return await _open_session(client, *args, **kwargs)


def login_data(assignment=REGIONAL_ORIGIN, *, token='synthetic-token'):
    return {
        'Token': token,
        'uuid': 'synthetic-session',
        'svcloc': {'api_dn': assignment},
    }


def handler_for(calls, assignment=REGIONAL_ORIGIN, *, device_response=None):
    def handler(request):
        calls.append(request)
        if request.url.path == UBOX_PROVIDER.login_path:
            return httpx.Response(200, json={'code': 0, 'data': login_data(assignment)})
        if request.url.path == UBOX_PROVIDER.devices_path:
            if device_response is not None:
                return device_response(request)
            return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})
        raise AssertionError('unexpected request path')
    return handler


class SimulatedTlsStream:
    def __init__(self):
        self.request = bytearray()
        self.response = bytearray()
        self.tls_identity = None
        self.closed = False

    async def write(self, buffer, timeout=None):
        self.request.extend(buffer)
        if self.response or b'\r\n\r\n' not in self.request:
            return
        head, body = bytes(self.request).split(b'\r\n\r\n', 1)
        length = 0
        for line in head.split(b'\r\n'):
            if line.lower().startswith(b'content-length:'):
                length = int(line.split(b':', 1)[1].strip())
        if len(body) < length:
            return
        payload = b'{"code":0,"data":{"infos":[]}}'
        self.response.extend(
            b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n'
            + f'Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n'.encode()
            + payload
        )

    async def read(self, max_bytes, timeout=None):
        if not self.response:
            return b''
        chunk = bytes(self.response[:max_bytes])
        del self.response[:max_bytes]
        return chunk

    async def aclose(self):
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.tls_identity = (
            server_hostname,
            ssl_context.verify_mode,
            ssl_context.check_hostname,
        )
        return self

    def get_extra_info(self, info):
        return None


class RecordingNetworkBackend:
    def __init__(self):
        self.connections = []
        self.streams = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.connections.append((host, port))
        stream = SimulatedTlsStream()
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError('unexpected Unix socket')

    async def sleep(self, seconds):
        await asyncio.sleep(seconds)


class RegionalPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_production_registry_covers_portal_subdomains_only_and_unknown_host_fails(self):
        self.assertEqual(
            {(rule.provider, rule.domain_family, rule.label_count) for rule in REGIONAL_API_RULES},
            {(provider, family, 3)
             for provider in ('ubox', 'ucon') for family in ('ubianet.com', 'ubiam.com')},
        )
        calls = []
        warning = io.StringIO()
        with patch('trailcam_smtp_bridge.cloud_transport.socket.getaddrinfo',
                   side_effect=AssertionError('unexpected DNS')), \
                contextlib.redirect_stderr(warning):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler_for(calls))) as client:
                with self.assertRaises(ApiError) as caught:
                    await open_session(client, 'fixture@example.invalid', 'synthetic', provider='ubox')
        self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                         ('login', 'disallowed_host'))
        self.assertEqual([request.url.path for request in calls], [UBOX_PROVIDER.login_path])
        self.assertEqual(warning.getvalue(), '')

    async def test_exact_and_synthetic_regional_origins_have_distinct_warning_behavior(self):
        exact_origin = next(iter(UBOX_PROVIDER.allowed_origins - {UBOX_PROVIDER.login_origin}))
        for label, assignment in (('exact', exact_origin), ('regional', REGIONAL_ORIGIN)):
            with self.subTest(label=label), regional_rule(), simulated_dns() as resolver:
                calls = []
                warning = io.StringIO()
                with contextlib.redirect_stderr(warning):
                    async with httpx.AsyncClient(
                            transport=httpx.MockTransport(handler_for(calls, assignment)),
                            follow_redirects=True, trust_env=False) as client:
                        session, items = await open_session(
                            client, 'fixture@example.invalid', 'synthetic', provider='ubox')
                        self.assertEqual(items, [])
                        self.assertEqual(await list_devices(client, session, provider='ubox'), [])
                self.assertEqual(session.api_origin, assignment)
                self.assertEqual(session.origin_decision.provider, 'ubox')
                self.assertEqual(session.origin_decision.origin, assignment)
                self.assertEqual(session.origin_decision.is_regional, label == 'regional')
                with self.assertRaises(FrozenInstanceError):
                    session.origin_decision.origin = UBOX_PROVIDER.login_origin
                self.assertEqual(len(calls), 3)
                device_requests = calls[1:]
                if label == 'exact':
                    self.assertEqual(resolver.call_count, 0)
                    self.assertEqual(warning.getvalue(), '')
                    self.assertEqual([str(request.url) for request in device_requests],
                                     [assignment + UBOX_PROVIDER.devices_path] * 2)
                else:
                    self.assertEqual(resolver.call_count, 2)
                    self.assertEqual(warning.getvalue().splitlines(),
                                     [UNVERIFIED_REGIONAL_API_WARNING] * 2)
                    for request in device_requests:
                        self.assertEqual(str(request.url),
                                         f'https://{SYNTHETIC_PUBLIC_IPV4}{UBOX_PROVIDER.devices_path}')
                        self.assertEqual(request.headers['Host'], REGIONAL_HOST)
                        self.assertEqual(request.extensions['sni_hostname'], REGIONAL_HOST)
                        self.assertEqual(request.headers['X-Ubia-Auth-UserToken'], 'synthetic-token')

    async def test_regional_rejects_invalid_labels_foreign_and_non_api_targets(self):
        assignments = (
            'extra.api-test.example.invalid',
            'api-test.other.invalid',
            'api-test.example.invalid.evil',
            'api-test.example.invalid.',
            'pay-test.example.invalid',
            'log-test.example.invalid',
            'dir-test.example.invalid',
            'evt-test.example.invalid',
            'other.example.invalid',
            'api-.example.invalid',
            '-api.example.invalid',
            'api_test.example.invalid',
            'https://api-test.example.invalid:443',
            'https://api-test.example.invalid/',
            'http://api-test.example.invalid',
            None,
        )
        for assignment in assignments:
            with self.subTest(assignment=assignment), regional_rule(), simulated_dns() as resolver:
                calls = []
                warning = io.StringIO()
                with contextlib.redirect_stderr(warning):
                    async with httpx.AsyncClient(
                            transport=httpx.MockTransport(handler_for(calls, assignment))) as client:
                        with self.assertRaises(ApiError) as caught:
                            await open_session(client, 'fixture@example.invalid', 'synthetic', provider='ubox')
                self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                                 ('login', 'disallowed_host'))
                self.assertEqual([request.url.path for request in calls], [UBOX_PROVIDER.login_path])
                self.assertEqual(resolver.call_count, 0)
                self.assertEqual(warning.getvalue(), '')

    async def test_direct_helpers_and_free_sessions_cannot_acquire_regional_permission(self):
        with regional_rule(), simulated_dns() as resolver:
            with self.assertRaises(DisallowedApiHostError):
                resolve_api_origin(UBOX_PROVIDER, {'svcloc': {'api_dn': REGIONAL_ORIGIN}})
            sessions = (
                ProviderSession('ubox', {}, REGIONAL_ORIGIN),
                ProviderSession('ubox', {}, REGIONAL_ORIGIN, True),
                ProviderSession('ubox', {}, UBOX_PROVIDER.login_origin),
            )
            for index, session in enumerate(sessions):
                with self.subTest(index=index):
                    calls = []
                    override = REGIONAL_ORIGIN if index == 2 else None
                    async with httpx.AsyncClient(transport=httpx.MockTransport(handler_for(calls))) as client:
                        with self.assertRaises(ApiError) as caught:
                            await list_devices(client, session, provider='ubox', origin=override)
                    self.assertEqual(caught.exception.diagnostic_kind, 'disallowed_host')
                    self.assertEqual(calls, [])
            calls = []
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler_for(calls))) as client:
                with self.assertRaises(ApiError):
                    await list_devices(client, {}, provider='ubox', origin=REGIONAL_ORIGIN)
            self.assertEqual(calls, [])
            self.assertEqual(resolver.call_count, 0)

    async def test_valid_session_fields_are_required_before_regional_decision(self):
        calls = []

        def handler(request):
            calls.append(request)
            data = login_data()
            data['Token'] = 'invalid token with spaces'
            return httpx.Response(200, json={'code': 0, 'data': data})

        with regional_rule(), patch('trailcam_smtp_bridge.cloud_transport.socket.getaddrinfo',
                                    side_effect=AssertionError('unexpected DNS')):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                with self.assertRaises(ApiError) as caught:
                    await open_session(client, 'fixture@example.invalid', 'synthetic', provider='ubox')
        self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                         ('login', 'invalid_schema'))
        self.assertEqual(len(calls), 1)

    async def test_relogin_rebinds_without_changing_exact_allowlist_or_other_session(self):
        allowed_before = UBOX_PROVIDER.allowed_origins
        calls = []
        login_count = 0

        def handler(request):
            nonlocal login_count
            calls.append(request)
            if request.url.path == UBOX_PROVIDER.login_path:
                login_count += 1
                assignment = REGIONAL_ORIGIN if login_count == 1 else UBOX_PROVIDER.login_origin
                data = login_data(assignment, token=f'synthetic-token-{login_count}')
                return httpx.Response(200, json={'code': 0, 'data': data})
            return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

        warning = io.StringIO()
        with regional_rule(), simulated_dns(), contextlib.redirect_stderr(warning):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                first, _ = await open_session(client, 'fixture@example.invalid', 'synthetic', provider='ubox')
                second, _ = await open_session(client, 'fixture@example.invalid', 'synthetic', provider='ubox')
                await list_devices(client, first, provider='ubox')
        self.assertEqual(first.api_origin, REGIONAL_ORIGIN)
        self.assertEqual(second.api_origin, UBOX_PROVIDER.login_origin)
        self.assertTrue(first.origin_decision.is_regional)
        self.assertFalse(second.origin_decision.is_regional)
        self.assertEqual(UBOX_PROVIDER.allowed_origins, allowed_before)
        self.assertEqual(warning.getvalue().splitlines(), [UNVERIFIED_REGIONAL_API_WARNING] * 2)
        self.assertEqual([request.headers.get('X-Ubia-Auth-UserToken') for request in calls], [
            None, 'synthetic-token-1', None, 'synthetic-token-2', 'synthetic-token-1',
        ])
        self.assertEqual(str(calls[1].url), f'https://{SYNTHETIC_PUBLIC_IPV4}{UBOX_PROVIDER.devices_path}')
        self.assertEqual(str(calls[3].url), UBOX_PROVIDER.login_origin + UBOX_PROVIDER.devices_path)
        self.assertEqual(str(calls[4].url), f'https://{SYNTHETIC_PUBLIC_IPV4}{UBOX_PROVIDER.devices_path}')


class RegionalAddressTests(unittest.TestCase):
    def test_real_classification_rejects_documentation_and_nonpublic_targets(self):
        addresses = (
            '192.0.2.1', '198.51.100.1', '203.0.113.1', '10.0.0.1', '127.0.0.1',
            '169.254.1.1', '224.0.0.1', '0.0.0.0', '2001:db8::1', 'fc00::1',
            'fe80::1', '::1', 'ff02::1', '::', '::ffff:192.0.2.1', '::ffff:10.0.0.1',
        )
        for address in addresses:
            with self.subTest(address=address):
                with self.assertRaises(RegionalTargetError):
                    resolve_public_addresses(
                        REGIONAL_HOST, 443, resolver=lambda *_args, value=address: [dns_answer(value)])

    def test_resolution_rejects_empty_malformed_mixed_and_resolver_failure(self):
        with patch('trailcam_smtp_bridge.cloud_transport._is_public_address', return_value=True):
            for answers in (
                [],
                [None],
                [(socket.AF_UNIX, socket.SOCK_STREAM, 6, '', ('ignored',))],
                [dns_answer(SYNTHETIC_PUBLIC_IPV4), dns_answer(SYNTHETIC_PUBLIC_IPV6)],
            ):
                with self.subTest(answers=answers):
                    with self.assertRaises(RegionalTargetError):
                        resolve_public_addresses(REGIONAL_HOST, 443, resolver=lambda *_args: answers)
            resolved = resolve_public_addresses(
                REGIONAL_HOST, 443, resolver=lambda *_args: [dns_answer(SYNTHETIC_PUBLIC_IPV4)])
            self.assertEqual(tuple(str(ip) for ip in resolved), (SYNTHETIC_PUBLIC_IPV4,))
        with patch('trailcam_smtp_bridge.cloud_transport._is_public_address',
                   side_effect=lambda ip: str(ip) == SYNTHETIC_PUBLIC_IPV4):
            with self.assertRaises(RegionalTargetError):
                resolve_public_addresses(
                    REGIONAL_HOST, 443,
                    resolver=lambda *_args: [dns_answer(SYNTHETIC_PUBLIC_IPV4), dns_answer('10.0.0.1')])

        def fail(*_args):
            raise socket.gaierror('synthetic DNS failure')

        with self.assertRaises(RegionalResolutionError):
            resolve_public_addresses(REGIONAL_HOST, 443, resolver=fail)

    def test_mapped_ipv4_is_classified_before_acceptance(self):
        seen = []
        with patch('trailcam_smtp_bridge.cloud_transport._is_public_address',
                   side_effect=lambda ip: seen.append(str(ip)) or False):
            with self.assertRaises(RegionalTargetError):
                resolve_public_addresses(
                    REGIONAL_HOST, 443,
                    resolver=lambda *_args: [dns_answer('::ffff:192.0.2.10')])
        self.assertEqual(seen, [SYNTHETIC_PUBLIC_IPV4])


class RegionalTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_async_resolver_uses_worker_thread_and_timeout(self):
        expected = (ipaddress.ip_address(SYNTHETIC_PUBLIC_IPV4),)
        with patch('trailcam_smtp_bridge.cloud_transport.asyncio.to_thread',
                   new_callable=AsyncMock, return_value=expected) as worker:
            self.assertEqual(await resolve_public_addresses_async(REGIONAL_HOST), expected)
        worker.assert_awaited_once()

        async def slow(*_args, **_kwargs):
            await asyncio.sleep(1)
            return expected

        with patch('trailcam_smtp_bridge.cloud_transport.asyncio.to_thread', side_effect=slow):
            with self.assertRaises(RegionalResolutionError) as caught:
                await resolve_public_addresses_async(REGIONAL_HOST, timeout=0.001)
        self.assertEqual(caught.exception.diagnostic_kind, 'timeout')

    async def test_transport_factory_receives_numeric_target_logical_host_sni_and_no_cookies(self):
        login_calls = []
        device_calls = []
        factory_calls = []
        warning = io.StringIO()

        def login_handler(request):
            login_calls.append(request)
            return httpx.Response(200, json={'code': 0, 'data': login_data()})

        def device_handler(request):
            device_calls.append(request)
            return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

        def factory():
            factory_calls.append(True)
            return httpx.MockTransport(device_handler)

        with regional_rule(), simulated_dns() as resolver, contextlib.redirect_stderr(warning):
            async with httpx.AsyncClient(transport=httpx.MockTransport(login_handler)) as client:
                client.cookies.set('synthetic-cookie', 'must-not-cross-origins')
                session, _ = await open_session(
                    client, 'fixture@example.invalid', 'synthetic', provider='ubox',
                    regional_transport_factory=factory)
        self.assertEqual(len(login_calls), 1)
        self.assertEqual(len(device_calls), 1)
        self.assertEqual(factory_calls, [True])
        self.assertEqual(resolver.call_count, 1)
        request = device_calls[0]
        self.assertEqual(str(request.url), f'https://{SYNTHETIC_PUBLIC_IPV4}{UBOX_PROVIDER.devices_path}')
        self.assertEqual(request.headers['Host'], REGIONAL_HOST)
        self.assertEqual(request.extensions['sni_hostname'], REGIONAL_HOST)
        self.assertNotIn('Cookie', request.headers)
        self.assertEqual(request.headers['X-Ubia-Auth-UserToken'], 'synthetic-token')
        self.assertEqual(warning.getvalue(), UNVERIFIED_REGIONAL_API_WARNING + '\n')
        self.assertTrue(session.origin_decision.is_regional)

    async def test_ipv6_numeric_target_preserves_logical_tls_identity(self):
        calls = []
        warning = io.StringIO()
        with regional_rule(), simulated_dns((SYNTHETIC_PUBLIC_IPV6,)), \
                contextlib.redirect_stderr(warning):
            async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler_for(calls))) as client:
                await open_session(client, 'fixture@example.invalid', 'synthetic', provider='ubox')
        request = calls[1]
        self.assertEqual(
            str(request.url),
            f'https://[{SYNTHETIC_PUBLIC_IPV6}]{UBOX_PROVIDER.devices_path}',
        )
        self.assertEqual(request.headers['Host'], REGIONAL_HOST)
        self.assertEqual(request.extensions['sni_hostname'], REGIONAL_HOST)
        self.assertEqual(warning.getvalue(), UNVERIFIED_REGIONAL_API_WARNING + '\n')

    async def test_httpcore_boundary_binds_numeric_tcp_and_logical_tls_identity(self):
        backend = RecordingNetworkBackend()
        login_calls = []
        warning = io.StringIO()

        def login_handler(request):
            login_calls.append(request)
            return httpx.Response(200, json={'code': 0, 'data': login_data()})

        def factory():
            transport = httpx.AsyncHTTPTransport(verify=True, trust_env=False, retries=0)
            transport._pool = httpcore.AsyncConnectionPool(
                ssl_context=ssl.create_default_context(),
                network_backend=backend,
                max_keepalive_connections=0,
                retries=0,
            )
            return transport

        with regional_rule(), simulated_dns() as resolver, contextlib.redirect_stderr(warning):
            async with httpx.AsyncClient(transport=httpx.MockTransport(login_handler)) as client:
                await open_session(
                    client, 'fixture@example.invalid', 'synthetic', provider='ubox',
                    regional_transport_factory=factory)
        self.assertEqual(len(login_calls), 1)
        self.assertEqual(resolver.call_count, 1)
        self.assertEqual(backend.connections, [(SYNTHETIC_PUBLIC_IPV4, 443)])
        self.assertEqual(len(backend.streams), 1)
        stream = backend.streams[0]
        self.assertEqual(stream.tls_identity, (REGIONAL_HOST, ssl.CERT_REQUIRED, True))
        request = bytes(stream.request).lower()
        self.assertIn(f'host: {REGIONAL_HOST}\r\n'.encode(), request)
        self.assertIn(b'x-ubia-auth-usertoken: synthetic-token\r\n', request)
        self.assertNotIn(b'cookie:', request)
        self.assertTrue(stream.closed)
        self.assertEqual(warning.getvalue(), UNVERIFIED_REGIONAL_API_WARNING + '\n')

    async def test_default_transport_disables_environment_and_retries(self):
        with patch('trailcam_smtp_bridge.cloud_transport.httpx.AsyncHTTPTransport') as factory:
            default_regional_transport_factory()
        factory.assert_called_once_with(verify=True, trust_env=False, retries=0)

    async def test_each_reconnect_resolves_and_uses_new_transport(self):
        login_calls = []
        device_calls = []
        factory_calls = []

        def login_handler(request):
            login_calls.append(request)
            return httpx.Response(200, json={'code': 0, 'data': login_data()})

        def factory():
            factory_calls.append(True)

            def device_handler(request):
                device_calls.append(request)
                return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})
            return httpx.MockTransport(device_handler)

        answers = [[dns_answer(SYNTHETIC_PUBLIC_IPV4)], [dns_answer('192.0.2.11')]]
        warning = io.StringIO()
        with regional_rule(), patch('trailcam_smtp_bridge.cloud_transport.socket.getaddrinfo',
                                    side_effect=answers) as resolver, \
                patch('trailcam_smtp_bridge.cloud_transport._is_public_address', return_value=True), \
                contextlib.redirect_stderr(warning):
            async with httpx.AsyncClient(transport=httpx.MockTransport(login_handler)) as client:
                session, _ = await open_session(
                    client, 'fixture@example.invalid', 'synthetic', provider='ubox',
                    regional_transport_factory=factory)
                await list_devices(client, session, provider='ubox')
        self.assertEqual(resolver.call_count, 2)
        self.assertEqual(factory_calls, [True, True])
        self.assertEqual([str(request.url) for request in device_calls], [
            f'https://{SYNTHETIC_PUBLIC_IPV4}{UBOX_PROVIDER.devices_path}',
            f'https://192.0.2.11{UBOX_PROVIDER.devices_path}',
        ])
        self.assertEqual(warning.getvalue().splitlines(), [UNVERIFIED_REGIONAL_API_WARNING] * 2)

    async def test_redirects_have_no_follow_up_or_fallback(self):
        for status in (301, 302, 303, 307, 308):
            with self.subTest(status=status), regional_rule(), simulated_dns() as resolver:
                login_calls = []
                device_calls = []
                warning = io.StringIO()
                location = OTHER_REGIONAL_ORIGIN + '/private?token=synthetic-secret'

                def login_handler(request):
                    login_calls.append(request)
                    return httpx.Response(200, json={'code': 0, 'data': login_data()})

                def factory():
                    def device_handler(request):
                        device_calls.append(request)
                        return httpx.Response(status, headers={'Location': location},
                                              content=b'private-response')
                    return httpx.MockTransport(device_handler)

                with contextlib.redirect_stderr(warning):
                    async with httpx.AsyncClient(transport=httpx.MockTransport(login_handler),
                                                 follow_redirects=True) as client:
                        with self.assertRaises(ApiError) as caught:
                            await open_session(
                                client, 'fixture@example.invalid', 'synthetic', provider='ubox',
                                regional_transport_factory=factory)
                self.assertEqual(caught.exception.http_status, status)
                self.assertEqual(len(login_calls), 1)
                self.assertEqual(len(device_calls), 1)
                self.assertEqual(resolver.call_count, 1)
                self.assertEqual(warning.getvalue(), UNVERIFIED_REGIONAL_API_WARNING + '\n')
                self.assertNotIn(location, str(caught.exception))
                self.assertNotIn('private-response', str(caught.exception))

    async def test_tls_and_dns_failures_have_no_fallback_or_authenticated_retry(self):
        for failure in ('tls', 'dns'):
            with self.subTest(failure=failure), regional_rule():
                calls = []
                warning = io.StringIO()

                def handler(request):
                    calls.append(request)
                    return httpx.Response(200, json={'code': 0, 'data': login_data()})

                if failure == 'tls':
                    def factory():
                        def fail(_request):
                            raise httpx.ConnectError('synthetic TLS secret')
                        return httpx.MockTransport(fail)
                    dns_context = simulated_dns()
                else:
                    factory = None
                    dns_context = patch('trailcam_smtp_bridge.cloud_transport.socket.getaddrinfo',
                                        side_effect=socket.gaierror('synthetic DNS secret'))
                with dns_context, contextlib.redirect_stderr(warning):
                    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                        with self.assertRaises(ApiError) as caught:
                            await open_session(
                                client, 'fixture@example.invalid', 'synthetic', provider='ubox',
                                regional_transport_factory=factory)
                self.assertEqual(caught.exception.diagnostic_kind, 'connect_error')
                self.assertEqual([request.url.path for request in calls], [UBOX_PROVIDER.login_path])
                self.assertNotIn('secret', str(caught.exception))
                if failure == 'tls':
                    self.assertEqual(warning.getvalue(), UNVERIFIED_REGIONAL_API_WARNING + '\n')
                else:
                    self.assertEqual(warning.getvalue(), '')

    async def test_nonpublic_first_use_and_refresh_are_disallowed_without_warning(self):
        for refresh in (False, True):
            with self.subTest(refresh=refresh), regional_rule():
                calls = []
                first_warning = io.StringIO()
                second_warning = io.StringIO()
                with simulated_dns(public=True), contextlib.redirect_stderr(first_warning):
                    async with httpx.AsyncClient(
                            transport=httpx.MockTransport(handler_for(calls))) as client:
                        if refresh:
                            session, _ = await open_session(
                                client, 'fixture@example.invalid', 'synthetic', provider='ubox')
                        else:
                            session = None
                if not refresh:
                    calls.clear()
                with simulated_dns(public=False), contextlib.redirect_stderr(second_warning):
                    async with httpx.AsyncClient(
                            transport=httpx.MockTransport(handler_for(calls))) as client:
                        with self.assertRaises(ApiError) as caught:
                            if refresh:
                                await list_devices(client, session, provider='ubox')
                            else:
                                await open_session(client, 'fixture@example.invalid', 'synthetic',
                                                   provider='ubox')
                expected_stage = 'device discovery' if refresh else 'login'
                self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                                 (expected_stage, 'disallowed_host'))
                self.assertEqual(second_warning.getvalue(), '')
                if refresh:
                    self.assertEqual(len(calls), 2)
                else:
                    self.assertEqual([request.url.path for request in calls], [UBOX_PROVIDER.login_path])

    async def test_warning_precedes_every_send_and_contains_no_target_or_session_data(self):
        events = []

        class EventStream(io.StringIO):
            def write(self, text):
                events.append(('warning', text))
                return super().write(text)

        calls = []

        def handler(request):
            events.append(('send', request))
            calls.append(request)
            if request.url.path == UBOX_PROVIDER.login_path:
                return httpx.Response(200, json={'code': 0, 'data': login_data()})
            return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

        warning = EventStream()
        with regional_rule(), simulated_dns(), contextlib.redirect_stderr(warning):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                session, _ = await open_session(client, 'fixture@example.invalid', 'synthetic', provider='ubox')
                await list_devices(client, session, provider='ubox')
        self.assertEqual([event for event, _ in events], [
            'send', 'warning', 'send', 'warning', 'send',
        ])
        self.assertEqual(warning.getvalue().splitlines(), [UNVERIFIED_REGIONAL_API_WARNING] * 2)
        for marker in (REGIONAL_HOST, SYNTHETIC_PUBLIC_IPV4, 'synthetic-token', 'synthetic-session'):
            self.assertNotIn(marker, warning.getvalue())


class RegionalChannelSelectionTests(unittest.IsolatedAsyncioTestCase):
    def channel_doubles(self, calls):
        async def default_resolver(*args):
            calls['default_resolver'].append(args)
            raise AssertionError(f'unexpected default resolver call {len(calls["default_resolver"])}')

        def default_factory():
            calls['default_factory'].append(())
            raise AssertionError(f'unexpected default transport factory call {len(calls["default_factory"])}')

        async def test_resolver(*args):
            calls['test_resolver'].append(args)
            return (ipaddress.ip_address(SYNTHETIC_PUBLIC_IPV4),)

        def test_factory():
            calls['test_factory'].append(())
            return httpx.MockTransport(handler_for(calls['requests']))

        return {
            'default_resolver': default_resolver,
            'default_factory': default_factory,
            'test_resolver': test_resolver,
            'test_factory': test_factory,
        }

    def channel_calls(self):
        return {
            name: []
            for name in ('default_resolver', 'default_factory', 'test_resolver', 'test_factory', 'requests')
        }

    def channel_patches(self, calls, doubles, warning):
        return (
            regional_rule(),
            patch('trailcam_smtp_bridge.cloud_transport._is_public_address', return_value=True),
            patch('trailcam_smtp_bridge.cloud_transport.resolve_public_addresses_async',
                  doubles['default_resolver']),
            patch('trailcam_smtp_bridge.cloud_transport.default_regional_transport_factory',
                  doubles['default_factory']),
            patch('trailcam_smtp_bridge.cloud_transport.socket.getaddrinfo',
                  side_effect=AssertionError('unexpected real DNS')),
            contextlib.redirect_stderr(warning),
        )

    async def assert_partial_pair_rejected(self, component):
        calls = self.channel_calls()
        doubles = self.channel_doubles(calls)
        warning = io.StringIO()
        kwargs = {
            'regional_transport_factory' if component == 'factory' else 'regional_resolver':
                doubles[f'test_{component}'],
        }
        patches = self.channel_patches(calls, doubles, warning)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler_for(calls['requests'])), trust_env=False) as client:
                configure_regional_client(client, allow_default=True)
                stored = (
                    getattr(client, '_trailcam_regional_transport_factory'),
                    getattr(client, '_trailcam_regional_resolver'),
                )
                with self.assertRaises(ApiError) as caught:
                    await _open_session(
                        client, 'fixture@example.invalid', 'synthetic', provider='ubox', **kwargs,
                    )
                self.assertEqual(stored, (
                    getattr(client, '_trailcam_regional_transport_factory'),
                    getattr(client, '_trailcam_regional_resolver'),
                ))
        self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                         ('login', 'disallowed_host'))
        for name in ('default_resolver', 'default_factory', 'test_resolver', 'test_factory'):
            self.assertEqual(calls[name], [], name)
        self.assertEqual([request.url.path for request in calls['requests']], [UBOX_PROVIDER.login_path])
        self.assertEqual(warning.getvalue(), '')

    async def test_only_explicit_factory_does_not_complete_client_pair(self):
        await self.assert_partial_pair_rejected('factory')

    async def test_only_explicit_resolver_does_not_complete_client_pair(self):
        await self.assert_partial_pair_rejected('resolver')

    async def assert_complete_pair_accepted(self, *, from_client):
        calls = self.channel_calls()
        doubles = self.channel_doubles(calls)
        warning = io.StringIO()
        patches = self.channel_patches(calls, doubles, warning)
        with patches[0], patches[1], patches[2], patches[3], patches[4], patches[5]:
            async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler_for(calls['requests'])), trust_env=False) as client:
                if from_client:
                    configure_regional_client(
                        client,
                        transport_factory=doubles['test_factory'],
                        resolver=doubles['test_resolver'],
                    )
                    kwargs = {}
                else:
                    configure_regional_client(client, allow_default=True)
                    kwargs = {
                        'regional_transport_factory': doubles['test_factory'],
                        'regional_resolver': doubles['test_resolver'],
                    }
                stored = (
                    getattr(client, '_trailcam_regional_transport_factory'),
                    getattr(client, '_trailcam_regional_resolver'),
                )
                session, devices = await _open_session(
                    client, 'fixture@example.invalid', 'synthetic', provider='ubox', **kwargs,
                )
                self.assertEqual(stored, (
                    getattr(client, '_trailcam_regional_transport_factory'),
                    getattr(client, '_trailcam_regional_resolver'),
                ))
        self.assertEqual(session.api_origin, REGIONAL_ORIGIN)
        self.assertEqual(devices, [])
        self.assertEqual(calls['default_resolver'], [])
        self.assertEqual(calls['default_factory'], [])
        self.assertEqual(len(calls['test_resolver']), 1)
        self.assertEqual(len(calls['test_factory']), 1)
        self.assertEqual([request.url.path for request in calls['requests']], [
            UBOX_PROVIDER.login_path,
            UBOX_PROVIDER.devices_path,
        ])
        self.assertEqual(warning.getvalue(), UNVERIFIED_REGIONAL_API_WARNING + '\n')

    async def test_complete_explicit_and_client_pairs_are_used_atomically(self):
        for from_client in (False, True):
            with self.subTest(from_client=from_client):
                await self.assert_complete_pair_accepted(from_client=from_client)


class RegionalReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    async def make_session(self, assignment, token, *, device_error=None, capture_warning=True):
        calls = []

        def login_handler(request):
            calls.append(('login-client', request))
            if request.url.path == UBOX_PROVIDER.login_path:
                data = login_data(assignment, token=token)
                data['uuid'] = f'{token}-uuid'
                return httpx.Response(
                    200, json={'code': 0, 'data': data},
                    headers={'Set-Cookie': 'login_state=one; Path=/'}, request=request,
                )
            return httpx.Response(200, json={'code': 0, 'data': {'infos': []}}, request=request)

        def factory():
            def device_handler(request):
                calls.append(('regional-client', request))
                if device_error is not None:
                    raise device_error
                return httpx.Response(
                    200,
                    json={'code': 0, 'data': {'infos': [{
                        'device_uid': f'{token}-device',
                        'device_name': 'Synthetic camera',
                    }]}},
                    headers={'Set-Cookie': 'regional_state=two; Path=/'},
                    request=request,
                )
            return httpx.MockTransport(device_handler)

        client = httpx.AsyncClient(transport=httpx.MockTransport(login_handler), trust_env=False)
        self.addAsyncCleanup(client.aclose)
        if capture_warning:
            with contextlib.redirect_stderr(io.StringIO()):
                session, devices = await open_session(
                    client, 'fixture@example.invalid', 'synthetic', provider='ubox',
                    regional_transport_factory=factory,
                )
        else:
            session, devices = await open_session(
                client, 'fixture@example.invalid', 'synthetic', provider='ubox',
                regional_transport_factory=factory,
            )
        return client, session, calls, devices

    async def test_session_binding_rejects_header_mutation_and_decision_transfer(self):
        for scenario in ('swapped_headers', 'mutated_headers', 'transferred_decision'):
            with self.subTest(scenario=scenario), regional_rule(), simulated_dns() as resolver:
                client_a, session_a, calls_a, _ = await self.make_session(REGIONAL_ORIGIN, 'token-a')
                client_b, session_b, calls_b, _ = await self.make_session(OTHER_REGIONAL_ORIGIN, 'token-b')
                calls_a.clear()
                calls_b.clear()
                resolver.reset_mock()
                warning = io.StringIO()
                with contextlib.redirect_stderr(warning):
                    if scenario == 'swapped_headers':
                        candidate = replace(session_a, headers=session_b.headers)
                    elif scenario == 'mutated_headers':
                        try:
                            session_a.headers['X-Ubia-Auth-UserToken'] = 'mutated-secret'
                        except TypeError:
                            pass
                        candidate = replace(session_a, headers=dict(session_a.headers))
                    else:
                        candidate = replace(
                            session_a,
                            api_origin=session_b.api_origin,
                            origin_decision=session_b.origin_decision,
                        )
                    with self.assertRaises(ApiError) as caught:
                        await list_devices(client_a, candidate, provider='ubox')
                self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                                 ('device discovery', 'disallowed_host'))
                self.assertEqual(calls_a, [])
                self.assertEqual(calls_b, [])
                self.assertEqual(resolver.call_count, 0)
                self.assertEqual(warning.getvalue(), '')
                for secret in ('token-a', 'token-b', 'mutated-secret'):
                    self.assertNotIn(secret, str(caught.exception))
                self.assertIsNotNone(client_b)

    async def test_valid_sessions_remain_independent_and_repr_hides_secrets(self):
        with regional_rule(), simulated_dns():
            client_a, session_a, calls_a, _ = await self.make_session(REGIONAL_ORIGIN, 'token-a')
            client_b, session_b, calls_b, _ = await self.make_session(OTHER_REGIONAL_ORIGIN, 'token-b')
            for session in (session_a, session_b):
                self.assertNotIn('token-a', repr(session))
                self.assertNotIn('token-b', repr(session))
                self.assertNotIn('-uuid', repr(session))
            calls_a.clear()
            calls_b.clear()
            warning = io.StringIO()
            with contextlib.redirect_stderr(warning):
                self.assertEqual(len(await list_devices(client_a, session_a, provider='ubox')), 1)
                self.assertEqual(len(await list_devices(client_b, session_b, provider='ubox')), 1)
            regional_a = [request for channel, request in calls_a if channel == 'regional-client']
            regional_b = [request for channel, request in calls_b if channel == 'regional-client']
            self.assertEqual(len(regional_a), 1)
            self.assertEqual(len(regional_b), 1)
            self.assertEqual(regional_a[0].headers['X-Ubia-Auth-UserToken'], 'token-a')
            self.assertEqual(regional_b[0].headers['X-Ubia-Auth-UserToken'], 'token-b')
            self.assertEqual(regional_a[0].headers['Host'], REGIONAL_HOST)
            self.assertEqual(regional_b[0].headers['Host'], 'api-two.example.invalid')
            self.assertEqual(warning.getvalue().splitlines(), [UNVERIFIED_REGIONAL_API_WARNING] * 2)
            self.assertEqual(client_a.cookies.get('login_state'), 'one')
            self.assertEqual(client_b.cookies.get('login_state'), 'one')
            self.assertIsNone(client_a.cookies.get('regional_state'))
            self.assertIsNone(client_b.cookies.get('regional_state'))

    async def test_post_json_rejects_foreign_regional_path_before_dns(self):
        with regional_rule(), simulated_dns() as resolver:
            client, session, calls, _ = await self.make_session(REGIONAL_ORIGIN, 'token-a')
            calls.clear()
            resolver.reset_mock()
            warning = io.StringIO()
            with contextlib.redirect_stderr(warning):
                with self.assertRaises(ApiError) as caught:
                    await post_json(
                        client, '/api/not-the-device-list', session.headers, {}, 'device discovery',
                        origin=session.api_origin,
                        decision=session.origin_decision,
                        regional_transport_factory=session.regional_transport_factory,
                    )
            self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                             ('device discovery', 'disallowed_host'))
            self.assertEqual(calls, [])
            self.assertEqual(resolver.call_count, 0)
            self.assertEqual(warning.getvalue(), '')

    async def test_post_json_rejects_raw_regional_origin_before_post(self):
        with regional_rule(), simulated_dns() as resolver:
            client, session, calls, _ = await self.make_session(REGIONAL_ORIGIN, 'token-a')
            calls.clear()
            resolver.reset_mock()
            warning = io.StringIO()
            with contextlib.redirect_stderr(warning):
                with self.assertRaises(ApiError) as caught:
                    await post_json(
                        client, UBOX_PROVIDER.devices_path,
                        {'X-Ubia-Auth-UserToken': 'raw-secret'}, {}, 'device discovery',
                        origin=REGIONAL_ORIGIN,
                    )
            self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                             ('device discovery', 'disallowed_host'))
            self.assertEqual(calls, [])
            self.assertEqual(resolver.call_count, 0)
            self.assertEqual(warning.getvalue(), '')
            self.assertNotIn('raw-secret', str(caught.exception))
            self.assertTrue(session.origin_decision.is_regional)

    async def test_removed_rule_rejects_existing_session_before_dns(self):
        with regional_rule(), simulated_dns() as resolver:
            client, session, calls, _ = await self.make_session(REGIONAL_ORIGIN, 'token-a')
            calls.clear()
            resolver.reset_mock()
            warning = io.StringIO()
            with patch('trailcam_smtp_bridge.cloud_providers.REGIONAL_API_RULES', frozenset()), \
                    contextlib.redirect_stderr(warning):
                with self.assertRaises(ApiError) as caught:
                    await list_devices(client, session, provider='ubox')
            self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                             ('device discovery', 'disallowed_host'))
            self.assertEqual(calls, [])
            self.assertEqual(resolver.call_count, 0)
            self.assertEqual(warning.getvalue(), '')

    async def test_incomplete_simulation_cannot_share_login_client_or_cookies(self):
        class SharedTransport(httpx.AsyncBaseTransport):
            def __init__(self):
                self.requests = []

            async def handle_async_request(self, request):
                self.requests.append(request)
                if request.url.path == UBOX_PROVIDER.login_path:
                    return httpx.Response(
                        200, json={'code': 0, 'data': login_data()},
                        headers={'Set-Cookie': 'login_state=one; Path=/'}, request=request,
                    )
                return httpx.Response(
                    200, json={'code': 0, 'data': {'infos': []}},
                    headers={'Set-Cookie': 'regional_state=two; Path=/'}, request=request,
                )

        transport = SharedTransport()
        with regional_rule(), simulated_dns():
            async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
                with self.assertRaises(ApiError) as caught:
                    await _open_session(client, 'fixture@example.invalid', 'synthetic', provider='ubox')
                self.assertEqual(client.cookies.get('login_state'), 'one')
                self.assertIsNone(client.cookies.get('regional_state'))
        self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                         ('login', 'disallowed_host'))
        self.assertEqual([request.url.path for request in transport.requests], [UBOX_PROVIDER.login_path])

    async def test_mapped_and_native_ipv4_answers_are_mixed_in_both_orders(self):
        mapped = '::ffff:192.0.2.11'
        for addresses in ((SYNTHETIC_PUBLIC_IPV4, mapped), (mapped, SYNTHETIC_PUBLIC_IPV4)):
            with self.subTest(addresses=addresses), patch(
                    'trailcam_smtp_bridge.cloud_transport._is_public_address', return_value=True):
                answers = [dns_answer(address) for address in addresses]
                with self.assertRaises(RegionalTargetError):
                    resolve_public_addresses(REGIONAL_HOST, 443, resolver=lambda *_args: answers)

    async def test_concurrent_device_diagnostics_are_task_local_and_reset(self):
        from trailcam_smtp_bridge import devices as devices_mod
        import tomllib

        a_started = asyncio.Event()
        b_started = asyncio.Event()
        a_done = asyncio.Event()
        out_a, out_b = io.StringIO(), io.StringIO()
        err_a, err_b = io.StringIO(), io.StringIO()
        background = io.StringIO()
        original_stderr = sys.stderr

        async def discover_a(account, password):
            a_started.set()
            await b_started.wait()
            *_, devices = await self.make_session(
                REGIONAL_ORIGIN, 'token-a', capture_warning=False,
            )
            return devices

        async def discover_b(account, password):
            b_started.set()
            await a_done.wait()
            *_, devices = await self.make_session(
                OTHER_REGIONAL_ORIGIN, 'token-b', capture_warning=False,
            )
            return devices

        args = devices_mod.build_parser().parse_args(['--provider', 'ubox', '--toml', '--tz', 'UTC'])

        async def run_a():
            try:
                return await devices_mod.run(
                    args, out=out_a, err=err_a, discover=discover_a, interactive=False,
                    now=1797960000,
                )
            finally:
                a_done.set()

        async def run_b():
            return await devices_mod.run(
                args, out=out_b, err=err_b, discover=discover_b, interactive=False,
                now=1797960000,
            )

        with regional_rule(), simulated_dns(), patch(
                'trailcam_smtp_bridge.devices.load_provider_credentials',
                return_value=('fixture@example.invalid', 'synthetic')), \
                contextlib.redirect_stderr(background):
            task_a = asyncio.create_task(run_a())
            await a_started.wait()
            task_b = asyncio.create_task(run_b())
            await b_started.wait()
            results = await asyncio.gather(task_a, task_b)
            self.assertIs(sys.stderr, background)
        self.assertIs(sys.stderr, original_stderr)
        self.assertEqual(results, [0, 0])
        self.assertEqual(err_a.getvalue().splitlines().count(UNVERIFIED_REGIONAL_API_WARNING), 1)
        self.assertEqual(err_b.getvalue().splitlines().count(UNVERIFIED_REGIONAL_API_WARNING), 1)
        self.assertNotIn(UNVERIFIED_REGIONAL_API_WARNING, background.getvalue())
        self.assertEqual(tomllib.loads(out_a.getvalue())['cameras'][0]['uid'], 'token-a-device')
        self.assertEqual(tomllib.loads(out_b.getvalue())['cameras'][0]['uid'], 'token-b-device')

    async def test_device_diagnostic_context_resets_after_error(self):
        from trailcam_smtp_bridge import devices as devices_mod

        out, err, background = io.StringIO(), io.StringIO(), io.StringIO()
        original_stderr = sys.stderr
        args = devices_mod.build_parser().parse_args(['--provider', 'ubox', '--toml', '--tz', 'UTC'])

        async def discover(account, password):
            *_, devices = await self.make_session(
                REGIONAL_ORIGIN, 'token-a', capture_warning=False,
                device_error=httpx.ConnectError('synthetic transport secret'),
            )
            return devices

        with regional_rule(), simulated_dns(), patch(
                'trailcam_smtp_bridge.devices.load_provider_credentials',
                return_value=('fixture@example.invalid', 'synthetic')), \
                contextlib.redirect_stderr(background):
            result = await devices_mod.run(
                args, out=out, err=err, discover=discover, interactive=False,
                now=1797960000,
            )
            self.assertIs(sys.stderr, background)
        self.assertIs(sys.stderr, original_stderr)
        self.assertEqual(result, 1)
        self.assertEqual(out.getvalue(), '')
        self.assertEqual(err.getvalue().splitlines().count(UNVERIFIED_REGIONAL_API_WARNING), 1)
        self.assertNotIn('synthetic transport secret', err.getvalue())
        self.assertNotIn(UNVERIFIED_REGIONAL_API_WARNING, background.getvalue())


class ProductionPortalRuleTests(unittest.IsolatedAsyncioTestCase):
    """Lean end-to-end checks against the production REGIONAL_API_RULES."""

    def handler_for_provider(self, calls, provider, assignment):
        spec = UBOX_PROVIDER if provider == 'ubox' else UCON_PROVIDER

        def handler(request):
            calls.append(request)
            if request.url.path == spec.login_path:
                return httpx.Response(200, json={'code': 0, 'data': login_data(assignment)})
            if request.url.path == spec.devices_path:
                return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})
            if request.url.path == ucon_protocol.EVENTS:
                return httpx.Response(200, json={'code': 0, 'data': {'items': []}})
            raise AssertionError('unexpected request path')
        return handler

    async def test_portal_assignment_works_for_both_providers(self):
        for provider in ('ubox', 'ucon'):
            spec = UBOX_PROVIDER if provider == 'ubox' else UCON_PROVIDER
            for host in ('portal-us.ubianet.com', 'portal-eu-acc.ubiam.com'):
                with self.subTest(provider=provider, host=host), simulated_dns():
                    calls = []
                    warning = io.StringIO()
                    assignment = f'https://{host}'
                    with contextlib.redirect_stderr(warning):
                        async with httpx.AsyncClient(
                                transport=httpx.MockTransport(
                                    self.handler_for_provider(calls, provider, assignment)),
                                follow_redirects=True, trust_env=False) as client:
                            session, devices = await open_session(
                                client, 'fixture@example.invalid', 'synthetic', provider=provider)
                            self.assertEqual(devices, [])
                            self.assertEqual(await list_devices(client, session, provider=provider), [])
                    self.assertEqual(session.api_origin, assignment)
                    self.assertTrue(session.origin_decision.is_regional)
                    self.assertEqual(session.origin_decision.rule.provider, provider)
                    self.assertEqual(session.origin_decision.rule.domain_family,
                                     host.split('.', 1)[1])
                    self.assertEqual([request.url.path for request in calls], [
                        spec.login_path, spec.devices_path, spec.devices_path,
                    ])
                    for request in calls[1:]:
                        self.assertEqual(request.url.host, SYNTHETIC_PUBLIC_IPV4)
                        self.assertEqual(request.headers['Host'], host)
                        self.assertEqual(request.extensions['sni_hostname'], host)
                        self.assertEqual(request.headers['X-Ubia-Auth-UserToken'], 'synthetic-token')
                    self.assertEqual(warning.getvalue().splitlines(),
                                     [UNVERIFIED_REGIONAL_API_WARNING] * 2)

    async def test_ucon_event_list_uses_the_regional_session_origin(self):
        for host in ('portal-us.ubianet.com', 'portal-eu-acc.ubiam.com'):
            with self.subTest(host=host), simulated_dns():
                calls = []
                warning = io.StringIO()
                assignment = f'https://{host}'
                with contextlib.redirect_stderr(warning):
                    async with httpx.AsyncClient(
                            transport=httpx.MockTransport(
                                self.handler_for_provider(calls, 'ucon', assignment)),
                            follow_redirects=True, trust_env=False) as client:
                        session, _ = await open_session(
                            client, 'fixture@example.invalid', 'synthetic', provider='ucon')
                        self.assertEqual(
                            await list_cloud_events(client, session, 'synthetic-a', 100, 200),
                            {'items': []})
                self.assertEqual([request.url.path for request in calls], [
                    UCON_PROVIDER.login_path, UCON_PROVIDER.devices_path, ucon_protocol.EVENTS,
                ])
                event_request = calls[-1]
                self.assertEqual(event_request.url.host, SYNTHETIC_PUBLIC_IPV4)
                self.assertEqual(event_request.headers['Host'], host)
                self.assertEqual(event_request.extensions['sni_hostname'], host)
                self.assertEqual(event_request.headers['X-Ubia-Auth-UserToken'], 'synthetic-token')
                self.assertEqual(json.loads(event_request.content),
                                 {'device_uids': ['synthetic-a'], 'begin': 100, 'end': 200})
                self.assertEqual(warning.getvalue().splitlines(),
                                 [UNVERIFIED_REGIONAL_API_WARNING] * 2)

    async def test_ubox_session_cannot_query_the_ucon_event_list(self):
        calls = []
        with simulated_dns() as resolver:
            async with httpx.AsyncClient(
                    transport=httpx.MockTransport(
                        self.handler_for_provider(calls, 'ubox', 'https://portal-us.ubianet.com'))
                    ) as client:
                with contextlib.redirect_stderr(io.StringIO()):
                    session, _ = await open_session(
                        client, 'fixture@example.invalid', 'synthetic', provider='ubox')
                calls.clear()
                resolver.reset_mock()
                with self.assertRaises(ApiError) as caught:
                    await list_cloud_events(client, session, 'synthetic-a', 100, 200)
        self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                         ('cloud event list', 'disallowed_host'))
        self.assertEqual(calls, [])
        self.assertEqual(resolver.call_count, 0)

    async def test_non_portal_hosts_stay_blocked_for_both_providers(self):
        hosts = (
            'log.ubianet.com',
            'pay.ubiam.com',
            'm1.ubianet.com',
            'evil.example.invalid',
            'portal-us.ubianet.com.evil.example.invalid',
        )
        for provider in ('ubox', 'ucon'):
            spec = UBOX_PROVIDER if provider == 'ubox' else UCON_PROVIDER
            for host in hosts:
                with self.subTest(provider=provider, host=host):
                    calls = []
                    warning = io.StringIO()
                    with patch('trailcam_smtp_bridge.cloud_transport.socket.getaddrinfo',
                               side_effect=AssertionError('unexpected DNS')), \
                            contextlib.redirect_stderr(warning):
                        async with httpx.AsyncClient(
                                transport=httpx.MockTransport(
                                    self.handler_for_provider(calls, provider, f'https://{host}'))
                                ) as client:
                            with self.assertRaises(ApiError) as caught:
                                await open_session(
                                    client, 'fixture@example.invalid', 'synthetic', provider=provider)
                    self.assertEqual((caught.exception.stage, caught.exception.diagnostic_kind),
                                     ('login', 'disallowed_host'))
                    self.assertEqual([request.url.path for request in calls], [spec.login_path])
                    self.assertEqual(warning.getvalue(), '')


if __name__ == '__main__':
    unittest.main()
