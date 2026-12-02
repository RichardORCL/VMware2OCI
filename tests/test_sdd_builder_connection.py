from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import app as app_module
from services.sdd_builder import BASE, ConnectionError, SDDBuilderConnection, safe_return


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.manager = SDDBuilderConnection(lambda: Path(self.temp.name) / 'client.json')
        self.callback = 'http://127.0.0.1:5059/auth/callback'

    def begin(self, connection_id='browser-a'):
        with patch.object(self.manager, '_json', return_value={'client_id': 'public-id', 'token_endpoint_auth_method': 'none', 'redirect_uris': [self.callback]}):
            link = self.manager.begin(connection_id, self.callback, '/step4?tab=ocvs', {'selected_rvtools_file': 'inventory.csv'})
        auth_url = self.manager.launch(link)
        return parse_qs(urlsplit(auth_url).query)

    def test_pkce_public_client_cache_and_no_secret(self):
        query = self.begin()
        flow = self.manager.pending[query['state'][0]]
        expected = base64.urlsafe_b64encode(hashlib.sha256(flow['verifier'].encode()).digest()).decode().rstrip('=')
        self.assertEqual(query['code_challenge'], [expected])
        self.assertEqual(query['code_challenge_method'], ['S256'])
        self.assertEqual(query['scope'][0].split(), ['openid', BASE + 'read', BASE + 'write', BASE + 'generate'])
        cache = json.loads((Path(self.temp.name) / 'client.json').read_text())
        self.assertEqual(set(cache), {'client_id', 'redirect_uri'})
        self.assertFalse((Path(self.temp.name) / 'client.json').stat().st_mode & 0o077)

    def test_registration_rejects_a_secret_client(self):
        with patch.object(self.manager, '_json', return_value={'client_id': 'id', 'client_secret': 'must-not-store', 'token_endpoint_auth_method': 'client_secret_post', 'redirect_uris': [self.callback]}):
            with self.assertRaises(ConnectionError):
                self.manager.begin('a', self.callback, '/', {})
        self.assertFalse((Path(self.temp.name) / 'client.json').exists())

    def test_invalid_or_expired_state_never_exchanges_a_code(self):
        self.begin()
        for flow in self.manager.pending.values():
            flow['deadline'] = 0
        with patch.object(self.manager, '_json') as http:
            with self.assertRaises(ConnectionError):
                self.manager.complete({'state': 'forged', 'code': 'not-for-us'})
            with self.assertRaises(ConnectionError):
                self.manager.complete({'state': next(iter(self.manager.pending), 'expired'), 'code': 'expired'})
            http.assert_not_called()

    def test_launch_link_is_single_use(self):
        with patch.object(self.manager, '_client', return_value='public-id'):
            link = self.manager.begin('a', self.callback, '/', {})
        self.manager.launch(link)
        with self.assertRaises(ConnectionError):
            self.manager.launch(link)

    def test_new_attempt_invalidates_previous_state(self):
        first = self.begin()
        second = self.begin()
        self.assertNotEqual(first['state'], second['state'])
        with self.assertRaises(ConnectionError):
            self.manager.complete({'state': first['state'][0], 'code': 'old'})

    def test_success_preserves_assessment_and_keeps_credentials_private(self):
        query = self.begin()
        with patch.object(self.manager, '_json', return_value={'access_token': 'private-access', 'refresh_token': 'private-refresh', 'token_type': 'Bearer', 'expires_in': 3600}) as exchange, patch.object(self.manager, 'catalog'):
            flow = self.manager.complete({'state': query['state'][0], 'code': 'one-time-code'})
        self.assertEqual(flow['snapshot']['selected_rvtools_file'], 'inventory.csv')
        self.assertEqual(flow['return_to'], '/step4?tab=ocvs')
        self.assertIn('code_verifier', exchange.call_args.args[1])
        public = json.dumps(self.manager.status('browser-a'))
        self.assertNotIn('private-access', public)
        self.assertNotIn('private-refresh', public)
        self.assertNotIn('private-access', (Path(self.temp.name) / 'client.json').read_text())
        with self.assertRaises(ConnectionError):
            self.manager.complete({'state': query['state'][0], 'code': 'one-time-code'})

    def test_issuer_mismatch_and_denial_do_not_exchange_tokens(self):
        for extra in ({'iss': 'https://untrusted.invalid', 'code': 'x'}, {'error': 'access_denied'}):
            query = self.begin()
            with patch.object(self.manager, '_json') as exchange:
                self.manager.complete({'state': query['state'][0], **extra})
                exchange.assert_not_called()
            self.assertEqual(self.manager.status('browser-a')['state'], 'error')

    def test_refresh_rotation_is_used_by_next_request(self):
        connection = {'access_token': 'old-access', 'refresh_token': 'old-refresh', 'client_id': 'id', 'expires_at': 0}
        with patch.object(self.manager, '_json', return_value={'access_token': 'new-access', 'refresh_token': 'new-refresh', 'token_type': 'Bearer', 'expires_in': 3600}) as http:
            self.assertEqual(self.manager._access_token(connection), 'new-access')
            self.assertEqual(self.manager._access_token(connection), 'new-access')
        self.assertEqual(connection['refresh_token'], 'new-refresh')
        self.assertEqual(http.call_count, 1)
        self.assertEqual(http.call_args.args[1]['refresh_token'], 'old-refresh')

    def test_failed_refresh_drops_credentials(self):
        connection = {'access_token': 'a', 'refresh_token': 'r', 'client_id': 'id', 'expires_at': 0}
        with patch.object(self.manager, '_json', side_effect=ConnectionError('Reconnect')):
            with self.assertRaises(ConnectionError):
                self.manager._access_token(connection)
        self.assertEqual(connection, {'state': 'expired'})

    def test_catalog_only_calls_read_tool_and_discovers_ocvs(self):
        self.manager.connections['a'] = {'access_token': 'a', 'state': 'connected', 'expires_at': time.monotonic() + 3600}
        calls = []
        def rpc(body, headers):
            calls.append(body)
            return {
                'initialize': {'protocolVersion': '2025-06-18'},
                'notifications/initialized': {},
                'tools/list': {'tools': [{'name': 'getTemplates'}, {'name': 'generateDocumentSingleCall'}]},
                'tools/call': {'content': [{'type': 'text', 'text': json.dumps({'templates': [{'id': 46, 'name': 'OCVS_SD_Template_v1.docx', 'category': 'cloud-infrastructure/vmware/ocvs-migration'}]})}]},
            }[body['method']]
        with patch.object(self.manager, '_rpc', side_effect=rpc):
            status = self.manager.catalog('a')
        self.assertTrue(status['catalog_ready'])
        self.assertEqual(status['ocvs_template']['id'], 46)
        self.assertEqual([b['params']['name'] for b in calls if b['method'] == 'tools/call'], ['getTemplates'])

    def test_sse_parser_and_response_id(self):
        raw = b'event: message\ndata: {"jsonrpc":"2.0","id":3,\ndata: "result":{"ok":true}}\n\n'
        with patch.object(self.manager, '_http', return_value=({'Mcp-Session-Id': 'session'}, raw)):
            headers = {}
            self.assertEqual(self.manager._rpc({'id': 3}, headers), {'ok': True})
            self.assertEqual(headers['Mcp-Session-Id'], 'session')
            with self.assertRaises(ConnectionError):
                self.manager._rpc({'id': 4}, {})

    def test_disconnect_invalidates_pending_callback(self):
        query = self.begin()
        self.manager.disconnect('browser-a')
        with self.assertRaises(ConnectionError):
            self.manager.complete({'state': query['state'][0], 'code': 'x'})
        self.assertEqual(self.manager.status('browser-a')['state'], 'disconnected')

    def test_safe_return_rejects_external_and_auth_paths(self):
        for value in ('https://outside.invalid', '//outside.invalid', '/\\outside.invalid', '/sdd-builder', '/auth/callback', '/\nmalicious'):
            self.assertEqual(safe_return(value), '/')
        self.assertEqual(safe_return('/step4?tab=ocvs'), '/step4?tab=ocvs')


class RouteTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True, SECRET_KEY='sdd-route-test')
        self.app = app_module.app
        self.manager = self.app.extensions['sdd_builder']
        self.client = self.app.test_client()
        self.manager.connections.clear()
        self.manager.pending.clear()

    def open_page(self):
        with patch.object(app_module, 'load_app_state', return_value={}):
            response = self.client.get('/sdd-builder?next=/step4%3Ftab%3Docvs')
        self.assertEqual(response.status_code, 200)
        with self.client.session_transaction() as cookie:
            return cookie['sdd_builder_csrf']

    def test_page_and_mutations_require_csrf(self):
        self.open_page()
        for route in ('connect', 'check', 'disconnect'):
            self.assertEqual(self.client.post('/sdd-builder/' + route).status_code, 400)

    def test_remote_host_is_rejected(self):
        self.assertEqual(self.client.get('/sdd-builder', headers={'Host': 'untrusted.invalid'}).status_code, 403)

    def test_connect_preserves_session_and_opens_local_handoff(self):
        csrf = self.open_page()
        with self.client.session_transaction() as cookie:
            cookie['selected_rvtools_file'] = 'inventory.csv'
        with patch.object(self.manager, '_client', return_value='public-id'), patch('services.sdd_builder.open_browser') as browser:
            response = self.client.post('/sdd-builder/connect', data={'csrf_token': csrf, 'browser': 'firefox', 'next': '/step4?tab=ocvs'})
        self.assertEqual(response.status_code, 303)
        browser.assert_called_once()
        self.assertEqual(browser.call_args.args[0], 'firefox')
        self.assertTrue(browser.call_args.args[1].startswith('http://localhost/sdd-builder/launch/'))
        flow = next(iter(self.manager.pending.values()))
        self.assertEqual(flow['snapshot']['selected_rvtools_file'], 'inventory.csv')
        with self.client.session_transaction() as cookie:
            self.assertNotIn('access_token', cookie)

    def test_callback_from_other_browser_restores_originating_assessment(self):
        csrf = self.open_page()
        with self.client.session_transaction() as cookie:
            cookie['selected_rvtools_file'] = 'inventory.csv'
        with patch.object(self.manager, '_client', return_value='public-id'), patch('services.sdd_builder.open_browser'):
            self.client.post('/sdd-builder/connect', data={'csrf_token': csrf, 'browser': 'firefox', 'next': '/step4?tab=ocvs'})
        state = next(iter(self.manager.pending))
        external = self.app.test_client()
        with patch.object(self.manager, '_json', return_value={'access_token': 'secret-access', 'refresh_token': 'secret-refresh', 'token_type': 'Bearer', 'expires_in': 3600}), patch.object(self.manager, 'catalog'):
            response = external.get('/auth/callback', query_string={'state': state, 'code': 'valid-code'})
        self.assertEqual(response.status_code, 303)
        with external.session_transaction() as cookie:
            self.assertEqual(cookie['selected_rvtools_file'], 'inventory.csv')
            self.assertNotIn('access_token', cookie)
            self.assertNotIn('refresh_token', cookie)
        self.assertEqual(self.client.get('/sdd-builder/status').json['state'], 'connected')
        self.assertEqual(response.headers['Referrer-Policy'], 'no-referrer')
        self.assertIn('no-store', response.headers['Cache-Control'])

    def test_disconnect_clears_only_connection(self):
        csrf = self.open_page()
        with self.client.session_transaction() as cookie:
            cookie['selected_rvtools_file'] = 'inventory.csv'
            cookie['sdd_connection_id'] = 'a'
        self.manager.connections['a'] = {'state': 'connected', 'access_token': 'secret'}
        self.client.post('/sdd-builder/disconnect', data={'csrf_token': csrf})
        self.assertNotIn('a', self.manager.connections)
        with self.client.session_transaction() as cookie:
            self.assertEqual(cookie['selected_rvtools_file'], 'inventory.csv')


if __name__ == '__main__':
    unittest.main()
