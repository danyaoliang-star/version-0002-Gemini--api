"""Deterministic regressions for shared trends and member authorization."""

import json
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import select

from backend import verify_medical_analysis as fixture
from backend import health_trends as trends, main as health, medical_context, report_agent, report_investigation
from backend.assistant_evidence import trend_claim_issue
from backend.verification_login import sign_in


NOW = datetime(2026, 10, 1, 13, tzinfo=trends.LOCAL_TIME)


def reading(identifier=1, **changes):
    return {'id': identifier, 'code': 'sbp', 'value': 133, 'unit': 'mmHg', 'condition': '家庭静息',
            'measured_at': '2026-09-01T09:00', 'report_id': None, 'data_state': 'confirmed', **changes}


class TrendPolicyTests(unittest.TestCase):
    def test_scoped_comparability_matrix(self):
        cases = [
            ({'condition': '家庭静息'}, {}, 'comparable'),
            ({'condition': '居家静息'}, {}, 'comparable'),
            ({'condition': '家庭'}, {'condition': '家庭血压'}, 'comparable'),
            ({'condition': '动态'}, {'condition': '动态血压'}, 'comparable'),
            ({'condition': '家庭'}, {'condition': '诊室'}, None),
            ({'condition': '家庭静息'}, {'condition': '家庭晨起'}, None),
            ({'condition': '动态'}, {'condition': '诊室'}, None),
            ({'condition': '家庭和诊室'}, {'condition': '家庭和诊室'}, None),
            ({'condition': '晨起'}, {'condition': '晨起'}, None),
            ({'condition': '未知'}, {'condition': '未知'}, None),
            ({'condition': '静息'}, {'condition': '静息'}, None),
            ({'method': '上臂'}, {'method': '腕部'}, None),
            ({'method': '上臂'}, {'method': '上臂'}, 'comparable'),
            ({'method': '上臂'}, {}, None),
            ({'laboratory': 'a'}, {'laboratory': 'b'}, None),
            ({'source_type': 'device'}, {'source_type': 'manual'}, None),
            ({'source_type': 'report', 'data_state': 'ocr'}, {'source_type': 'report'}, 'comparable'),
            ({'source_type': 'report'}, {'source_type': 'manual'}, None),
            ({'code': 'fbg', 'unit': 'mg/dL', 'value': 100, 'condition': '空腹'},
             {'code': 'fbg', 'unit': 'mmol/L', 'value': 5, 'condition': 'fasting'}, 'comparable'),
            ({'code': 'glucose', 'unit': 'mmol/L', 'condition': '空腹'},
             {'code': 'glucose', 'unit': 'mmol/L', 'condition': '餐后'}, None),
            ({'code': 'lpa', 'unit': 'mg/dL', 'condition': '空腹'},
             {'code': 'lpa_mg_l', 'unit': 'mg/L', 'condition': '空腹'}, 'comparable'),
            ({'code': 'lpa', 'unit': 'mg/dL', 'condition': '空腹'},
             {'code': 'lpa_nmol', 'unit': 'nmol/L', 'condition': '空腹'}, None),
            ({'code': 'alt', 'unit': 'IU/L', 'condition': '未注明', 'report_id': 1},
             {'code': 'alt', 'unit': 'U/L', 'condition': '报告未注明', 'report_id': 2}, 'recorded_values'),
            ({'code': 'alt', 'unit': 'IU/L', 'condition': '空腹', 'report_id': 1},
             {'code': 'alt', 'unit': 'IU/L', 'condition': '报告未注明', 'report_id': 2}, None),
            ({'code': 'alt', 'unit': 'IU/L', 'condition': '报告未注明'},
             {'code': 'alt', 'unit': 'IU/L', 'condition': '报告未注明'}, None),
        ]
        for first, last, expected in cases:
            with self.subTest(first=first, last=last):
                a = trends.reading(reading(**first), through=NOW)
                b = trends.reading(reading(2, measured_at='2026-09-02', **last), through=NOW)
                self.assertEqual(trends.comparison_kind(a, b), expected)

    def test_invalid_points_are_excluded_without_affecting_independent_rows(self):
        invalid = [
            {'measured_at': '2026-02-30'}, {'measured_at': '2026-10-01T14:00'}, {'measured_at': None},
            {'value': float('nan')}, {'value': -1}, {'value': 0}, {'unit': 'mg/dL'},
            {'analysis_eligible': False}, {'quality_issues': ['人工核对']}, {'conflicts_with': [7]},
            {'data_state': 'suspicious'}, {'data_state': 'superseded'}, {'code': 'invalid'},
        ]
        for index, override in enumerate(invalid, start=2):
            with self.subTest(override=override):
                (group,) = trends.series_payload([reading(), reading(index, **override)], through=NOW)['metrics']['sbp']
                self.assertEqual([point['id'] for point in group['points']], [1])
                self.assertIsNone(group['change'])

    def test_timestamp_precision_units_and_valid_zero_baseline(self):
        local = trends.reading(reading(measured_at='2026-09-01T17:05+00:00'))
        self.assertEqual(local['date'], '2026-09-02')
        self.assertEqual(local['measured_at'], '2026-09-02T01:05:00+08:00')
        first = reading(code='lpa_mg_l', unit='mg/L', condition='空腹', value=0)
        second = reading(2, code='lpa', unit='mg/dL', condition='空腹', value=10, measured_at='2026-09-02')
        group = trends.series_payload([second, first], through=NOW)['metrics']['lpa'][0]
        self.assertEqual(group['change']['delta'], 10)
        self.assertIsNone(group['change']['percent_change'])
        self.assertEqual(group['change']['from']['id'], 1)

    def test_conflicts_precision_and_confirmed_precedence(self):
        a = reading(report_id=1, measured_at='2026-09-01')
        b = reading(2, report_id=2, measured_at='2026-09-01T18:00', value=135)
        (points, conflicts), = trends.measurement_groups([a, b])
        self.assertEqual(points, [])
        self.assertEqual({row['id'] for row in conflicts}, {1, 2})
        (points, conflicts), = trends.measurement_groups([{**a, 'data_state': 'ocr'}, b])
        self.assertEqual([row['id'] for row in points], [2])
        self.assertFalse(conflicts)
        (points, conflicts), = trends.measurement_groups([reading(), {**b, 'report_id': None}])
        self.assertEqual([row['id'] for row in points], [1, 2])
        self.assertFalse(conflicts)

    def test_bp_pairing_needs_same_session_and_two_valid_parts(self):
        lower = reading(2, code='dbp', value=82)
        for a, b, pairs in [
            (reading(), lower, 0),
            (reading(measurement_session='A'), {**lower, 'measurement_session': 'B'}, 0),
            (reading(measurement_session='A'), {**lower, 'measurement_session': 'A', 'analysis_eligible': False}, 0),
            (reading(measurement_session='A'), {**lower, 'measurement_session': 'A', 'condition': '诊室'}, 0),
            (reading(measurement_session='A'), {**lower, 'measurement_session': 'A', 'value': 140}, 0),
            (reading(measurement_session='A'), {**lower, 'measurement_session': 'A'}, 1),
            (reading(report_id=19), {**lower, 'report_id': 20}, 0),
            (reading(report_id=19), {**lower, 'report_id': 19}, 1),
        ]:
            with self.subTest(a=a, b=b):
                self.assertEqual(sum(len(group['pairs']) for group in trends.series_payload([a, b])['blood_pressure']), pairs)

    def test_reporting_and_chat_reject_cross_conditions_and_wrong_direction(self):
        home = reading(measured_at='2026-09-02', value=130, report_id=1, unit='mmHg')
        clinic = reading(2, measured_at='2026-09-01', value=150, report_id=2, condition='诊室')
        context = {'同一成员的相关历史指标': [home, clinic]}
        self.assertEqual(medical_context.comparison_calculations(context), [])
        rejected = '收缩压从诊室 150 mmHg 降到家庭 130 mmHg，趋势好转。'
        safe = '家庭收缩压 130 mmHg，诊室收缩压 150 mmHg，测量场景不同，不能判断趋势。'
        self.assertIsNotNone(trend_claim_issue(rejected, [home, clinic], []))
        self.assertIsNone(trend_claim_issue(safe, [home, clinic], []))
        history = [home, {**clinic, 'condition': '家庭静息'}]
        calculations = medical_context.comparison_calculations({'同一成员的相关历史指标': history})
        self.assertIsNone(trend_claim_issue('收缩压较上次下降 20 mmHg。', history, calculations))
        self.assertIsNotNone(trend_claim_issue('收缩压较上次下降 30 mmHg。', history, calculations))
        self.assertIsNotNone(trend_claim_issue('收缩压较上次上升 20 mmHg。', history, calculations))
        indicators = medical_context.history_evidence([home, clinic], {'confirmed': [], 'usable_ocr_candidates': []})
        self.assertEqual(len(indicators), 2)
        reviewed = json.dumps({'issues': [], 'independent': [0], 'time_checks': [],
                               'observation_scope': [{'block': 0, 'kind': 'none'}]})
        with patch('backend.main.model_reply', side_effect=(rejected + '\n\n' + safe, reviewed)):
            actual = health.grounded_chat_reply('我的血压趋势如何', [], {'指标': indicators, '指标变化计算': []})
            self.assertIn(safe, actual)
            self.assertNotIn(rejected, actual)


class FamilyAccessTests(unittest.TestCase):
    def setUp(self):
        if (health.engine.dialect.name == 'sqlite' and
                Path(health.engine.url.database).resolve().parent != Path(fixture.temporary.name).resolve()):
            self.fail('The test fixture must select a temporary database before importing the app.')
        self.sample = fixture.MedicalAnalysisIntegrationTests()
        self.sample.setUp()
        self.addCleanup(self.sample.doCleanups)
        self.addCleanup(self.sample.tearDown)
        self.owner = self.sample.client
        self.guest = TestClient(health.app)
        self.addCleanup(self.guest.close)
        sign_in(self.guest, 'family', 'Health2026!').raise_for_status()
        self.member_id = self.sample.member('可信趋势验证成员')
        self.root = f'/api/v1/members/{self.member_id}'
        self.grant('read')

    def grant(self, scope):
        self.owner.post(self.root + '/grants', json={'username': 'family', 'scope': scope}).raise_for_status()

    def revoke(self, scope):
        identifier = next(item['id'] for item in self.owner.get(self.root + '/grants').json() if item['scope'] == scope)
        self.owner.delete(self.root + f'/grants/{identifier}').raise_for_status()

    def member_access_revision(self):
        return next(row['access_revision'] for row in self.guest.get('/api/v1/members').json() if row['id'] == self.member_id)

    def test_chart_followup_and_permissions_use_current_member(self):
        entered = {'code': 'sbp', 'value': 132, 'diastolic': 79, 'condition': '家庭静息', 'measured_at': '2026-09-01T10:00+08:00'}
        previous = {**entered, 'value': 140, 'measured_at': '2026-08-01T02:00+00:00'}
        clinic = {**entered, 'value': 158, 'condition': '诊室', 'measured_at': '2026-09-02T10:00'}
        for row in (entered, previous, clinic):
            self.owner.post(self.root + '/observations', json=row).raise_for_status()
        self.owner.post(self.root + '/care/goals', json={
            'code': 'sbp', 'high': 135, 'condition': '居家静息', 'source': '合成的已登记个人目标', 'goal_date': '2026-07-01',
        }).raise_for_status()
        response = self.guest.get(self.root + '/observations?include_trends=true')
        self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        result = response.json()['trends']
        self.assertEqual(len(result['metrics']['sbp']), 2)
        self.assertEqual([group['latest_change']['upper'] for group in result['blood_pressure'] if group['latest_change']], [-8])
        care = self.guest.get(self.root + '/care').json()['goals'][0]
        self.assertEqual(care['latest']['value'], 132)
        self.assertEqual(care['comparison'], 'within')
        self.assertEqual(self.guest.post(self.root + '/observations', json=entered).status_code, 403)
        self.grant('supervise')
        self.grant('export')
        self.revoke('read')
        for path in ['/observations?include_trends=true', '/care', '/memories', '/assistant/messages']:
            with self.subTest(path=path):
                self.assertEqual(self.guest.get(self.root + path).status_code, 403)
        self.assertEqual(self.guest.get(self.root + '/plans').status_code, 200)
        self.assertEqual(self.guest.get(self.root + '/visit.pdf?start=2026-08-01&end=2026-09-02').status_code, 200)

    def test_grant_reissue_does_not_restore_prior_tasks_and_blocks_existing_model_guard(self):
        results = []
        with health.Session(health.engine) as db:
            actor = db.scalar(select(health.Account).where(health.Account.username == 'family'))
            self.assertIsNone(self.member_access_revision())
            began = health.message_time()
            for version in (report_agent.GRAPH_VERSION, report_investigation.GRAPH_VERSION):
                question = health.AssistantMessage(member_id=self.member_id, account_id=actor.id, role='user', content='合成问题')
                reply = health.AssistantMessage(member_id=self.member_id, account_id=actor.id, role='assistant',
                                                content='PRIVATE_CACHED_TASK', mode='agent_comparison')
                db.add_all([question, reply])
                db.flush()
                db.add(health.MessageMetadata(message_id=question.id, created_at=began))
                db.add(report_agent.ReportAgentTask(message_id=reply.id, question_id=question.id, account_id=actor.id,
                    member_id=self.member_id, request_id=str(uuid4()), graph_id=str(uuid4()), graph_version=version,
                    skill_version='1', destination='https://model.test/v1', selected_reports='[]', state='done'))
                results.append(reply.id)
            actor_id = actor.id
            db.commit()
        before = self.guest.get(self.root + '/assistant/messages')
        self.assertEqual(sum(row['content'] == 'PRIVATE_CACHED_TASK' for row in before.json()), 2)
        with patch('backend.main.model_configuration', return_value=('test', 'test', 'https://model.test/v1')):
            guard = health.scoped_model_guard(health.engine, actor_id, self.member_id, 'https://model.test/v1', {}, [], {})
            guard()
            self.revoke('read')
            self.grant('read')
            with self.assertRaises(health.HTTPException) as raised:
                guard()
            self.assertEqual(raised.exception.status_code, 403)
        self.assertIsNotNone(self.member_access_revision())
        self.assertEqual(self.guest.get(self.root + '/assistant/messages').json(), [])
        with health.Session(health.engine) as db:
            for identifier in results:
                with self.assertRaises(health.HTTPException) as raised:
                    health.authorized_task_message(db, db.get(report_agent.ReportAgentTask, identifier))
                self.assertEqual(raised.exception.status_code, 403)

    def test_revised_and_expired_memory_does_not_survive_in_saved_answer(self):
        payload = {'category': 'allergy', 'content': 'SYNTHETIC_MEMORY_TEXT', 'confirmed': True}
        result = self.owner.post(self.root + '/memories', json=payload)
        result.raise_for_status()
        item = result.json()['item']
        immediate = self.guest.post(self.root + '/assistant/messages', json={'content': '我的过敏'})
        immediate.raise_for_status()
        self.assertIn(payload['content'], immediate.json()['messages'][-1]['content'])
        self.owner.put(self.root + f"/memories/{item['id']}",
                       json={**payload, 'valid_until': '2025-01-01', 'revision': item['revision']}).raise_for_status()
        response = self.guest.get(self.root + '/assistant/messages')
        self.assertTrue(response.json()[-1]['analysis_stale'])
        self.assertNotIn(payload['content'], response.text)
        reread = self.guest.get(self.root + '/memories').json()['items'][0]
        self.assertEqual(reread['effective_state'], 'expired')

    def test_report_revision_refreshes_shared_trend_and_invalidates_saved_analysis(self):
        first = self.sample.report(self.member_id, 'stage1-before', date='2025-01-01',
                                   text='LDL-C | 4.0 | mmol/L | 0-3.4')
        second = self.sample.report(self.member_id, 'stage1-after', date='2025-02-01',
                                    text='LDL-C | 3.2 | mmol/L | 0-3.4')
        for identifier in (first, second):
            confirmation = self.sample.confirmation_body(self.member_id, identifier)
            confirmation['items'][0]['condition'] = '空腹'
            self.owner.post(self.root + f'/reports/{identifier}/confirm', json=confirmation).raise_for_status()
        overview = self.guest.get(self.root + '/observations?include_trends=true')
        self.assertEqual(overview.json()['trends']['metrics']['ldl'][0]['change']['delta'], -.8)
        stale_text = '已根据合成报告完成对照。'
        with patch('backend.main.model_configuration', return_value=('fixture', 'fixture', 'https://model.test/v1')), patch(
                'backend.main.model_reply', return_value=stale_text):
            answer = self.guest.post(self.root + '/assistant/messages', json={
                'content': '综合解读两份报告', 'report_ids': [first, second], 'model_destination': 'https://model.test/v1',
            })
        answer.raise_for_status()
        self.assertIn(stale_text, answer.text)
        correction = self.sample.confirmation_body(self.member_id, second)
        correction['items'][0].update(value=3.6, condition='空腹')
        self.owner.put(self.root + f'/reports/{second}/confirm', json=correction).raise_for_status()
        result = self.guest.get(self.root + '/observations?include_trends=true').json()
        group = result['trends']['metrics']['ldl'][0]
        self.assertEqual([point['value'] for point in group['points']], [4, 3.6])
        self.assertEqual(group['change']['delta'], -.4)
        self.assertEqual(group['change']['to']['data_state'], 'corrected')
        self.assertNotIn(stale_text, self.guest.get(self.root + '/assistant/messages').text)
        stale = self.guest.get(self.root + f'/reports/{second}/saved-analysis?include_stale=true').json()
        self.assertEqual(stale['changed_report_ids'], [second])
        self.assertNotIn('text', stale)


if __name__ == '__main__':
    unittest.main()
