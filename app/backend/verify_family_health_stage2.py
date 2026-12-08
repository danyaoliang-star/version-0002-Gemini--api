"""End-to-end regressions for the shared plan, review and follow-up workflow."""

import json
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from uuid import uuid4

from backend import verify_medical_analysis as fixture
from backend import care_loop, health_inbox, health_trends, main as health
from backend.verification_login import sign_in
from fastapi import HTTPException
from fastapi.testclient import TestClient


DESTINATION = 'https://model.test/v1'


class CareLoopTests(unittest.TestCase):
    def setUp(self):
        self.sample = fixture.MedicalAnalysisIntegrationTests()
        self.sample.setUp()
        self.addCleanup(self.sample.doCleanups)
        self.addCleanup(self.sample.tearDown)
        self.client = self.sample.client
        self.member = self.sample.member('计划与复查合成成员')
        self.root = f'/api/v1/members/{self.member}'
        self.weekly = self.root + '/plan-weekly'
        self.today = health.weekly_today()
        self.week = self.today - timedelta(days=self.today.weekday())
        # Always exercise at least five elapsed days and one pending execution week.
        if self.today.weekday() < 4:
            today = patch.object(health, 'weekly_today', return_value=self.week + timedelta(days=4))
            self.today = today.start().return_value
            self.addCleanup(today.stop)
        self.model = patch.object(health, 'model_configuration', return_value=('synthetic', 'mock', DESTINATION))
        self.model.start()
        self.addCleanup(self.model.stop)

    def ok(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def report(self, value, day, condition='空腹'):
        identifier = self.sample.report(self.member, uuid4().hex, date=str(day),
            text=f'低密度脂蛋白胆固醇 | {value} | mmol/L | 0.0-3.4')
        form = self.sample.confirmation_body(self.member, identifier)
        for item in form['items']:
            item['condition'] = condition
        self.ok(self.client.post(self.root + f'/reports/{identifier}/confirm', json=form))
        return identifier

    def plan(self, kind='运动', **overrides):
        return self.ok(self.client.post(self.root + '/plans', json={
            'title': '记录日常活动', 'kind': kind, 'start': str(self.week),
            'end': str(self.week + timedelta(days=27)), 'input_mode': 'number',
            'target_amount': 20, 'target_unit': '分钟', **overrides,
        }))

    def checkin(self, plan, offset, state, **detail):
        day = self.week + timedelta(days=offset)
        return self.ok(self.client.put(self.root + f'/plans/{plan["id"]}/logs/{day}',
                                      json={'state': state, **detail}))

    def weekly_ai(self, *, client=None):
        return (client or self.client).post(self.weekly + '/ai', json={
            'week': str(self.week), 'consent': True, 'use_indicators': True, 'destination': DESTINATION,
        })

    def wizard(self, report, **overrides):
        return {'report_ids': [report], 'use_context': True, 'goal': '健康记录', 'request_key': uuid4().hex,
                'ability': 'unsure', 'restricted': False, 'preference': 'flexible',
                'destination': DESTINATION, **overrides}

    def adjustment(self, plan):
        return json.dumps({'suggestions': [{'plan_id': plan['id'], 'action': 'simplify',
            'adjustment': {'weekly_days': 3, 'time': 'evening', 'target_amount': 10}}]})

    def followup(self, **overrides):
        return self.ok(self.client.post(self.root + '/care/followups', json={
            'title': '复查血脂', 'source_note': '门诊提供的预约日期', 'conditions': '按预约要求空腹',
            'due_date': str(health.care_today()), 'state': 'proposed', **overrides,
        }))

    def change_followup(self, row, state, **overrides):
        fields = {key: row[key] for key in ('title', 'due_date', 'note', 'revision')}
        return self.client.put(self.root + f'/care/followups/{row["id"]}',
                               json={**fields, 'state': state, **overrides})

    def grant(self, scope):
        self.ok(self.client.post(self.root + '/grants', json={'username': 'family', 'scope': scope}))
        return next(row for row in self.ok(self.client.get(self.root + '/grants')) if row['scope'] == scope)

    def revoke(self, grant):
        self.ok(self.client.delete(self.root + f'/grants/{grant["id"]}'))

    def guest(self):
        client = TestClient(health.app)
        self.addCleanup(client.close)
        self.ok(sign_in(client, 'family', 'Health2026!'))
        return client

    def test_confirmed_report_to_idempotent_confirmed_plan(self):
        report = self.report(4.1, self.week)
        request = self.wizard(report)
        with patch.object(health, 'model_reply', return_value='{"tasks":[{"id":"record_review","days":7,"focus":"measurement"}]}') as model:
            draft = self.ok(self.client.post(self.root + '/plan-wizard/drafts', json=request))
        self.assertEqual(self.ok(self.client.get(self.root + '/plans')), [])
        self.assertEqual(draft['evidence'][0]['report_id'], report)
        self.assertEqual(draft['tasks'][0]['completion'], '如实记录执行结果')
        self.assertTrue(json.loads(model.call_args.args[2])['care_context']['trend'])
        confirm = self.root + f'/plan-wizard/drafts/{draft["id"]}/confirm'
        body = {'items': [{key: draft['tasks'][0][key] for key in ('id', 'start', 'end')}]}
        result = self.ok(self.client.post(confirm, json=body))
        self.assertEqual(self.ok(self.client.post(confirm, json=body))['plan_ids'], result['plan_ids'])
        self.assertEqual(len(self.ok(self.client.get(self.root + '/plans'))), 1)
        basis = self.ok(self.client.get(self.root + f'/plans/{result["plan_ids"][0]}/health-basis'))
        self.assertEqual(basis['report_ids'], [report])

    def test_manual_report_when_ocr_unavailable_and_followup_reuses_source(self):
        content = b'\x89PNG\r\n\x1a\n' + uuid4().bytes
        files = {'file': ('manual.png', content, 'image/png')}
        report = self.ok(self.client.post(self.root + '/reports', files=files))
        report_id = report['id']
        url = self.root + f'/reports/{report_id}'
        review = self.ok(self.client.get(url + '/review'))
        self.assertEqual(review['ocr_status'], 'failed')
        self.assertFalse(review['candidates'])
        form = {'revision': review['revision'], 'report_date': str(health.care_today()), 'confirmed': True,
                'items': [{'code': 'ldl', 'value': 3.8, 'unit': 'mmol/L', 'condition': '空腹'}]}
        bogus = {**form, 'items': [{**form['items'][0], 'source_index': 0}]}
        self.assertEqual(self.client.post(url + '/confirm', json=bogus).status_code, 422)
        self.ok(self.client.post(url + '/confirm', json=form))
        self.assertTrue(self.ok(self.client.post(url + '/confirm', json=form))['replayed'])
        self.assertEqual(self.ok(self.client.post(self.root + '/reports', files=files))['id'], report_id)
        self.assertEqual(self.ok(self.client.get(url + '/review'))['ocr_status'], 'failed')
        self.assertEqual([row['id'] for row in self.ok(self.client.get(self.root + '/plan-wizard/sources'))['reports']], [report_id])
        draft = self.ok(self.client.post(self.root + '/plan-wizard/drafts', json=self.wizard(report_id, use_model=False)))
        self.assertEqual(draft['evidence'][0]['report_id'], report_id)
        followup = self.followup(source_report_id=report_id)
        self.assertEqual(self.followup(source_report_id=report_id)['id'], followup['id'])
        active = self.ok(self.change_followup(followup, 'pending'))
        done = self.ok(self.change_followup(active, 'done', result_report_id=report_id))
        self.assertEqual(done['result_report_id'], report_id)
        self.assertFalse(done['result_stale'])
        self.assertEqual(len(self.ok(self.client.get(self.root + '/observations?include_trends=true'))['records']), 1)

    def test_revised_report_invalidates_unconfirmed_draft(self):
        report = self.report(4.1, self.week)
        draft = self.ok(self.client.post(self.root + '/plan-wizard/drafts', json=self.wizard(report, use_model=False)))
        revised = self.sample.confirmation_body(self.member, report)
        revised['items'][0]['value'] = 3.9
        self.ok(self.client.put(self.root + f'/reports/{report}/confirm', json=revised))
        body = {'items': [{key: draft['tasks'][0][key] for key in ('id', 'start', 'end')}]}
        self.assertEqual(self.client.post(self.root + f'/plan-wizard/drafts/{draft["id"]}/confirm', json=body).status_code, 409)

    def test_weekly_feedback_distinguishes_no_record_and_four_states(self):
        plan = self.plan()
        self.checkin(plan, 0, '完成', amount=21)
        self.checkin(plan, 1, '部分完成', note='早班前时间不足')
        self.checkin(plan, 2, '未完成', note='加班')
        self.checkin(plan, 3, '跳过', note='本人选择休息')
        self.checkin(plan, 1, '部分完成', note='早班前时间不足')
        weekly = self.ok(self.client.get(self.weekly, params={'week': self.week.isoformat()}))
        self.assertEqual({key: weekly['execution'][key] for key in ('done', 'partial', 'missed', 'skipped', 'recorded')},
                         {'done': 1, 'partial': 1, 'missed': 1, 'skipped': 1, 'recorded': 4})
        self.assertGreaterEqual(weekly['execution']['blank'], 1)
        self.assertEqual(weekly['execution']['goal_assessed'], 1)
        self.assertIn('早班前时间不足', [row['note'] for row in weekly['reasons']])

    def test_review_adjustment_reject_edit_confirm_and_keep_history(self):
        plan = self.plan()
        self.checkin(plan, 1, '部分完成', note='晚间更有时间')
        with patch.object(health, 'model_reply', return_value=self.adjustment(plan)) as provider:
            reflection = self.ok(self.weekly_ai())
        self.assertIn('晚间更有时间', provider.call_args.args[2])
        self.assertEqual(reflection['ai']['suggestions'][0]['adjustment']['target_amount'], 10)
        source = {'week': str(self.week), 'adjust_existing': True}
        draft = self.ok(self.client.post(self.weekly + '/drafts', json=source))
        self.assertEqual(draft['items'][0]['target_amount'], 10)
        url = self.weekly + f'/drafts/{draft["id"]}'
        rejected = self.ok(self.client.post(url + '/reject', json={'revision': draft['revision']}))
        self.assertEqual(rejected['state'], 'rejected')
        self.assertEqual(self.client.post(url + '/confirm', json={'revision': rejected['revision']}).status_code, 409)
        draft = self.ok(self.client.post(self.weekly + '/drafts', json={**source, 'regenerate_revision': rejected['revision']}))
        item = {**draft['items'][0], 'adjustment_reason': '本人改到下班后，先试行一周', 'target_amount': 12}
        applied = self.ok(self.client.post(url + '/confirm', json={'revision': draft['revision'], 'items': [item]}))
        updated = self.ok(self.client.get(self.root + '/plans'))
        original = next(row for row in updated if row['id'] == plan['id'])
        adjusted_id = applied['confirmed_plan_ids'][0]
        self.assertEqual(original['logs'][0]['note'], '晚间更有时间')
        self.assertEqual(next(row['target_amount'] for row in updated if row['id'] == adjusted_id), 12)
        with health.Session(health.engine) as db:
            event = db.get(health.PlanAdjustmentEvent, (plan['id'], plan['revision']))
            record = json.loads(event.snapshot)
            self.assertEqual(record['previous']['end'], plan['end'])
            self.assertEqual(record['reason'], item['adjustment_reason'])
            self.assertTrue(record['confirmed_at'])
            self.assertIsNotNone(event.resumed_plan_id)

    def test_followup_waits_confirmation_and_reminders_are_idempotent(self):
        self.ok(self.client.put(self.root + '/health-inbox/subscription', json={
            'followups': True, 'reviews': False, 'report_changes': False, 'lead_days': 7}))
        row = self.followup()
        self.assertEqual(self.change_followup(row, 'done').status_code, 409)
        health_inbox.tick(datetime.now(timezone.utc))
        self.assertEqual(self.ok(self.client.get(self.root + '/health-inbox'))['cards'], [])
        row = self.ok(self.change_followup(row, 'pending'))
        future = str(date.fromisoformat(row['due_date']) + timedelta(days=3))
        self.assertEqual(self.change_followup(row, 'postponed', due_date=future).status_code, 422)
        row = self.ok(self.change_followup(row, 'postponed', due_date=future, transition_reason='预约改期'))
        health_inbox.tick(datetime.now(timezone.utc))
        health_inbox.tick(datetime.now(timezone.utc))
        [card] = self.ok(self.client.get(self.root + '/health-inbox'))['cards']
        self.assertEqual((card['followup_id'], card['date'], card['conditions']), (row['id'], future, '按预约要求空腹'))
        history = self.ok(self.client.get(self.root + f'/care/followups/{row["id"]}/history'))
        self.assertEqual([event['state'] for event in history], ['postponed', 'pending', 'proposed'])
        self.assertEqual(history[0]['transition_reason'], '预约改期')

    def test_result_reuses_trusted_series_and_flags_revision(self):
        earlier = self.report(4.2, self.week - timedelta(days=7))
        end = min(self.week + timedelta(days=1), health.care_today())
        result = self.report(3.5, end)
        row = self.followup(state='pending', due_date=str(end), source_report_id=earlier)
        row = self.ok(self.change_followup(row, 'done', result_report_id=result, result_note='本人称已完成复查'))
        self.assertFalse(row['result_stale'])
        weekly = self.ok(self.client.get(self.weekly, params={'week': self.week.isoformat()}))
        [trend] = weekly['care_context']['trend']
        self.assertEqual(trend['latest']['report_id'], result)
        self.assertEqual(trend['comparison']['from']['report_id'], earlier)
        self.assertEqual(weekly['care_context']['followups'][0]['result_note'], '本人称已完成复查')
        form = self.sample.confirmation_body(self.member, result)
        form['items'][0]['value'] = 3.6
        self.ok(self.client.put(self.root + f'/reports/{result}/confirm', json=form))
        saved = self.ok(self.client.get(self.root + '/care'))['followups'][0]
        self.assertTrue(saved['result_stale'])

    def test_revoke_read_blocks_reminder_results_and_inflight_publication(self):
        read = self.grant('read')
        self.grant('write')
        self.grant('supervise')
        guest = self.guest()
        self.ok(guest.put(self.root + '/health-inbox/subscription', json={
            'followups': True, 'reviews': False, 'report_changes': False, 'lead_days': 7}))
        row = self.followup(state='pending')
        plan = self.plan()
        self.checkin(plan, 0, '部分完成', note='已安排其他任务')
        with patch.object(health, 'model_reply', return_value=self.adjustment(plan)):
            self.ok(self.weekly_ai())
        draft = self.ok(self.client.post(self.weekly + '/drafts', json={'week': str(self.week), 'adjust_existing': True}))

        def revoke_while_waiting(*args, **kwargs):
            self.revoke(read)
            return self.adjustment(plan)

        with patch.object(health, 'model_reply', side_effect=revoke_while_waiting):
            self.assertEqual(self.weekly_ai(client=guest).status_code, 403)
        with patch.object(health, 'model_reply') as provider:
            self.assertEqual(self.weekly_ai(client=guest).status_code, 403)
            provider.assert_not_called()
        health_inbox.tick(datetime.now(timezone.utc) + timedelta(seconds=1))
        self.assertEqual(self.ok(guest.get(self.root + '/health-inbox'))['cards'], [])
        self.assertEqual(guest.get(self.root + f'/care/followups/{row["id"]}/history').status_code, 403)
        weekly = self.ok(guest.get(self.weekly, params={'week': self.week.isoformat()}))
        self.assertNotIn('care_context', weekly)
        self.assertIsNone(weekly['ai'])
        self.assertTrue(weekly['draft']['requires_read'])
        self.assertEqual(guest.post(self.weekly + f'/drafts/{draft["id"]}/confirm',
                                    json={'revision': draft['revision']}).status_code, 403)

    def test_safe_model_failure_does_not_break_local_flow(self):
        plan = self.plan()
        self.checkin(plan, 1, '未完成', note='行程冲突')
        with patch.object(health, 'model_reply', side_effect=HTTPException(503, 'provider unavailable')):
            self.assertEqual(self.weekly_ai().status_code, 503)
        with patch.object(health, 'model_reply', return_value='{"suggestions":[{"plan_id":9999,"action":"simplify"}]}'):
            self.assertEqual(self.weekly_ai().status_code, 502)
        self.assertEqual(len(self.ok(self.client.get(self.root + '/plans'))), 1)
        self.assertEqual(self.ok(self.client.get(self.weekly, params={'week': self.week.isoformat()}))['explicit_missed'], 1)
        self.assertEqual(self.followup(state='pending')['state'], 'pending')

    def test_cross_member_followup_result_is_rejected(self):
        other = self.sample.member('另一合成成员')
        reading = self.ok(self.client.post(f'/api/v1/members/{other}/observations',
            json={'code': 'fbg', 'value': 5.5, 'condition': '空腹', 'measured_at': str(health.care_today())}))
        row = self.followup(state='pending')
        self.assertEqual(self.change_followup(row, 'done', result_observation_id=reading['id']).status_code, 422)

    def test_manual_result_weekly_and_cancellation_withdraw_reminder(self):
        reading = self.ok(self.client.post(self.root + '/observations', json={
            'code': 'fbg', 'value': 5.9, 'condition': '空腹', 'measured_at': str(health.care_today()),
        }))
        row = self.followup(state='pending')
        completed = self.ok(self.change_followup(row, 'done', result_observation_id=reading['id']))
        self.assertEqual(completed['result_observation_id'], reading['id'])
        self.assertEqual(self.ok(self.client.get(self.root + '/care'))['reminders'], [])
        reopened = self.ok(self.change_followup(completed, 'pending'))
        self.assertIsNone(reopened.get('result_observation_id'))
        self.ok(self.change_followup(reopened, 'cancelled', transition_reason='预约取消'))
        self.assertEqual(self.ok(self.client.get(self.root + '/care'))['reminders'], [])

    def test_readings_alone_and_outside_lead_window_do_not_create_reminders(self):
        self.ok(self.client.put(self.root + '/health-inbox/subscription', json={
            'followups': True, 'reviews': False, 'report_changes': False, 'lead_days': 2}))
        for day in (health.care_today() - timedelta(days=1), health.care_today()):
            self.ok(self.client.post(self.root + '/observations', json={
                'code': 'sbp', 'value': 159, 'diastolic': 95, 'condition': '家庭静息', 'measured_at': str(day),
            }))
            health_inbox.tick(datetime.now(timezone.utc))
            self.assertEqual(self.ok(self.client.get(self.root + '/health-inbox'))['cards'], [])
        self.followup(state='pending', due_date=str(health.care_today() + timedelta(days=6)))
        health_inbox.tick(datetime.now(timezone.utc))
        self.assertEqual(self.ok(self.client.get(self.root + '/health-inbox'))['cards'], [])

    def test_report_revision_invalidates_clinical_reflection_and_adjustment(self):
        report = self.report(4.2, self.week)
        plan = self.plan()
        self.checkin(plan, 0, '部分完成', note='执行时间不合适')
        with patch.object(health, 'model_reply', return_value=self.adjustment(plan)):
            self.ok(self.weekly_ai())
        draft = self.ok(self.client.post(self.weekly + '/drafts', json={'week': str(self.week), 'adjust_existing': True}))
        form = self.sample.confirmation_body(self.member, report)
        form['items'][0].update(value=3.7, condition='空腹')
        self.ok(self.client.put(self.root + f'/reports/{report}/confirm', json=form))
        weekly = self.ok(self.client.get(self.weekly, params={'week': self.week.isoformat()}))
        self.assertTrue(weekly['ai']['stale'])
        self.assertTrue(weekly['draft']['stale'])
        self.assertEqual(self.client.post(self.weekly + f'/drafts/{draft["id"]}/confirm',
                                         json={'revision': draft['revision']}).status_code, 409)

    def test_new_report_can_prompt_review_without_changing_treatment_or_schedule(self):
        report = self.report(3.9, self.week)
        plan = self.plan()
        self.checkin(plan, 0, '完成', amount=20)
        proposed = {'plan_id': plan['id'], 'action': 'review', 'source': {'kind': 'report', 'id': report}}
        with patch.object(health, 'model_reply', return_value=json.dumps({'suggestions': [proposed]})):
            review = self.ok(self.weekly_ai())
        suggestion = review['ai']['suggestions'][0]
        self.assertEqual(suggestion['source'], proposed['source'])
        self.assertIn('短期变化不能说明计划效果', suggestion['text'])
        self.assertEqual(suggestion['adjustment'], {})
        for invalid in ({**proposed, 'source': {'kind': 'report', 'id': report + 999}}, {
                **proposed, 'adjustment': {'weekly_days': 3}}):
            with patch.object(health, 'model_reply', return_value=json.dumps({'suggestions': [invalid]})):
                self.assertEqual(self.weekly_ai().status_code, 502)

    def test_updated_goal_is_current_even_when_original_goal_date_is_old(self):
        endpoint = self.root + '/care/goals'
        item = {'code': 'ldl', 'high': 3.4, 'condition': '空腹', 'source': '合成门诊记录',
                'goal_date': str(self.week - timedelta(days=14))}
        goal = self.ok(self.client.post(endpoint, json=item))
        self.ok(self.client.put(endpoint + f'/{goal["id"]}', json={**item, 'revision': goal['revision'], 'high': 3.2}))
        plan = self.plan()
        self.checkin(plan, 0, '完成', amount=20)
        recommendation = {'suggestions': [{'plan_id': plan['id'], 'action': 'review',
                                           'source': {'kind': 'goal', 'id': goal['id']}}]}
        with patch.object(health, 'model_reply', return_value=json.dumps(recommendation)):
            review = self.ok(self.weekly_ai())
        self.assertIn('更新了健康目标', review['ai']['suggestions'][0]['text'])

    def test_review_trend_excludes_unpaired_and_cross_condition_changes(self):
        common = {'code': 'sbp', 'unit': 'mmHg', 'data_state': 'confirmed'}
        rows = [
            dict(common, id=1, measured_at='2025-04-21T10:00', condition='诊室', value=152, measurement_session='c'),
            dict(common, id=2, measured_at='2025-04-22T10:00', condition='家庭静息', value=130, measurement_session='h'),
            dict(common, id=3, measured_at='2025-04-22T10:00', condition='家庭静息', value=80, measurement_session='h', code='dbp'),
        ]
        trend = care_loop.trend_context(rows, date(2025, 4, 21), date(2025, 4, 27),
            now=datetime(2025, 4, 27, tzinfo=health_trends.LOCAL_TIME))
        self.assertEqual({row['latest']['id'] for row in trend}, {2, 3})
        self.assertTrue(all(row['comparison'] is None for row in trend))


if __name__ == '__main__':
    unittest.main()
