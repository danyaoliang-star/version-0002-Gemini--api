"""Isolated plan-wizard scheduling regressions for the publication path."""
import json
from datetime import date
from unittest import TestCase, main, mock
from uuid import uuid4

from backend import verify_family_memory_3c_real as fixtures
from backend.plan_wizard import Candidate, WizardRequest, plan_timing, task_options


DESTINATION = 'https://isolated.test/v1'


def request(focus, **overrides):
    return {'request_key': uuid4().hex, 'goal': '日常活动', 'use_context': True, 'context_focus': focus,
            'cycle_days': 14, 'use_model': True, 'ability': 'comfortable', 'restricted': False,
            'preference': 'flexible', 'destination': DESTINATION, **overrides}


def timing(focus, **overrides):
    return plan_timing(WizardRequest.model_validate(request(focus, **overrides)))


class PlanTimingTests(TestCase):
    def test_duration_is_separate_from_a_relative_offset(self):
        parsed = timing('下班后半小时再整理，用十分钟记录。')
        self.assertEqual(parsed.relative_windows, ('下班后30 分钟',))
        self.assertEqual(parsed.daily_minutes, 10)
        self.assertTrue(parsed.minutes_from_text)

    def test_medication_and_test_timing_do_not_become_wizard_schedule(self):
        parsed = timing('饭后服药十分钟再测血糖，每周复查两次。起床后花三分钟整理记录。')
        self.assertEqual(parsed.relative_windows, ('起床后',))
        self.assertEqual(parsed.daily_minutes, 3)
        self.assertFalse(parsed.weekly_from_text)

    def test_conflicts_can_use_explicit_fields_or_stay_provisional(self):
        text = '起床后记录，用两三分钟。每周两次或每周四次。'
        ambiguous = timing(text)
        self.assertIsNone(ambiguous.daily_minutes)
        self.assertEqual(ambiguous.weekly_days, 1)
        self.assertEqual(len(ambiguous.needs_confirmation), 2)
        explicit = timing(text, daily_minutes=6, weekly_days=7, preference='evening')
        self.assertEqual((explicit.daily_minutes, explicit.weekly_days), (6, 7))
        self.assertEqual(explicit.reminder('evening'), '19:00')
        self.assertEqual(explicit.instruction('evening'), '')

    def test_text_protects_an_existing_activity_restriction(self):
        body = WizardRequest.model_validate(request('医生不让进行新的训练，只记录当天已经做过的活动。'))
        parsed = plan_timing(body)
        self.assertTrue(parsed.record_only)
        self.assertEqual([row['id'] for row in task_options(body, True, [], timing=parsed)], ['activity_log'])

    def test_current_constraints_do_not_depend_on_archive_scope(self):
        parsed = timing('夜班时用十分钟，每周三次，只记录。', use_context=False)
        self.assertEqual((parsed.daily_minutes, parsed.weekly_days), (10, 3))
        self.assertTrue(parsed.record_only)

    def test_named_weekdays_and_explicit_capacity_have_priority(self):
        parsed = timing('晚饭后能划出六分钟，周三周六有空，一周只做两回。', daily_minutes=15)
        self.assertEqual((parsed.daily_minutes, parsed.weekly_days), (6, 2))
        schedule = parsed.schedule(date(2026, 12, 7), 14, Candidate(id='record', days=7, sessions=7))
        self.assertEqual(schedule['weekdays'], (1 << 2) | (1 << 5))
        self.assertTrue(parsed.needs_confirmation)

    def test_dynamic_or_one_off_calendar_does_not_invent_duty_days(self):
        daily = Candidate(id='record', days=7, sessions=7)
        today = date(2026, 12, 7)
        shift = timing('交班后整理清单，只在当班，休息日不做。用四分钟。', preference='evening')
        self.assertEqual(shift.relative_windows, ('交班后',))
        self.assertIn('休息日不做', shift.instruction('evening'))
        self.assertTrue(shift.schedule(today, 14, daily)['once'])
        self.assertIsNone(shift.reminder('evening'))
        appointment = timing('周四准备一次复诊记录，别安排负重。午睡醒后用五分钟。')
        self.assertEqual((appointment.relative_windows, appointment.daily_minutes), (('午睡醒后',), 5))
        self.assertTrue(appointment.avoid_load)
        self.assertEqual(appointment.schedule(today, 14, daily)['start'], '2026-12-10')

    def test_reconciling_medication_records_keeps_time_without_scheduling_doses(self):
        body = WizardRequest.model_validate(request('每周日早饭后核对服药记录，七分钟以内。不改变治疗。',
                                                     goal='健康记录', use_context=False))
        parsed = plan_timing(body)
        task = task_options(body, True, [], timing=parsed)[0]
        self.assertEqual((parsed.relative_windows, parsed.daily_minutes, parsed.weekdays), (('早饭后',), 7, 1 << 6))
        self.assertEqual(task['id'], 'medication_reconciliation')
        self.assertFalse(task['once'])
        self.assertEqual(task['fact_ids'], [])


class PlanTimingPublicationTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.fixtures.FamilySubjectTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.root = self.fixture.member_path(self.fixture.member) + '/plan-wizard/drafts'

    def test_user_timing_is_enforced_even_with_a_model_suggesting_daily_execution(self):
        body = request('轮班时间不定，午饭后或下班时花十分钟记录，每周安排三次，只记录。')
        calls = []

        def reply(prompt, history, question):
            context = json.loads(question)
            calls.append(context)
            return json.dumps({'tasks': [{'id': context['choices'][0]['id'], 'days': 7, 'sessions': 7}]})

        with mock.patch.object(fixtures.health, 'model_configuration', return_value=('test', 'fixture', DESTINATION)), \
             mock.patch.object(fixtures.health, 'model_reply', side_effect=reply):
            generated = self.fixture.accept(self.fixture.client.post(self.root, json=body))
            draft = self.fixture.accept(self.fixture.client.post(self.root, json=body))
            changed = self.fixture.client.post(self.root, json={**body, 'weekly_days': 7})
        self.assertEqual(draft, generated)
        self.assertEqual(changed.status_code, 409, changed.text)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['timing_constraints']['relative_windows'], ['午饭后', '下班时'])
        self.assertEqual((calls[0]['daily_minutes'], calls[0]['weekly_days']), (10, 3))
        self.assertNotIn('context_focus', calls[0])
        self.assertEqual(draft['plan_ids'], [])
        task = draft['tasks'][0]
        self.assertEqual(task['allocated_minutes'], 10)
        self.assertEqual(task['weekdays'].bit_count(), 3)
        self.assertIsNone(task['reminder_time'])
        self.assertIn('午饭后或下班时', task['note'])
        fields = {key: task[key] for key in ('id', 'start', 'end', 'weekdays', 'reminder_time')}
        confirmed = self.fixture.accept(self.fixture.client.post(f'{self.root}/{draft["id"]}/confirm', json={'items': [fields]}))
        self.assertEqual(len(confirmed['plan_ids']), 1)
        self.assertEqual(confirmed['timing_constraints'], draft['timing_constraints'])

    def test_archive_opt_out_keeps_current_limits_and_does_not_send_free_text(self):
        body = request('来源识别标识不会外发。每周一次，四分钟。', use_context=False)

        def reply(prompt, history, question):
            payload = json.loads(question)
            self.assertNotIn('来源识别标识', question)
            self.assertNotIn('memory', payload)
            self.assertNotIn('structured_facts', payload)
            self.assertNotIn('care_context', payload)
            self.assertEqual((payload['daily_minutes'], payload['weekly_days']), (4, 1))
            return json.dumps({'tasks': [{'id': payload['choices'][0]['id'], 'days': 7, 'sessions': 7}]})

        with mock.patch.object(fixtures.health, 'model_configuration', return_value=('test', 'fixture', DESTINATION)), \
             mock.patch.object(fixtures.health, 'model_reply', side_effect=reply) as model:
            generated = self.fixture.accept(self.fixture.client.post(self.root, json=body))
        self.assertEqual(model.call_count, 1)
        self.assertEqual(generated['tasks'][0]['weekdays'].bit_count(), 1)
        self.assertEqual(generated['tasks'][0]['allocated_minutes'], 4)


if __name__ == '__main__':
    main()
