import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile
import xml.etree.ElementTree as ET

import app
from tool_version import APP_VERSION, VERSION_FIELDS, release_history
from assessment_portability import validate_portable_package
from services.export_versioning import stamp_office_bytes
from tests.test_assessment_portability import valid_package


class ToolVersioningTests(unittest.TestCase):
    def test_release_identity_and_history_are_visible_on_shared_pages(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'APP_STATE_DIR', Path(tmp)):
            client = app.app.test_client()
            for path in ('/', '/whats-new', '/sdd-builder'):
                response = client.get(path)
                self.assertEqual(response.status_code, 200, path)
                self.assertIn(b'v1.0.0', response.data)
                self.assertIn(b'/whats-new', response.data)
            history = client.get('/whats-new').get_data(as_text=True)
            self.assertIn('2026-12-02', history)
            self.assertIn('15 OCVS clusters', history)
        self.assertEqual(APP_VERSION, release_history()[0]['version'])

    def test_legacy_assessment_save_does_not_invent_creation_or_calculation_version(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'APP_STATE_DIR', Path(tmp)), app.app.test_request_context('/'):
            legacy = app.normalize_app_state({'selected_vm_names': ['legacy-vm']})
            app.save_app_state(legacy)
            loaded = app.load_app_state()
            self.assertEqual(loaded['tool_version'], APP_VERSION)
            self.assertEqual(loaded['created_with_tool_version'], '')
            self.assertEqual(loaded['last_calculated_tool_version'], '')
            saved = app.build_saved_assessment_snapshot('Legacy', '')
            self.assertEqual(saved['tool_version'], APP_VERSION)
            self.assertEqual(saved['last_calculated_tool_version'], '')
            self.assertEqual(saved['app_state']['last_calculated_tool_version'], '')

    def test_new_assessment_records_creation_and_keeps_prior_calculation_when_resaved(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(app, 'APP_STATE_DIR', Path(tmp)), app.app.test_request_context('/'):
            state = app.load_app_state()
            self.assertEqual(state['created_with_tool_version'], APP_VERSION)
            state['last_calculated_tool_version'] = '0.9.0'
            app.save_app_state(state)
            saved = app.build_saved_assessment_snapshot('New', '')
            self.assertEqual(saved['tool_version'], APP_VERSION)
            self.assertEqual(saved['created_with_tool_version'], APP_VERSION)
            self.assertEqual(saved['last_calculated_tool_version'], '0.9.0')

    def test_portable_assessment_preserves_each_version_separately_and_accepts_fifteen(self):
        package = valid_package()
        versions = dict(zip(VERSION_FIELDS, ('1.0.0', '0.8.0', '0.9.0')))
        package['assessment'].update(versions)
        package['assessment']['app_state'].update(versions)
        package['assessment']['step4_snapshot'].update(versions)
        package['source']['tool_version'] = APP_VERSION
        package['assessment']['app_state']['step4_ocvs_target_clusters'] = [
            {'name': f'Target {i}', 'source_clusters': [f'Source {i}'], 'profile': 'best_fit'} for i in range(15)]
        output = validate_portable_package(json.loads(json.dumps(package)))
        for section in (output['assessment'], output['assessment']['app_state'], output['assessment']['step4_snapshot']):
            for key, version in versions.items():
                self.assertEqual(section[key], version)
        self.assertEqual(output['source']['tool_version'], APP_VERSION)
        self.assertEqual(len(output['assessment']['app_state']['step4_ocvs_target_clusters']), 15)

    def test_excel_carries_version_without_changing_original_sheet_position(self):
        data = app._build_xlsx_workbook_bytes([{'name': 'Customer', 'rows': [['Original data', 42]]}],
            currency_fmt_code='0.00', calculation_version='0.9.0')
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            sheets = ET.fromstring(archive.read('xl/workbook.xml'))
            ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
            self.assertEqual([x.get('name') for x in sheets.findall('s:sheets/s:sheet', ns)], ['Customer', 'Tool Version'])
            self.assertIn(b'Original data', archive.read('xl/worksheets/sheet1.xml'))
            self.assertIn(b'v1.0.0', archive.read('xl/worksheets/sheet2.xml'))
            properties = ET.fromstring(archive.read('docProps/custom.xml'))
            values = {p.get('name'): list(p)[0].text for p in properties}
            self.assertEqual(values['ToolVersion'], APP_VERSION)
            self.assertEqual(values['CalculationToolVersion'], '0.9.0')
            # Re-stamping must preserve a valid, non-duplicated custom property part.
            twice = stamp_office_bytes(data, 'xlsx', '0.9.0')
        with zipfile.ZipFile(io.BytesIO(twice)) as archive:
            self.assertEqual(len(ET.fromstring(archive.read('docProps/custom.xml'))), 2)


if __name__ == '__main__':
    unittest.main()
