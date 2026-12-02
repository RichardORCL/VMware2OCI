"""Local OAuth connection to SDD Builder TE. Credentials never enter assessments."""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
from pathlib import Path
import secrets
import ssl
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener
import webbrowser

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, session, url_for

BASE = 'https://j7mbdjiupacpln57aetfbo6qsm.apigateway.us-chicago-1.oci.customer-oci.com'
SCOPES = 'openid ' + ' '.join(BASE + name for name in ('read', 'write', 'generate'))


class ConnectionError(Exception):
    """A safe, user-facing connection failure; never include remote bodies."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def safe_return(value):
    value = str(value or '/')
    if not value.startswith('/') or value.startswith('//') or any(c in value for c in ('\\', '\r', '\n')):
        return '/'
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc or parsed.path.startswith(('/auth/', '/sdd-builder')):
        return '/'
    return parsed.path + ('?' + parsed.query if parsed.query else '')


def open_browser(browser, url):
    """Use the user's installed browser, including its enterprise certificates."""
    if browser not in ('default', 'firefox', 'safari', 'chrome'):
        raise ConnectionError('Choose an available browser.')
    if sys.platform == 'darwin' and browser != 'default':
        names = {'firefox': 'Firefox', 'safari': 'Safari', 'chrome': 'Google Chrome'}
        if subprocess.run(['open', '-a', names[browser], url], capture_output=True, timeout=10).returncode:
            raise ConnectionError('That browser could not be opened. Choose your default browser or another installed browser.')
    else:
        controller = webbrowser if browser == 'default' else webbrowser.get(browser)
        if not controller.open(url, new=2):
            raise ConnectionError('The browser could not be opened. Choose another installed browser.')


class SDDBuilderConnection:
    def __init__(self, client_path):
        self.client_path = client_path
        self.connections = {}
        self.pending = {}
        self.launches = {}
        self.lock = threading.RLock()
        self.opener = build_opener(_NoRedirect(), HTTPSHandler(context=ssl.create_default_context()))

    def _http(self, path, body=None, headers=None, form=False, timeout=20):
        headers = dict(headers or {})
        if body is not None:
            body = (urlencode(body) if form else json.dumps(body)).encode()
            headers['Content-Type'] = 'application/x-www-form-urlencoded' if form else 'application/json'
        req = Request(BASE + path, data=body, headers=headers)
        try:
            with self.opener.open(req, timeout=timeout) as response:
                raw = response.read(2_000_001)
                if len(raw) > 2_000_000:
                    raise ConnectionError('The service returned an unexpectedly large response.')
                return dict(response.headers), raw
        except HTTPError as error:
            if error.code in (401, 403):
                raise ConnectionError('The service refused access. Reconnect to SDD Builder TE and approve the requested permissions.') from None
            raise ConnectionError('SDD Builder TE is temporarily unavailable. Please try again.') from None
        except (URLError, TimeoutError, OSError):
            raise ConnectionError('SDD Builder TE could not be reached. Check your connection, VPN or proxy and try again.') from None

    def _json(self, path, body=None, form=False):
        _, raw = self._http(path, body, {'Accept': 'application/json'}, form)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise ValueError()
            return data
        except (ValueError, UnicodeError):
            raise ConnectionError('The service returned an invalid response. Please try again.') from None

    def _client(self, callback):
        path = Path(self.client_path())
        try:
            cached = json.loads(path.read_text())
            if cached.get('redirect_uri') == callback and cached.get('client_id'):
                return cached['client_id']
        except (OSError, ValueError, AttributeError):
            pass
        data = self._json('/mcp/register', {
            'client_name': 'VMware2OCI', 'application_type': 'native',
            'redirect_uris': [callback], 'grant_types': ['authorization_code', 'refresh_token'],
            'response_types': ['code'], 'token_endpoint_auth_method': 'none',
        })
        if not data.get('client_id') or data.get('client_secret') or data.get('token_endpoint_auth_method') != 'none' or callback not in data.get('redirect_uris', []):
            raise ConnectionError('The service did not accept a local application without a client secret.')
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(path.name + '.' + secrets.token_hex(8) + '.tmp')
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'w') as output:
                json.dump({'client_id': data['client_id'], 'redirect_uri': callback}, output)
            os.replace(temp, path)
        except OSError:
            raise ConnectionError('The local connection settings could not be saved.') from None
        return data['client_id']

    def _prune(self):
        now = time.monotonic()
        for store in (self.pending, self.launches):
            for key, value in list(store.items()):
                if value['deadline'] < now:
                    del store[key]

    def begin(self, connection_id, callback, return_to, snapshot):
        with self.lock:
            self._prune()
            client_id = self._client(callback)
            verifier = secrets.token_urlsafe(48)
            state = secrets.token_urlsafe(32)
            launch_id = secrets.token_urlsafe(32)
            # A new attempt invalidates earlier attempts for the same local session.
            for key, value in list(self.pending.items()):
                if value['connection_id'] == connection_id:
                    del self.pending[key]
            self.pending[state] = {'connection_id': connection_id, 'client_id': client_id,
                'callback': callback, 'return_to': safe_return(return_to), 'snapshot': dict(snapshot),
                'verifier': verifier, 'deadline': time.monotonic() + 900}
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            query = urlencode({'client_id': client_id, 'redirect_uri': callback, 'response_type': 'code',
                'scope': SCOPES, 'state': state, 'code_challenge': challenge, 'code_challenge_method': 'S256',
                'resource': BASE + '/mcp'})
            self.launches[launch_id] = {'url': BASE + '/mcp/authorize?' + query, 'deadline': time.monotonic() + 120}
            self.connections[connection_id] = {'state': 'waiting', 'return_to': safe_return(return_to), 'deadline': time.monotonic() + 900}
            return launch_id

    def launch(self, launch_id):
        with self.lock:
            self._prune()
            item = self.launches.pop(launch_id, None)
            if not item:
                raise ConnectionError('This connection link has expired. Start the connection again.')
            return item['url']

    def _set_tokens(self, connection, data):
        if not isinstance(data.get('access_token'), str) or not data['access_token'] or str(data.get('token_type', '')).lower() != 'bearer':
            raise ConnectionError('The service did not return a valid access token.')
        try:
            lifetime = float(data.get('expires_in', 300))
            if not math.isfinite(lifetime) or lifetime <= 0:
                raise ValueError()
        except (TypeError, ValueError):
            raise ConnectionError('The service returned an invalid token lifetime.') from None
        connection['access_token'] = data['access_token']
        if data.get('refresh_token'):
            connection['refresh_token'] = data['refresh_token']
        connection.update(expires_at=time.monotonic() + lifetime, state='connected')

    def complete(self, args):
        with self.lock:
            self._prune()
            flow = self.pending.pop(args.get('state', ''), None)
            if not flow:
                raise ConnectionError('The connection has expired or this return link has already been used. Please reconnect.')
            connection = self.connections[flow['connection_id']]
            try:
                if args.get('iss') and args['iss'] != BASE + '/mcp':
                    raise ConnectionError('The authentication provider could not be verified.')
                if args.get('error') or not args.get('code'):
                    raise ConnectionError('Connection was cancelled or refused. Your assessment is unchanged.')
                data = self._json('/mcp/token', {'grant_type': 'authorization_code', 'code': args['code'],
                    'client_id': flow['client_id'], 'redirect_uri': flow['callback'],
                    'code_verifier': flow['verifier'], 'resource': BASE + '/mcp'}, form=True)
                self._set_tokens(connection, data)
                connection['client_id'] = flow['client_id']
                self.catalog(flow['connection_id'])
            except ConnectionError as error:
                connection['state'] = 'error'
                connection['message'] = str(error)
            return flow

    def _access_token(self, connection):
        if connection.get('expires_at', 0) <= time.monotonic() + 45:
            if not connection.get('refresh_token'):
                connection.update(state='expired')
                raise ConnectionError('Your connection has expired. Please reconnect to SDD Builder TE.')
            try:
                data = self._json('/mcp/token', {'grant_type': 'refresh_token',
                    'refresh_token': connection['refresh_token'], 'client_id': connection['client_id'],
                    'resource': BASE + '/mcp'}, form=True)
                self._set_tokens(connection, data)
            except ConnectionError:
                connection.clear()
                connection['state'] = 'expired'
                raise
        return connection['access_token']

    def _rpc(self, body, headers, timeout=20):
        response_headers, raw = self._http('/mcp/', body, headers, timeout=timeout)
        sid = next((v for k, v in response_headers.items() if k.lower() == 'mcp-session-id'), None)
        if sid:
            headers['Mcp-Session-Id'] = sid
        if 'id' not in body:
            return {}
        try:
            text = raw.decode()
            if text.lstrip().startswith('{'):
                items = [json.loads(text)]
            else:
                items = []
                for event in text.replace('\r\n', '\n').split('\n\n'):
                    lines = [line[5:].lstrip() for line in event.splitlines() if line.startswith('data:')]
                    if lines:
                        items.append(json.loads('\n'.join(lines)))
            response = next(item for item in items if item.get('id') == body['id'])
            if 'error' in response or not isinstance(response.get('result'), dict):
                raise ValueError()
            return response['result']
        except (ValueError, UnicodeError, StopIteration, AttributeError, TypeError):
            raise ConnectionError('The service returned an invalid response to this request.') from None

    def call_tool(self, connection_id, name, arguments):
        allowed = {'getTemplates', 'getTemplateQuestions', 'generateDocumentSingleCall', 'checkGenerationStatus'}
        if name not in allowed:
            raise ConnectionError('This SDD Builder TE operation is not supported.')
        with self.lock:
            connection = self.connections.get(connection_id, {})
            if not connection.get('access_token'):
                raise ConnectionError('Connect to SDD Builder TE first.')
            token = self._access_token(connection)
        headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream'}
        init = self._rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
            'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'VMware2OCI', 'version': '1.0'}}}, headers)
        headers['MCP-Protocol-Version'] = init.get('protocolVersion', '2025-06-18')
        self._rpc({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, headers)
        listing = self._rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, headers)
        canonical = name.lower().replace('_', '')
        tool = next((item for item in listing.get('tools', []) if item.get('name', '').lower().replace('_', '') == canonical), None)
        if not tool:
            raise ConnectionError('The requested operation is unavailable on SDD Builder TE.')
        timeout = 90 if name == 'generateDocumentSingleCall' else 30
        result = self._rpc({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {
            'name': tool['name'], 'arguments': arguments}}, headers, timeout=timeout)
        if result.get('isError'):
            raise ConnectionError('SDD Builder TE could not complete this request. Check the connection and supplied project details.')
        data = result.get('structuredContent')
        if not isinstance(data, dict):
            try:
                data = json.loads(next(item['text'] for item in result.get('content', []) if item.get('type') == 'text'))
            except (ValueError, StopIteration, KeyError):
                raise ConnectionError('SDD Builder TE returned an invalid result.') from None
        if not isinstance(data, dict):
            raise ConnectionError('SDD Builder TE returned an invalid result.')
        return data

    def catalog(self, connection_id):
        with self.lock:
            connection = self.connections.get(connection_id, {})
            if not connection.get('access_token'):
                raise ConnectionError('Connect to SDD Builder TE first.')
            token = self._access_token(connection)
            headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream'}
            init = self._rpc({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                'protocolVersion': '2025-06-18', 'capabilities': {}, 'clientInfo': {'name': 'VMware2OCI', 'version': '1.0'}}}, headers)
            headers['MCP-Protocol-Version'] = init.get('protocolVersion', '2025-06-18')
            self._rpc({'jsonrpc': '2.0', 'method': 'notifications/initialized'}, headers)
            listing = self._rpc({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'}, headers)
            tool = next((t for t in listing.get('tools', []) if t.get('name', '').lower().replace('_', '') == 'gettemplates'), None)
            if not tool:
                raise ConnectionError('The template catalogue is not available on this service.')
            result = self._rpc({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': tool['name'], 'arguments': {}}}, headers)
            if result.get('isError'):
                raise ConnectionError('The service could not read the template catalogue. Please reconnect or try again.')
            data = result.get('structuredContent')
            if not isinstance(data, dict) or not isinstance(data.get('templates'), list):
                try:
                    data = json.loads(next(item['text'] for item in result.get('content', []) if item.get('type') == 'text'))
                except (ValueError, StopIteration, KeyError):
                    raise ConnectionError('The service returned an invalid template catalogue.') from None
            if not isinstance(data, dict) or not isinstance(data.get('templates'), list):
                raise ConnectionError('The service returned an invalid template catalogue.')
            ocvs = next((t for t in data['templates'] if isinstance(t, dict) and 'ocvs-migration' in str(t.get('category', '')).lower()), None)
            connection.update(state='connected', catalog_ready=True, template_count=len(data['templates']),
                ocvs_template={'id': ocvs.get('id'), 'name': str(ocvs.get('name', ''))} if ocvs else None)
            connection.pop('message', None)
            return self.status(connection_id)

    def status(self, connection_id):
        with self.lock:
            item = self.connections.get(connection_id, {})
            state = item.get('state', 'disconnected')
            if state == 'waiting' and item.get('deadline', 0) < time.monotonic():
                state = 'expired'
            if state == 'connected' and item.get('expires_at', 0) <= time.monotonic() and not item.get('refresh_token'):
                state = 'expired'
            return {'state': state, 'catalog_ready': bool(item.get('catalog_ready')) and state == 'connected',
                'template_count': item.get('template_count', 0), 'ocvs_template': item.get('ocvs_template'),
                'message': item.get('message', ''), 'return_to': safe_return(item.get('return_to', '/'))}

    def disconnect(self, connection_id):
        with self.lock:
            self.connections.pop(connection_id, None)
            for key, item in list(self.pending.items()):
                if item['connection_id'] == connection_id:
                    del self.pending[key]


def register_sdd_builder(app, workspace_context, client_path):
    manager = SDDBuilderConnection(client_path)
    app.extensions['sdd_builder'] = manager
    bp = Blueprint('sdd_builder', __name__)

    def local_only():
        try:
            parts = urlsplit(request.host_url)
            if parts.hostname not in ('127.0.0.1', 'localhost', '::1') or request.remote_addr not in ('127.0.0.1', '::1'):
                abort(403)
            _ = parts.port
        except ValueError:
            abort(400)

    def csrf():
        expected = session.get('sdd_builder_csrf', '')
        if not expected or not secrets.compare_digest(request.form.get('csrf_token', ''), expected):
            abort(400)

    def connection_id():
        if not session.get('sdd_connection_id'):
            session['sdd_connection_id'] = secrets.token_urlsafe(32)
        return session['sdd_connection_id']

    @app.context_processor
    def connection_context():
        return {'sdd_builder_status': manager.status(session.get('sdd_connection_id'))}

    @bp.get('/sdd-builder')
    def page():
        local_only()
        session.setdefault('sdd_builder_csrf', secrets.token_urlsafe(32))
        status = manager.status(session.get('sdd_connection_id'))
        return_to = safe_return(request.args.get('next', status['return_to']))
        stage = 'results' if return_to.startswith(('/step4', '/scenario')) else 'scenarios' if return_to.startswith('/step3') else 'inventory' if return_to.startswith('/step2') else 'setup'
        context = workspace_context(stage, readiness={}, connection=status, return_to=return_to, csrf_token=session['sdd_builder_csrf'])
        context.update(workspace_connection_page=True, workspace_previous_url=None, workspace_continue_url=None)
        return render_template('sdd_builder.html', **context)

    @bp.get('/sdd-builder/status')
    def status():
        local_only()
        return jsonify(manager.status(session.get('sdd_connection_id')))

    @bp.post('/sdd-builder/connect')
    def connect():
        local_only()
        csrf()
        return_to = safe_return(request.form.get('next', '/'))
        browser = request.form.get('browser', 'default')
        if browser not in ('default', 'firefox', 'safari', 'chrome'):
            abort(400)
        try:
            callback = request.host_url.rstrip('/') + '/auth/callback'
            launch_id = manager.begin(connection_id(), callback, return_to, dict(session))
            launch_url = request.host_url.rstrip('/') + url_for('sdd_builder.launch', launch_id=launch_id)
            open_browser(browser, launch_url)
            flash('Complete the Oracle connection in your browser. This page will update when you return.', 'info')
        except (ConnectionError, OSError, subprocess.TimeoutExpired, webbrowser.Error):
            manager.disconnect(session.get('sdd_connection_id'))
            flash('The connection could not be started. Check your network and selected browser, then try again.', 'error')
        return redirect(url_for('sdd_builder.page', next=return_to)), 303

    @bp.get('/sdd-builder/launch/<launch_id>')
    def launch(launch_id):
        local_only()
        try:
            return redirect(manager.launch(launch_id))
        except ConnectionError as error:
            flash(str(error), 'error')
            return redirect(url_for('sdd_builder.page')), 303

    @bp.get('/auth/callback')
    def callback():
        local_only()
        try:
            flow = manager.complete(request.args)
            # Continue the originating assessment even when OAuth uses another browser.
            session.clear()
            session.update(flow['snapshot'])
            session['sdd_connection_id'] = flow['connection_id']
            status = manager.status(flow['connection_id'])
            if status['state'] == 'connected':
                flash('Connected to SDD Builder TE. The template catalogue is available.', 'success')
            else:
                flash(status['message'] or 'Connection could not be completed. Please reconnect.', 'error')
            return redirect(url_for('sdd_builder.page', next=flow['return_to'])), 303
        except ConnectionError as error:
            flash(str(error), 'error')
            return redirect(url_for('sdd_builder.page')), 303

    @bp.post('/sdd-builder/check')
    def check():
        local_only()
        csrf()
        try:
            manager.catalog(session.get('sdd_connection_id'))
            flash('Connection checked. The template catalogue is available.', 'success')
        except ConnectionError as error:
            flash(str(error), 'error')
        return redirect(url_for('sdd_builder.page', next=safe_return(request.form.get('next')))), 303

    @bp.post('/sdd-builder/disconnect')
    def disconnect():
        local_only()
        csrf()
        manager.disconnect(session.get('sdd_connection_id'))
        session.pop('sdd_connection_id', None)
        flash('Disconnected from SDD Builder TE on this application.', 'success')
        return redirect(url_for('sdd_builder.page', next=safe_return(request.form.get('next')))), 303

    @bp.after_request
    def private_response(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    app.register_blueprint(bp)


class OAuthSafeRequestHandler:
    """Resolve lazily so ordinary imports do not change application logging."""
    @staticmethod
    def build():
        from werkzeug.serving import WSGIRequestHandler
        class Handler(WSGIRequestHandler):
            def log_request(self, code='-', size='-'):
                self.log('info', '%s %s %s', self.command, self.path.split('?')[0], code)
        return Handler
