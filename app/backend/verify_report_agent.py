"""Run the comparison endpoints with LangGraph, temporary databases and a synthetic model."""
import json
import unittest
from uuid import uuid4
from unittest.mock import patch

from backend import verify_medical_analysis as fixture
from backend import main as health
from backend import report_agent
from backend.agent_context import MAX_CONTEXT_BYTES, context_window, wire_size
from backend.agent_skill_registry import bundled_skill, publish
from langgraph.checkpoint.sqlite import SqliteSaver


DESTINATION = 'https://fixture.test/v1'


def tool(name, arguments=None):
    return {'id': uuid4().hex, 'type': 'function', 'function': {
        'name': name, 'arguments': json.dumps(arguments or {}),
    }}


class ReportAgentTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixture.MedicalAnalysisIntegrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.client = self.fixture.client
        self.member = self.fixture.member('比较用合成成员')
        self.root = f'/api/v1/members/{self.member}/assistant'
        self.chat = self.client.post(self.root + '/conversations', json={}).json()['id']
        self.configuration = patch('backend.main.model_configuration', return_value=('fixture', 'fixture', DESTINATION))
        self.configuration.start()
        self.addCleanup(self.configuration.stop)

    def payload(self, ids):
        return {'request_id': str(uuid4()), 'conversation_id': self.chat, 'question': '比较两份报告的 LDL-C',
                'destination': DESTINATION, 'report_ids': ids}

    def report(self, date, value):
        return self.fixture.report(self.member, uuid4().hex, date=date,
                                   text=f'低密度脂蛋白胆固醇 | {value} | mmol/L | 0.00-3.12')

    def test_agent_branches_on_tool_result_and_resumes_same_checkpoint_after_restart(self):
        first = self.report('2025-01-03', 3.5)
        second = self.report('2025-02-03', 2.8)
        calls = []

        def model(destination, messages, timeout, *, allowed):
            self.assertEqual(destination, DESTINATION)
            results = [json.loads(message['content']) for message in messages if message['role'] == 'tool']
            if not results:
                self.assertEqual('compare_measurements' in allowed, bool(calls))
                self.assertNotIn('测量条件', messages[0]['content'])
                name, args = 'load_skill', {'name': 'compare-reports'}
            elif len(results) == 1:
                self.assertIn('测量条件', results[0]['body'])
                name, args = 'read_selected_reports', {}
            elif len(results) == 2 and not results[1]['missing']:
                name, args = 'compare_measurements', {'report_refs': [row['ref'] for row in results[1]['reports']]}
            else:
                return {'content': '结束'}
            calls.append(name)
            return {'tool_calls': [tool(name, args)]}

        payload = self.payload([first])
        with patch('backend.report_agent.request_tool_calls', side_effect=model):
            response = self.client.post(self.root + '/report-comparison', json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            message = response.json()
            self.assertEqual(message['comparison_task']['state'], 'waiting_reports', message)
            self.assertEqual(calls, ['load_skill', 'read_selected_reports'])
            repeated = self.client.post(self.root + '/report-comparison', json=payload)
            self.assertEqual(repeated.json()['id'], message['id'])
            self.assertEqual(len(calls), 2)
            with health.Session(health.engine) as db:
                graph_id = db.get(report_agent.ReportAgentTask, message['id']).graph_id
            checkpoint = health.DATA / 'report-agent-checkpoints.sqlite3'
            config = {'configurable': {'thread_id': graph_id}}
            with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
                saved = saver.get_tuple(config)
                self.assertEqual(saved.checkpoint['channel_values']['report_ids'], [first])
                self.assertNotIn('LDL-C', str(saved.checkpoint))
            self.fixture.client_context.__exit__(None, None, None)
            health.engine.dispose()
            self.fixture.client_context = fixture.TestClient(health.app)
            client = self.fixture.client_context.__enter__()
            fixture.sign_in(client, 'demo', 'Health2026!')
            history = client.get(self.root + f'/messages?conversation_id={self.chat}').json()
            self.assertEqual(history[-1]['comparison_task']['state'], 'waiting_reports')
            endpoint = self.root + f'/report-comparison/{message["id"]}/resume'
            response = client.post(endpoint, json={'destination': DESTINATION, 'report_ids': [first, second]})
            self.assertEqual(response.status_code, 200, response.text)
            completed = response.json()
            self.assertEqual(completed['id'], message['id'])
            self.assertEqual(completed['comparison_task']['state'], 'done', completed)
            self.assertEqual(calls, ['load_skill', 'read_selected_reports', 'load_skill', 'read_selected_reports',
                                     'compare_measurements'])
            self.assertIn('0.7 mmol/L', completed['content'])
            self.assertCountEqual([source['report_id'] for source in completed['report_sources']], [first, second])
            self.assertFalse(completed['comparison_task']['trace'][-1]['fallback'])
            replay = client.post(endpoint, json={'destination': DESTINATION, 'report_ids': [first, second]})
            self.assertEqual(replay.json()['comparison_task']['trace'], completed['comparison_task']['trace'])
            with SqliteSaver.from_conn_string(str(checkpoint)) as saver:
                saved = saver.get_tuple(config)
                self.assertEqual(saved.checkpoint['channel_values']['report_ids'], [first, second])

    def test_rejects_foreign_reports_and_rechecks_scope_on_resume(self):
        first = self.report('2025-01-03', 3.5)
        second = self.report('2025-02-03', 2.8)
        different_member = self.fixture.member('另一成员')
        foreign = self.fixture.report(different_member, uuid4().hex)
        with patch('backend.report_agent.request_tool_calls', return_value={'content': '暂无资料'}) as model:
            bad = self.client.post(self.root + '/report-comparison', json=self.payload([first, foreign]))
            self.assertEqual(bad.status_code, 404)
            model.assert_not_called()
            waiting = self.client.post(self.root + '/report-comparison', json=self.payload([first])).json()
            endpoint = self.root + f'/report-comparison/{waiting["id"]}/resume'
            with patch('backend.main.model_configuration', return_value=('fixture', 'fixture', 'https://new.test/v1')):
                result = self.client.post(endpoint, json={'destination': DESTINATION, 'report_ids': [first, second]})
                self.assertEqual(result.json()['detail']['code'], 'model_destination_changed')
            with fixture.TestClient(health.app) as family:
                fixture.sign_in(family, 'family', 'Health2026!')
                result = family.post(endpoint, json={'destination': DESTINATION, 'report_ids': [first, second]})
                self.assertEqual(result.status_code, 403)
            model.assert_called_once()

    def test_unknown_tool_cannot_read_other_reports_and_falls_back(self):
        first = self.report('2025-01-03', 3.5)
        second = self.report('2025-02-03', 2.8)
        wrong_access = {'member_id': 1234567}
        with patch('backend.report_agent.request_tool_calls', side_effect=[
            {'tool_calls': [tool('read_selected_reports', wrong_access), tool('external_fetch')]},
            {'content': 'unsupported'},
        ]) as model:
            response = self.client.post(self.root + '/report-comparison', json=self.payload([first, second]))
            self.assertEqual(response.status_code, 200, response.text)
            completed = response.json()
            self.assertTrue(completed['comparison_task']['trace'][-1]['fallback'])
            self.assertIn('已按本地档案比较', completed['content'])
            sent = model.call_args.args[1]
            self.assertEqual([json.loads(row['content']) for row in sent if row['role'] == 'tool'],
                             [{'error': 'invalid_arguments'}, {'error': 'unregistered_tool'}])
            self.assertNotIn('1234567', repr(completed['comparison_task']))

    def test_model_indicator_alias_reaches_comparison_and_unknown_code_returns_error(self):
        first = self.report('2025-01-03', 3.5)
        second = self.report('2025-02-03', 2.8)

        def model(destination, messages, timeout, *, allowed):
            results = [json.loads(message['content']) for message in messages if message['role'] == 'tool']
            if not results:
                return {'tool_calls': [tool('read_selected_reports', {'codes': ['unknown-marker']})]}
            if len(results) == 1:
                self.assertEqual(results[0], {'error': 'unknown_indicator_code'})
                return {'tool_calls': [tool('read_selected_reports', {'codes': [' LDL-C ']})]}
            if len(results) == 2:
                reports = results[1]['reports']
                self.assertEqual([row['readings'][0]['code'] for row in reports], ['ldl', 'ldl'])
                return {'tool_calls': [tool('compare_measurements', {
                    'report_refs': [row['ref'] for row in reports], 'codes': ['低密度脂蛋白胆固醇'],
                })]}
            self.assertAlmostEqual(results[2]['comparisons'][0]['delta'], -0.7)
            return {'content': '完成'}

        with patch('backend.report_agent.request_tool_calls', side_effect=model):
            response = self.client.post(self.root + '/report-comparison', json=self.payload([first, second]))
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertIn('减少 0.7 mmol/L', result['content'])
        self.assertEqual([step['ok'] for step in result['comparison_task']['trace'][-1]['steps']], [False, True, True])
        self.assertFalse(result['comparison_task']['trace'][-1]['fallback'])

    def test_read_knowledge_source_is_limited_to_retrieved_and_still_active_chunks(self):
        run = object.__new__(report_agent.ComparisonRun)
        run.sources = [{'id': 'KB-012', 'chunk_id': 12, 'excerpt': 'row / unit / footnote', 'applicability': 'adults'}]
        reference = report_agent.KnowledgeReference
        with patch.object(run, 'require_current') as scope, patch.object(health, 'active_knowledge_ids', return_value={12}):
            self.assertEqual(run.execute('read_knowledge_source', reference(source_id='KB-012'))['excerpt'], 'row / unit / footnote')
            self.assertEqual(run.execute('read_knowledge_source', reference(source_id='KB-013')), {'error': 'source_unavailable'})
            self.assertEqual(scope.call_count, 2)
        with patch.object(run, 'require_current'), patch.object(health, 'active_knowledge_ids', return_value=set()):
            self.assertEqual(run.execute('read_knowledge_source', reference(source_id='KB-012')), {'error': 'source_unavailable'})

    def test_no_selected_sources_keeps_only_public_search_and_skill_tools(self):
        body = {**self.payload([]), 'skill': 'prepare-followup', 'question': '帮我准备复查'}
        with patch('backend.report_agent.request_tool_calls', return_value={'content': '完成'}) as model:
            response = self.client.post(self.root + '/report-comparison', json=body)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(model.call_args.kwargs['allowed'], {'load_skill', 'search_guidelines'})
        context = model.call_args.args[1][0]['content']
        self.assertIn('本次已选 0 份报告。尚未选复查安排。', context)
        self.assertIn('尚未选择已登记的复查安排', response.json()['content'])

    def test_skill_publication_pins_paused_tasks_and_rollback_changes_new_tasks(self):
        first = self.report('2025-01-03', 3.5)
        second = self.report('2025-02-03', 2.8)
        name = 'compare-reports'
        version_two = bundled_skill(name).body + '\n复核记录：第二版测试标识。\n'

        def restore():
            with health.Session(health.engine) as db:
                publish(db, name, 'v1', 'test operator')

        self.addCleanup(restore)
        with patch('backend.report_agent.request_tool_calls', return_value={'content': '待补充'}):
            v1 = self.client.post(self.root + '/report-comparison', json=self.payload([first])).json()
            with health.Session(health.engine) as db:
                publish(db, name, 'v2', 'test operator', version_two)
                with self.assertRaises(ValueError):
                    publish(db, name, 'v2', 'test operator', version_two + 'modified')
            v2 = self.client.post(self.root + '/report-comparison', json=self.payload([first])).json()
            restore()
            fresh = self.client.post(self.root + '/report-comparison', json=self.payload([first])).json()
        self.assertEqual([message['comparison_task']['skill_version'] for message in (v1, v2, fresh)],
                         ['v1', 'v2', 'v1'])
        with patch('backend.report_agent.request_tool_calls', side_effect=[
            {'tool_calls': [tool('load_skill', {'name': name})]}, {'content': '完成'},
        ]) as model:
            resumed = self.client.post(self.root + f'/report-comparison/{v2["id"]}/resume',
                                       json={'destination': DESTINATION, 'report_ids': [first, second]})
            self.assertEqual(resumed.json()['comparison_task']['skill_version'], 'v2')
            self.assertIn('第二版测试标识', model.call_args.args[1][-1]['content'])

    def test_followup_preparation_uses_only_selected_sources_and_flags_outdated_schedule(self):
        report = self.report('2025-01-03', 3.5)
        care_path = f'/api/v1/members/{self.member}/care/followups'
        visit = self.client.post(care_path, json={'title': '保密标题', 'note': '仅本地的说明',
                                                  'due_date': '2027-01-12'}).json()
        body = {**self.payload([report]), 'question': '帮我准备复查',
                'skill': 'prepare-followup', 'followup_id': visit['id']}
        other = self.fixture.member('另一位复查成员')
        unrelated_visit = self.client.post(f'/api/v1/members/{other}/care/followups', json={
            'title': '其他成员复查', 'due_date': '2027-01-26'}).json()
        with patch('backend.report_agent.request_tool_calls') as model:
            refused = self.client.post(self.root + '/report-comparison',
                                       json={**body, 'followup_id': unrelated_visit['id']})
            self.assertEqual(refused.status_code, 409)
            model.assert_not_called()
        with patch('backend.report_agent.request_tool_calls', side_effect=[
            {'tool_calls': [tool('load_skill', {'name': 'prepare-followup'}), tool('read_followup')]},
            {'content': '完成'},
        ]) as model:
            result = self.client.post(self.root + '/report-comparison', json=body)
            self.assertEqual(result.status_code, 200, result.text)
            sent = model.call_args.args[1]
            self.assertIn('2027-01-12', repr(sent))
            self.assertNotIn('保密标题', repr(sent))
            self.assertNotIn('仅本地的说明', repr(sent))
        payload = result.json()
        self.assertIn('2027-01-12', payload['content'])
        self.assertEqual(payload['report_sources'][0]['report_id'], report)
        self.assertEqual(payload['comparison_task']['followup_id'], visit['id'])
        self.assertFalse(payload['comparison_task']['followup_stale'])
        changed = self.client.put(f'{care_path}/{visit["id"]}', json={'title': '新复查',
            'revision': visit['revision'], 'due_date': '2027-01-13'})
        self.assertEqual(changed.status_code, 200, changed.text)
        history = self.client.get(self.root + f'/messages?conversation_id={self.chat}').json()
        self.assertTrue(history[-1]['comparison_task']['followup_stale'])
        with patch('backend.report_agent.request_tool_calls', return_value={'content': '完成'}):
            missing = self.client.post(self.root + '/report-comparison',
                json={**self.payload([]), 'skill': 'prepare-followup'}).json()
        self.assertIn('尚未选择已登记的复查安排', missing['content'])
        self.assertIn('本次未选报告', missing['content'])

    def test_context_budget_evicts_complete_turns_and_keeps_recent_evidence(self):
        base = [{'role': 'user', 'content': '已选报告的复查准备'}]
        turns = []
        for name in ['load_skill', 'read_selected_reports', 'search_guidelines', 'compare_measurements']:
            call = tool(name)
            turns.append([{'role': 'assistant', 'content': None, 'tool_calls': [call]},
                          {'role': 'tool', 'tool_call_id': call['id'], 'content': '报告' * 900}])
        window, omitted = context_window(base, turns)
        self.assertGreater(omitted, 0)
        self.assertLessEqual(wire_size(window), MAX_CONTEXT_BYTES)
        self.assertIn(turns[0][0], window)
        self.assertIn(turns[-1][-1], window)
        for assistant, response in zip(window[1::2], window[2::2]):
            self.assertEqual(assistant['tool_calls'][0]['id'], response['tool_call_id'])


if __name__ == '__main__':
    try:
        result = unittest.main(exit=False)
    finally:
        health.engine.dispose()
        fixture.temporary.cleanup()
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
