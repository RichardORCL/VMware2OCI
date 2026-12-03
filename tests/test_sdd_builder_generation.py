from __future__ import annotations

from copy import deepcopy
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from docx import Document
from flask import Flask, session
from jinja2 import ChoiceLoader, DictLoader, FileSystemLoader

from services.sdd_builder import ConnectionError, SDDBuilderConnection
from services.sdd_builder_generation import RemoteGenerationStore, build_answers, document_review_items, project_review_items, register_remote_generation, valid_download_url, validate_docx
from services.ocvs_sdd_adapter import normalize_sdd_configuration
from tests.test_ocvs_sdd_flask_integration import source_and_config

URL = 'https://objectstorage.us-chicago-1.oraclecloud.com/p/fictional-test-link/n/test/b/test/o/test.docx'
TEMPLATE = {'id': 46, 'name': 'OCVS_SD_Template_v1.docx'}


def word_bytes():
    document = Document()
    document.add_paragraph('Fictional OCVS integration test')
    output = io.BytesIO()
    document.save(output)
    return output.getvalue()


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.connection = Mock()
        self.store = RemoteGenerationStore(lambda: Path(self.temp.name) / 'jobs', self.connection)
        self.snapshot, self.config = source_and_config()

    def job(self):
        return self.store.create(self.snapshot, self.config, 'MOCK-OPPORTUNITY', 'Verbatim additional details\nKeep this wording.', TEMPLATE)

    def test_all_project_details_are_preserved_without_credentials(self):
        self.config['business']['customer_business_context'] = 'Two  spaces\nand a newline.'
        text = build_answers(self.snapshot, self.config, 'Extra\twords\nexactly.')
        self.assertIn('Two  spaces\\nand a newline.', text)
        self.assertTrue(text.endswith('Extra\twords\nexactly.'))
        job = self.job()
        saved = json.loads((self.store.directory(job['id']) / 'request.json').read_text())
        self.assertEqual(saved['opportunity_id'], 'MOCK-OPPORTUNITY')
        self.assertNotIn('access_token', saved)
        self.assertFalse((self.store.directory(job['id']) / 'request.json').stat().st_mode & 0o077)

    def test_pricing_exclusion_is_respected(self):
        self.config['section_flags']['include_pricing'] = False
        data = json.loads(build_answers(self.snapshot, self.config))
        self.assertNotIn('commercial', data['assessment'])
        self.assertTrue(all('monthly_cost' not in row for row in data['assessment']['target_clusters']))
        self.assertIn('do not insert monetary amounts', data['document_instructions']['bom']['pricing'])

    def test_official_template_and_step4_data_are_preserved(self):
        original = deepcopy(self.snapshot)
        self.config['section_flags']['include_pricing'] = True
        data = json.loads(build_answers(self.snapshot, self.config))
        self.assertEqual(data['assessment'], original)
        self.assertEqual(self.snapshot, original)
        instructions = data['document_instructions']
        self.assertIn('do not replace or redesign', instructions['template_fidelity'])
        self.assertIn('do not choose a different shape', instructions['step4_consistency'])
        bom = instructions['bom']
        self.assertEqual(bom['notice_before_existing_table'], 'Indicative pricing — Account Owner validation required')
        self.assertIn('must not be reused directly', bom['commercial_validation_after_existing_table'])
        self.assertIn('Pending completion and validation', bom['commercial_validation_after_existing_table'])
        self.assertIn('never commercially validated', bom['pricing'])

    def test_oversized_answers_are_rejected_without_truncation(self):
        with self.assertRaises(ValueError):
            build_answers(self.snapshot, self.config, 'x' * 2_000_001)

    def test_content_instructions_preserve_styles_and_legal_notices(self):
        data = json.loads(build_answers(self.snapshot, self.config))
        rules = data['document_instructions']
        self.assertIn('including template blue text', rules['personalization'])
        self.assertIn('To be confirmed', rules['personalization'])
        self.assertIn('existing Executive Summary', rules['executive_summary'])
        self.assertIn('Do not automatically change template copyright', rules['dates_and_contents'])
        self.assertIn('Never fabricate page numbers', rules['dates_and_contents'])

    def test_test_values_are_flagged_without_changing_saved_inputs(self):
        self.config['business']['customer_business_context'] = 'TESTER'
        before = deepcopy(self.config)
        warnings = project_review_items(self.config)
        self.assertTrue(any('customer_business_context' in item for item in warnings))
        self.assertEqual(self.config, before)
        self.assertEqual(project_review_items({'network': {'details': 'Confirm the location of the latest test environment.'}}), [])

    def test_returned_document_audit_is_read_only_and_finds_empty_summary(self):
        document = Document()
        document.add_heading('Executive Summary', level=2)
        document.add_heading('Business Value', level=2)
        document.add_paragraph('A Company Making Everything uses ENV NAME at LOCATION.')
        document.add_paragraph('To be confirmed')
        document.sections[0].footer.paragraphs[0].text = 'Copyright © 2022 Oracle'
        output = io.BytesIO()
        document.save(output)
        data = output.getvalue()
        warnings = document_review_items(data)
        self.assertTrue(any('empty Executive Summary' in item for item in warnings))
        self.assertTrue(any('ENV NAME' in item for item in warnings))
        self.assertTrue(any('copyright dates' in item for item in warnings))
        self.assertTrue(any('indicative pricing notice' in item for item in warnings))
        self.assertEqual(data, output.getvalue())

    def test_populated_summary_is_not_reported_empty(self):
        document = Document()
        document.add_heading('Executive Summary', level=2)
        document.add_paragraph('Migrate the selected workloads to the saved OCVS design.')
        document.add_heading('Business Value', level=2)
        output = io.BytesIO()
        document.save(output)
        self.assertFalse(any('empty Executive Summary' in item for item in document_review_items(output.getvalue())))

    def test_processing_then_check_never_repeats_generation(self):
        job = self.job()
        def tool(_connection_id, name, args):
            if name == 'getTemplateQuestions':
                self.assertEqual(args, {'template_id': 46})
                return {'questions': []}
            if name == 'generateDocumentSingleCall':
                return {'status': 'processing', 'generation_id': 'server-reference'}
            self.assertEqual(name, 'checkGenerationStatus')
            self.assertEqual(args, {'generation_id': 'server-reference'})
            return {'status': 'completed', 'generation_id': 'server-reference', 'download_url': URL}
        self.connection.call_tool.side_effect = tool
        self.store.run(job['id'], 'connection')
        self.assertEqual(self.store.read(job['id'])['state'], 'processing')
        with patch.object(self.store, 'download', return_value=word_bytes()):
            self.store.run(job['id'], 'connection', check=True)
        result = self.store.read(job['id'])
        self.assertEqual(result['state'], 'completed')
        self.assertNotIn('download_url', result)
        self.assertTrue(result['review_items'])
        self.assertEqual(self.store.public(result)['review_items'], result['review_items'])
        validate_docx(self.store.artifact(result))
        names = [call.args[1] for call in self.connection.call_tool.call_args_list]
        self.assertEqual(names, ['getTemplateQuestions', 'generateDocumentSingleCall', 'checkGenerationStatus'])

    def test_timeout_after_submission_is_uncertain_and_not_retried(self):
        job = self.job()
        self.connection.call_tool.side_effect = [{}, ConnectionError('Timeout')]
        self.store.run(job['id'], 'connection')
        self.assertEqual(self.store.read(job['id'])['state'], 'uncertain')
        self.assertEqual(self.connection.call_tool.call_count, 2)

    def test_failure_before_submission_does_not_claim_generation_started(self):
        job = self.job()
        self.connection.call_tool.side_effect = ConnectionError('No token')
        self.store.run(job['id'], 'connection')
        result = self.store.read(job['id'])
        self.assertEqual(result['state'], 'failed')
        self.assertNotIn('submitted_at', result)

    def test_download_failure_retries_only_download(self):
        job = self.job()
        self.connection.call_tool.side_effect = [{}, {'status': 'completed', 'download_url': URL}]
        with patch.object(self.store, 'download', side_effect=ValueError('Network')):
            self.store.run(job['id'], 'connection')
        self.assertEqual(self.store.read(job['id'])['state'], 'download_pending')
        with patch.object(self.store, 'download', return_value=word_bytes()):
            self.store.run(job['id'], 'connection', check=True)
        self.assertEqual(self.store.read(job['id'])['state'], 'completed')
        self.assertEqual(self.connection.call_tool.call_count, 2)

    def test_completed_docx_is_cached_and_checksum_checked(self):
        job = self.job()
        data = word_bytes()
        with patch.object(self.store, 'download', return_value=data):
            self.store.finish(job, {'status': 'completed', 'download_url': URL})
        self.assertEqual(self.store.artifact(self.store.read(job['id'])), data)
        (self.store.directory(job['id']) / 'document.docx').write_bytes(b'changed')
        with self.assertRaises(ValueError):
            self.store.artifact(self.store.read(job['id']))

    def test_storage_download_receives_no_oauth_header(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = word_bytes()
        self.connection.opener.open.return_value = response
        self.store.download(URL)
        outgoing = self.connection.opener.open.call_args.args[0]
        self.assertNotIn('Authorization', dict(outgoing.header_items()))

    def test_untrusted_download_urls_are_blocked_before_network(self):
        for url in ('http://127.0.0.1/test.docx', 'https://localhost/test.docx', 'https://outside.invalid/test.docx', 'https://objectstorage.us-chicago-1.oraclecloud.com.evil.invalid/file', 'https://user:password@objectstorage.us-chicago-1.oraclecloud.com/file'):
            self.assertFalse(valid_download_url(url))
            with self.assertRaises(ValueError):
                self.store.download(url)
        self.connection.opener.open.assert_not_called()

    def test_invalid_files_and_path_traversal_are_rejected(self):
        with self.assertRaises(ValueError):
            validate_docx(b'<html>not a word document</html>')
        with self.assertRaises(ValueError):
            self.store.directory('../other')

    def test_restart_does_not_repeat_uncertain_submission(self):
        job = self.job()
        result = self.store.interrupted(self.store.read(job['id']))
        self.assertEqual(result['state'], 'uncertain')
        self.connection.call_tool.assert_not_called()

    def test_signed_urls_and_server_references_are_not_public(self):
        job = self.job()
        job.update(download_url=URL, generation_id='private-reference')
        public = self.store.public(job)
        self.assertNotIn('download_url', public)
        self.assertNotIn('generation_id', public)
        self.assertNotIn('opportunity_id', public)

    def test_stale_status_read_does_not_overwrite_a_completed_job(self):
        job = self.job()
        stale = deepcopy(job)
        with patch.object(self.store, 'download', return_value=word_bytes()):
            self.store.finish(job, {'status': 'completed', 'download_url': URL})
        self.assertEqual(self.store.interrupted(stale)['state'], 'completed')


class RouteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.snapshot, self.config = source_and_config()
        self.state = {'sdd_configuration': self.config, 'sdd_source_snapshot': self.snapshot}
        self.scenario = {'id': 'ocvs'}
        self.app = Flask(__name__)
        self.app.config.update(TESTING=True, SECRET_KEY='generation-test-only')
        templates = Path(__file__).resolve().parents[1] / 'templates'
        self.app.jinja_loader = ChoiceLoader([DictLoader({'base.html': '{% block stage_content %}{% endblock %}'}), FileSystemLoader(str(templates))])
        for endpoint in ('step4', 'step4_sdd_configure', 'step4_sdd_review'):
            self.app.add_url_rule('/' + endpoint, endpoint, lambda: '')
        self.app.add_url_rule('/connection', 'sdd_builder.page', lambda: '')
        self.manager = Mock()
        self.manager.status.return_value = {'state': 'connected', 'ocvs_template': TEMPLATE}
        self.app.extensions['sdd_builder'] = self.manager
        self.app.context_processor(lambda: {'sdd_builder_status': self.manager.status.return_value})
        self.store = register_remote_generation(self.app, lambda _stage, **values: values,
            lambda: self.state, self.save, lambda: (deepcopy(self.snapshot), ''), lambda: self.scenario,
            lambda: Path(self.temp.name) / 'jobs')
        self.client = self.app.test_client()
        with self.client.session_transaction() as cookie:
            cookie.update(sdd_builder_csrf='csrf', sdd_connection_id='connection')

    def save(self, value):
        self.state = deepcopy(value)

    def form(self, **extra):
        self.client.get('/step4/sdd/builder')
        from services.ocvs_sdd_review import review_content_hash
        from services.ocvs_sdd_adapter import snapshot_hash
        config = normalize_sdd_configuration(self.state['sdd_configuration'])
        config.update(source_snapshot_hash=snapshot_hash(self.snapshot), source_step4_updated_at=self.snapshot['source_step4_updated_at'], source_assessment_id=self.snapshot['assessment_id'])
        return {'csrf_token': 'csrf', 'preview_hash': review_content_hash(self.snapshot, config),
            'opportunity_id': 'MOCK-OPPORTUNITY', 'additional': 'Verbatim text\nAnother line', 'accept_partial': '1', **extra}

    def generate(self, **extra):
        with patch.object(self.store, 'start'):
            response = self.client.post('/step4/sdd/builder/generate', data=self.form(**extra))
        return response

    def test_preview_reuses_scope_and_does_not_send_data(self):
        response = self.client.get('/step4/sdd/builder')
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'Sales Cloud Opportunity ID', response.data)
        self.assertIn(b'Generate with SDD Builder TE', response.data)
        self.manager.call_tool.assert_not_called()

    def test_preview_displays_possible_test_values_for_confirmation(self):
        self.state['sdd_configuration']['business']['customer_business_context'] = 'TESTER'
        response = self.client.get('/step4/sdd/builder')
        self.assertIn(b'Confirm possible test or template text', response.data)
        self.assertIn(b'accept_partial', response.data)

    def test_completed_job_displays_document_review_findings(self):
        self.generate()
        job_id = self.state['sdd_builder_jobs'][0]
        job = self.store.read(job_id)
        job.update(state='completed', review_items=['Complete the empty Executive Summary section.'])
        self.store.save(job)
        response = self.client.get('/step4/sdd/builder/jobs/' + job_id)
        self.assertIn(b'Review before customer delivery', response.data)
        self.assertIn(b'Complete the empty Executive Summary section.', response.data)

    def test_opportunity_is_required_and_never_invented(self):
        response = self.generate(opportunity_id='')
        self.assertEqual(response.status_code, 303)
        self.assertFalse(self.state.get('sdd_builder_jobs'))
        self.manager.call_tool.assert_not_called()

    def test_generation_requires_csrf_connection_and_current_preview(self):
        self.generate(csrf_token='wrong')
        self.assertFalse(self.state.get('sdd_builder_jobs'))
        response = self.generate(preview_hash='old-assessment')
        self.assertEqual(response.status_code, 303)
        self.assertFalse(self.state.get('sdd_builder_jobs'))
        self.manager.status.return_value = {'state': 'disconnected', 'ocvs_template': None}
        self.generate()
        self.assertFalse(self.state.get('sdd_builder_jobs'))

    def test_other_scenarios_are_rejected(self):
        self.scenario['id'] = 'compute'
        self.assertEqual(self.client.get('/step4/sdd/builder').status_code, 403)

    def test_creation_persists_opportunity_and_avoids_duplicate_submission(self):
        response = self.generate()
        self.assertEqual(response.status_code, 303)
        self.assertEqual(len(self.state['sdd_builder_jobs']), 1)
        self.assertEqual(self.state['sdd_configuration']['customer_document']['opportunity_id'], 'MOCK-OPPORTUNITY')
        self.assertEqual(self.state['sdd_configuration']['sdd_builder_additional'], 'Verbatim text\nAnother line')
        self.generate()
        self.assertEqual(len(self.state['sdd_builder_jobs']), 1)

    def test_job_ownership_and_checks_are_local_until_explicit_post(self):
        self.generate()
        job_id = self.state['sdd_builder_jobs'][0]
        self.assertEqual(self.client.get('/step4/sdd/builder/jobs/' + job_id).status_code, 200)
        self.assertEqual(self.client.get('/step4/sdd/builder/jobs/' + job_id + '/status').status_code, 200)
        self.manager.call_tool.assert_not_called()
        self.state['sdd_builder_jobs'] = []
        self.assertEqual(self.client.get('/step4/sdd/builder/jobs/' + job_id).status_code, 404)

    def test_download_serves_local_docx_without_repeating_generation(self):
        self.generate()
        job = self.store.read(self.state['sdd_builder_jobs'][0])
        data = word_bytes()
        with patch.object(self.store, 'download', return_value=data):
            self.store.finish(job, {'status': 'completed', 'download_url': URL})
        response = self.client.get('/step4/sdd/builder/jobs/' + job['id'] + '/word')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, data)
        self.assertIn('.docx', response.headers['Content-Disposition'])
        self.manager.call_tool.assert_not_called()


class TransportTests(unittest.TestCase):
    def test_tool_discovery_refresh_and_arguments_are_forwarded(self):
        manager = SDDBuilderConnection(lambda: Path('unused'))
        manager.connections['c'] = {'access_token': 'secret', 'expires_at': time.monotonic() + 3600}
        calls = []
        def rpc(body, headers, timeout=20):
            calls.append((body, timeout))
            if body['method'] == 'initialize': return {'protocolVersion': '2025-06-18'}
            if body['method'] == 'tools/list': return {'tools': [{'name': 'generateDocumentSingleCall'}]}
            if body['method'] == 'tools/call': return {'structuredContent': {'status': 'processing', 'generation_id': 'ref'}}
            return {}
        args = {'template_id': 46, 'opportunity_id': 'MOCK-OPPORTUNITY', 'answers': 'Original\nwording'}
        with patch.object(manager, '_rpc', side_effect=rpc):
            result = manager.call_tool('c', 'generateDocumentSingleCall', args)
        self.assertEqual(result['generation_id'], 'ref')
        self.assertEqual(calls[-1][0]['params']['arguments'], args)
        self.assertEqual(calls[-1][1], 90)


class ReviewArtifactTests(unittest.TestCase):
    def test_empty_generation_fields_preserve_existing_review_hashes(self):
        from services.ocvs_sdd_review import review_content_hash
        snapshot, config = source_and_config()
        legacy = deepcopy(config)
        legacy.pop('sdd_builder_additional', None)
        legacy['customer_document'].pop('opportunity_id', None)
        self.assertEqual(review_content_hash(snapshot, legacy), review_content_hash(snapshot, config))
        config['sdd_builder_additional'] = 'A new customer constraint.'
        self.assertNotEqual(review_content_hash(snapshot, legacy), review_content_hash(snapshot, config))

    def test_finalization_reuses_exact_remote_word_and_rejects_stale_content(self):
        import app as application
        from services.ocvs_sdd_review import review_content_hash
        snapshot, config = source_and_config()
        data = word_bytes()
        store = Mock()
        store.read.return_value = {'content_hash': review_content_hash(snapshot, config), 'document_sha256': 'checksum'}
        store.artifact.return_value = data
        with application.app.test_request_context(), patch.object(application, 'load_app_state', return_value={'sdd_builder_latest_job': 'job'}), patch.dict(application.app.extensions, {'sdd_generation': store}):
            actual, report, _ = application._generate_ocvs_sdd_document(snapshot, config, final=True)
            self.assertEqual(actual, data)
            self.assertEqual(report['provider'], 'SDD Builder TE')
            changed = deepcopy(config)
            changed['business']['customer_business_context'] += ' Changed scope.'
            with self.assertRaises(ValueError):
                application._generate_ocvs_sdd_document(snapshot, changed, final=True)


if __name__ == '__main__':
    unittest.main()
