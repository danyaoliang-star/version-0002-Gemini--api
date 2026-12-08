"""Regression tests for the P0 report trust boundaries."""

import json
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from backend import verify_medical_analysis as fixture
from backend import knowledge_debug, main as health, report_agent
from backend.assistant_evidence import citation_issue
from backend.verification_login import sign_in


DESTINATION = 'https://model.test/v1'
CONFIGURATION = ('synthetic-key', 'synthetic-model', DESTINATION)
READING = '谷丙转氨酶 | 82 | U/L | 0-40'
REVIEW_BLOCKS = health.review_report_blocks


class ReportTrustTests(unittest.TestCase):
    def setUp(self):
        self.sample = fixture.MedicalAnalysisIntegrationTests()
        self.sample.setUp()
        self.addCleanup(self.sample.doCleanups)
        self.addCleanup(self.sample.tearDown)
        self.client = self.sample.client
        self.member = self.sample.member('合成甲')
        self.root = f'/api/v1/members/{self.member}'
        self.config = patch('backend.main.model_configuration', return_value=CONFIGURATION)
        self.config.start()
        self.addCleanup(self.config.stop)

    def report(self, **values):
        return self.sample.report(self.member, uuid4().hex, **values)

    def question(self, reports, **values):
        return {'content': '分析报告，说明关键发现', 'model_destination': DESTINATION,
                'report_ids': reports, 'include_health_context': True, 'include_report_history': True, **values}

    def memory(self):
        with health.Session(health.engine) as db:
            member = db.get(health.Member, self.member)
            row = health.HealthMemory(member_id=self.member, category='history', content='SYNTH_PRIVATE_MEMORY',
                                      model_base=DESTINATION, created_by=member.owner_id, revision=1)
            db.add(row)
            db.commit()
            return row.id

    def test_unverified_report_stays_useful_before_and_after_subject_confirmation(self):
        report = self.report(text=READING, subject_confirmed=False)
        self.memory()
        with patch('backend.main.model_reply', return_value='谷丙转氨酶 82 IU/L，高于本次参考范围。') as provider:
            first = self.client.post(self.root + '/assistant/messages', json=self.question([report]))
            self.assertEqual(first.status_code, 200, first.text)
            self.assertIn('82', first.json()['messages'][1]['content'])
            self.assertIn('核对受检者', first.json()['messages'][1]['content'])
            self.assertNotIn('SYNTH_PRIVATE_MEMORY', str(provider.call_args.kwargs['evidence']))
        path = self.root + f'/reports/{report}'
        self.assertEqual(self.client.get(self.root + '/observations').json(), [])
        self.assertEqual(self.client.get(path + '/review').json()['subject_status'], 'unverified')
        linked = self.client.put(path + '/subject', json={'revision': 1, 'state': 'confirmed'})
        self.assertEqual(linked.json(), {'revision': 2, 'subject_status': 'confirmed'})
        self.assertEqual(self.client.put(path + '/subject', json={'revision': 1, 'state': 'confirmed'}).json(), linked.json())
        self.assertEqual([row['code'] for row in self.client.get(self.root + '/observations').json()], ['alt'])
        with patch('backend.main.model_reply', return_value='谷丙转氨酶 82 IU/L。') as provider:
            second = self.client.post(self.root + '/assistant/messages', json=self.question([report]))
            self.assertEqual(second.status_code, 200, second.text)
            self.assertIn('SYNTH_PRIVATE_MEMORY', str(provider.call_args.kwargs['evidence']))
        reopened = self.client.put(path + '/subject', json={'revision': 2, 'state': 'unverified'})
        self.assertEqual(reopened.json()['subject_status'], 'unverified')
        self.assertEqual(self.client.get(self.root + '/observations').json(), [])
        self.assertTrue(self.client.get(path + '/saved-analysis?include_stale=true').json()['stale'])

    def test_label_conflict_overrides_legacy_confirmation(self):
        report = self.report(text='姓名：合成乙\n' + READING)
        path = self.root + f'/reports/{report}'
        self.assertEqual(self.client.get(path + '/review').json()['subject_status'], 'conflict')
        self.assertEqual(self.client.put(path + '/subject', json={'revision': 1, 'state': 'confirmed'}).status_code, 409)
        self.assertEqual(self.client.post(path + '/confirm', json=self.sample.confirmation_body(self.member, report)).status_code, 409)
        with patch('backend.main.model_reply', return_value='谷丙转氨酶 82 IU/L，高于本次参考范围。') as provider:
            response = self.client.post(self.root + '/assistant/messages', json=self.question([report]))
            self.assertEqual(response.status_code, 200, response.text)
            sent = str(provider.call_args)
            self.assertNotIn('合成乙', sent)
            self.assertIn('本次仅解读所提供的报告', response.json()['messages'][1]['content'])

    def test_unknown_pair_uses_individual_readings_on_both_routes(self):
        first = self.report(text=READING)
        second = self.report(text='谷丙转氨酶 | 35 | U/L | 0-40', date='2025-02-03', subject_confirmed=False)
        chat = self.client.post(self.root + '/assistant/conversations', json={}).json()['id']
        with patch('backend.main.model_reply') as provider, patch('backend.report_agent.request_tool_calls') as tools:
            fixed = self.client.post(self.root + '/assistant/messages',
                                     json=self.question([first, second], content='比较两份报告'))
            dynamic = self.client.post(self.root + '/assistant/report-comparison', json={
                'conversation_id': chat, 'destination': DESTINATION, 'question': '比较两份报告',
                'request_id': str(uuid4()), 'report_ids': [first, second]})
        provider.assert_not_called()
        tools.assert_not_called()
        for message in (fixed.json()['messages'][1], dynamic.json()):
            self.assertIn('82', message['content'])
            self.assertIn('35', message['content'])
            self.assertIn('核对受检者', message['content'])
            self.assertNotIn('一起看这几份报告', message['content'])

    def test_comparison_does_not_replace_saved_interpretation_including_legacy_rows(self):
        first = self.report(text=READING)
        second = self.report(text=READING, date='2025-02-03')
        chat = self.client.post(self.root + '/assistant/conversations', json={}).json()['id']
        with patch('backend.main.model_reply', return_value='谷丙转氨酶 82 IU/L。'):
            self.client.post(self.root + '/assistant/messages', json=self.question([first])).raise_for_status()
            self.client.post(self.root + '/assistant/messages',
                             json=self.question([first, second], content='比较两份报告')).raise_for_status()
        with patch('backend.report_agent.request_tool_calls', return_value={'content': '完成'}):
            agent = self.client.post(self.root + '/assistant/report-comparison', json={
                'conversation_id': chat, 'destination': DESTINATION, 'question': '比较两份报告',
                'request_id': str(uuid4()), 'report_ids': [first, second]}).json()
        with health.Session(health.engine) as db:
            db.get(health.AssistantMessage, agent['id']).mode = 'model'
            saved = db.get(health.MessageKnowledge, agent['id'])
            metadata = json.loads(saved.sources)
            metadata.pop('analysis_kind')
            saved.sources = json.dumps(metadata)
            db.commit()
        saved = self.client.get(self.root + f'/reports/{first}/saved-analysis').json()
        self.assertEqual(saved['analysis_kind'], 'report_interpretation')
        self.assertEqual(saved['text'], '谷丙转氨酶 82 IU/L。')

    def intercept_generation(self, change):
        send = httpx.Client.send
        payloads = []

        def intercept(client, request, **kwargs):
            if request.url.host != 'model.test':
                return send(client, request, **kwargs)
            payloads.append(json.loads(request.content))
            if len(payloads) == 1:
                change()
            return httpx.Response(200, request=request, json={'choices': [
                {'finish_reason': 'stop', 'message': {'content': '谷丙转氨酶 82 IU/L，高于参考范围。'}}]})

        return payloads, patch.object(httpx.Client, 'send', intercept)

    def test_memory_consent_revoked_after_generation_before_semantic_review(self):
        report = self.report(text=READING)
        memory_id = self.memory()

        def revoke():
            with health.Session(health.engine) as db:
                memory = db.get(health.HealthMemory, memory_id)
                memory.model_base = ''
                memory.revision += 1
                db.commit()

        payloads, intercept = self.intercept_generation(revoke)
        with intercept, patch('backend.main.review_report_blocks', side_effect=REVIEW_BLOCKS):
            response = self.client.post(self.root + '/assistant/messages', json=self.question([report]))
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(len(payloads), 1)
        self.assertIn('SYNTH_PRIVATE_MEMORY', str(payloads[0]))
        self.assertEqual(self.client.get(self.root + '/assistant/messages').json(), [])

    def test_read_grant_revoked_after_generation_before_semantic_review(self):
        report = self.report(text=READING)
        with health.Session(health.engine) as db:
            family = db.scalar(select(health.Account).where(health.Account.username == 'family'))
            db.add(health.Grant(member_id=self.member, account_id=family.id, scope='read'))
            db.commit()

        def revoke():
            with health.Session(health.engine) as db:
                db.execute(delete(health.Grant).where(health.Grant.member_id == self.member))
                db.commit()

        payloads, intercept = self.intercept_generation(revoke)
        with TestClient(health.app) as family, intercept, patch('backend.main.review_report_blocks', side_effect=REVIEW_BLOCKS):
            sign_in(family, 'family', 'Health2026!').raise_for_status()
            response = family.post(self.root + '/assistant/messages', json=self.question([report]))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(len(payloads), 1)
        self.assertEqual(self.client.get(self.root + '/assistant/messages').json(), [])

    def test_removing_memory_permission_marks_previously_saved_analysis_stale(self):
        report = self.report(text=READING)
        memory_id = self.memory()
        with patch('backend.main.model_reply', return_value='谷丙转氨酶 82 IU/L。'):
            self.client.post(self.root + '/assistant/messages', json=self.question([report])).raise_for_status()
        with health.Session(health.engine) as db:
            memory = db.get(health.HealthMemory, memory_id)
            memory.revision += 1
            memory.model_base = ''
            db.commit()
        path = self.root + f'/reports/{report}/saved-analysis'
        self.assertIsNone(self.client.get(path).json())
        self.assertTrue(self.client.get(path + '?include_stale=true').json()['stale'])

    def test_clinical_source_verification_does_not_authorize_definitive_personal_claims(self):
        source = {'id': 'KB-001', 'excerpt': '总体风险分层', 'source_review': 'source_verified'}
        evidence = {'医学依据': [source]}
        self.assertIsNotNone(citation_issue('你属于高危。[KB-001]', evidence))
        self.assertIsNotNone(citation_issue('你已确诊糖尿病。[KB-001]', evidence))
        self.assertIsNotNone(citation_issue('## 风险等级：高危。[KB-001]', evidence))
        self.assertIsNone(citation_issue('如果符合某项条件，需要结合其他结果评估总体风险。[KB-001]', evidence))
        self.assertIsNone(citation_issue('这项结果可能与几种情况有关，可结合后续结果判断。', evidence))

    def test_trace_events_exclude_context_and_patient_identifiers(self):
        logger = Mock()
        with patch.object(knowledge_debug, '_trace_logger', return_value=logger):
            knowledge_debug.record('trace', 'model_request', context={'private': 'SECRET'}, request='SECRET',
                                   question='SECRET', destination='SECRET', reports=1, citations=['REPORT-007'])
        _, event = logger.info.call_args.args
        self.assertNotIn('SECRET', event)
        self.assertNotIn('REPORT-007', event)
        self.assertEqual(json.loads(event)['reports'], 1)
        self.assertEqual(json.loads(event)['citation_count'], 1)


if __name__ == '__main__':
    try:
        result = unittest.main(exit=False)
    finally:
        health.engine.dispose()
        fixture.temporary.cleanup()
    raise SystemExit(not result.result.wasSuccessful())
