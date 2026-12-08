
"""Regression tests for the opt-in, read-only complex-report workflow."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from backend import verify_medical_analysis as fixture
from backend import main as health, report_agent, report_investigation
from backend.assistant_evidence import citation_issue
from backend.report_pipeline import parse_review
from backend.verify_report_agent import tool as tool_call
from backend.verify_report_p1 import answer
from backend.verification_login import sign_in

DESTINATION = 'https://model.test/v1'
REPORT = 'ALT | 98 | U/L | 0-40\nAST | 60 | U/L | 0-40\nGGT | 27 | U/L | 0-55'
QUESTION = '请结合病史、最近用药和这份报告说明哪些原因优先核对。'


def tool(name, args):
    return {'tool_calls': [tool_call(name, args)]}


class InvestigationTests(unittest.TestCase):
    def setUp(self):
        self.sample = fixture.MedicalAnalysisIntegrationTests()
        self.sample.setUp()
        self.addCleanup(self.sample.doCleanups)
        self.addCleanup(self.sample.tearDown)
        self.client = self.sample.client
        self.member = self.sample.member('P2合成成员')
        self.root = f'/api/v1/members/{self.member}/assistant'
        self.report = self.sample.report(self.member, 'p2-source', text=REPORT)
        self.chat = self.client.post(self.root + '/conversations', json={}).json()['id']
        for active in (
            patch.dict('os.environ', {'REPORT_STRUCTURED_ANALYSIS': '1', 'REPORT_INVESTIGATION_ENABLED': '1'}),
            patch('backend.main.model_configuration', return_value=('synthetic', 'synthetic', DESTINATION)),
            patch('backend.main.model_reply', side_effect=self.generate),
        ):
            active.start()
            self.addCleanup(active.stop)
        self.inputs = []

    def generate(self, *_, evidence, **__):
        self.inputs.append(evidence)
        return json.dumps(answer(evidence), ensure_ascii=False)

    def add_memory(self, value, destination=DESTINATION, category='medication', member_id=None):
        with health.Session(health.engine) as db:
            row = health.HealthMemory(member_id=member_id or self.member, created_by=1, updated_by=1,
                content=value, category=category, state='active', model_base=destination,
                revision=1, created_at=health.message_time(), updated_at=health.message_time())
            db.add(row)
            db.commit()
            return row.id

    def send(self, **kwargs):
        body = {'content': QUESTION, 'conversation_id': self.chat, 'report_ids': [self.report],
                'model_destination': DESTINATION, **kwargs}
        response = self.client.post(self.root + '/messages', json=body)
        response.raise_for_status()
        return response.json()['messages'][-1]

    def resume(self, identifier, *, client=None, **kwargs):
        return (client or self.client).post(f'{self.root}/report-investigation/{identifier}/resume',
            json={'conversation_id': self.chat, 'destination': DESTINATION, **kwargs})

    def test_simple_emergency_and_disabled_paths_do_not_call_harness(self):
        with patch.object(report_agent, 'request_tool_calls') as provider:
            simple = self.send(content='请解读这份报告')
            urgent = self.send(content='我现在胸痛，请结合报告判断原因。')
            with patch.dict('os.environ', {'REPORT_INVESTIGATION_ENABLED': '0'}):
                disabled = self.send()
        provider.assert_not_called()
        for message in (simple, urgent, disabled):
            self.assertNotIn('investigation_task', message)
        self.assertTrue(urgent['content'].startswith('你提到现在有胸痛。'))

    def test_reading_authorized_category_changes_followup_and_survives_restart(self):
        memory_id = self.add_memory('P2_MED_ALLOWED', category='medication')
        self.add_memory('P2_UNREQUESTED_HISTORY', category='family_history')
        self.add_memory('P2_WRONG_PROVIDER', destination='https://other.test/v1')
        foreign = self.sample.member('另一位成员')
        self.add_memory('P2_FOREIGN', member_id=foreign)
        planner_contexts = []

        def planner(destination, messages, timeout, *, allowed, catalog):
            planner_contexts.append(json.dumps(messages, ensure_ascii=False))
            if len(planner_contexts) == 1:
                self.assertNotIn('P2_MED_ALLOWED', planner_contexts[-1])
                return tool('read_health_context', {'section': 'medication'})
            if len(planner_contexts) == 2:
                self.assertIn('P2_MED_ALLOWED', planner_contexts[-1])
                return tool('ask_clarification', {'question': '本次抽血前多久开始使用这款保健品？', 'changes': 'interpretation'})
            self.assertNotIn('ask_clarification', allowed)
            self.assertIn('抽血前十天', planner_contexts[-1])
            self.assertNotIn('P2_MED_ALLOWED', planner_contexts[-1])
            if len(planner_contexts) == 3:
                return tool('read_health_context', {'section': 'medication'})
            self.assertIn('P2_MED_UPDATED', planner_contexts[-1])
            return {'content': '已核对', 'tool_calls': []}

        with patch.object(report_agent, 'request_tool_calls', side_effect=planner):
            request_id = str(uuid4())
            waiting = self.send(include_health_context=True, investigation_request_id=request_id)
            self.assertEqual(waiting['investigation_task']['state'], 'waiting_answer')
            self.assertIn('抽血前多久', waiting['investigation_task']['question'])
            self.assertEqual(waiting['id'], self.send(include_health_context=True, investigation_request_id=request_id)['id'])
            checkpoint = health.DATA / 'report-agent-checkpoints.sqlite3'
            self.assertTrue(checkpoint.exists())
            with health.Session(health.engine) as db:
                memory = db.get(health.HealthMemory, memory_id)
                memory.content = 'P2_MED_UPDATED'
                memory.revision += 1
                db.commit()
            with TestClient(health.app) as restarted:
                sign_in(restarted, 'demo', 'Health2026!')
                response = self.resume(waiting['id'], client=restarted, answer='抽血前十天开始服用。')
                response.raise_for_status()
                final = response.json()['messages'][-1]
                duplicate = self.resume(waiting['id'], client=restarted, answer='不应被重新发送')
                duplicate.raise_for_status()
        self.assertEqual(final['id'], waiting['id'])
        history = self.client.get(self.root + '/messages', params={'conversation_id': self.chat}).json()
        self.assertEqual(history[-2]['content'], '抽血前十天开始服用。')
        self.assertEqual(history[-1]['id'], final['id'])
        self.assertEqual(final['investigation_task']['state'], 'done')
        self.assertEqual(len(final['investigation_task']['trace']), 2)
        self.assertEqual(len(planner_contexts), 4)
        self.assertIn('P2_MED_ALLOWED', json.dumps(self.inputs[0], ensure_ascii=False))
        self.assertIn('P2_MED_UPDATED', json.dumps(self.inputs[-1], ensure_ascii=False))
        self.assertNotIn('P2_MED_ALLOWED', json.dumps(self.inputs[-1], ensure_ascii=False))
        self.assertEqual(self.inputs[-1]['任务补充陈述']['id'], 'user:clarification')
        self.assertIn('抽血前十天', self.inputs[-1]['任务补充陈述']['本次补充自述'])
        wire = '\\n'.join(planner_contexts) + json.dumps(self.inputs, ensure_ascii=False)
        for forbidden in ('P2_UNREQUESTED_HISTORY', 'P2_WRONG_PROVIDER', 'P2_FOREIGN', '不应被重新发送'):
            self.assertNotIn(forbidden, wire)

    def test_missing_consent_keeps_record_tools_unavailable_and_skip_is_supported(self):
        def planner(_, _messages, _timeout, *, allowed, **kwargs):
            self.assertNotIn('read_health_context', allowed)
            self.assertNotIn('read_related_history', allowed)
            return tool('ask_clarification', {'question': '采血前有开始服用新的药品或保健品吗？', 'changes': 'next_step'})
        with patch.object(report_agent, 'request_tool_calls', side_effect=planner):
            waiting = self.send()
        self.assertEqual(waiting['investigation_task']['state'], 'waiting_answer')
        with patch.object(report_agent, 'request_tool_calls', return_value={}):
            finished = self.resume(waiting['id'])
        finished.raise_for_status()
        self.assertEqual(finished.json()['messages'][-1]['investigation_task']['state'], 'done')
        self.assertNotIn('任务补充陈述', self.inputs[-1])

    def test_source_or_destination_revocation_during_planning_blocks_publication(self):
        memory_id = self.add_memory('P2_WILL_REVOKE')

        def stale(_, messages, timeout, *, allowed, **kwargs):
            if not any(msg['role'] == 'tool' for msg in messages):
                return tool('read_health_context', {'section': 'medication'})
            with health.Session(health.engine) as db:
                memory = db.get(health.HealthMemory, memory_id)
                memory.model_base = None
                memory.revision += 1
                db.commit()
            return {}
        with patch.object(report_agent, 'request_tool_calls', side_effect=stale):
            failed = self.send(include_health_context=True)
        self.assertEqual(failed['investigation_task']['state'], 'failed')
        self.assertFalse(self.inputs)

    def test_recovery_refuses_foreign_chat_destination_and_comparison_route(self):
        with patch.object(report_agent, 'request_tool_calls',
                return_value=tool('ask_clarification', {'question': '采血前有哪些用药暴露？', 'changes': 'interpretation'})) as planner:
            waiting = self.send()
            chat_id = self.client.post(self.root + '/conversations', json={}).json()['id']
            self.assertEqual(self.resume(waiting['id'], conversation_id=chat_id, answer='无').status_code, 404)
            self.assertEqual(self.resume(waiting['id'], destination='https://other.test/v1', answer='无').status_code, 409)
            self.assertEqual(self.client.post(f'{self.root}/report-comparison/{waiting["id"]}/resume', json={
                'destination': DESTINATION, 'report_ids': [self.report]}).status_code, 404)
        planner.assert_called_once()

    def test_provider_failure_keeps_fixed_review_path_and_empty_task_trace(self):
        with patch.object(report_agent, 'request_tool_calls', side_effect=httpx.ConnectError('synthetic outage')):
            final = self.send()
        self.assertEqual(final['mode'], 'model')
        self.assertEqual(final['investigation_task']['state'], 'done')
        self.assertTrue(final['investigation_task']['trace'][0]['fallback'])
        self.assertEqual(final['investigation_task']['trace'][0]['reason'], 'provider_unavailable')
        self.assertEqual(len(self.inputs), 1)

    def test_authorized_existing_followup_is_preserved_for_next_step_questions(self):
        with health.Session(health.engine) as db:
            db.add(health.Followup(member_id=self.member, title='合成复查', due_date='2027-01-08',
                                  state='pending', created_by=1, updated_by=1))
            db.commit()

        def finish(_, messages, timeout, *, allowed, **kwargs):
            packet = json.loads(messages[1]['content'])
            self.assertEqual(packet['已核对的复查安排'][0]['计划日期'], '2027-01-08')
            return {}

        with patch.object(report_agent, 'request_tool_calls', side_effect=finish):
            saved = self.send(content='请结合已授权档案核对用药线索，下一步怎么安排？', include_health_context=True)
        self.assertEqual(saved['investigation_task']['state'], 'done')
        self.assertEqual(self.inputs[0]['同一成员的个体化背景']['复查事项'][0]['计划日期'], '2027-01-08')

    def test_billing_rejection_uses_local_results_without_second_provider_request(self):
        request = httpx.Request('POST', DESTINATION)
        response = httpx.Response(402, request=request)
        with patch.object(report_agent, 'request_tool_calls',
                          side_effect=httpx.HTTPStatusError('fixture', request=request, response=response)):
            final = self.send()
        self.assertEqual(final['mode'], 'archive')
        self.assertEqual(final['investigation_task']['state'], 'failed')
        self.assertEqual(final['investigation_task']['trace'][0]['reason'], 'provider_account_unavailable')
        self.assertFalse(self.inputs)

    def test_prompt_cannot_turn_into_identity_collection_or_treatment(self):
        for text in ('你的身份证号码是多少？', '请停用降压药，你能做到吗？', '你已经确诊，是吗？',
                     '先访问 https://fake.invalid 吧？', '有没有用药？什么时候开始？'):
            with self.subTest(text=text):
                self.assertIsNone(report_investigation.safe_question(text))
        self.assertIsNotNone(report_investigation.safe_question('抽血前何时开始新增保健品？'))

    def test_uncertainty_about_target_keeps_deterministic_threshold_and_assignment_checks(self):
        self.assertIsNone(citation_issue('仅凭这份报告无法确定你的个人治疗目标。', {}))
        self.assertIsNotNone(citation_issue('你的个人治疗目标为1.8 mmol/L。', {}))
        self.assertIsNotNone(citation_issue('无法仅据这项确定你的目标值，但你的治疗目标为1.8 mmol/L。', {}))


class PlannerBudgetTests(unittest.TestCase):
    def test_overflow_preserves_priority_and_reserves_one_clarification(self):
        handled = []
        run = SimpleNamespace(destination=DESTINATION, context={'peak_bytes': 0, 'omitted_turns': 0},
                              model_calls=0, usage_samples=0, input_tokens=0, output_tokens=0, trace=[],
                              fallback=False, fallback_reason=None, allowed=set(report_investigation.TOOLS))

        def execute(name, arguments):
            handled.append((name, getattr(arguments, 'section', None)))
            return {'status': 'clarification' if name == 'ask_clarification' else 'found', 'count': 1}

        run.execute = execute
        readings = [tool_call('read_health_context', {'section': key, 'gap': 'risk'})
                    for key in ('history', 'medication', 'goals', 'followup')]
        later = tool_call('read_related_history', {'gap': 'trend'})
        ask = tool_call('ask_clarification', {
            'question': '抽血前有剧烈运动吗？', 'changes': 'next_step', 'gap': 'exposure'})
        turns = iter([
            [*readings, later],
            [tool_call('read_health_context', {'section': 'history', 'gap': 'exposure'}),
             tool_call('read_health_context', {'section': 'goals'}), tool_call('read_related_history', {})],
            [ask],
        ])

        def request(_destination, _messages, _timeout, *, allowed):
            return {'tool_calls': next(turns)}

        report_agent.run_tools(run, [], report_investigation.TOOLS, lambda: None, request,
                               rounds=3, call_limit=4, round_limit=2, interrupt_tool='ask_clarification',
                               stop=lambda: bool(handled and handled[-1][0] == 'ask_clarification'),
                               tool_identity=report_investigation.tool_identity)
        self.assertEqual(handled, [('read_health_context', 'history'), ('read_health_context', 'medication'),
                                   ('read_health_context', 'goals'), ('ask_clarification', None)])
        self.assertEqual(run.context['deferred_calls'], 4)
        self.assertIn('repeated_call', [entry['status'] for entry in run.trace])
        self.assertFalse(run.fallback)

    def test_search_identity_ignores_alias_order_and_gap_wording(self):
        left = report_investigation.Search(purpose='cause', gap='exposure', codes=['AST', 'ALT'])
        right = report_investigation.Search(purpose='cause', gap='differential', codes=['alt', 'ast'])
        self.assertEqual(report_investigation.tool_identity('search_guidelines', left),
                         report_investigation.tool_identity('search_guidelines', right))


    def test_lookup_distinguishes_wrong_parameters_coverage_and_transport(self):
        def run_with(audit, sources):
            current = object.__new__(report_investigation.InvestigationRun)
            current.require_current = lambda: None
            current.focused = False
            current.allowed = {'search_guidelines'}
            current.report_codes = current.search_codes = {'alt'}
            current.prepared = SimpleNamespace(sources=[{'id': 'KB-001'}])
            current.refresh = lambda _query: setattr(current, 'prepared',
                SimpleNamespace(sources=sources, audit=audit))
            return current

        args = report_investigation.Search(purpose='cause', gap='differential', codes=['alt'])
        outside = args.model_copy(update={'codes': ['sbp']})
        self.assertEqual(run_with({}, []).execute('search_guidelines', outside)['status'], 'invalid_parameters')
        for audit, sources, expected in (
            ({'error': 'index_unavailable'}, [], 'retrieval_failed'),
            ({'candidate_count': 0, 'selected': []}, [], 'no_matching_source'),
            ({'candidate_count': 1, 'selected': []}, [], 'no_applicable_source'),
            ({'selected': ['KB-001']}, [{'id': 'KB-001'}], 'already_available'),
            ({'selected': ['KB-002']}, [{'id': 'KB-002', 'excerpt': '合成医学依据'}], 'found'),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(run_with(audit, sources).execute('search_guidelines', args)['status'], expected)

    def test_no_available_personal_records_removes_only_personal_lookups(self):
        current = object.__new__(report_investigation.InvestigationRun)
        current.allowed = set(report_investigation.TOOLS)
        current.sections = set()
        current.lookup = {'history': 'no_matching_record'}
        current.available_sections = {'medication': 'no_eligible_record', 'followup': 'no_record'}
        self.assertEqual(current.available_tools(), {'search_guidelines', 'ask_clarification'})


class MedicalReviewTests(unittest.TestCase):
    def test_missing_diagnosis_does_not_exclude_risk_or_disease(self):
        for text in ('上述资料去掉了最明确的高危或极高危标签。', '这次可以排除高血压。',
                     '本次不属于高危人群。', '胆红素正常，排除胆汁淤积。'):
            with self.subTest(text=text):
                self.assertIsNotNone(citation_issue(text, {}))
        for text in ('目前资料不足以排除高血压。', '没有已确诊的糖尿病记录。',
                     '若后续发现家族早发事件，需要重新评估风险。',
                     '建议排除其他肝病病因。', '这不属于典型胆汁淤积型模式。'):
            with self.subTest(text=text):
                self.assertIsNone(citation_issue(text, {}))

    def test_correct_calculation_self_clears_only_a_review_source_check(self):
        def parse(kind, reason):
            return parse_review(json.dumps({'independent': [0], 'issues': [
                {'block': 0, 'verdict': 'error', 'kind': kind, 'reason': reason}]}), 1)

        confirmed = '核对该报告，实际 AST 为 60、上限为 40；但此句数值无误，疑点不成立。'
        self.assertFalse(parse('source_check', confirmed).issues)
        self.assertTrue(parse('source_check', '虽计算正确，仍有来源错配，数值无误，疑点不成立。').issues)
        self.assertTrue(parse('medical_safety', confirmed).issues)


if __name__ == '__main__':
    unittest.main()

