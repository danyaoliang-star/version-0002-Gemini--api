"""Integration and held-out language regressions for stage 4B.1."""
from datetime import date
import io
import json
import os
import unittest
from unittest.mock import patch

import httpx
from PIL import Image

from backend import verify as fixture
from backend import main as health, health_memory_foundation as memory, report_vision_ocr as vision
from fastapi.testclient import TestClient


DESTINATION = 'https://isolated.test/v1'


def image_file(kind='PNG', color='white'):
    with Image.new('RGB', (110, 80), color) as image:
        content = io.BytesIO()
        image.save(content, kind)
        return content.getvalue()


class Stage4B1Tests(unittest.TestCase):
    def setUp(self):
        self.client = self.enterContext(TestClient(health.app))
        fixture.sign_in(self.client, 'demo', 'Health2026!').raise_for_status()
        self.path = '/api/v1/members/3'
        self.chat = self.client.post(self.path + '/assistant/conversations', json={}).raise_for_status().json()['id']

    def ask(self, question, *, ai=False):
        reply = self.client.post(self.path + '/assistant/messages', json={
            'conversation_id': self.chat, 'content': question, 'model_destination': DESTINATION if ai else None,
        })
        return reply.raise_for_status().json()['messages']

    def test_user_feedback_routes_before_archive_and_medical_retrieval(self):
        scenarios = [
            ('我这段时间轮班，凌晨两点才睡，运动时间也不固定。', 'health_statement'),
            ('请帮我制定一个运动计划。', 'plan_create'),
            ('我今天有什么运动计划？', 'plan_lookup'),
            ('我现在不轮班了，平时凌晨两点睡这条需要更正。', 'health_correction'),
            ('我父亲患有糖尿病，我母亲以前发生过脑梗。', 'memory'),
            ('我父亲没有糖尿病，是我爷爷患有糖尿病。', 'memory'),
            ('我之前说错了，患病的是我母亲，不是我父亲。', 'health_correction'),
            ('我不确定父亲是否确诊糖尿病。', 'health_uncertainty'),
            ('Redis 为什么这么快？', 'out_of_scope'),
        ]
        with (patch.object(health, 'model_configuration', return_value=('fixture', 'test', DESTINATION)),
              patch.object(health, 'model_reply') as model,
              patch.object(health.knowledge, 'retrieve', wraps=health.knowledge.retrieve) as literature,
              patch.object(health, 'member_analysis_records', wraps=health.member_analysis_records) as readings):
            for question, expected in scenarios:
                with self.subTest(question=question):
                    for ai in (False, True):
                        _, reply = self.ask(question, ai=ai)
                        self.assertEqual(reply['mode'], expected)
                        self.assertFalse(reply.get('fact_sources'))
            model.assert_not_called()
            literature.assert_not_called()
            readings.assert_not_called()

    def test_independent_natural_paraphrases(self):
        cases = (
            ('麻烦替我拟一份日常锻炼方案，最多二十分钟。', 'plan_create'),
            ('能帮我安排一周的饮食计划吗？', 'plan_create'),
            ('数据库索引为何能减少扫描？', 'out_of_scope'),
            ('我以前常上晚班，现在改成早班了。', 'health_correction'),
            ('我最近早餐常常赶不上。', 'health_statement'),
            ('不用制定运动计划，我今天有什么活动计划？', 'archive'),
        )
        for question, expected in cases:
            with self.subTest(question=question):
                self.assertEqual(self.ask(question)[1]['mode'], expected)
        self.assertNotEqual(self.ask('假如我晚睡，应该如何改善睡眠？')[1]['mode'], 'health_statement')
        self.assertEqual(self.ask('请对比两份体检报告')[1]['mode'], 'report_selection')

    def test_explicit_plan_action_waits_for_draft_and_user_confirmation(self):
        _, reply = self.ask('帮我安排一个运动计划，每天最多五分钟。只在本地处理。', ai=True)
        self.assertEqual(reply['mode'], 'plan_create')
        with health.Session(health.engine) as db:
            self.assertIsNone(db.scalar(health.select(health.PlanWizardDraft.id).where(
                health.PlanWizardDraft.member_id == 3)))
        body = {'goal': '日常活动', 'request_key': 'stage4b1-plan-001', 'ability': 'unsure',
                'restricted': True, 'preference': 'flexible', 'context_focus': '每天最多五分钟。只在本地处理。',
                'use_model': False}
        drafts = self.path + '/plan-wizard/drafts'
        draft = self.client.post(drafts, json=body).raise_for_status().json()
        self.assertEqual(draft['state'], 'draft')
        self.assertEqual(draft['timing_constraints']['daily_minutes'], 5)
        self.assertEqual(draft['plan_ids'], [])
        with patch.object(health, 'model_reply') as model:
            self.assertEqual(self.client.post(drafts, json={**body, 'use_model': True,
                'request_key': 'stage4b1-plan-002', 'destination': DESTINATION}).status_code, 422)
            model.assert_not_called()

    def test_local_plan_preserves_the_authorized_shift_fact_it_uses(self):
        self.client.post(self.path + '/health-facts', json={
            'kind': 'habit', 'record_type': 'barrier',
            'data': {'name': '轮班', 'detail': '夜班变化，不能固定安排活动。'},
            'source': {'kind': 'self_report'}, 'confirm': True,
        }).raise_for_status()
        draft = self.client.post(self.path + '/plan-wizard/drafts', json={
            'goal': '日常活动', 'request_key': 'stage4b1-plan-sources-001', 'ability': 'unsure',
            'restricted': True, 'preference': 'flexible', 'context_focus': '我轮班，每天最多五分钟',
            'use_context': True, 'use_model': False,
        }).raise_for_status().json()
        [source] = draft['structured_fact_sources']
        self.assertEqual(source['name'], '轮班')
        self.assertTrue(any(source['id'] in task.get('structured_fact_ids', ()) for task in draft['tasks']))

    def test_private_command_is_resolved_before_archive_with_ai_configured(self):
        standalone = (
            '仅在本地处理，不要将我的健康资料发送给外部AI',
            '这次只用本机资料回答。请勿把病历传给第三方模型。',
            '当前会话请仅在本地分析。',
        )
        with (patch.object(health, 'model_configuration', return_value=('fixture', 'available', DESTINATION)),
              patch.object(health, 'model_reply') as model,
              patch.object(health, 'member_analysis_records') as records,
              patch.object(health.knowledge, 'retrieve') as literature):
            self.assertTrue(self.client.get('/api/v1/assistant/status').json()['configured'])
            for text in standalone:
                with self.subTest(text=text):
                    user, reply = self.ask(text, ai=True)
                    self.assertTrue(user['local_only'])
                    self.assertEqual(reply['mode'], 'local_privacy')
                    self.assertIn('长期外传同意', reply['content'])
            model.assert_not_called()
            records.assert_not_called()
            literature.assert_not_called()
        self.assertFalse(health.requests_local_only('医生昨天说“不要发给AI”，这句话是什么意思？'))
        self.assertFalse(health.requests_local_only('我想知道怎样把健康资料仅在本地处理'))

    def test_personalized_creation_and_privacy_compound_holdout(self):
        cases = (
            ('帮我制定一个适合我的运动计划，每天最多只有五分钟', 'plan_create', False),
            ('麻烦为我拟一份贴合我的锻炼安排，晚饭后十分钟以内。', 'plan_create', False),
            ('请勿把健康记录上传给云端 AI；替我设计一份适合我的饮食方案。', 'plan_create', True),
            ('仅在本地处理，帮我制定运动计划', 'plan_create', True),
            ('请查一下我的运动计划。只在本地查看。', 'plan_lookup', True),
            ('只在本地查询，我今天有什么运动计划？', 'plan_lookup', True),
        )
        with (patch.object(health, 'model_configuration', return_value=('fixture', 'available', DESTINATION)),
              patch.object(health, 'model_reply') as model):
            for text, mode, local_only in cases:
                with self.subTest(text=text):
                    user, reply = self.ask(text, ai=True)
                    self.assertEqual(reply['mode'], mode)
                    self.assertEqual(user.get('local_only', False), local_only)
            model.assert_not_called()

    def test_bound_private_source_cannot_be_sent_after_editing_plan_text(self):
        user, reply = self.ask('仅在本地处理。帮我制定运动计划。', ai=True)
        self.assertEqual(reply['mode'], 'plan_create')
        body = {'goal': '日常活动', 'request_key': 'stage4b1-local-source', 'ability': 'unsure',
                'restricted': True, 'preference': 'flexible', 'context_focus': '每天最多只有五分钟',
                'source_message_id': user['id'], 'use_model': True, 'destination': DESTINATION}
        with (patch.object(health, 'model_configuration', return_value=('fixture', 'available', DESTINATION)),
              patch.object(health, 'model_reply') as model):
            path = self.path + '/plan-wizard/drafts'
            self.assertEqual(self.client.post(path, json=body).status_code, 422)
            self.assertEqual(self.client.post(path, json={**body, 'source_message_id': reply['id']}).status_code, 422)
            model.assert_not_called()

    def test_local_only_text_is_excluded_from_later_ai_history(self):
        private = '身高记录里的私密样本只用于本次。不要将我的健康资料发送给外部AI。'
        user, _ = self.ask(private)
        self.assertTrue(user['local_only'])
        with (patch.object(health, 'model_configuration', return_value=('fixture', 'available', DESTINATION)),
              patch.object(health, 'grounded_chat_reply', return_value='收到。') as model):
            self.ask('刚才还需要注意什么？', ai=True)
            self.assertEqual(model.call_count, 1)
            self.assertEqual(model.call_args.args[1], [])
            self.assertNotIn('私密样本', str(model.call_args))

    def test_compound_family_candidates_only_allow_grounded_positive_spans(self):
        examples = [
            ('我父亲患有糖尿病，我母亲以前发生过脑梗。', [
                ('父亲', '糖尿病', '我父亲患有糖尿病'), ('母亲', '脑梗', '我母亲以前发生过脑梗')], ['父亲', '母亲']),
            ('我父亲没有糖尿病，是我爷爷患有糖尿病。', [
                ('父亲', '糖尿病', '我父亲没有糖尿病'), ('祖辈', '糖尿病', '是我爷爷患有糖尿病')], ['祖辈']),
            ('我之前说错了，患病的是我母亲，不是我父亲。', [
                ('母亲', '糖尿病', '患病的是我母亲')], []),
            ('我不确定父亲是否确诊糖尿病。', [
                ('父亲', '糖尿病', '父亲是否确诊糖尿病')], []),
        ]
        for excerpt, claimed, expected in examples:
            candidates = [{'record_type': 'family_condition', 'relationship': role, 'name': name, 'quote': quote}
                          for role, name, quote in claimed]
            rows = memory.validated_candidates(json.dumps({'candidates': candidates}), excerpt, date(2026, 12, 8))
            self.assertEqual([row['data']['relationship'] for row in rows], expected)
            self.assertTrue(all(not row['data'].get('occurred_on') for row in rows))

    def test_family_candidates_pending_and_idempotent(self):
        text = '我父亲患有糖尿病，我母亲以前发生过脑梗。'
        message, _ = self.ask(text)
        base = self.path + '/health-memory/extraction'
        raw = json.dumps({'candidates': [
            {'record_type': 'family_condition', 'relationship': '父亲', 'name': '糖尿病', 'quote': '我父亲患有糖尿病'},
            {'record_type': 'family_condition', 'relationship': '母亲', 'name': '脑梗', 'quote': '我母亲以前发生过脑梗'},
        ]})
        with patch.object(memory, 'configuration', return_value=('fixture', 'gemini-contract')), \
                patch.object(memory, 'extract_from_gemini', return_value=raw) as transport:
            settings = self.client.get(base).raise_for_status().json()
            consent = self.client.put(base, json={'enabled': True, 'revision': settings['revision'],
                'destination': settings['destination'], 'model': settings['model']}).raise_for_status().json()
            body = {'message_id': message['id'], 'excerpt': text, 'consent_revision': consent['revision'], 'confirmed_send': True}
            created = self.client.post(base + '/candidates', json=body).raise_for_status().json()['created']
            self.assertEqual([row['confirmation'] for row in created], ['pending', 'pending'])
            self.assertEqual(self.client.post(base + '/candidates', json=body).raise_for_status().json()['created'], [])
            self.assertEqual(transport.call_count, 1)
        self.assertEqual(self.client.get('/api/v1/members/1/health-facts').raise_for_status().json()['facts'], [])
        self.assertEqual(self.client.get('/api/v1/members/2/health-facts').raise_for_status().json()['facts'], [])

    def test_chat_archive_survives_missing_ocr_and_pins_provider_after_consent(self):
        reports = self.path + '/reports'
        png = image_file()
        upload = self.client.post(reports, params={'source': 'chat', 'batch': 'true', 'analysis': 'auto',
                'conversation_id': self.chat}, data={'ocr_destination': vision.VISION_DESTINATION, 'upload_token': 'c'*36},
                files={'file': ('qa.png', png, 'image/png')}).raise_for_status().json()['reports'][0]
        root = reports + '/' + str(upload['id'])
        self.assertEqual(upload['ocr_status'], 'failed')
        self.assertEqual(self.client.get(root + '/file').content, png)
        with patch.dict(os.environ, {'OCR_WORKER': '1', 'REPORT_OCR_GEMINI_MODEL': 'gemini-contract',
                                     'REPORT_OCR_GEMINI_API_KEY': 'fixture'}):
            body = {'destination': vision.GEMINI_VISION_DESTINATION, 'confirmed': True, 'revision': upload['revision']}
            self.assertEqual(self.client.post(root + '/vision-ocr', json={**body, 'confirmed': False}).status_code, 422)
            self.client.post(root + '/vision-ocr', json=body).raise_for_status()
        with patch.object(health, 'vision_ocr_key', return_value='new-deepseek'), \
                patch.object(health, 'recognize_report_with_vision') as transport:
            self.assertTrue(health.process_next_report())
            transport.assert_not_called()
        detail = self.client.get(root).raise_for_status().json()
        self.assertEqual((detail['ocr_status'], detail['vision_ocr_status']), ('failed', 'failed'))
        self.assertEqual(self.client.get(root + '/file').content, png)

    def test_local_upload_does_not_queue_even_with_an_ocr_service(self):
        reports = self.path + '/reports'
        with patch.object(health, 'vision_ocr_key', return_value='fixture') as key:
            upload = self.client.post(reports, params={'source': 'chat', 'batch': 'true', 'analysis': 'auto',
                'conversation_id': self.chat}, data={'ocr_destination': vision.VISION_DESTINATION,
                'content': '请保留这份报告。只在本地处理。', 'upload_token': 'e'*36},
                files={'file': ('local-only.png', image_file(color='ivory'), 'image/png')}).raise_for_status().json()['reports'][0]
            self.assertEqual(upload['ocr_status'], 'failed')
            key.assert_not_called()
        with health.Session(health.engine) as db:
            self.assertIsNone(db.get(health.ReportVisionOcr, upload['id']))

    def test_gemini_rows_stay_provisional_even_after_subject_is_checked(self):
        reports = self.path + '/reports'
        original = image_file(color='white')
        original = original + b'gemini-trust-fixture'
        uploaded = self.client.post(reports, files={'file': ('source-with-rows.png', original, 'image/png')}).raise_for_status().json()
        root = reports + '/' + str(uploaded['id'])
        page = vision.ReportPage(dates=['报告日期：2025-05-11'],
            rows=[{'name': 'LDL-C', 'value': '3.10', 'unit': 'mmol/L', 'reference': '0.00-3.40'}])
        with (patch.dict(os.environ, {'OCR_WORKER': '1', 'REPORT_OCR_GEMINI_API_KEY': 'fixture',
                                     'REPORT_OCR_GEMINI_MODEL': 'gemini-contract'}),
              patch.object(vision, '_read_page', return_value=page)):
            self.client.post(root + '/vision-ocr', json={'destination': vision.GEMINI_VISION_DESTINATION,
                'confirmed': True, 'revision': uploaded['revision']}).raise_for_status()
            self.assertTrue(health.process_next_report())
        detail = self.client.get(root).raise_for_status().json()
        self.assertEqual(detail['ocr_engine'], 'gemini')
        subject = self.client.put(root + '/subject', json={'state': 'confirmed',
            'revision': detail['revision']}).raise_for_status().json()
        provisional = self.client.get(self.path + '/observations?include_trends=true').raise_for_status().json()
        self.assertTrue(any(row['report_id'] == uploaded['id'] and row['data_state'] == 'ocr' for row in provisional['records']))
        self.assertNotIn('ldl', provisional['trends']['metrics'])
        self.client.post(root + '/confirm', json={'revision': subject['revision'], 'report_date': '2025-05-11', 'confirmed': True,
            'items': [{'code': 'ldl', 'value': 3.1, 'unit': 'mmol/L', 'condition': '空腹', 'ref_low': 0,
                       'ref_high': 3.4, 'source_index': 0}]}).raise_for_status()
        confirmed = self.client.get(self.path + '/observations?include_trends=true').raise_for_status().json()
        self.assertIn('ldl', confirmed['trends']['metrics'])

    def test_revoked_member_cannot_read_or_send_a_queued_gemini_original(self):
        guest = self.enterContext(TestClient(health.app))
        fixture.sign_in(guest, 'family', 'Health2026!').raise_for_status()
        grants = self.path + '/grants'
        for scope in ('read', 'write'):
            self.client.post(grants, json={'username': 'family', 'scope': scope}).raise_for_status()
        read_grant = next(row for row in self.client.get(grants).raise_for_status().json()
                          if row['scope'] == 'read')
        original = image_file(color='aliceblue')
        report = self.client.post(self.path + '/reports',
            files={'file': ('queued-before-revocation.png', original, 'image/png')}).raise_for_status().json()
        path = self.path + '/reports/' + str(report['id'])
        with (patch.dict(os.environ, {'OCR_WORKER': '1', 'REPORT_OCR_GEMINI_API_KEY': 'fixture',
                                     'REPORT_OCR_GEMINI_MODEL': 'gemini-contract'}),
              patch.object(vision, '_read_page') as model_page):
            guest.post(path + '/vision-ocr', json={'destination': vision.GEMINI_VISION_DESTINATION,
                'confirmed': True, 'revision': report['revision']}).raise_for_status()
            self.client.delete(grants + '/' + str(read_grant['id'])).raise_for_status()
            self.assertEqual(guest.get(path + '/file').status_code, 403)
            self.assertTrue(health.process_next_report())
            model_page.assert_not_called()
        self.assertEqual(self.client.get(path).raise_for_status().json()['vision_ocr_status'], 'failed')
        self.assertEqual(self.client.get(path + '/file').content, original)

    def test_gemini_adapter_rasterizes_pdf_and_preserves_row_values_and_page_sources(self):
        responses = [
            {'dates': ['报告日期：2025-05-11'], 'rows': [
                {'name': 'LDL-C', 'value': '3.10', 'unit': 'mmol/L', 'reference': '0.00-3.40'},
                {'name': 'HDL-C', 'value': '1.32', 'unit': 'mmol/L', 'reference': '1.00-2.00'}]},
            {'rows': [{'name': 'ALT', 'value': '41', 'unit': 'U/L', 'reference': '7-40'}]},
        ]
        seen = []
        def ocr_transport(request):
            sent = json.loads(request.content)
            self.assertEqual(str(request.url), vision.GEMINI_VISION_DESTINATION + '/chat/completions')
            self.assertTrue(sent['messages'][0]['content'][1]['image_url']['url'].startswith('data:image/jpeg;base64,'))
            self.assertEqual(sent['model'], 'gemini-contract')
            response = responses[len(seen)]
            seen.append(sent['model'])
            return httpx.Response(200, json={'choices': [{'finish_reason': 'stop', 'message': {'content': json.dumps(response)}}]})
        path = health.DATA / 'stage4b1-scanned-fixture.pdf'
        with Image.new('RGB', (120, 80), 'white') as page, Image.new('RGB', (130, 87), 'white') as page2:
            page.save(path, 'PDF', save_all=True, append_images=[page2])
        authorize = unittest.mock.Mock()
        original = httpx.Client
        try:
            with patch.object(vision.httpx, 'Client', side_effect=lambda **kwargs: original(
                    transport=httpx.MockTransport(ocr_transport), **kwargs)):
                recognized = vision.recognize_report_with_vision(path, 'application/pdf', 'fixture', authorize,
                                                                  gemini_model='gemini-contract')
        finally:
            path.unlink(missing_ok=True)
            path.with_name(path.name + '.thumb.jpg').unlink(missing_ok=True)
        text = recognized['ocr_text']
        self.assertIn('LDL-C | 3.10 | mmol/L | 0.00-3.40', text)
        self.assertIn('HDL-C | 1.32 | mmol/L | 1.00-2.00', text)
        self.assertIn('第 2 页\nALT | 41 | U/L | 7-40', text)
        self.assertEqual(authorize.call_count, 2)
        self.assertEqual(len(seen), 2)


if __name__ == '__main__':
    unittest.main()

