#!/usr/bin/env python3
"""Session lifetime and HTTP login/logout checks without a listening socket."""

from concurrent.futures import ThreadPoolExecutor
import http.client
from http.cookies import SimpleCookie
import importlib.util
import io
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from manet_web_sessions import SessionStore, LoginThrottled


TOOLS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('web_session_status', TOOLS / 'mesh-status.py')
status = importlib.util.module_from_spec(spec)
spec.loader.exec_module(status)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.password = 'shared-test-password'
        self.now = 1000.0
        self.store = self.new_store()

    def new_store(self, limit=64):
        return SessionStore(lambda: self.password, lifetime=120, limit=limit,
                            clock=lambda: self.now)

    def test_logins_have_independent_random_tokens(self):
        first = self.store.login(self.password)
        second = self.store.login(self.password)
        self.assertNotEqual(first, second)
        self.assertRegex(first, r'^[A-Za-z0-9_-]{43}$')
        self.assertTrue(self.store.valid(first))
        self.assertTrue(self.store.valid(second))
        self.assertFalse(self.store.valid('a' * 43))
        self.assertFalse(self.store.valid('a' * 64))

    def test_bad_credentials_and_malformed_tokens_are_rejected(self):
        for supplied in ('', 'wrong', None, {}, '\ud800'):
            with self.subTest(password=repr(supplied)):
                self.assertIsNone(self.store.login(supplied))
        for token in ('', None, {}, 'é' * 43, 'a' * 10000):
            with self.subTest(token=repr(token)[:30]):
                self.assertFalse(self.store.valid(token))
                self.store.logout(token)
        self.password = 'pássword-安全'
        self.assertTrue(self.store.valid(self.store.login(self.password)))

    def test_logout_revokes_only_that_session(self):
        first = self.store.login(self.password)
        second = self.store.login(self.password)
        self.store.logout(first)
        self.store.logout(first)
        self.assertFalse(self.store.valid(first))
        self.assertTrue(self.store.valid(second))

    def test_successful_relogin_replaces_old_token(self):
        first = self.store.login(self.password)
        other = self.store.login(self.password)
        self.assertIsNone(self.store.login('wrong', first))
        self.assertTrue(self.store.valid(first))
        replacement = self.store.login(self.password, first)
        self.assertNotEqual(first, replacement)
        self.assertFalse(self.store.valid(first))
        self.assertTrue(self.store.valid(replacement))
        self.assertTrue(self.store.valid(other))

    def test_expiry_is_absolute_and_independent_of_wall_clock(self):
        token = self.store.login(self.password)
        for offset in (20, 40, 80, 119):
            self.now = 1000 + offset
            with patch('time.time', return_value=0 if offset < 50 else 4_000_000_000):
                self.assertTrue(self.store.valid(token))
        self.now = 1120
        self.assertFalse(self.store.valid(token))

    def test_password_changes_or_removal_invalidate_sessions(self):
        for changed in ('new-password', ''):
            with self.subTest(changed=changed):
                self.password = 'original'
                token = self.store.login(self.password)
                self.password = changed
                self.assertFalse(self.store.valid(token))
                self.assertIsNone(self.store.login('original'))
                self.password = 'original'
                self.assertFalse(self.store.valid(token))

    def test_other_nodes_and_restarted_processes_reject_old_tokens(self):
        token = self.store.login(self.password)
        other = self.new_store()
        self.assertFalse(other.valid(token))
        self.assertFalse(self.store.valid(other.login(self.password)))

    def test_limit_evicts_oldest_only_after_successful_login(self):
        self.store = self.new_store(limit=2)
        first = self.store.login(self.password)
        second = self.store.login(self.password)
        self.assertIsNone(self.store.login('wrong'))
        self.assertTrue(self.store.valid(first))
        third = self.store.login(self.password)
        self.assertFalse(self.store.valid(first))
        self.assertTrue(self.store.valid(second))
        self.assertTrue(self.store.valid(third))

    def test_expired_entries_make_room_for_new_sessions(self):
        self.store = self.new_store(limit=2)
        old = self.store.login(self.password)
        self.now += 60
        recent = self.store.login(self.password)
        self.now += 60
        new = self.store.login(self.password)
        self.assertFalse(self.store.valid(old))
        self.assertTrue(self.store.valid(recent))
        self.assertTrue(self.store.valid(new))

    def test_concurrent_logins_and_logouts(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            tokens = list(pool.map(self.store.login, [self.password] * 32))
            self.assertEqual(len(set(tokens)), 32)
            self.assertTrue(all(pool.map(self.store.valid, tokens)))
            list(pool.map(self.store.logout, tokens[::2]))
            self.assertEqual(list(pool.map(self.store.valid, tokens)),
                             [bool(i % 2) for i in range(32)])

    def test_failure_budgets_expire_without_revoking_sessions(self):
        token = self.store.login(self.password, client='a')
        for _ in range(5):
            self.assertIsNone(self.store.login('wrong', client='a'))
        with self.assertRaises(LoginThrottled) as raised:
            self.store.login(self.password, client='a')
        self.assertEqual(raised.exception.retry_after, 60)
        self.assertTrue(self.store.valid(token))
        self.assertIsNotNone(self.store.login(self.password, client='b'))
        self.now += 60
        self.assertIsNotNone(self.store.login(self.password, client='a'))

    def test_parallel_and_rotating_clients_cannot_exceed_global_budget(self):
        def attempt(index):
            try:
                self.store.login('wrong', client=str(index))
                return True
            except LoginThrottled:
                return False
        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(attempt, range(100))), 30)
        self.assertEqual(len(self.store._login_failures), 30)


class MemoryConnection:
    def __init__(self, raw):
        self.raw = raw
        self.output = bytearray()

    def settimeout(self, seconds):
        pass

    def makefile(self, *args):
        return io.BytesIO(self.raw)

    def sendall(self, data):
        self.output.extend(data)


class WebSessionTests(unittest.TestCase):
    def setUp(self):
        status.STATUS_CACHE.invalidate()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.conf = Path(scratch.name) / 'mesh.conf'
        self.password = 'audit-test-password'
        self.write_conf(self.password)
        self.now = 1000.0
        self.store = SessionStore(status.get_provisioned_manage_password, lifetime=120,
                                  clock=lambda: self.now)
        for target, name, value in (
                (status, 'MESH_CONF_FILE', str(self.conf)),
                (status, 'WEB_SESSIONS', self.store)):
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def write_conf(self, password):
        self.conf.write_text(f'admin_password={password}\nipv4_network=10.30.2.0/24\n'
                             'mesh_key=radio-password\nlan_ap_key=ap-password\n')

    def request(self, method, path, body=b'', cookie='', client='127.0.0.1',
                host='manet.local', extra_headers=()):
        headers = [f'{method} {path} HTTP/1.1', f'Host: {host}',
                   f'Content-Length: {len(body)}', *extra_headers]
        if cookie:
            headers.append(f'Cookie: {status.PERF_AUTH_COOKIE}={cookie}')
        raw = ('\r\n'.join(headers) + '\r\n\r\n').encode() + body
        connection = MemoryConnection(raw)
        status.MeshHandler(connection, (client, 12345), SimpleNamespace())
        response = http.client.HTTPResponse(MemoryConnection(bytes(connection.output)))
        response.begin()
        response.payload = response.read()
        return response

    def test_wipe_order_requires_an_admin_session_and_same_origin_json(self):
        endpoint = '/api/admin/radio-wipe'
        headers = ('Content-Type: application/json', 'Origin: http://manet.local')
        fp = 'ab' * 16
        body = json.dumps({'fingerprint': fp, 'name': 'North', 'replace_oldest': ''}).encode()
        token = self.store.login(self.password)
        with patch.object(status, 'WipeState') as state:
            self.assertEqual(self.request('POST', endpoint, body, extra_headers=headers).status, 401)
            self.assertEqual(self.request('POST', endpoint, body, cookie=token).status, 415)
            other = (headers[0], 'Origin: http://other.local')
            self.assertEqual(self.request('POST', endpoint, body, cookie=token, extra_headers=other).status, 403)
            self.assertEqual(self.request('POST', endpoint, b'[]', cookie=token, extra_headers=headers).status, 400)
            state.assert_not_called()
            response = self.request('POST', endpoint, body, cookie=token, extra_headers=headers)
            self.assertEqual(response.status, 202)
            state.return_value.issue.assert_called_once_with(fp, 'North', '')

    def test_pages_admit_only_localhost_and_this_radios_pool(self):
        dhcp = self.conf.parent / 'mesh-eud.conf'
        with patch.object(status, 'ATAK_DHCP_CONF', dhcp):
            # Before the radio claims a pool, a mesh address is refused.
            self.assertEqual(self.request('GET', '/', client='10.30.2.5').status, 403)
            self.assertEqual(self.request('GET', '/manage/', client='127.0.0.1').status, 401)
            dhcp.write_text('dhcp-range=10.30.2.128,10.30.2.131,4m\n')
            self.assertEqual(self.request('GET', '/manage/', client='10.30.2.130').status, 401)
            # Another radio's EUD or the radio itself is outside this pool.
            for client in ('10.30.2.140', '10.30.2.5'):
                self.assertEqual(self.request('GET', '/manage/', client=client).status, 403)
                self.assertEqual(self.request('POST', '/manage/login', b'password=x',
                                              client=client).status, 403)

    def test_local_phone_management_pins_address_before_login(self):
        dhcp = self.conf.parent / 'mesh-eud.conf'
        dhcp.write_text('dhcp-range=10.30.2.128,10.30.2.131,4m\n'
                        'dhcp-option=3,10.30.2.127\n')
        with patch.object(status, 'ATAK_DHCP_CONF', dhcp):
            response = self.request('GET', '/manage/?tab=uplink',
                                    client='10.30.2.129')
            self.assertEqual(response.status, 302)
            self.assertEqual(response.getheader('Location'),
                             'http://10.30.2.127/manage/?tab=uplink')
            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
            self.assertIsNone(response.getheader('Set-Cookie'))
            response = self.request('GET', '/manage/',
                                    client='10.30.2.129', host='10.30.2.127')
            self.assertEqual(response.status, 401)
            body = urlencode({'password': self.password,
                              'next': '/manage/'}).encode()
            response = self.request('POST', '/manage/login', body,
                                    client='10.30.2.129', host='10.30.2.127')
            token = SimpleCookie(response.getheader('Set-Cookie'))[
                status.PERF_AUTH_COOKIE].value
            # A new phone MAC/lease has no bearing on a node-local token.
            with patch.object(status.MeshHandler, '_dispatch_manage',
                              lambda handler: handler.send_json({'ok': True})):
                response = self.request('GET', '/manage/api/uplink/wifi',
                                        cookie=token, client='10.30.2.130',
                                        host='10.30.2.127')
                self.assertEqual(response.status, 200)
            # Clients outside this radio's pool are refused, and APIs keep
            # their existing origin.
            self.assertEqual(self.request('GET', '/manage/',
                             client='10.30.2.140').status, 403)
            self.assertEqual(self.request('GET', '/manage/api/uplink/wifi',
                             client='10.30.2.129').status, 401)

    def login(self, path='/manage/login', cookie='', next_path='/manage/'):
        body = urlencode({'password': self.password, 'next': next_path}).encode()
        response = self.request('POST', path, body, cookie)
        self.assertEqual(response.status, 303)
        cookies = SimpleCookie(response.getheader('Set-Cookie'))
        return response, cookies[status.PERF_AUTH_COOKIE].value

    def test_form_and_legacy_logins_set_private_cookie_and_safe_redirect(self):
        for path in ('/manage/login', '/auth/perf-login'):
            with self.subTest(path=path):
                response, token = self.login(path, next_path='/manage/?theme=dark#voice')
                self.assertEqual(response.getheader('Location'), '/manage/?theme=dark#voice')
                self.assertEqual(response.getheader('Cache-Control'), 'no-store')
                cookie = SimpleCookie(response.getheader('Set-Cookie'))[status.PERF_AUTH_COOKIE]
                self.assertEqual(cookie['max-age'], '120')
                self.assertEqual(cookie['path'], '/')
                self.assertTrue(cookie['httponly'])
                self.assertEqual(cookie['samesite'], 'Lax')
                self.assertTrue(self.store.valid(token))

    def test_json_login_returns_session_and_sets_cookie(self):
        response = self.request('POST', '/api/perf-auth',
                                json.dumps({'password': self.password}).encode())
        self.assertEqual(response.status, 200)
        data = json.loads(response.payload)
        cookie = SimpleCookie(response.getheader('Set-Cookie'))[status.PERF_AUTH_COOKIE]
        self.assertEqual(cookie.value, data['token'])
        self.assertEqual(data['expires_in'], 120)
        self.assertEqual(response.getheader('Cache-Control'), 'no-store')
        self.assertTrue(self.store.valid(data['token']))

    def test_invalid_stage_has_no_local_or_mesh_effect(self):
        _, token = self.login()
        with patch.object(status, 'apply_local_settings') as local, \
                patch.object(status, 'broadcast_config_package') as broadcast:
            for changes in ({'lan_ap_key': 'goodpassword', 'mesh_ssid': 'é' * 17},
                            {'max_euds_per_node': '5'}, {'unknown': ''}):
                response = self.request('POST', '/api/admin/stage',
                                        json.dumps({'config': changes}).encode(), token)
                self.assertEqual(response.status, 400, response.payload)
            local.assert_not_called(); broadcast.assert_not_called()

    def test_unchanged_older_values_do_not_block_unrelated_edit(self):
        self.conf.write_text(self.conf.read_text() + "mesh_ssid=Team's Mesh\n")
        _, token = self.login()
        with patch.object(status, 'apply_local_settings') as local, \
                patch.object(status, 'broadcast_config_package') as broadcast:
            response = self.request('POST', '/api/admin/stage', json.dumps({'config': {
                'mesh_ssid': "Team's Mesh", 'lan_ap_key': 'newpassword'}}).encode(), token)
        self.assertEqual(response.status, 200, response.payload)
        self.assertTrue(json.loads(response.payload)['local_only'])
        local.assert_called_once_with({'lan_ap_key': 'newpassword'}, str(self.conf))
        broadcast.assert_not_called()

    def test_json_login_rejects_bad_body_and_non_admin_passwords(self):
        bodies = [b'not json', b'[]', b'null', b'{}']
        bodies += [json.dumps({'password': value}).encode()
                   for value in (None, [], '\ud800', 'wrong', 'radio-password', 'ap-password')]
        for body in bodies:
            with self.subTest(body=body):
                self.now += 60  # Each malformed-input case has its own budget.
                response = self.request('POST', '/api/perf-auth', body)
                self.assertEqual(response.status, 401)
                self.assertFalse(json.loads(response.payload)['ok'])
                self.assertIsNone(response.getheader('Set-Cookie'))

    def test_login_aliases_share_limit_and_return_retry_header(self):
        paths = ['/manage/login', '/auth/perf-login', '/api/perf-auth']
        for i in range(6):
            path = paths[i % len(paths)]
            body = (json.dumps({'password': 'wrong'}).encode() if path == '/api/perf-auth'
                    else urlencode({'password': 'wrong'}).encode())
            response = self.request('POST', path, body)
            if i < 5:
                self.assertNotEqual(response.status, 429)
            else:
                self.assertEqual(response.status, 429)
                self.assertEqual(response.getheader('Retry-After'), '60')
        self.now += 60
        self.login()

    def test_logout_rejects_replayed_cookie_but_other_login_survives(self):
        for path in ('/manage/logout', '/auth/perf-logout'):
            with self.subTest(path=path):
                _, first = self.login()
                _, other = self.login()
                response = self.request('GET', path, cookie=first)
                self.assertEqual(response.status, 303)
                self.assertIn('Max-Age=0', response.getheader('Set-Cookie'))
                self.assertEqual(response.getheader('Cache-Control'), 'no-store')
                self.assertEqual(self.request('GET', '/manage/api/measure/status', cookie=first).status, 401)
                self.assertEqual(self.request('GET', '/manage/api/measure/status', cookie=other).status, 200)

    def test_relogin_invalidates_prior_cookie(self):
        _, first = self.login()
        _, replacement = self.login(cookie=first)
        self.assertNotEqual(first, replacement)
        self.assertEqual(self.request('GET', '/manage/api/measure/status', cookie=first).status, 401)
        self.assertEqual(self.request('GET', '/manage/api/measure/status', cookie=replacement).status, 200)

    def test_expired_session_cannot_reach_get_post_or_delete_handlers(self):
        _, token = self.login()
        self.now += 120
        with patch('manet_manage.set_voice_channel') as voice, \
                patch('manet_manage.delete_session') as delete, \
                patch.object(status, 'assemble_admin_status') as config, \
                patch.object(status, 'broadcast_config_package') as publish:
            routes = [('GET', '/manage/api/measure/status'),
                      ('POST', '/manage/api/voice/channel'),
                      ('DELETE', '/manage/api/sessions/audit'),
                      ('GET', '/api/admin/status'),
                      ('POST', '/api/admin/stage'),
                      ('POST', '/api/admin/activate'),
                      ('POST', '/api/admin/cancel')]
            for method, path in routes:
                with self.subTest(method=method, path=path):
                    response = self.request(method, path, b'{}', token)
                    self.assertEqual(response.status, 401)
                    self.assertTrue(json.loads(response.payload)['auth_required'])
            voice.assert_not_called()
            delete.assert_not_called()
            config.assert_not_called()
            publish.assert_not_called()
        self.assertEqual(self.request('GET', '/manage/', cookie=token).status, 401)

    def test_valid_cookie_reaches_management_handlers(self):
        _, token = self.login()
        with patch('manet_manage.set_voice_channel', return_value={'ok': True}) as voice, \
                patch('manet_manage.delete_session', return_value=(True, '')) as delete, \
                patch.object(status, 'assemble_admin_status', return_value={'config': {}}) as config, \
                patch.object(status, 'get_my_hostname', return_value='test-node'):
            response = self.request('POST', '/manage/api/voice/channel', b'{"channel":2}', token)
            self.assertEqual(response.status, 200)
            voice.assert_called_once_with(2)
            response = self.request('DELETE', '/manage/api/sessions/audit', cookie=token)
            self.assertEqual(response.status, 200)
            delete.assert_called_once_with('audit')
            response = self.request('GET', '/api/admin/status', cookie=token)
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader('Cache-Control'), 'no-store')
            config.assert_called_once()

    def test_ots_host_requires_an_admin_session_and_same_origin_local_eud(self):
        path = '/manage/api/ots'
        body = b'{"enabled":true}'
        headers = ('Content-Type: application/json',)
        _, token = self.login()
        with patch('manet_manage.OTS_READY') as prepared, \
                patch('manet_manage.subprocess.run') as systemctl, \
                patch.object(status, 'local_eud', return_value=False) as local:
            prepared.is_file.return_value = True
            self.assertEqual(self.request('POST', path, body, extra_headers=headers).status, 401)
            self.assertEqual(self.request('POST', path, body, token, extra_headers=headers).status, 403)
            local.return_value = True
            foreign = headers + ('Origin: http://other.example',)
            self.assertEqual(self.request('POST', path, body, token, extra_headers=foreign).status, 403)
            systemctl.assert_not_called()
            same_origin = headers + ('Origin: http://manet.local',)
            self.assertEqual(self.request('POST', path, body, token, extra_headers=same_origin).status, 202)
            self.assertEqual(systemctl.call_args.args[0],
                             ['systemctl', '--no-block', 'enable', '--now', 'manet-ots.service'])

    def test_ots_migration_targets_require_an_admin_on_the_active_host(self):
        path = '/manage/api/ots/targets'
        self.assertEqual(self.request('GET', path).status, 401)
        _, token = self.login()
        with patch('manet_manage.ots_status', return_value={'can_plan_migration': False}) as host, \
                patch('manet_manage.STATUS_CACHE') as cache:
            self.assertEqual(self.request('GET', path, cookie=token).status, 409)
            cache.get.assert_not_called()
            host.return_value['can_plan_migration'] = True
            cache.get.return_value = [{'id': '01', 'hostname': 'peer', 'mbps': 43.2, 'state': 'ACTIVE'}]
            self.assertEqual(self.request('GET', path, cookie=token).status, 200)

    def test_ots_replica_checks_require_an_admin_session_and_local_eud(self):
        path = '/manage/api/ots/replicas/check'
        body = b'{"id":"020000000002"}'
        headers = ('Content-Type: application/json', 'Origin: http://manet.local')
        self.assertEqual(self.request('GET', '/manage/api/ots/replicas').status, 401)
        _, token = self.login()
        with patch('manet_manage.start_ots_check', return_value=(202, None)) as start, \
                patch.object(status, 'local_eud', return_value=False) as local:
            self.assertEqual(self.request('POST', path, body, extra_headers=headers).status, 401)
            self.assertEqual(self.request('POST', path, body, token, extra_headers=headers).status, 403)
            local.return_value = True
            self.assertEqual(self.request('POST', path, b'{"id":"../x"}', token,
                                         extra_headers=headers).status, 400)
            start.assert_not_called()
            self.assertEqual(self.request('POST', path, body, token, extra_headers=headers).status, 202)
            start.assert_called_once_with('020000000002')
            response = self.request('GET', '/manage/api/ots/replicas', cookie=token)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.payload),
                             {'checks': {}, 'copies': [], 'actions': {}, 'handover': None})

    def test_password_change_and_missing_config_revoke_sessions(self):
        _, token = self.login()
        self.write_conf('changed-password')
        self.assertEqual(self.request('GET', '/manage/api/measure/status', cookie=token).status, 401)
        self.write_conf(self.password)
        self.assertEqual(self.request('GET', '/manage/api/measure/status', cookie=token).status, 401)
        _, new = self.login()
        self.conf.unlink()
        self.assertEqual(self.request('GET', '/manage/api/measure/status', cookie=new).status, 401)
        response = self.request('POST', '/api/perf-auth',
                                json.dumps({'password': self.password}).encode())
        self.assertEqual(response.status, 401)

    def test_unrelated_config_edits_preserve_sessions(self):
        _, token = self.login()
        with self.conf.open('a') as stream:
            stream.write('voice_channel=2\n')
        self.assertEqual(self.request('GET', '/manage/api/measure/status', cookie=token).status, 200)

    def test_status_remains_public_when_management_session_expires(self):
        _, token = self.login()
        self.now += 120
        with patch.object(status, 'assemble_status_data', return_value={'nodes': []}):
            response = self.request('GET', '/api/data', cookie=token)
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.payload), {'nodes': []})

    def test_login_still_requires_an_allowed_source_address(self):
        response = self.request('POST', '/api/perf-auth',
                                json.dumps({'password': self.password}).encode(),
                                client='203.0.113.10')
        self.assertEqual(response.status, 403)
        self.assertIsNone(response.getheader('Set-Cookie'))

    def test_redirect_cannot_leave_manage_or_inject_headers(self):
        for target in ('https://example.com', '//example.com', '/api/debug',
                       '/manage/\r\nX-Injected: yes', '/manage/\\example.com'):
            with self.subTest(target=target):
                response, _ = self.login(next_path=target)
                self.assertEqual(response.getheader('Location'), '/manage/')
                self.assertIsNone(response.getheader('X-Injected'))

    def test_management_json_errors_keep_http_status(self):
        _, token = self.login()
        with patch('manet_manage.voice_status', side_effect=RuntimeError('unavailable')):
            response = self.request('GET', '/manage/api/voice', cookie=token)
        self.assertEqual(response.status, 500)
        self.assertEqual(json.loads(response.payload)['error'], 'unavailable')


if __name__ == '__main__':
    unittest.main()
