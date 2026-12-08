"""Stage 3C end-to-end authorization tests using a synthetic, isolated SQLite fixture."""

import json
from datetime import timedelta
from unittest import TestCase, main, mock
from uuid import uuid4

from fastapi.testclient import TestClient

from backend import verify_family_subject_links as fixtures


DESTINATION = 'https://isolated.test/v1'
REPLY = '可先核对档案记录的主体、时间和来源。'


class FamilyMemory3CSafetyTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.FamilySubjectTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client = self.fixture.client
        self.member = self.fixture.member
        self.health = fixtures.health

    def path(self, member=None):
        return self.fixture.member_path(self.member if member is None else member)

    def create(self, kind, record_type, name, *, member=None, source=None, confirmed=True, **data):
        return self.fixture.accept(self.client.post(self.path(member) + '/health-facts', json={
            'kind': kind, 'record_type': record_type, 'data': {'name': name, **data},
            'source': source or {'kind': 'self_report'}, 'confirm': confirmed,
        }))

    def history_fact(self, name, **kwargs):
        return self.create('history', 'reported_history', name, **kwargs)

    def withdraw(self, fact, member=None):
        return self.fixture.accept(self.client.post(self.path(member) + f'/health-facts/{fact["id"]}/revoke',
            json={'revision': fact['revision'], 'reason': '合成测试撤回原记录'}))

    def deactivate_family(self, fact):
        return self.fixture.accept(self.client.post(self.path() + f'/health-facts/{fact["id"]}/state',
            json={'revision': fact['revision'], 'active': False, 'reason': '合成测试停止使用此记录'}))

    def question(self, content, *, member=None, client=None, include=True, model=REPLY, conversation=None):
        with mock.patch.object(self.health, 'model_configuration', return_value=('isolated-test', 'isolated-test', DESTINATION)), \
             mock.patch.object(self.health, 'grounded_chat_reply',
                               side_effect=model if callable(model) else None,
                               return_value=REPLY if callable(model) else model) as transport:
            response = (client or self.client).post(self.path(member) + '/assistant/messages', json={
                'content': content, 'model_destination': DESTINATION, 'include_health_context': include,
                'conversation_id': conversation,
            })
        return response, transport

    def background(self, transport):
        self.assertTrue(transport.called, 'Expected the ordinary health model route')
        return transport.call_args.args[2]['个体化背景']

    def fact_ids(self, transport):
        return {row['id'] for row in self.background(transport).get('结构化健康事实', [])}

    @staticmethod
    def fact_id(record):
        return f'FACT-{record["id"]:03}'

    def test_model_send_requires_context_opt_in_and_relevant_facts_only(self):
        history = self.history_fact('合成既往肺病甲', occurred_on='2024-09',
            source={'kind': 'self_report', 'note': '仅用于本地来源审计的隐私备注'})
        self.history_fact('另一个合成病史乙')
        self.create('medication', 'actual_use', '不相关合成药丙', status='active')
        prompt = '结合我的健康档案，合成既往肺病甲这条既往病史有哪些信息还需要核对？'
        response, transport = self.question(prompt, include=False)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), set())

        response, transport = self.question(prompt)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), {self.fact_id(history)})
        serialized = json.dumps(self.background(transport), ensure_ascii=False)
        for value in ('2024-09', 'self_report'):
            self.assertIn(value, serialized)
        for value in ('仅用于本地来源审计的隐私备注', '另一个合成病史乙', '不相关合成药丙'):
            self.assertNotIn(value, serialized)

        response, transport = self.question('今天的星期几怎么用英文说？')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), set())

    def test_named_medication_does_not_select_unrelated_stopped_or_disease_context(self):
        medication = self.create('medication', 'actual_use', '合成左甲状腺素甲', status='stopped', end_date='2025-01-16')
        self.create('medication', 'actual_use', '合成无关药乙', status='paused')
        self.history_fact('合成甲状腺功能减退丙')
        response, transport = self.question('我的合成左甲状腺素甲什么时候停用？')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), {self.fact_id(medication)})

    def test_named_same_drug_facets_require_context_opt_in_and_own_subject(self):
        use = self.create('medication', 'actual_use', '合成甲片', frequency='不固定')
        plan = self.create('medication', 'prescribed', '合成甲片', dose='4', unit='mg',
                           source={'kind': 'reported_clinician_plan'})
        self.create('medication', 'prescribed', '合成无关片', dose='10', unit='mg',
                    source={'kind': 'reported_clinician_plan'})
        self.create('medication', 'actual_use', '合成甲片', member=self.fixture.father, dose='11', unit='mg')
        question = '我把合成甲片登记为每周几次。这是我填的使用情况，还是医生制定的方案？'
        response, transport = self.question(question)
        self.assertEqual(response.status_code, 200, response.text)
        ledger = {row['id']: row for row in self.background(transport)['结构化健康事实']}
        self.assertEqual(set(ledger), {self.fact_id(use), self.fact_id(plan)})
        self.assertEqual(ledger[self.fact_id(use)]['record_type'], 'actual_use')
        self.assertEqual(ledger[self.fact_id(plan)]['source_kind'], 'reported_clinician_plan')

        response, transport = self.question(question, include=False)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), set())

        response, transport = self.question('普通情况下合成甲片为什么做成片剂？')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), set())

    def test_medication_readback_preserves_dose_unit_and_prescription_status(self):
        from backend.assistant_evidence import direct_medication_readback

        medication = {'id': 'FACT-001', 'name': '合成甲状腺药', 'kind': 'medication', 'record_type': 'prescribed',
                      'subject': '该档案成员', 'data': {'status': 'active', 'dose': '50', 'unit': 'μg'}}
        answer = direct_medication_readback('我的合成甲状腺药剂量记录是什么？', [medication], '')
        self.assertIn('50 μg', answer)
        self.assertIn('无法由此证明实际服药', answer)
        self.assertEqual(direct_medication_readback('我的合成甲状腺药剂量应该怎么调整？', [medication], ''), '')

    def test_comparison_and_action_threshold_need_applicable_evidence(self):
        from backend.assistant_evidence import citation_issue, ordinary_health_scope_issue
        from backend.clinical_applicability import comparison_dimensions

        history = [{'id': 1, 'code': 'fbg', 'value': 5.4, 'unit': 'mmol/L', 'condition': '空腹',
                    'measured_at': '2025-01-01', 'report_id': 10},
                   {'id': 2, 'code': 'glucose', 'value': 7.5, 'unit': 'mmol/L', 'condition': '未知',
                    'measured_at': '2025-02-01', 'report_id': 20}]
        dimensions = comparison_dimensions(history)
        self.assertEqual(dimensions[0]['condition'], 'unknown')
        evidence = {'测量口径核对': dimensions, '报告证据': {'REPORT-010': 10, 'REPORT-020': 20}}
        self.assertIsNotNone(citation_issue('两次血糖检测口径不同 [REPORT-010] [REPORT-020]。', evidence))
        self.assertIsNone(citation_issue('两次血糖的检测口径是否不同仍待核对 [REPORT-010] [REPORT-020]。', evidence))
        self.assertIsNotNone(ordinary_health_scope_issue('家庭血压持续超过 130 mmHg 就诊。', {}))

    def test_source_member_and_requested_relative_are_separate_subjects(self):
        own = self.history_fact('合成血管病甲')
        mother = self.create('family_history', 'family_condition', '合成血管病甲', relationship='母亲',
            source={'kind': 'caregiver_report'}, occurred_on='2021')
        self.create('family_history', 'family_condition', '合成血管病甲', relationship='父亲')
        self.history_fact('合成血管病甲', member=self.fixture.father)
        response, transport = self.question('只结合我母亲的合成血管病甲家族史，说明这条信息能支持哪些风险判断？')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), {self.fact_id(mother)})
        payload = json.dumps(self.background(transport), ensure_ascii=False)
        self.assertIn('母亲', payload)
        self.assertIn('caregiver_report', payload)
        self.assertNotIn(self.fact_id(own), payload)

    def test_model_excludes_pending_expired_inactive_and_conflicting_facts(self):
        names = ('合成待确认病甲', '合成已过期病乙', '合成冲突病丙', '合成停用病丁')
        self.history_fact(names[0], confirmed=False)
        self.history_fact(names[1], valid_until=(self.health.weekly_today() - timedelta(days=1)).isoformat())
        self.history_fact(names[2])
        self.create('history', 'denied_history', names[2])
        self.deactivate_family(self.create('family_history', 'family_condition', names[3], relationship='父亲'))
        prompt = f'我想结合自己的病史和父亲的家族史，核对{"、".join(names)}能否作为评估风险的资料？'
        response, transport = self.question(prompt)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), set())

    def test_revised_or_withdrawn_fact_invalidates_an_answer_in_an_older_conversation(self):
        fact = self.history_fact('需更正的合成病史甲')
        path = self.path() + '/assistant'
        conversation = self.fixture.accept(self.client.post(path + '/conversations', json={'title': '合成历史回归'}))['id']
        prompt = '我的需更正的合成病史甲这条档案能说明什么情况？'
        response, transport = self.question(prompt, conversation=conversation)
        original = self.fixture.accept(response)['messages'][1]
        self.assertEqual(self.fact_ids(transport), {self.fact_id(fact)})
        updated = self.fixture.revise(fact, name='更正后的合成病史乙')

        thread = self.fixture.accept(self.client.get(path + '/messages', params={'conversation_id': conversation}))
        stale = next(row for row in thread if row['id'] == original['id'])
        self.assertTrue(stale['analysis_stale'])
        self.assertNotIn(REPLY, stale['content'])
        response, transport = self.question('我的更正后的合成病史乙还缺哪些资料？')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), {self.fact_id(updated)})
        self.assertNotIn('需更正的合成病史甲', json.dumps(self.background(transport), ensure_ascii=False))
        self.withdraw(updated)
        response, transport = self.question('我的更正后的合成病史乙还缺哪些资料？')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), set())

    def test_removing_grant_after_context_read_prevents_dispatch_and_review(self):
        self.history_fact('代看档案合成病史甲')
        _, username = self.fixture.new_account()
        delegate = TestClient(self.health.app)
        self.addCleanup(delegate.close)
        self.fixture.accept(fixtures.sign_in(delegate, username, 'Health2026!'))
        path = self.path() + '/grants'
        self.fixture.accept(self.client.post(path, json={'username': username, 'scope': 'read'}))
        grant = next(row for row in self.fixture.accept(self.client.get(path)) if row['scope'] == 'read')
        prompt = '结合当前成员代看档案合成病史甲，核对这段既往病史还有什么不确定？'
        guard = self.health.scoped_model_guard

        def wrap_guard(*args, **kwargs):
            check = guard(*args, **kwargs)
            self.fixture.accept(self.client.delete(path + f'/{grant["id"]}'))
            return check

        with mock.patch.object(self.health, 'scoped_model_guard', side_effect=wrap_guard):
            response, transport = self.question(prompt, client=delegate)
        self.assertEqual(response.status_code, 403, response.text)
        transport.assert_not_called()
        denied = delegate.post(self.path() + '/health-context/preview', json={'query': '代看档案合成病史甲'})
        self.assertEqual(denied.status_code, 403, denied.text)
        self.assertEqual(denied.headers['Cache-Control'], 'private, no-store')

    def test_withdrawal_during_generation_blocks_completed_reply(self):
        fact = self.history_fact('运行中撤回合成病史')

        def reply(*args, **kwargs):
            self.withdraw(fact)
            return REPLY

        response, transport = self.question('我的运行中撤回合成病史需要怎样核对？', model=reply)
        self.assertEqual(self.fact_ids(transport), {self.fact_id(fact)})
        self.assertEqual(response.status_code, 409, response.text)
        self.assertNotIn(REPLY, response.text)

    def test_revoked_family_access_blocks_inflight_chat_reply_and_its_history(self):
        fact = self.history_fact('代看期间撤权合成病史')
        _, username = self.fixture.new_account()
        delegate = TestClient(self.health.app)
        self.addCleanup(delegate.close)
        self.fixture.accept(fixtures.sign_in(delegate, username, 'Health2026!'))
        grants = self.path() + '/grants'
        grant_body = {'username': username, 'scope': 'read'}
        self.fixture.accept(self.client.post(grants, json=grant_body))
        grant = next(row for row in self.fixture.accept(self.client.get(grants)) if row['scope'] == 'read')
        chat = self.fixture.accept(delegate.post(self.path() + '/assistant/conversations', json={}))

        def reply(*args, **kwargs):
            self.fixture.accept(self.client.delete(grants + f"/{grant['id']}"))
            return REPLY

        response, transport = self.question('当前成员的代看期间撤权合成病史需要怎样核对？',
            client=delegate, conversation=chat['id'], model=reply)
        self.assertEqual(self.fact_ids(transport), {self.fact_id(fact)})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotIn(REPLY, response.text)
        messages = self.path() + '/assistant/messages'
        self.assertEqual(delegate.get(messages, params={'conversation_id': chat['id']}).status_code, 403)
        self.fixture.accept(self.client.post(grants, json=grant_body))
        self.assertEqual(self.fixture.accept(delegate.get(messages, params={'conversation_id': chat['id']})), [])

    def test_removing_source_document_invalidates_associated_fact_and_older_answer(self):
        identifier = self.fixture.sample.report(self.member, uuid4().hex)
        fact = self.history_fact('合成报告关联病史甲', source={'kind': 'report_reference', 'report_id': identifier})
        path = self.path() + '/assistant'
        conversation = self.fixture.accept(self.client.post(path + '/conversations', json={'title': '合成报告来源复核'}))['id']
        prompt = '我的合成报告关联病史甲这项档案信息需要核对哪些内容？'
        response, transport = self.question(prompt, conversation=conversation)
        prior = self.fixture.accept(response)['messages'][1]
        self.assertEqual(self.fact_ids(transport), {self.fact_id(fact)})
        self.assertIn('report_reference', json.dumps(self.background(transport), ensure_ascii=False))

        self.fixture.accept(self.client.delete(self.path() + f'/reports/{identifier}'))
        self.assertFalse(next(row for row in self.fixture.facts() if row['id'] == fact['id'])['source_available'])
        thread = self.fixture.accept(self.client.get(path + '/messages', params={'conversation_id': conversation}))
        self.assertTrue(next(row for row in thread if row['id'] == prior['id'])['analysis_stale'])
        response, transport = self.question(prompt)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.fact_ids(transport), set())


if __name__ == '__main__':
    main()
