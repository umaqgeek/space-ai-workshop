import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch
from wsgiref.util import setup_testing_defaults

from backend import admin
from backend.webapp import application
from data.record_store import get_records


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = patch.dict(os.environ, {'SPACELAB_DATA_DIR': directory.name,
                                        'SPACELAB_INTEGRATION_TOKEN': 'student-test-token'})
        config.start()
        self.addCleanup(config.stop)
        self.original = get_records()[0]

    def request(self, path, data=None, method=None, token='student-test-token', mime='application/json'):
        body = data.encode() if isinstance(data, str) else json.dumps(data).encode() if data is not None else b''
        environ = {}
        setup_testing_defaults(environ)
        route, _, query = path.partition('?')
        environ.update(REQUEST_METHOD=method or ('POST' if data is not None else 'GET'),
                       PATH_INFO=route, QUERY_STRING=query, CONTENT_LENGTH=str(len(body)),
                       CONTENT_TYPE=mime, HTTP_AUTHORIZATION='Bearer ' + token,
                       **{'wsgi.input': io.BytesIO(body)})
        captured = {}
        response = application(environ, lambda status, headers: captured.update(status=int(status.split()[0]), headers=dict(headers)))
        payload = b''.join(response)
        if payload and 'json' in captured['headers']['Content-Type']:
            payload = json.loads(payload)
        return captured['status'], payload

    def test_token_required_for_reads_and_writes_and_rotation(self):
        for path, data in (('/api/v1/catalog', None), ('/api/v1/records', None),
                           ('/api/v1/records/import', {'records': [{'id': self.original['id'], 'value': 500}]}),
                           ('/api/v1/ask', {'question': 'flood in Klang'})):
            self.assertEqual(self.request(path, data, token='wrong')[0], 401)
            with patch.dict(os.environ, {'SPACELAB_INTEGRATION_TOKEN': ''}):
                self.assertEqual(self.request(path, data)[0], 503)
        with patch.dict(os.environ, {'SPACELAB_INTEGRATION_TOKEN': 'rotated'}):
            self.assertEqual(self.request('/api/v1/records')[0], 401)
        self.assertEqual(get_records()[0], self.original)

    def test_catalogue_describes_only_available_data(self):
        status, data = self.request('/api/v1/catalog')
        self.assertEqual(status, 200)
        self.assertEqual(sum(c['count'] for c in data['collections']), len(get_records()))
        self.assertIn('weather', data['unavailable'])
        self.assertNotIn('student-test-token', json.dumps(data))

    def test_filters_pagination_formats_and_detail(self):
        status, data = self.request('/api/v1/records?theme=flood&state=selangor&bbox=100,2,102,4&start_date=2026-10-15&end_date=2026-10-15&limit=2')
        self.assertEqual(status, 200)
        self.assertEqual(data['total'], 6)
        self.assertEqual(data['next_offset'], 2)
        self.assertEqual(len(data['records']), 2)
        status, next_page = self.request('/api/v1/records?theme=flood&state=selangor&limit=2&offset=2')
        self.assertFalse({r['id'] for r in data['records']} & {r['id'] for r in next_page['records']})
        self.assertEqual(self.request('/api/v1/records/' + self.original['id'])[1]['record'], self.original)
        self.assertEqual(self.request('/api/v1/records/FLOOD-999')[0], 404)
        status, geo = self.request('/api/v1/records?location=Klang&format=geojson')
        self.assertEqual(geo['type'], 'FeatureCollection')
        self.assertEqual(geo['features'][0]['geometry']['coordinates'], [self.original['longitude'], self.original['latitude']])
        for query in ('location=missing', 'offset=99999'):
            self.assertEqual(self.request('/api/v1/records?' + query + '&format=geojson')[1]['features'], [])
            self.assertTrue(self.request('/api/v1/records?' + query + '&format=csv')[1].startswith(b'id,'))
        self.assertEqual(self.request('/api/v1/records', method='HEAD'), (200, b''))

    def test_invalid_filters(self):
        for query in ('theme=weather', 'limit=0', 'limit=2001', 'offset=-1', 'limit=x',
                      'format=xml', 'bbox=0,1,2', 'bbox=nan,0,1,2', 'bbox=5,0,2,1',
                      'start_date=bad', 'start_date=2026-12-01&end_date=2026-01-01',
                      'theme=flood&theme=coastal', 'unknown=true', 'end_date='):
            with self.subTest(query=query):
                self.assertEqual(self.request('/api/v1/records?' + query)[0], 400)

    def test_json_upserts_visible_in_existing_dataset_answers_and_exports(self):
        added = dict(self.original, id='FLOOD-999', value=999)
        status, result = self.request('/api/v1/records/import', {'records': [
            {'id': self.original['id'], 'value': 888}, added]})
        self.assertEqual(status, 200, result)
        self.assertEqual((result['added'], result['updated']), (1, 1))
        self.assertEqual(get_records()[0]['value'], 888)
        self.assertIn('888 ha', get_records()[0]['description'])
        self.assertEqual(self.request('/api/records')[1][0]['value'], 888)
        self.assertEqual(self.request('/sample-data/observations.json')[1][0]['value'], 888)
        status, answer = self.request('/api/v1/ask', {'question': 'top 1 flood observations'})
        self.assertEqual(status, 200)
        self.assertEqual(answer['sources'][0]['id'], 'FLOOD-999')

    def test_heterogeneous_partial_updates_preserve_omitted_fields(self):
        second = get_records()[1]
        status, data = self.request('/api/v1/records/import', {'records': [
            {'id': self.original['id'], 'value': 555},
            {'id': second['id'], 'limitations': 'Student revised limitation.'}]})
        self.assertEqual(status, 200, data)
        self.assertEqual(get_records()[0]['limitations'], self.original['limitations'])
        self.assertEqual(get_records()[1]['value'], second['value'])

    def test_invalid_json_batch_rolls_back(self):
        for invalid in ({'id': 'FLOOD-002', 'value': -1}, {'id': 'FLOOD-002', 'value': True},
                        {'id': 'FLOOD-002', 'value': float('nan')}, {'id': 'FLOOD-002', 'value': '123'},
                        {'id': 'FLOOD-002', 'value': 10 ** 400},
                        {'id': 'FLOOD-002', 'synthetic': False}, {'id': 'FLOOD-002', 'theme': 'weather'},
                        {'id': 'FLOOD-002', 'unknown': 'field'}, {'value': 1}, None,
                        {'id': self.original['id'], 'value': 123}):
            with self.subTest(invalid=invalid):
                status, data = self.request('/api/v1/records/import', {'records': [
                    {'id': self.original['id'], 'value': 555}, invalid]})
                self.assertEqual(status, 400, data)
                self.assertEqual(get_records()[0], self.original)
        for data in ({'records': []}, {'records': {}}, {}, [], {'records': [], 'extra': True}):
            self.assertEqual(self.request('/api/v1/records/import', data)[0], 400)
        self.assertEqual(self.request('/api/v1/records/import', {'records': [
            {'id': 'FLOOD-999', 'value': 123}]})[0], 400)
        self.assertEqual(self.request('/api/v1/records/import', {'records': [
            {'id': 'FLOOD-001'}] * 2001})[0], 400)

    def test_csv_import_and_conflict_checked_edit(self):
        status, data = self.request('/api/v1/records/import', 'id,value\nFLOOD-001,600\n', mime='text/csv')
        self.assertEqual(status, 200, data)
        status, _ = self.request('/api/v1/records/FLOOD-001', {'original': self.original, 'changes': {'value': 700}})
        self.assertEqual(status, 409)
        status, data = self.request('/api/v1/records/FLOOD-001', {'original': get_records()[0], 'changes': {'value': 700}})
        self.assertEqual(status, 200, data)
        self.assertEqual(data['record']['value'], 700)

    def test_admin_settings_apply_to_integrations(self):
        admin.settings({'allow_record_updates': False, 'excerpt_only': True})
        self.assertEqual(self.request('/api/v1/records/import', {'records': [{'id': 'FLOOD-001', 'value': 500}]})[0], 403)
        self.assertEqual(self.request('/api/v1/records/FLOOD-001', {'original': self.original, 'changes': {'value': 500}})[0], 403)
        self.assertEqual(self.request('/api/v1/ask', {'question': 'flood in Klang', 'mode': 'qwen'})[0], 403)
        self.assertEqual(self.request('/api/v1/records')[0], 200)

    def test_content_types_size_limits_and_storage_failure(self):
        self.assertEqual(self.request('/api/v1/records/import', '{}', mime='text/plain')[0], 415)
        self.assertEqual(self.request('/api/v1/ask', '{}', mime='text/plain')[0], 415)
        self.assertEqual(self.request('/api/v1/records/import', '{')[0], 400)
        self.assertEqual(self.request('/api/v1/records/import', 'x' * (2 * 1024 * 1024 + 1))[0], 413)
        with patch('backend.integrations.get_records', side_effect=OSError('disk unavailable')):
            self.assertEqual(self.request('/api/v1/records')[0], 503)
        self.assertEqual(self.request('/api/v1/records', method='DELETE')[0], 405)
        self.assertEqual(self.request('/api/v1/missing')[0], 404)


if __name__ == '__main__':
    unittest.main()
