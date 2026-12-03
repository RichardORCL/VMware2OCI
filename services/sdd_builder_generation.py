"""Generate official OCVS Word documents through SDD Builder TE."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import io
import json
import os
from pathlib import Path
import re
import secrets
import threading
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import Request
from uuid import uuid4
import zipfile
from xml.etree import ElementTree as ET

from flask import Blueprint, abort, flash, jsonify, redirect, render_template, request, send_file, session, url_for

from services.ocvs_sdd_adapter import normalize_sdd_configuration, readiness, snapshot_hash, validate_section, WIZARD_SECTIONS
from services.ocvs_sdd_review import invalidate_if_stale, review_content_hash
from services.sdd_builder import BASE, ConnectionError
from services.sdd_document_contract import (MAX_DOCX_BYTES, PRICING_NOTICE, COMMERCIAL_VALIDATION_NOTICE,
    document_instructions, project_review_items, document_review_items, validate_docx, build_document_answers)

ACTIVE = {'queued', 'starting', 'checking', 'processing', 'uncertain', 'download_pending'}
ID_PATTERN = re.compile(r'[0-9a-f]{32}')
TEMPLATE_URL = 'https://orahub.oci.oraclecorp.com/emea-workloadarchitecture/wad-snippets/-/tree/main/starter-packs/cloud-infrastructure/vmware/ocvs-migration'











def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def build_answers(snapshot, configuration, additional=''):
    """Keep every stored user reply verbatim, alongside calculated assessment data."""
    config = normalize_sdd_configuration(configuration)
    assessment = deepcopy(snapshot)
    if not config['section_flags'].get('include_pricing'):
        assessment.pop('commercial', None)
        for cluster in assessment.get('target_clusters', []):
            cluster.pop('monthly_cost', None)
    details = {key: deepcopy(configuration.get(key, config[key])) for key in (
        'customer_document', 'business', 'network', 'security', 'operations', 'delivery', 'section_flags')}
    return build_document_answers(assessment, details, additional, bool(config['section_flags'].get('include_pricing')))


def valid_download_url(value):
    try:
        parts = urlsplit(str(value or ''))
        host = (parts.hostname or '').lower()
        allowed = host == urlsplit(BASE).hostname or bool(re.fullmatch(
            r'(?:[a-z0-9-]+\.)?objectstorage\.[a-z0-9-]+\.(?:oraclecloud\.com|oci\.customer-oci\.com)', host))
        return parts.scheme == 'https' and parts.port in (None, 443) and not parts.username and not parts.password and allowed
    except ValueError:
        return False




class RemoteGenerationStore:
    def __init__(self, root, connection):
        self.root = root
        self.connection = connection
        self.lock = threading.RLock()
        self.running = set()

    def directory(self, job_id, create=False):
        if not ID_PATTERN.fullmatch(str(job_id)):
            raise ValueError('Invalid generation reference.')
        root = Path(self.root())
        if root.is_symlink():
            raise ValueError('The document store cannot be a symbolic link.')
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        directory = root / job_id
        if directory.is_symlink():
            raise ValueError('The document location is invalid.')
        if create:
            directory.mkdir(mode=0o700, exist_ok=False)
        return directory

    def _write(self, path, data):
        temp = path.with_name('.' + path.name + '.' + uuid4().hex)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, 'wb') as output:
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temp, path)
        finally:
            temp.unlink(missing_ok=True)

    def save(self, job):
        with self.lock:
            job['updated_at'] = now()
            self._write(self.directory(job['id']) / 'job.json', json.dumps(job, ensure_ascii=False, indent=2).encode())

    def read(self, job_id):
        try:
            job = json.loads((self.directory(job_id) / 'job.json').read_text())
            if job.get('id') != job_id:
                raise ValueError()
            return job
        except (OSError, ValueError, AttributeError):
            raise ValueError('This generation could not be found.') from None

    def create(self, snapshot, config, opportunity_id, additional, template):
        answers = build_answers(snapshot, config, additional)
        arguments = {'template_id': template['id'], 'opportunity_id': opportunity_id, 'answers': answers}
        fingerprint = hashlib.sha256(json.dumps(arguments, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        job_id = uuid4().hex
        self.directory(job_id, create=True)
        filename = re.sub(r'[^A-Za-z0-9_.-]+', '_', config['customer_document'].get('customer_legal_name') or 'Customer')[:80] + '_OCVS_SDD.docx'
        job = {'id': job_id, 'state': 'queued', 'created_at': now(), 'fingerprint': fingerprint,
            'content_hash': review_content_hash(snapshot, config), 'assessment_id': snapshot.get('assessment_id'),
            'opportunity_id': opportunity_id, 'template_id': template['id'], 'template_name': template['name'],
            'template_url': TEMPLATE_URL, 'filename': filename, 'document_version': config['customer_document']['version']}
        self._write(self.directory(job_id) / 'request.json', json.dumps(arguments, ensure_ascii=False).encode())
        self.save(job)
        return job

    def public(self, job):
        return {key: job.get(key) for key in ('id', 'state', 'created_at', 'updated_at', 'filename', 'template_name', 'message', 'review_items')}

    def interrupted(self, job):
        with self.lock:
            job = self.read(job['id'])
            if job['state'] in {'queued', 'starting', 'checking'} and job['id'] not in self.running:
                job['state'] = 'processing' if job.get('generation_id') else 'uncertain'
                job['message'] = 'The application restarted during this request. Check progress if a generation reference is available; do not submit the same document again automatically.'
                self.save(job)
        return job

    def download(self, url):
        for _ in range(4):
            if not valid_download_url(url):
                raise ValueError('The service returned an unsupported download address.')
            try:
                # Signed storage links are fetched without forwarding OAuth credentials.
                with self.connection.opener.open(Request(url, headers={'Accept': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'}), timeout=30) as response:
                    data = response.read(MAX_DOCX_BYTES + 1)
                validate_docx(data)
                return data
            except HTTPError as error:
                if error.code in (301, 302, 303, 307, 308) and error.headers.get('Location'):
                    url = urljoin(url, error.headers['Location'])
                    continue
                raise ValueError('The Word download is unavailable or its link has expired.') from None
            except (URLError, TimeoutError, OSError):
                raise ValueError('The Word download could not be completed. Check your connection and retry the download.') from None
        raise ValueError('The download returned too many redirects.')

    def finish(self, job, result):
        state = result.get('status')
        if result.get('generation_id'):
            job['generation_id'] = str(result['generation_id'])
        if state == 'processing':
            job['state'] = 'processing' if job.get('generation_id') else 'uncertain'
            job['message'] = 'SDD Builder TE is preparing your document. Check progress in one or two minutes.'
        elif state == 'completed':
            if not result.get('download_url'):
                raise ValueError('The service completed the document without returning a download address.')
            job['download_url'] = str(result['download_url'])
            job['link_expires_at'] = result.get('expires_at')
            job['state'] = 'download_pending'
            self.save(job)
            self.cache_document(job)
        elif state in {'needs_opportunity_id', 'needs_answers', 'needs_template_id'}:
            job['state'] = 'needs_attention'
            job['message'] = {'needs_opportunity_id': 'SDD Builder TE requires a valid Sales Cloud Opportunity ID.',
                'needs_answers': 'SDD Builder TE requires more project information.', 'needs_template_id': 'Reconnect to load the OCVS template again.'}[state]
        elif state == 'failed':
            job.update(state='failed', message='SDD Builder TE could not generate this document. Review the project information before starting a new request.')
        else:
            raise ValueError('The service returned an unrecognized generation status.')
        self.save(job)

    def cache_document(self, job):
        data = self.download(job.get('download_url'))
        job['review_items'] = document_review_items(data)
        self._write(self.directory(job['id']) / 'document.docx', data)
        job.update(state='completed', document_sha256=hashlib.sha256(data).hexdigest(), document_size=len(data),
            message='Your Word document is ready. A copy is stored locally with this generation.')
        job.pop('download_url', None)

    def artifact(self, job):
        if job.get('state') != 'completed':
            raise ValueError('The Word document is not ready yet.')
        try:
            data = (self.directory(job['id']) / 'document.docx').read_bytes()
        except OSError:
            raise ValueError('The local Word document could not be found.') from None
        if hashlib.sha256(data).hexdigest() != job.get('document_sha256'):
            raise ValueError('The local Word document failed its integrity check.')
        validate_docx(data)
        return data

    def run(self, job_id, connection_id, check=False):
        job = self.read(job_id)
        starting = not check
        try:
            if check and job['state'] == 'download_pending':
                self.cache_document(job)
                self.save(job)
                return
            job['state'] = 'checking' if check else 'starting'
            self.save(job)
            if check:
                result = self.connection.call_tool(connection_id, 'checkGenerationStatus', {'generation_id': job['generation_id']})
            else:
                arguments = json.loads((self.directory(job_id) / 'request.json').read_text())
                # This follows the service's template -> questions -> generation flow.
                self.connection.call_tool(connection_id, 'getTemplateQuestions', {'template_id': arguments['template_id']})
                job['submitted_at'] = now()
                self.save(job)
                result = self.connection.call_tool(connection_id, 'generateDocumentSingleCall', arguments)
            self.finish(job, result)
        except (ConnectionError, ValueError, OSError, KeyError):
            if job.get('state') == 'download_pending':
                job['message'] = 'The document is generated, but its download failed. Retry the download without generating another document.'
            elif job.get('generation_id'):
                job.update(state='processing', message='The progress check failed. You can check again without starting another generation.')
            elif starting and job.get('submitted_at'):
                job.update(state='uncertain', message='The request may have reached SDD Builder TE, but no generation reference was received. Do not automatically submit it again; check with the service owner.')
            else:
                job.update(state='failed', message='The request could not be prepared. Check your connection to SDD Builder TE and try again.')
            self.save(job)
        finally:
            with self.lock:
                self.running.discard(job_id)

    def start(self, job_id, connection_id, check=False):
        with self.lock:
            if job_id in self.running:
                return
            self.running.add(job_id)
        worker = threading.Thread(target=self.run, args=(job_id, connection_id, check), daemon=True)
        worker.start()


def register_remote_generation(app, workspace_context, state_load, state_save, snapshot_current, scenario, root):
    connection = app.extensions['sdd_builder']
    store = RemoteGenerationStore(root, connection)
    app.extensions['sdd_generation'] = store
    bp = Blueprint('sdd_generation', __name__)

    def guard(post=False):
        if request.remote_addr not in ('127.0.0.1', '::1') or urlsplit(request.host_url).hostname not in ('127.0.0.1', 'localhost', '::1'):
            abort(403)
        if str((scenario() or {}).get('id')) != 'ocvs':
            abort(403)
        if post:
            token = session.get('sdd_builder_csrf', '')
            if not token or not secrets.compare_digest(request.form.get('csrf_token', ''), token):
                abort(400)

    def context(state):
        snapshot, _ = snapshot_current()
        config = normalize_sdd_configuration(state.get('sdd_configuration'))
        errors = []
        gaps = []
        if not snapshot:
            errors.append('Open a saved OCVS sizing result before generating the SDD.')
            return {}, config, errors, gaps
        config['source_snapshot_hash'] = snapshot_hash(snapshot)
        config['source_step4_updated_at'] = snapshot.get('source_step4_updated_at', '')
        config['source_assessment_id'] = snapshot.get('assessment_id', '')
        config, _ = invalidate_if_stale(config, snapshot)
        validation = readiness(snapshot, config, scenario_id='ocvs')
        form_errors = {error for section in WIZARD_SECTIONS[:-1] for error in validate_section(section, config)['errors']}
        errors.extend(error for error in validation['blocking_errors'] if error not in form_errors)
        gaps.extend(sorted(form_errors))
        return snapshot, config, errors, gaps

    def job_for_session(job_id):
        state = state_load()
        if job_id not in state.get('sdd_builder_jobs', []):
            abort(404)
        try:
            return store.interrupted(store.read(job_id))
        except ValueError:
            abort(404)

    def page_context(**values):
        result = workspace_context('results', readiness={}, **values)
        result.update(workspace_connection_page=True, workspace_previous_url=None, workspace_continue_url=None)
        return result

    @bp.get('/step4/sdd/builder')
    def preview():
        guard()
        session.setdefault('sdd_builder_csrf', secrets.token_urlsafe(32))
        state = state_load()
        snapshot, config, errors, gaps = context(state)
        status = connection.status(session.get('sdd_connection_id'))
        if status['state'] != 'connected' or not status.get('ocvs_template'):
            errors.append('Connect to SDD Builder TE to load the OCVS template.')
        form = state.get('sdd_builder_form', {})
        additional = str(form.get('additional', config.get('sdd_builder_additional', '')))
        gaps.extend(project_review_items(config, additional))
        try:
            answers = build_answers(snapshot, config, additional)
        except ValueError as error:
            errors.append(str(error))
            answers = 'The request is too large. No project information has been sent.'
        return render_template('sdd_builder_generate.html', **page_context(
            snapshot=snapshot, config=config, errors=errors, gaps=gaps, additional=additional,
            answers=answers, preview_hash=review_content_hash(snapshot, config),
            csrf_token=session['sdd_builder_csrf'], template=status.get('ocvs_template'),
            opportunity_id=form.get('opportunity_id', config['customer_document'].get('opportunity_id', '')),
            job_ids=state.get('sdd_builder_jobs', [])))

    @bp.post('/step4/sdd/builder/generate')
    def generate():
        guard(post=True)
        state = state_load()
        snapshot, config, errors, gaps = context(state)
        if request.form.get('preview_hash') != review_content_hash(snapshot, config):
            errors.append('The assessment changed while you were reviewing it. Review the updated summary before generating.')
        opportunity = str(request.form.get('opportunity_id', '')).strip()
        if not opportunity or len(opportunity) > 128 or any(ord(char) < 32 for char in opportunity):
            errors.append('Enter your Sales Cloud Opportunity ID. It is required by SDD Builder TE.')
        status = connection.status(session.get('sdd_connection_id'))
        template = status.get('ocvs_template')
        if status['state'] != 'connected' or not template or not isinstance(template.get('id'), int):
            errors.append('Connect to SDD Builder TE first.')
        additional = str(request.form.get('additional', '')).replace('\r\n', '\n')
        gaps.extend(project_review_items(config, additional))
        if gaps and request.form.get('accept_partial') != '1':
            errors.append('Complete the missing project details or confirm that you want a draft with details still to be confirmed.')
        state['sdd_builder_form'] = {'opportunity_id': opportunity, 'additional': additional}
        if errors:
            state_save(state)
            flash(errors[0], 'error')
            return redirect(url_for('sdd_generation.preview')), 303
        config['customer_document']['opportunity_id'] = opportunity
        config['sdd_builder_additional'] = additional
        config, _ = invalidate_if_stale(config, snapshot)
        state.update(sdd_configuration=config, sdd_source_snapshot=snapshot)
        try:
            arguments = {'template_id': template['id'], 'opportunity_id': opportunity, 'answers': build_answers(snapshot, config, additional)}
        except ValueError as error:
            state_save(state)
            flash(str(error), 'error')
            return redirect(url_for('sdd_generation.preview')), 303
        fingerprint = hashlib.sha256(json.dumps(arguments, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        with store.lock:
            for job_id in state.get('sdd_builder_jobs', []):
                try:
                    existing = store.read(job_id)
                    if existing.get('fingerprint') == fingerprint and existing['state'] in ACTIVE | {'completed'}:
                        state['sdd_builder_latest_job'] = job_id
                        state_save(state)
                        return redirect(url_for('sdd_generation.job_page', job_id=job_id)), 303
                except ValueError:
                    continue
            job = store.create(snapshot, config, opportunity, additional, template)
            state.setdefault('sdd_builder_jobs', []).append(job['id'])
            state['sdd_builder_latest_job'] = job['id']
            state_save(state)
            store.start(job['id'], session.get('sdd_connection_id'))
        return redirect(url_for('sdd_generation.job_page', job_id=job['id'])), 303

    @bp.get('/step4/sdd/builder/jobs/<job_id>')
    def job_page(job_id):
        guard()
        session.setdefault('sdd_builder_csrf', secrets.token_urlsafe(32))
        job = job_for_session(job_id)
        return render_template('sdd_builder_job.html', **page_context(job=store.public(job),
            csrf_token=session['sdd_builder_csrf'], template_url=TEMPLATE_URL))

    @bp.get('/step4/sdd/builder/jobs/<job_id>/status')
    def job_status(job_id):
        guard()
        return jsonify(store.public(job_for_session(job_id)))

    @bp.post('/step4/sdd/builder/jobs/<job_id>/check')
    def job_check(job_id):
        guard(post=True)
        job = job_for_session(job_id)
        if job['state'] in {'processing', 'download_pending'}:
            if job['state'] != 'download_pending' and not job.get('generation_id'):
                abort(409)
            store.start(job_id, session.get('sdd_connection_id'), check=True)
        return redirect(url_for('sdd_generation.job_page', job_id=job_id)), 303

    @bp.get('/step4/sdd/builder/jobs/<job_id>/word')
    def word(job_id):
        guard()
        job = job_for_session(job_id)
        try:
            data = store.artifact(job)
        except ValueError as error:
            flash(str(error), 'error')
            return redirect(url_for('sdd_generation.job_page', job_id=job_id)), 303
        return send_file(io.BytesIO(data), as_attachment=True, download_name=job['filename'],
            mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document', max_age=0)

    @bp.after_request
    def private(response):
        response.headers['Cache-Control'] = 'no-store'
        response.headers['Referrer-Policy'] = 'no-referrer'
        return response

    app.register_blueprint(bp)
    return store
