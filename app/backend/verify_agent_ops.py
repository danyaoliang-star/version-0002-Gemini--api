"""Regression coverage for rollout controls, recovery and data-minimal monitoring."""
import json
import os
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import select, update

# Install the temporary database and file paths before importing the application.
from backend import verify_report_agent
from backend import health_inbox
from backend import main as health
from backend.manage_agent_ops import overview
from backend.manage_health_inbox import requeue_failed_event
from backend.verify_medical_analysis import temporary


class AgentOperationTests(unittest.TestCase):
    def setUp(self):
        self.assertEqual(health.DATA.resolve(), (Path(temporary.name) / 'files').resolve())
        self.fixture = verify_report_agent.ReportAgentTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client, self.root = self.fixture.client, self.fixture.root

    def test_rollout_switch_keeps_resume_and_legacy_history_available(self):
        first = self.fixture.report('2025-01-03', 3.5)
        second = self.fixture.report('2025-02-03', 2.8)
        body = self.fixture.payload([first])
        body['question'] += ' synthetic-private-marker'
        endpoint = self.root + '/report-comparison'
        with patch('backend.report_agent.request_tool_calls', return_value={'content': '需要报告', '_usage': {
            'prompt_tokens': 19, 'completion_tokens': 3, 'untrusted': 'synthetic-private-marker',
        }}) as model:
            waiting = self.client.post(endpoint, json=body).json()
            self.assertEqual(waiting['comparison_task']['state'], 'waiting_reports')
            self.assertEqual(model.call_count, 1)
        with patch.dict(os.environ, {'AGENT_COMPARE_ENABLED': '0', 'AGENT_FOLLOWUP_ENABLED': '0'}), \
             patch('backend.report_agent.request_tool_calls', side_effect=httpx.ReadTimeout('synthetic-private-marker')) as model:
            response = self.client.post(endpoint, json={**body, 'request_id': str(uuid4())})
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()['detail']['code'], 'agent_feature_paused')
            prep = self.client.post(endpoint, json={**body, 'request_id': str(uuid4()), 'skill': 'prepare-followup'})
            self.assertEqual(prep.status_code, 409)
            replay = self.client.post(endpoint, json=body).json()
            self.assertEqual(replay['id'], waiting['id'])
            self.assertEqual(model.call_count, 0)
            url = self.root + f'/messages?conversation_id={self.fixture.chat}'
            legacy = self.client.post(self.root + '/messages', json={'content': '查看资料', 'report_ids': [first],
                                      'conversation_id': self.fixture.chat})
            self.assertEqual(legacy.status_code, 200, legacy.text)
            self.assertFalse(self.client.get('/api/v1/assistant/status').json()['agent_features']['compare-reports'])
            result = self.client.post(endpoint + f'/{waiting["id"]}/resume',
                                      json={'destination': body['destination'], 'report_ids': [first, second]})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertIn('已按本地档案比较', result.json()['content'])
            self.assertEqual(model.call_count, 1)
            history = self.client.get(url).json()
            self.assertIn(waiting['id'], [row['id'] for row in history])
        with health.Session(health.engine) as db:
            metrics = overview(db, datetime.now(UTC), 24)
        comparison = metrics['attempts']['compare-reports']
        self.assertEqual(comparison['outcomes']['waiting_reports'], 1)
        self.assertEqual(comparison['outcomes']['done'], 1)
        self.assertEqual(comparison['fallbacks'], 1)
        self.assertEqual(comparison['calls_reporting_usage'], 1)
        self.assertEqual(comparison['reported_input_tokens'], 19)
        self.assertEqual(comparison['reasons'], {'provider_unavailable': 1})
        self.assertNotIn('synthetic-private-marker', json.dumps(metrics))
        self.assertNotIn(body['destination'], json.dumps(metrics))

    def test_targeted_poll_remains_scoped_to_member_owner_and_chat(self):
        chat = self.fixture.chat
        selected_id = self.client.post(self.root + '/messages',
            json={'content': '第一段', 'conversation_id': chat}).json()['messages'][-1]['id']
        other = self.client.post(self.root + '/conversations', json={}).json()['id']
        other_id = self.client.post(self.root + '/messages',
            json={'content': '另一对话', 'conversation_id': other}).json()['messages'][-1]['id']
        response = self.client.get(self.root + '/messages', params={
            'conversation_id': chat, 'message_ids': [other_id, selected_id]})
        self.assertEqual([row['id'] for row in response.json()], [selected_id])
        self.assertEqual(self.client.get(self.root + '/messages',
                         params={'conversation_id': chat, 'message_ids': [selected_id] * 65}).status_code, 422)

    def test_frozen_outbox_queues_and_replays_without_recreating_card(self):
        root = f'/api/v1/members/{self.fixture.member}'
        inbox = root + '/health-inbox'
        response = self.client.put(inbox + '/subscription', json={'followups': True})
        self.assertEqual(response.status_code, 200)
        visit = self.client.post(root + '/care/followups', json={'title': 'synthetic-private-title',
            'due_date': health_inbox.clock().astimezone(health_inbox.BEIJING).date().isoformat()}).json()
        with health.Session(health.engine) as db:
            event = db.scalar(select(health_inbox.HealthEvent).where(
                health_inbox.HealthEvent.kind == 'followup.changed', health_inbox.HealthEvent.member_id == self.fixture.member))
            event_id = event.id
            db.execute(update(health_inbox.HealthEvent).where(health_inbox.HealthEvent.id == event_id)
                       .values(state='failed', attempts=6))
            db.commit()
        with patch.dict(os.environ, {'HEALTH_INBOX_ENABLED': '0'}):
            health_inbox.tick()
            self.assertFalse(self.client.get(inbox).json()['enabled'])
            self.assertEqual(self.client.get(inbox).json()['cards'], [])
            with health.Session(health.engine) as db:
                self.assertTrue(requeue_failed_event(db, event_id))
                self.assertFalse(requeue_failed_event(db, event_id))
            health_inbox.tick()
            self.assertEqual(self.client.get(inbox).json()['cards'], [])
        health_inbox.tick()
        [card] = self.client.get(inbox).json()['cards']
        self.assertEqual(card['followup_id'], visit['id'])
        health_inbox.tick()
        self.assertEqual([row['id'] for row in self.client.get(inbox).json()['cards']], [card['id']])
        with patch.dict(os.environ, {'HEALTH_INBOX_ENABLED': '0'}):
            self.assertEqual([row['id'] for row in self.client.get(inbox).json()['cards']], [card['id']])


if __name__ == '__main__':
    try:
        result = unittest.main(exit=False)
    finally:
        health.engine.dispose()
        temporary.cleanup()
    raise SystemExit(0 if result.result.wasSuccessful() else 1)
