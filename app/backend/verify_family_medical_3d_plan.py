"""Isolated API regressions for the 3C plan cases and their source boundaries."""
import json
from datetime import date, timedelta
from unittest import TestCase, main, mock
from uuid import uuid4

from backend import verify_family_memory_3c_real as fixtures


CORPUS = json.loads(fixtures.CORPUS.read_text(encoding='utf-8'))
DESTINATION = 'https://isolated.test/v1'


class MedicalPlanTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.fixtures.FamilySubjectTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def prepare(self, identifier, **overrides):
        case = next(row for row in CORPUS['cases'] if row['id'] == identifier)
        member, refs = fixtures.seed(self.fixture, case, CORPUS['facts'])
        self.root = self.fixture.member_path(member)
        goal = {'3C43': '饮食习惯', '3C46': '健康记录'}.get(identifier, '日常活动')
        body = {'request_key': uuid4().hex, 'goal': goal, 'cycle_days': 14, 'use_model': True,
                'use_context': case.get('consent', True), 'context_focus': case['question'],
                'ability': 'unsure', 'restricted': False, 'preference': 'flexible', 'destination': DESTINATION,
                **overrides}
        return body, {key: f"FACT-{row['fact']:03}" for key, row in refs.items() if row.get('fact')}

    def draft(self, body, *, references=(), task_id=None, expected=200):
        def reply(prompt, history, question):
            self.model_payload = json.loads(question)
            choice = self.model_payload['choices'][0]
            return json.dumps({'tasks': [{'id': task_id or choice['id'], 'days': 7,
                                          'sessions': 7, 'fact_ids': list(references)}]})

        with mock.patch.object(fixtures.health, 'model_configuration', return_value=('test', 'fixture', DESTINATION)), \
             mock.patch.object(fixtures.health, 'model_reply', side_effect=reply):
            response = self.fixture.client.post(self.root + '/plan-wizard/drafts', json=body)
        self.assertEqual(response.status_code, expected, response.text)
        return response.json()

    def test_shift_activity_and_time_budget_are_visible_in_the_draft(self):
        body, refs = self.prepare('3C41', weekly_days=2, daily_minutes=4, preference='evening')
        draft = self.draft(body)
        task = draft['tasks'][0]
        self.assertEqual(task['id'], 'shift_activity_log')
        self.assertIn('原本就有散步', task['note'])
        self.assertIn('预留 4 分钟', task['note'])
        self.assertEqual(task['weekdays'].bit_count(), 2)
        self.assertEqual(task['reminder_time'], '19:00')
        self.assertEqual(set(task['structured_fact_ids']), {refs['HABIT_SHIFT'], refs['PREF_LOW_IMPACT']})
        self.assertNotIn(refs['HABIT_GYM_EXPIRED'], task['structured_fact_ids'])
        self.assertEqual(draft['plan_ids'], [])

    def test_barrier_produces_a_record_based_option_not_a_new_exercise_prescription(self):
        body, refs = self.prepare('3C42', restricted=True)
        draft = self.draft(body)
        task = draft['tasks'][0]
        self.assertEqual(task['id'], 'adapt_activity_log')
        self.assertEqual(task['input_mode'], 'record')
        self.assertIn(refs['BARRIER_KNEE'], task['structured_fact_ids'])
        self.assertIn('不舒服的动作', task['note'])
        self.draft({**body, 'request_key': uuid4().hex}, task_id='easy_walk', expected=502)

    def test_drinking_barrier_does_not_turn_disease_into_a_fluid_target_or_citation(self):
        body, refs = self.prepare('3C43')
        task = self.draft(body, references=[refs['HX_GOUT']])['tasks'][0]
        self.assertEqual(task['id'], 'hydration_access_log')
        self.assertEqual(task['structured_fact_ids'], [refs['HABIT_WATER_SHIFT']])
        self.assertIn('饮水限制时按原安排', task['note'])
        self.assertNotIn('痛风', task['note'])
        self.assertNotIn('毫升', task['note'])
        self.draft({**body, 'request_key': uuid4().hex}, references=['FACT-999999'], expected=502)

    def test_visit_preparation_is_once_and_requires_confirmation(self):
        body, refs = self.prepare('3C45')
        draft = self.draft(body)
        task = draft['tasks'][0]
        self.assertEqual(task['id'], 'visit_preparation')
        self.assertEqual(task['structured_fact_ids'], [refs['EVENT_DYSPNEA']])
        self.assertTrue(task['once'])
        self.assertEqual(task['start'], task['end'])
        self.assertIn('不清楚的结果留空', task['note'])
        self.assertEqual(draft['plan_ids'], [])
        path = f"{self.root}/plan-wizard/drafts/{draft['id']}/confirm"
        item = {field: task[field] for field in ('id', 'start', 'end')}
        later = (date.fromisoformat(item['start']) + timedelta(days=1)).isoformat()
        response = self.fixture.client.post(path, json={'items': [{**item, 'end': later}]})
        self.assertEqual(response.status_code, 422, response.text)
        edited = {**item, 'title': '用户只整理自己的提问', 'note': '记录需要核对的问题'}
        confirmed = self.fixture.accept(self.fixture.client.post(path, json={'items': [edited]}))
        self.assertEqual(len(confirmed['plan_ids']), 1)
        self.assertNotIn('structured_fact_ids', confirmed['tasks'][0])
        self.assertEqual(confirmed['structured_fact_sources'], [])

    def test_medication_preparation_keeps_reported_regimen_separate_from_actual_use(self):
        body, refs = self.prepare('3C46', daily_minutes=2)
        draft = self.draft(body)
        task = draft['tasks'][0]
        self.assertEqual(task['id'], 'medication_reconciliation')
        self.assertTrue(task['once'])
        self.assertEqual(task['allocated_minutes'], 2)
        self.assertIn('已有方案、实际使用与仍待核对的差异', task['note'])
        self.assertNotIn('10mg', task['note'])
        self.assertEqual(task['structured_fact_ids'], [refs['MED_STATIN_ACTIVE']])
        self.assertEqual(draft['structured_fact_sources'][0]['record_type'], 'actual_use')

    def test_unconsented_context_stays_out_of_generic_plan(self):
        body, _ = self.prepare('3C44')
        task = self.draft(body)['tasks'][0]
        self.assertEqual(task['id'], 'activity_log')
        self.assertNotIn('structured_facts', self.model_payload)
        self.assertNotIn('structured_fact_ids', task)


if __name__ == '__main__':
    main()
