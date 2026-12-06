"""Versioned SpaceLab dataset API for student workspaces and ADIL."""
import csv
import hmac
import io
import json
import math
import os
import re
from datetime import date
from urllib.parse import parse_qs

from data.generate_data import THEMES
from data.record_store import get_records, export_records


def authorize(headers):
    expected = os.environ.get('SPACELAB_INTEGRATION_TOKEN', '')
    if not expected:
        return {'error': 'Integration access is not configured.'}, 503
    supplied = headers.get('Authorization', '')
    if not hmac.compare_digest(supplied.encode(), ('Bearer ' + expected).encode()):
        return {'error': 'A valid integration bearer token is required.'}, 401
    return None


def catalogue():
    records = get_records()
    return {
        'service': 'SpaceLab', 'api_version': 'v1',
        'data_policy': 'Synthetic teaching observations only; not real satellite measurements.',
        'collections': [
            {'id': theme, 'metric': spec[2], 'unit': spec[3],
             'count': sum(r['theme'] == theme for r in records)}
            for theme, spec in THEMES.items()],
        'endpoints': {'records': '/api/v1/records', 'record': '/api/v1/records/{id}',
                      'import': '/api/v1/records/import', 'ask': '/api/v1/ask'},
        'write_policy': 'JSON/CSV atomic upserts or conflict-checked edits; admin update settings apply.',
        'unavailable': ['live imagery', 'weather', 'lunar data', 'LMS records', 'career records'],
    }


def select_records(query):
    params = parse_qs(query, keep_blank_values=True)
    allowed = {'theme', 'state', 'location', 'start_date', 'end_date', 'bbox', 'limit', 'offset', 'format'}
    if params.keys() - allowed or any(len(values) != 1 for values in params.values()):
        raise ValueError('Use supported query parameters once each.')
    params = {key: values[0] for key, values in params.items()}
    theme = params.get('theme')
    if theme is not None and theme not in THEMES:
        raise ValueError('Unsupported theme.')
    for field in ('start_date', 'end_date'):
        if field in params:
            if date.fromisoformat(params[field]).isoformat() != params[field]:
                raise ValueError('Dates must use YYYY-MM-DD.')
    if params.get('start_date', '') > params.get('end_date', '9999-12-31'):
        raise ValueError('start_date must not follow end_date.')
    limit, offset = int(params.get('limit', '100')), int(params.get('offset', '0'))
    if not 1 <= limit <= 2000 or not 0 <= offset <= 1_000_000:
        raise ValueError('limit must be 1–2000 and offset 0–1000000.')
    extension = params.get('format', 'json')
    if extension not in ('json', 'geojson', 'csv'):
        raise ValueError('format must be json, geojson or csv.')
    bbox = None
    if 'bbox' in params:
        bbox = [float(value) for value in params['bbox'].split(',')]
        if (len(bbox) != 4 or not all(math.isfinite(value) for value in bbox)
                or not -180 <= bbox[0] <= bbox[2] <= 180
                or not -90 <= bbox[1] <= bbox[3] <= 90):
            raise ValueError('bbox must be west,south,east,north in coordinate bounds.')
    records = []
    for record in get_records():
        if theme and record['theme'] != theme:
            continue
        if any(record[field].casefold() != params[field].casefold()
               for field in ('state', 'location') if field in params):
            continue
        if not params.get('start_date', '') <= record['observation_date'] <= params.get('end_date', '9999-12-31'):
            continue
        if bbox and not (bbox[0] <= record['longitude'] <= bbox[2] and bbox[1] <= record['latitude'] <= bbox[3]):
            continue
        records.append(record)
    # Stable ID ordering makes pagination reproducible across server workers.
    records.sort(key=lambda r: r['id'])
    page = records[offset:offset + limit]
    return page, {'total': len(records), 'limit': limit, 'offset': offset,
                  'next_offset': offset + limit if offset + limit < len(records) else None}, extension


def get(request, path, query):
    if path == '/api/v1/catalog':
        return request.respond(catalogue())
    if path == '/api/v1/records':
        records, pagination, extension = select_records(query)
        if extension == 'json':
            return request.respond(dict(pagination, records=records))
        if extension == 'geojson':
            payload = json.loads(export_records(records, extension))
            return request.respond(dict(payload, **pagination), content_type='application/geo+json; charset=utf-8')
        # Preserve CSV headers even when no observations match.
        if records:
            body = export_records(records, 'csv')
        else:
            output = io.StringIO(newline='')
            csv.DictWriter(output, fieldnames=get_records()[0].keys(), lineterminator='\n').writeheader()
            body = output.getvalue().encode()
        return request.respond(body, content_type='text/csv; charset=utf-8')
    match = re.fullmatch(r'/api/v1/records/([A-Z]+-\d{3})', path)
    if match:
        record = next((r for r in get_records() if r['id'] == match[1]), None)
        return request.respond({'record': record} if record else {'error': 'Record not found.'}, 200 if record else 404)
    return request.respond({'error': 'Not found'}, 404)
