"""Exercise the health inbox with an isolated database and a controlled calendar."""
import unittest
import os
from datetime import datetime
from time import monotonic, sleep
from unittest.mock import patch

from sqlalchemy import select, update

from backend import verify_medical_analysis as fixture
from backend import main as health
from backend import health_inbox


class HealthInboxTests(unittest.TestCase):
    def setUp(self):
        self.at = datetime.fromisoformat('2026-11-27T10:00:00+08:00')
        for target, value in [('backend.health_inbox.clock', lambda: self.at),
                              ('backend.main.weekly_today', lambda: self.at.date())]:
            mock = patch(target, side_effect=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.fixture = fixture.MedicalAnalysisIntegrationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.addCleanup(self.fixture.tearDown)
        self.client = self.fixture.client
        self.member = self.fixture.member('任务流模拟成员')
        self.root = f'/api/v1/members/{self.member}'
        self.inbox = self.root + '/health-inbox'

    def change_time(self, text):
        self.at = datetime.fromisoformat(text + '+08:00')

    def cards(self, kind=None, client=None):
        response = (client or self.client).get(self.inbox)
        self.assertEqual(response.status_code, 200, response.text)
        return [row for row in response.json()['cards'] if not kind or kind == row['kind']]

    def subscribe(self, **values):
        result = self.client.put(self.inbox + '/subscription', json=values)
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def assert_ok(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def make_plan(self, start='2026-11-23', end='2026-11-29'):
        return self.assert_ok(self.client.post(self.root + '/plans', json={
            'title': '散步', 'kind': '运动', 'start': start, 'end': end, 'reminder_time': '18:30', 'note': ''}))

    def checkin(self, plan, day, state, revision=0):
        return self.assert_ok(self.client.put(self.root + f'/plans/{plan["id"]}/logs/{day}',
                                              json={'state': state, 'revision': revision}))

    def propose(self, card, reminder, revision=0):
        return self.assert_ok(self.client.put(self.inbox + f'/cards/{card["id"]}/preference', json={
            'kind': '运动', 'reminder_time': reminder, 'card_version': card['version'], 'revision': revision}))

    def decide(self, card, proposal, action):
        return self.assert_ok(self.client.post(self.inbox + f'/cards/{card["id"]}/preference',
                                               json={'action': action, 'revision': proposal['revision']}))

    def test_two_week_loop_refreshes_cards_and_applies_only_confirmed_preference(self):
        self.change_time('2026-11-23T09:00:00')
        self.subscribe(reviews=True)
        report = self.fixture.report(self.member, 'loop-report', text='低密度脂蛋白胆固醇 | 4.5 | mmol/L | 0.00-3.12')
        self.assert_ok(self.client.post(self.root + f'/reports/{report}/confirm',
                                       json=self.fixture.confirmation_body(self.member, report)))
        lifestyle = self.assert_ok(self.client.post(self.root + '/lifestyle',
                                   json={'report_ids': [report], 'readiness': 'comfortable'}))
        self.assertEqual(lifestyle['evidence'][0]['report_id'], report)
        self.assertEqual(self.client.get(self.root + '/plans').json(), [])
        initial = self.assert_ok(self.client.post(self.root + f'/lifestyle/{lifestyle["id"]}/confirm',
                                 json={'action_ids': ['walk'], 'start': '2026-11-23'}))
        plan = {'id': initial['plan_ids'][0]}
        log = self.checkin(plan, '2026-11-23', '完成')
        health_inbox.tick()
        self.assertEqual(self.cards(), [])
        self.change_time('2026-11-30T09:00:00')
        health_inbox.tick()
        [card] = self.cards('weekly')
        self.assertEqual((card['week'], card['totals']['done'], card['skill_version']), ('2026-11-23', 1, 'v1'))
        with health.Session(health.engine) as db:
            db.execute(update(health_inbox.HealthEvent).where(health_inbox.HealthEvent.id == card['event_id']).values(state='pending'))
            db.commit()
        health_inbox.tick()
        self.assertEqual([item['id'] for item in self.cards()], [card['id']])
        self.checkin(plan, '2026-11-23', '未完成', log['revision'])
        health_inbox.tick()
        [updated] = self.cards()
        self.assertEqual(updated['id'], card['id'])
        self.assertNotEqual(updated['version'], card['version'])
        self.assertEqual(updated['totals']['done'], 0)

        draft_url = self.root + '/plan-weekly/drafts'
        first = self.assert_ok(self.client.post(draft_url, json={'week': card['week']}))
        self.assertIsNone(first['items'][0]['reminder_time'])
        proposed = self.propose(updated, '12:15')
        revised = self.propose(updated, '12:30', proposed['revision'])
        self.assertEqual(self.client.get(self.root + '/memories').json()['items'], [])
        accepted = self.decide(updated, revised, 'accept')
        self.assertEqual(self.decide(updated, revised, 'accept')['memory_id'], accepted['memory_id'])
        [memory] = self.client.get(self.root + '/memories').json()['items']
        self.assertFalse(memory['use_in_model'])
        weekly = self.client.get(self.root + '/plan-weekly?week=2026-11-23').json()
        self.assertTrue(weekly['draft']['stale'])
        self.assertEqual(self.client.post(f'{draft_url}/{first["id"]}/confirm',
                         json={'revision': first['revision']}).status_code, 409)

        draft = self.assert_ok(self.client.post(draft_url, json={'week': card['week'], 'regenerate_revision': first['revision']}))
        self.assertEqual(draft['items'][0]['reminder_time'], '12:30')
        self.assertEqual(draft['items'][0]['reminder_preference']['id'], accepted['memory_id'])
        confirmation = f'{draft_url}/{draft["id"]}/confirm'
        saved = self.assert_ok(self.client.post(confirmation, json={'revision': draft['revision']}))
        replayed = self.assert_ok(self.client.post(confirmation, json={'revision': draft['revision']}))
        self.assertEqual(saved['confirmed_plan_ids'], replayed['confirmed_plan_ids'])
        [new_id] = saved['confirmed_plan_ids']
        self.checkin({'id': new_id}, '2026-11-30', '完成')
        self.change_time('2026-12-07T09:00:00')
        health_inbox.tick()
        new_card = next(item for item in self.cards('weekly') if item['week'] == '2026-11-30')
        self.assertEqual(new_card['totals']['done'], 1)
        skipped = self.propose(new_card, '06:00')
        self.assertEqual(self.decide(new_card, skipped, 'reject')['state'], 'rejected')
        following = self.assert_ok(self.client.post(draft_url, json={'week': new_card['week']}))
        self.assertEqual(following['items'][0]['reminder_time'], '12:30')
        self.assertEqual(len(self.client.get(self.root + '/memories').json()['items']), 1)
        self.assert_ok(self.client.put(self.root + f'/memories/{memory["id"]}', json={
            'content': memory['content'], 'category': memory['category'], 'confirmed': True,
            'revision': memory['revision'], 'state': 'archived'}))
        refreshed = self.client.get(self.root + '/plan-weekly?week=2026-11-30').json()
        self.assertTrue(refreshed['draft']['stale'])
        self.assertEqual(self.client.post(f'{draft_url}/{following["id"]}/confirm',
                         json={'revision': following['revision']}).status_code, 409)

    def test_followup_quiet_hours_snooze_reschedule_and_cancel(self):
        self.change_time('2026-11-29T23:10:00')
        self.subscribe(followups=True, lead_days=2, quiet_from='22:00', quiet_until='07:00')
        url = self.root + '/care/followups'
        visit = self.assert_ok(self.client.post(url, json={'title': '合成复查', 'due_date': '2026-12-01'}))
        with patch('backend.main.model_reply') as model:
            health_inbox.tick()
            model.assert_not_called()
        self.assertEqual(self.cards(), [])
        self.change_time('2026-11-30T07:00:00')
        [card] = self.cards()
        self.assertEqual(card['followup_id'], visit['id'])
        self.assert_ok(self.client.post(self.inbox + f'/cards/{card["id"]}',
                                        json={'action': 'snooze', 'version': card['version']}))
        self.assertEqual(self.cards(), [])
        self.change_time('2026-12-01T07:01:00')
        self.assertEqual(len(self.cards()), 1)
        changed = self.assert_ok(self.client.put(url + f'/{visit["id"]}', json={
            'title': visit['title'], 'due_date': '2026-12-09', 'revision': visit['revision']}))
        health_inbox.tick()
        self.assertEqual(self.cards(), [])
        self.change_time('2026-12-07T08:00:00')
        health_inbox.tick()
        self.assertEqual([row['id'] for row in self.cards()], [card['id']])
        self.assert_ok(self.client.put(url + f'/{visit["id"]}', json={
            'title': visit['title'], 'due_date': changed['due_date'], 'revision': changed['revision'], 'state': 'cancelled'}))
        self.assertEqual(self.cards(), [])

    def test_replay_failure_retry_and_revoked_scope(self):
        self.subscribe(report_changes=True, reviews=True)
        self.make_plan()
        report = self.fixture.report(self.member, 'event-report')
        row = self.client.get(self.root + f'/reports/{report}').json()
        self.assert_ok(self.client.patch(self.root + f'/reports/{report}/date', json={
            'report_date': '2025-01-02', 'revision': row['revision']}))
        with health.Session(health.engine) as db:
            event = db.scalar(select(health_inbox.HealthEvent).where(
                health_inbox.HealthEvent.member_id == self.member, health_inbox.HealthEvent.kind == 'report.corrected'))
            self.assertIsNotNone(event)
        with patch('backend.health_inbox.project', side_effect=RuntimeError):
            health_inbox.tick()
        with health.Session(health.engine) as db:
            self.assertEqual(db.get(health_inbox.HealthEvent, event.id).attempts, 1)
        self.change_time('2026-11-27T10:01:00')
        health_inbox.tick()
        self.assertEqual([card['report_id'] for card in self.cards('report')], [report])
        grant_url = self.root + '/grants'
        self.assert_ok(self.client.post(grant_url, json={'username': 'family', 'scope': 'supervise'}))
        with fixture.TestClient(health.app) as family:
            fixture.sign_in(family, 'family', 'Health2026!')
            self.assert_ok(family.put(self.inbox + '/subscription', json={'reviews': True}))
            self.change_time('2026-11-30T10:00:00')
            health_inbox.tick()
            [card] = self.cards('weekly', family)
            self.assertNotIn('preference', card)
            self.assertEqual(family.get(self.inbox).json()['permissions']['read'], False)
            grants = self.client.get(grant_url).json()
            grant = next(row for row in grants if row['username'] == 'family')
            self.assert_ok(self.client.delete(grant_url + f'/{grant["id"]}'))
            self.assertEqual(family.get(self.inbox).status_code, 403)

    def test_worker_delivers_a_pending_event_after_application_restart(self):
        self.subscribe(followups=True)
        visit = self.assert_ok(self.client.post(self.root + '/care/followups',
            json={'title': '重启前已登记', 'due_date': '2026-11-27'}))
        self.assertEqual(self.cards(), [])
        self.fixture.client_context.__exit__(None, None, None)
        health.engine.dispose()
        with patch.dict(os.environ, {'HEALTH_INBOX_WORKER': '1'}):
            self.fixture.client_context = fixture.TestClient(health.app)
            self.client = self.fixture.client_context.__enter__()
        fixture.sign_in(self.client, 'demo', 'Health2026!')
        deadline = monotonic() + 4
        cards = self.cards()
        while not cards and monotonic() < deadline:
            sleep(0.06)
            cards = self.cards()
        self.assertEqual([row['followup_id'] for row in cards], [visit['id']])

if __name__ == '__main__':
    try:
        result = unittest.main(exit=False)
    finally:
        health.engine.dispose()
        fixture.temporary.cleanup()
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
