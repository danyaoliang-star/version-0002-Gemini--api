"""Date evidence and retry integrity for the existing report OCR workflow."""
import io
import json
import os
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

from backend import verify as fixture
from backend import main as health, report_vision_ocr as vision
from backend.report_ocr import extract_dates, report_date_lines
from fastapi.testclient import TestClient


class ReportDateTests(unittest.TestCase):
    def test_labeled_date_formats_and_distinct_events(self):
        cases = (
            ('报告日期：２０２５年１１月１８日', '2025-11-18'),
            ('Report date: 2025-08-14', '2025-08-14'),
            ('Reported on: Aug 14, 2025', '2025-08-14'),
            ('Report Date: 14 Aug. 2025', '2025-08-14'),
            ('Report Date: 14/08/2025', '2025-08-14'),
            ('Report Date: 08/14/2025', '2025-08-14'),
            ('Report Date: 20250814', '2025-08-14'),
            ('Report Date: 2025.08.14', '2025-08-14'),
        )
        for entry, expected in cases:
            with self.subTest(entry=entry):
                selected, candidates = extract_dates([(2, entry)], labeled_only=True)
                self.assertEqual(selected, expected)
                self.assertEqual(candidates[0]['page'], 2)
        dates = [(1, 'Specimen Collection Date: 18/11/2025\nTest Date: 2025/11/19'),
                 (2, 'Report date: 20251120')]
        selected, candidates = extract_dates(dates, labeled_only=True)
        self.assertEqual(selected, '2025-11-20')
        self.assertEqual([(item['label'], item['page']) for item in candidates],
                         [('Report date', 2), ('Test Date', 1), ('Specimen Collection Date', 1)])

    def test_unknown_ambiguity_and_unrelated_dates(self):
        for entry in ('Report Date: 08/09/2025', '报告日期：2025-08-1?', 'Report Date: 2025-02-30',
                      'Report Date: 2025-08', '', '2025-08-14', 'DOB: 2025-08-14', 'Upload Date: 2025-08-14',
                      '上传日期：2025-08-14'):
            with self.subTest(entry=entry):
                self.assertEqual(extract_dates([(1, entry)], labeled_only=True), (None, []))
        self.assertEqual(list(report_date_lines(['DOB: 2000-01-02', '上传时间：2025-08-14', '2025-08-14'])), [])
        dates = [(1, 'Report Date: 08/09/2025\nCollected On: 2025-08-06')]
        selected, candidates = extract_dates(dates, labeled_only=True)
        self.assertIsNone(selected)
        self.assertEqual(candidates[0]['label'], 'Collected On')
        self.assertIsNone(extract_dates([(1, 'Report Date: 2025-08-14'), (2, '报告日期：2025-08-15')],
                                        labeled_only=True)[0])

    def test_503_timeout_and_retry_preserve_one_report_and_no_unconfirmed_measurement(self):
        key = 'fixture-only'
        destination = vision.GEMINI_VISION_DESTINATION
        status_codes = []
        row = {'name': 'LDL-C', 'value': '3.25', 'unit': 'mmol/L', 'reference': '0.00-3.40'}
        baseline = {'dates': ['Report date: 2025-08-14'], 'rows': [row]}

        def transport(request):
            result = next(responses)
            status_codes.append(result)
            if result == 'timeout':
                raise httpx.ReadTimeout('Synthetic timeout', request=request)
            if result == 503:
                return httpx.Response(503, json={'error': {'status': 'UNAVAILABLE'}})
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop',
                'message': {'content': json.dumps(baseline)}}]})

        responses = iter((503, 'timeout', 200))
        client_type = httpx.Client
        with Image.new('RGB', (200, 120), 'lightblue') as image:
            buffer = io.BytesIO()
            image.save(buffer, 'PNG')
            original = buffer.getvalue()
        with TestClient(health.app) as client:
            fixture.sign_in(client, 'demo', 'Health2026!').raise_for_status()
            reports = '/api/v1/members/3/reports'
            before = len(client.get(reports).raise_for_status().json())
            file = {'file': ('4c0-date-retry.png', original, 'image/png')}
            uploaded = client.post(reports, files=file).raise_for_status().json()
            path = f'{reports}/{uploaded["id"]}'
            settings = {'OCR_WORKER': '1', 'REPORT_OCR_GEMINI_API_KEY': key, 'REPORT_OCR_GEMINI_MODEL': 'gemini-test'}
            with (patch.dict(os.environ, settings),
                  patch.object(vision.httpx, 'Client', side_effect=lambda **opts: client_type(
                      **opts, transport=httpx.MockTransport(transport)))):
                for state in ('failed', 'failed', 'done'):
                    detail = client.get(path).raise_for_status().json()
                    body = {'revision': detail['revision'], 'destination': destination, 'confirmed': True}
                    client.post(path + '/vision-ocr', json=body).raise_for_status()
                    self.assertEqual(client.post(path + '/vision-ocr', json=body).status_code, 409)
                    self.assertTrue(health.process_next_report())
                    self.assertFalse(health.process_next_report())
                    detail = client.get(path).raise_for_status().json()
                    self.assertEqual(detail['vision_ocr_status'], state)
                    self.assertEqual(client.get(path + '/file').raise_for_status().content, original)
            self.assertEqual(status_codes, [503, 'timeout', 200])
            self.assertEqual(client.post(reports, files=file).raise_for_status().json()['id'], uploaded['id'])
            self.assertEqual(len(client.get(reports).raise_for_status().json()), before + 1)
            self.assertEqual(detail['report_date'], '2025-08-14')
            self.assertEqual(detail['date_candidates'][0]['label'], 'Report date')
            self.assertEqual(detail['ocr_engine'], 'gemini')
            self.assertEqual(detail['indicators'][0]['source'], 'LDL-C | 3.25 | mmol/L | 0.00-3.40')
            saved = client.get('/api/v1/members/3/observations').raise_for_status().json()
            self.assertFalse(any(record.get('report_id') == uploaded['id'] for record in saved))


if __name__ == '__main__':
    unittest.main()
