import json
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from trailcam_smtp_bridge.camera import ucon_protocol
from trailcam_smtp_bridge.cloud_api import (
    ApiError,
    ProviderSession,
    authenticate,
    discover_devices,
    list_cloud_events,
    list_devices,
    open_session,
)
from trailcam_smtp_bridge.cloud_providers import (
    DisallowedApiHostError,
    RegionalApiRule,
    UBOX_PROVIDER,
    UCON_PROVIDER,
    resolve_api_origin,
)
from trailcam_smtp_bridge.safe_diagnostics import cloud_fields


class CloudApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_login_refresh_and_event_query_reuse_session(self):
        calls = []
        devices = [{'device_uid': 'synthetic-a'}, {'device_uid': 'synthetic-b'}]

        def respond(request):
            calls.append(request.url.path)
            self.assertEqual(request.method, 'POST')
            self.assertEqual(request.headers['Content-Type'], 'application/json; charset=utf-8')
            body = json.loads(request.content)
            if request.url.path == '/api/v3/login':
                self.assertNotIn('X-Ubia-Auth-Usertoken', request.headers)
                self.assertEqual(body, {'account': 'test@example.invalid', 'password': 'encoded-fixture',
                                        'app': 'ucon', 'app_version': '2.0.10', 'device_type': 1,
                                        'lang': 'en', 'brand': 'Linux'})
                self.assertIn('uuid=local-fixture&lang=en', request.headers['X-Ubiaapi-Callcontext'])
                return httpx.Response(200, json={'code': 0, 'data': {'Token': 'fixture-token', 'uuid': 'server-fixture'}})
            self.assertEqual(request.headers['X-Ubia-Auth-Usertoken'], 'fixture-token')
            self.assertEqual(request.headers['X-Ubiaapi-Callcontext'],
                             'source=app&app=ucon&ver=2.0.10&uuid=server-fixture&lang=en')
            if request.url.path == '/api/v2/user/device_list':
                self.assertEqual(body, {})
                return httpx.Response(200, json={'code': 0, 'data': {'infos': devices}})
            self.assertEqual(request.url.path, '/api/user/qry/cloudvideo/list/v2')
            self.assertEqual(body, {'device_uids': ['synthetic-b'], 'begin': 100, 'end': 200})
            return httpx.Response(200, json={'code': 0, 'data': {'items': [], 'next': 7}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch('trailcam_smtp_bridge.camera.ucon_protocol.encode_password', return_value='encoded-fixture') as encode, \
                    patch('trailcam_smtp_bridge.cloud_api.uuid4', return_value='local-fixture'):
                headers, found = await discover_devices(client, 'test@example.invalid', 'fixture-password')
                self.assertEqual(found, devices)
                self.assertEqual(await list_devices(client, headers), devices)
                self.assertEqual(await list_cloud_events(client, headers, 'synthetic-b', 100, 200),
                                 {'items': [], 'next': 7})
            encode.assert_called_once_with('fixture-password')
        self.assertEqual(calls, ['/api/v3/login', '/api/v2/user/device_list',
                                 '/api/v2/user/device_list', '/api/user/qry/cloudvideo/list/v2'])

    async def test_login_rejection_stops_before_device_request(self):
        calls = []

        def respond(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={'code': 20005, 'data': {'private': 'fixture-secret'}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch('trailcam_smtp_bridge.camera.ucon_protocol.encode_password', return_value='encoded-fixture'):
                with self.assertRaises(ApiError) as caught:
                    await discover_devices(client, 'test@example.invalid', 'fixture-password')
        self.assertEqual(calls, ['/api/v3/login'])
        self.assertEqual(cloud_fields(caught.exception), 'stage=login category=api_code api_code=20005')
        self.assertNotIn('fixture-secret', str(caught.exception))

    async def test_missing_token_stops_before_device_request(self):
        calls = []

        def respond(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={'code': 0, 'data': {'other': 'fixture-secret'}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with patch('trailcam_smtp_bridge.camera.ucon_protocol.encode_password', return_value='encoded-fixture'):
                with self.assertRaises(ApiError) as caught:
                    await discover_devices(client, 'test@example.invalid', 'fixture-password')
        self.assertEqual(calls, ['/api/v3/login'])
        self.assertEqual(cloud_fields(caught.exception), 'stage=login category=invalid_schema')

    async def test_invalid_event_array_is_not_an_empty_success(self):
        for data in ({}, {'items': None}, {'items': {'private': 'fixture-secret'}}):
            with self.subTest(data=data):
                async with httpx.AsyncClient(transport=httpx.MockTransport(
                        lambda _: httpx.Response(200, json={'code': 0, 'data': data}))) as client:
                    with self.assertRaises(ApiError) as caught:
                        await list_cloud_events(client, {}, 'synthetic-a', 100, 200)
                self.assertEqual(cloud_fields(caught.exception), 'stage=cloud_event_list category=invalid_schema')
                self.assertNotIn('fixture-secret', str(caught.exception))

    async def test_uid_selection_never_falls_back_to_index(self):
        a, b = {'device_uid': 'synthetic-a'}, {'device_uid': 'synthetic-b'}
        with patch('trailcam_smtp_bridge.cloud_api.discover_devices', new_callable=AsyncMock) as discover:
            discover.return_value = ({'fixture': 'header'}, [b, a])
            self.assertEqual(await authenticate(None, 'account', 'password', 0, camera_uid='synthetic-a'),
                             ({'fixture': 'header'}, 'synthetic-a'))
            for devices in ([b], [a, a], None):
                discover.return_value = ({}, devices)
                with self.assertRaises(ApiError):
                    await authenticate(None, 'account', 'password', 0, camera_uid='synthetic-a')

    async def test_relay_credentials_from_selected_device_only(self):
        a = {'device_uid': 'synthetic-a', 'device_pwd': 'fixture-a', 'device_name': 'a'}
        b = {'device_uid': 'synthetic-b', 'device_pwd': 'fixture-b', 'device_name': 'b'}
        from trailcam_smtp_bridge.camera_selection import SelectionError, relay_credentials, select_device

        self.assertEqual(relay_credentials(select_device([b, a], uid='synthetic-a')),
                         ('synthetic-a', 'fixture-a', 'a'))
        with self.assertRaises(SelectionError):
            relay_credentials(select_device([b, {'device_uid': 'synthetic-a'}], uid='synthetic-a'))

    async def test_boolean_api_code_cannot_authorize_an_empty_success(self):
        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={'code': False, 'data': {'items': []}}))) as client:
            with self.assertRaises(ApiError) as error:
                await list_cloud_events(client, {}, 'fixture', 100, 200)
            self.assertEqual(error.exception.diagnostic_kind, 'invalid_schema')

    async def test_ubox_login_and_device_discovery_with_assigned_allowed_host(self):
        for api_dn in ('https://portal-uni-acc.ubiam.com', 'Portal-Uni-Acc.ubiam.com'):
            with self.subTest(api_dn=api_dn):
                calls = []
                devices = [{'device_uid': 'ubox-a'}, {'device_uid': 'ubox-b'}]

                def respond(request):
                    calls.append((str(request.url), dict(request.headers), json.loads(request.content)))
                    if request.url.path == '/api/pub/account/login/v3':
                        return httpx.Response(200, json={
                            'code': 0,
                            'data': {
                                'Token': 'ubox-token-1',
                                'Token_secret': 'ubox-secret-must-not-leak',
                                'uuid': 'ubox-server-uuid',
                                'login_node': 'us',
                                'svcloc': {'api_dn': api_dn},
                            },
                        })
                    return httpx.Response(200, json={'code': 0, 'data': {'infos': devices, 'items': []}})

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                    with patch('trailcam_smtp_bridge.camera.ucon_protocol.encode_password', return_value='encoded-ubox') as encode, \
                            patch('trailcam_smtp_bridge.cloud_api.uuid4', return_value='ubox-local-uuid'):
                        headers, found = await discover_devices(
                            client, 'ubox@example.invalid', 'ubox-password', provider='ubox',
                        )
                    encode.assert_called_once_with('ubox-password')
                self.assertEqual(found, devices)
                self.assertEqual(len(calls), 2)
                login_url, login_headers, login_body = calls[0]
                self.assertEqual(login_url, 'https://portal-uni.ubianet.com/api/pub/account/login/v3')
                self.assertNotIn('x-ubia-auth-usertoken', {k.lower() for k in login_headers})
                self.assertEqual(login_headers['user-agent'], 'ubox/1.1.372')
                self.assertEqual(
                    login_headers['x-ubiaapi-callcontext'],
                    'source=app&app=ubox&os=android&ver=1.1.372&uuid=ubox-local-uuid&lang=en',
                )
                self.assertEqual(login_body, {
                    'app': 'ubox', 'app_version': '1.1.372', 'lang': 'en',
                    'device_type': 1, 'brand': 'Android',
                    'account': 'ubox@example.invalid', 'password': 'encoded-ubox',
                })
                dev_url, dev_headers, dev_body = calls[1]
                self.assertEqual(dev_url, 'https://portal-uni-acc.ubiam.com/api/user/qry/device/list/v2')
                self.assertEqual(dev_headers['x-ubia-auth-usertoken'], 'ubox-token-1')
                self.assertEqual(
                    dev_headers['x-ubiaapi-callcontext'],
                    'source=app&app=ubox&os=android&ver=1.1.372&uuid=ubox-server-uuid&lang=en',
                )
                self.assertEqual(dev_body, {})
                self.assertEqual(headers['X-Ubia-Auth-UserToken'], 'ubox-token-1')

    async def test_ubox_omitted_svcloc_uses_fixed_login_origin(self):
        cases = (
            ('missing_svcloc', {}),
            ('empty_svcloc', {'svcloc': {}}),
            ('foreign_service_fields', {
                'login_node': 'synthetic-region',
                'device_region': 'synthetic-region',
                'svcloc': {
                    'pay': 'https://pay.example.invalid',
                    'pay_sub': 'https://pay-sub.example.invalid',
                    'evt_dn': 'https://events.example.invalid',
                },
            }),
        )
        for label, extra in cases:
            with self.subTest(label=label):
                urls = []

                def respond(request):
                    urls.append(str(request.url))
                    if request.url.path == UBOX_PROVIDER.login_path:
                        data = {'Token': 'ubox-token', 'uuid': 'u1', **extra}
                        return httpx.Response(200, json={'code': 0, 'data': data})
                    return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                    with patch('trailcam_smtp_bridge.camera.ucon_protocol.encode_password', return_value='enc'):
                        _, found = await discover_devices(client, 'ubox@example.invalid', 'pw', provider='ubox')
                self.assertEqual(found, [])
                self.assertEqual(urls, [
                    UBOX_PROVIDER.login_origin + UBOX_PROVIDER.login_path,
                    UBOX_PROVIDER.login_origin + UBOX_PROVIDER.devices_path,
                ])

    async def test_ubox_disallowed_svcloc_host_fails_closed_before_second_request(self):
        bad_svclocs = (
            ('foreign_domain', {'api_dn': 'evil.example'}),
            ('https_foreign_domain', {'api_dn': 'https://evil.example'}),
            ('unverified_ubiam_subdomain', {'api_dn': 'portal-eu.ubiam.com'}),
            ('https_unverified_ubiam_subdomain', {'api_dn': 'https://portal-eu.ubiam.com'}),
            ('directory_subdomain', {'api_dn': 'm1.ubianet.com'}),
            ('suffix_spoof', {'api_dn': 'https://portal-uni-acc.ubiam.com.evil.example'}),
            ('http_scheme', {'api_dn': 'http://portal-uni-acc.ubiam.com'}),
            ('uppercase_scheme', {'api_dn': 'HTTPS://portal-uni-acc.ubiam.com'}),
            ('double_scheme', {'api_dn': 'https://https://portal-uni-acc.ubiam.com'}),
            ('bare_scheme', {'api_dn': 'https://'}),
            ('with_port', {'api_dn': 'portal-uni-acc.ubiam.com:8443'}),
            ('https_with_port', {'api_dn': 'https://portal-uni-acc.ubiam.com:8443'}),
            ('https_with_443', {'api_dn': 'https://portal-uni-acc.ubiam.com:443'}),
            ('with_path', {'api_dn': 'portal-uni-acc.ubiam.com/x'}),
            ('https_with_slash', {'api_dn': 'https://portal-uni-acc.ubiam.com/'}),
            ('https_with_path', {'api_dn': 'https://portal-uni-acc.ubiam.com/x'}),
            ('with_query', {'api_dn': 'https://portal-uni-acc.ubiam.com?x=1'}),
            ('with_fragment', {'api_dn': 'https://portal-uni-acc.ubiam.com#x'}),
            ('with_userinfo', {'api_dn': 'a@portal-uni-acc.ubiam.com'}),
            ('https_with_userinfo', {'api_dn': 'https://a@portal-uni-acc.ubiam.com'}),
            ('ipv4', {'api_dn': '127.0.0.1'}),
            ('https_ipv4', {'api_dn': 'https://127.0.0.1'}),
            ('ipv6', {'api_dn': '[::1]'}),
            ('empty_str', {'api_dn': ''}),
            ('whitespace', {'api_dn': '   '}),
            ('surrounding_space', {'api_dn': ' https://portal-uni-acc.ubiam.com '}),
            ('inner_space', {'api_dn': 'https:// portal-uni-acc.ubiam.com'}),
            ('control_char', {'api_dn': 'https://portal-uni-acc.ubiam.com\r\nX-Inject: 1'}),
            ('none_host', {'api_dn': None}),
            ('int_host', {'api_dn': 443}),
            ('svcloc_not_dict', 'https://portal-uni-acc.ubiam.com'),
            ('svcloc_none', None),
        )
        for label, svcloc in bad_svclocs:
            with self.subTest(label=label):
                calls = []

                def respond(request):
                    calls.append(str(request.url))
                    return httpx.Response(200, json={
                        'code': 0,
                        'data': {'Token': 'secret-ubox-token', 'uuid': 'u1', 'svcloc': svcloc},
                    })

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                    with patch('trailcam_smtp_bridge.camera.ucon_protocol.encode_password', return_value='enc'):
                        with self.assertRaises(ApiError) as caught:
                            await discover_devices(client, 'ubox@example.invalid', 'pw', provider='ubox')
                # Token must never be sent to any second endpoint.
                self.assertEqual(calls, ['https://portal-uni.ubianet.com/api/pub/account/login/v3'])
                self.assertEqual(cloud_fields(caught.exception), 'stage=login category=disallowed_host')
                self.assertNotIn('evil.example', str(caught.exception))
                self.assertNotIn('secret-ubox-token', str(caught.exception))

    async def test_invalid_session_fields_and_disallowed_list_origin_fail_closed(self):
        bad_logins = (
            {'Token': 'token with space', 'uuid': 'u1'},
            {'Token': 'tok\r\nX:1', 'uuid': 'u1'},
            {'Token': 'tok1', 'token': 'tok2', 'uuid': 'u1'},
            {'Token': 'tok1', 'uuid': 'bad&app=evil'},
            {'Token': 'tok1', 'uuid': ''},
        )
        for data in bad_logins:
            with self.subTest(data=data):
                calls = []

                def respond(request):
                    calls.append(request.url.path)
                    return httpx.Response(200, json={'code': 0, 'data': data})

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
                    with patch('trailcam_smtp_bridge.camera.ucon_protocol.encode_password', return_value='enc'):
                        with self.assertRaises(ApiError) as caught:
                            await discover_devices(client, 'ubox@example.invalid', 'pw', provider='ubox')
                self.assertEqual(len(calls), 1)
                self.assertEqual(cloud_fields(caught.exception), 'stage=login category=invalid_schema')

        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: AssertionError('disallowed origin must not send HTTP'))) as client:
            with self.assertRaises(ApiError) as caught:
                await list_devices(client, {}, provider='ubox', origin='https://evil.example')
        self.assertEqual(cloud_fields(caught.exception), 'stage=device_discovery category=disallowed_host')

        async with httpx.AsyncClient(transport=httpx.MockTransport(
                lambda _: AssertionError('unsupported provider must not send HTTP'))) as client:
            with self.assertRaises(ValueError):
                await discover_devices(client, 'a', 'b', provider='invalid')

    async def test_open_session_passes_full_session_to_first_device_request(self):
        requests = []

        def reply(request):
            requests.append(request)
            return httpx.Response(200, json={'code': 0, 'data': {
                'Token': 'ubox-token',
                'uuid': 'ubox-session',
                'svcloc': {'api_dn': UCON_PROVIDER.login_origin},
            }})

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            with patch('trailcam_smtp_bridge.cloud_api.list_devices', new_callable=AsyncMock) as listing:
                listing.return_value = []
                session, found = await open_session(
                    client, 'ubox@example.invalid', 'fixture-password', provider='ubox',
                )
        self.assertEqual(found, [])
        self.assertEqual(len(requests), 1)
        listing.assert_awaited_once()
        args = listing.await_args
        self.assertIs(args.args[1], session)
        self.assertEqual(args.kwargs, {'provider': 'ubox'})
        self.assertEqual(session.api_origin, UCON_PROVIDER.login_origin)

    async def test_raw_headers_keep_validated_explicit_origin_variant(self):
        assigned, = UBOX_PROVIDER.allowed_origins - {UBOX_PROVIDER.login_origin}
        requests = []

        def reply(request):
            requests.append(request)
            return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
            found = await list_devices(client, {'X-Fixture': 'raw-headers'},
                                       provider='ubox', origin=assigned)
        self.assertEqual(found, [])
        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), assigned + UBOX_PROVIDER.devices_path)
        self.assertEqual(requests[0].headers['X-Fixture'], 'raw-headers')

    async def test_provider_session_origin_binding_regression_cases(self):
        spec = UBOX_PROVIDER
        assigned, = spec.allowed_origins - {spec.login_origin}
        unknown = 'https://unverified.example.invalid'
        rejected = ('disallowed_host', 0)
        cases = (
            ('same', assigned, assigned, ('ok', 1)),
            ('other_allowed', assigned, spec.login_origin, rejected),
            ('invalid_session', unknown, spec.login_origin, rejected),
            ('disallowed_target', assigned, unknown, rejected),
            ('redirect', assigned, None, (307, 1)),
        )
        for case, bound, override, expected in cases:
            with self.subTest(case=case):
                requests = []

                def reply(request):
                    requests.append(request)
                    if case == 'redirect' and len(requests) == 1:
                        return httpx.Response(307, headers={'Location': unknown})
                    return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

                async with httpx.AsyncClient(transport=httpx.MockTransport(reply),
                                             follow_redirects=True, trust_env=False) as client:
                    try:
                        await list_devices(client, ProviderSession(spec.name, {}, bound),
                                           provider=spec.name, origin=override)
                        result = 'ok'
                    except ApiError as exc:
                        result = exc.diagnostic_kind or exc.http_status
                self.assertEqual((result, len(requests)), expected)

    async def test_invalid_session_origin_cannot_be_hidden_by_valid_override(self):
        spec = UBOX_PROVIDER
        assigned, = spec.allowed_origins - {spec.login_origin}
        invalid_origins = (
            None,
            [],
            {},
            443,
            object(),
            'https://unverified.example.invalid',
            assigned.upper(),
        )
        for index, bound in enumerate(invalid_origins):
            with self.subTest(case='session', index=index):
                requests = []

                def reply(request):
                    requests.append(request)
                    return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

                async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                    with self.assertRaises(ApiError) as caught:
                        await list_devices(client, ProviderSession(spec.name, {}, bound),
                                           provider=spec.name, origin=spec.login_origin)
                self.assertEqual(requests, [])
                self.assertEqual(caught.exception.stage, 'device discovery')
                self.assertEqual(caught.exception.diagnostic_kind, 'disallowed_host')
                self.assertEqual(str(caught.exception), 'device discovery: disallowed API host')

    async def test_device_target_types_fail_closed_for_session_and_raw_headers(self):
        spec = UBOX_PROVIDER
        assigned, = spec.allowed_origins - {spec.login_origin}
        invalid_targets = ([], {}, 443, object(), 'https://unverified.example.invalid')
        for raw_headers in (False, True):
            for index, target in enumerate(invalid_targets):
                with self.subTest(raw_headers=raw_headers, index=index):
                    requests = []

                    def reply(request):
                        requests.append(request)
                        return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})

                    headers = {} if raw_headers else ProviderSession(spec.name, {}, assigned)
                    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
                        with self.assertRaises(ApiError) as caught:
                            await list_devices(client, headers, provider=spec.name, origin=target)
                    self.assertEqual(requests, [])
                    self.assertEqual(caught.exception.stage, 'device discovery')
                    self.assertEqual(caught.exception.diagnostic_kind, 'disallowed_host')
                    self.assertEqual(cloud_fields(caught.exception),
                                     'stage=device_discovery category=disallowed_host')

    async def test_ucon_assigned_host_requires_matching_rule_and_regional_channel(self):
        cases = (
            ('exact_allowed', UCON_PROVIDER.login_origin, True),
            ('regional_portal', 'https://portal-us.ubianet.com', False),
            ('other_provider_login', UBOX_PROVIDER.login_origin, False),
            ('non_portal_subdomain', 'https://log.ubianet.com', False),
            ('foreign_domain', 'https://evil.example.invalid', False),
            ('invalid_value', None, False),
        )
        for label, assignment, succeeds in cases:
            with self.subTest(label=label):
                urls = []

                def respond(request):
                    urls.append(str(request.url))
                    if request.url.path == ucon_protocol.LOGIN:
                        return httpx.Response(200, json={'code': 0, 'data': {
                            'Token': 'ucon-token',
                            'uuid': 'ucon-session',
                            'svcloc': {'api_dn': assignment},
                        }})
                    if request.url.path == ucon_protocol.DEVICES:
                        return httpx.Response(200, json={'code': 0, 'data': {'infos': []}})
                    if request.url.path == ucon_protocol.EVENTS:
                        return httpx.Response(200, json={'code': 0, 'data': {'items': []}})
                    raise AssertionError('unexpected request path')

                async with httpx.AsyncClient(transport=httpx.MockTransport(respond),
                                             follow_redirects=True, trust_env=False) as client:
                    if succeeds:
                        headers, found = await discover_devices(
                            client, 'ucon@example.invalid', 'fixture-password', provider='ucon',
                        )
                        self.assertEqual(found, [])
                        self.assertEqual(await list_cloud_events(client, headers, 'synthetic-a', 100, 200),
                                         {'items': []})
                        self.assertEqual(urls, [
                            UCON_PROVIDER.login_origin + ucon_protocol.LOGIN,
                            assignment + ucon_protocol.DEVICES,
                            assignment + ucon_protocol.EVENTS,
                        ])
                    else:
                        with self.assertRaises(ApiError) as caught:
                            await discover_devices(
                                client, 'ucon@example.invalid', 'fixture-password', provider='ucon',
                            )
                        self.assertEqual(cloud_fields(caught.exception),
                                         'stage=login category=disallowed_host')
                        self.assertEqual(urls, [UCON_PROVIDER.login_origin + ucon_protocol.LOGIN])

    async def test_redirects_are_not_followed_for_login_devices_or_ucon_events(self):
        operations = (
            ('login', 'login'),
            ('devices', 'device discovery'),
            ('events', 'cloud event list'),
        )
        targets = (
            ('allowed', UCON_PROVIDER.login_origin + ucon_protocol.LOGIN),
            ('unknown', 'https://unverified.example.invalid/redirect'),
        )
        for status in (301, 302, 303, 307, 308):
            for target_label, location in targets:
                for operation, stage in operations:
                    with self.subTest(status=status, target=target_label, operation=operation):
                        requests = []

                        def reply(request):
                            requests.append(request)
                            return httpx.Response(status, headers={'Location': location},
                                                  content=b'private-fixture-response')

                        async with httpx.AsyncClient(transport=httpx.MockTransport(reply),
                                                     follow_redirects=True, trust_env=False) as client:
                            with self.assertRaises(ApiError) as caught:
                                if operation == 'login':
                                    await open_session(client, 'test@example.invalid', 'fixture-password',
                                                       provider='ucon')
                                elif operation == 'devices':
                                    session = ProviderSession('ucon', {}, UCON_PROVIDER.login_origin)
                                    await list_devices(client, session, provider='ucon')
                                else:
                                    await list_cloud_events(client, {}, 'synthetic-a', 100, 200)
                        self.assertEqual(len(requests), 1)
                        self.assertEqual(caught.exception.http_status, status)
                        self.assertEqual(caught.exception.stage, stage)
                        self.assertEqual(str(caught.exception), f'{stage}: HTTP {status}')
                        self.assertNotIn(location, str(caught.exception))
                        self.assertNotIn('private-fixture-response', str(caught.exception))

    async def test_regional_rule_does_not_expand_legacy_direct_origin_helper(self):
        rule = RegionalApiRule(
            provider='ubox',
            domain_family='example.invalid',
            label_count=3,
            host_pattern=r'api-[a-z0-9]+\.example\.invalid',
        )
        with patch('trailcam_smtp_bridge.cloud_providers.REGIONAL_API_RULES', (rule,)):
            with self.assertRaises(DisallowedApiHostError):
                resolve_api_origin(
                    UBOX_PROVIDER,
                    {'svcloc': {'api_dn': 'https://api-test.example.invalid'}},
                )
