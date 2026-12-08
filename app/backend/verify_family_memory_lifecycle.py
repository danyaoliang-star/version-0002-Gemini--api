"""Deterministic API checks for family memory use, revision, and authorization."""

import json
from unittest import TestCase, main, mock

from fastapi.testclient import TestClient

from backend import verify_family_subject_links as fixtures


QUESTION = '我爸以前得过什么病？'
MOTHER_HISTORY = '合成母亲旧病史'
CORRECTED_HISTORY = '合成父亲更正后的病史'


class FamilyMemoryLifecycleTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.FamilySubjectTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.client = self.fixture.client
        self.source = self.fixture.member
        self.target = self.fixture.father

    def archive_path(self, member):
        return self.fixture.member_path(member) + '/health-facts'

    def assistant_path(self, member):
        return self.fixture.member_path(member) + '/assistant'

    def question(self, *, conversation=None, content=QUESTION):
        path = self.assistant_path(self.source)
        if conversation is None:
            conversation = self.fixture.accept(self.client.post(path + '/conversations',
                json={'title': '合成普通健康问答'}))['id']
        result = self.fixture.accept(self.client.post(path + '/messages', json={
            'content': content, 'conversation_id': conversation,
        }))
        return conversation, next(row for row in result['messages'] if row['role'] == 'assistant')

    def set_active(self, fact, active):
        return self.fixture.accept(self.client.post(self.archive_path(self.source) + f'/{fact["id"]}/state',
            json={'revision': fact['revision'], 'active': active, 'reason': '合成来源复核'}))

    def test_natural_question_in_new_conversation_uses_only_confirmed_relevant_family_history(self):
        pending = self.fixture.candidate()
        unrelated = self.fixture.accept(self.client.post(self.archive_path(self.source), json={
            'kind': 'family_history', 'record_type': 'family_condition', 'confirm': True,
            'data': {'name': MOTHER_HISTORY, 'relationship': '母亲'}, 'source': {'kind': 'self_report'},
        }))
        self.assertEqual(unrelated['confirmation'], 'confirmed')
        _, before = self.question()
        self.assertNotIn(fixtures.DISEASE, before['content'])

        confirmed = self.fixture.revise(pending)
        _, current = self.question()
        self.assertIn(fixtures.DISEASE, current['content'])
        self.assertIn('父亲', current['content'])
        self.assertNotIn(MOTHER_HISTORY, current['content'])
        self.assertEqual(confirmed['confirmation'], 'confirmed')
        self.assertEqual(self.fixture.facts(self.target), [])

    def test_grouped_relationship_does_not_establish_a_specific_relative(self):
        condition = '合成外婆病史'
        self.fixture.accept(self.client.post(self.archive_path(self.source), json={
            'kind': 'family_history', 'record_type': 'family_condition', 'confirm': True,
            'data': {'name': condition, 'relationship': '祖辈', 'detail': '我外婆得过合成外婆病史'},
            'source': {'kind': 'self_report'},
        }))
        self.assertIn(condition, self.question(content='家里人有哪些病史？')[1]['content'])
        self.assertNotIn(condition, self.question(content='我爷爷以前得过什么病？')[1]['content'])
        self.assertIsNone(fixtures.memory.family_history_readback('我爸有糖尿病病史，这对我有什么影响？'))

    def test_candidate_source_is_not_resent_as_model_conversation_history(self):
        path = self.assistant_path(self.source)
        conversation = self.fixture.accept(self.client.post(path + '/conversations', json={'title': '合成权限回归'}))['id']
        message = self.fixture.local_message()
        health = fixtures.health
        with health.Session(health.engine) as db:
            db.add(health.ConversationMessage(conversation_id=conversation, message_id=message))
            db.commit()
        target = 'https://isolated.test'
        body = {'content': '这件事下一步怎么办？', 'conversation_id': conversation, 'model_destination': target}
        with mock.patch.object(health, 'model_configuration', return_value=('test', 'test', target)), \
             mock.patch.object(health, 'grounded_chat_reply', return_value='合成回答') as model:
            self.fixture.accept(self.client.post(path + '/messages', json=body))
            self.assertIn(fixtures.DISEASE, str(model.call_args.args[1]))
            candidate = self.fixture.candidate(message)
            model.reset_mock()
            self.fixture.accept(self.client.post(path + '/messages', json=body))
            self.assertNotIn(fixtures.DISEASE, str(model.call_args.args[1]))
            self.assertEqual(candidate['confirmation'], 'pending')

    def test_family_diagnosis_date_uses_immediately_following_scoped_correction(self):
        initial = '我父亲在2020-08确诊合成甲病'
        source = initial + '。纠正一下，确诊日期是2023-08，前面时间记错了。'
        entry = {'record_type': 'family_condition', 'relationship': '父亲', 'name': '合成甲病',
                 'quote': initial, 'occurred_on': '2020-08'}
        def check(value, quote):
            model = json.dumps({'candidates': [{**entry, 'quote': quote}]}, ensure_ascii=False)
            return fixtures.memory.validated_candidates(model, value, fixtures.health.weekly_today())
        result = check(source, initial)[0]
        self.assertEqual(result['data']['occurred_on'], '2023-08')
        self.assertIn('纠正', result['quote'])
        separate = initial + '。我母亲在2021-09确诊另一病。纠正一下，确诊日期是2024-09。'
        self.assertEqual(check(separate, initial)[0]['data']['occurred_on'], '2020-08')
        self.assertEqual(check('假设' + source, initial), [])

    def test_ordinary_answer_and_history_track_correction_pause_reactivation_and_withdrawal(self):
        original = self.fixture.revise(self.fixture.candidate())
        source_path = self.archive_path(self.source)
        conversation, old_answer = self.question()
        self.assertIn(fixtures.DISEASE, old_answer['content'])

        revised = self.fixture.revise(original, name=CORRECTED_HISTORY)
        messages = self.fixture.accept(self.client.get(self.assistant_path(self.source) + '/messages',
                                                       params={'conversation_id': conversation}))
        archived = next(row for row in messages if row['id'] == old_answer['id'])
        self.assertTrue(archived.get('analysis_stale'))
        self.assertNotIn(fixtures.DISEASE, archived['content'])
        _, answer = self.question(conversation=conversation)
        self.assertIn(CORRECTED_HISTORY, answer['content'])
        self.assertNotIn(fixtures.DISEASE, answer['content'])

        paused = self.set_active(revised, False)
        self.assertEqual(paused['confirmation'], 'inactive')
        self.assertNotIn(CORRECTED_HISTORY, self.question()[1]['content'])
        self.assertEqual(self.fixture.preview(self.source, '父亲以前的病史')['items'], [])

        restored = self.set_active(paused, True)
        self.assertIn(CORRECTED_HISTORY, self.question()[1]['content'])
        withdrawn = self.fixture.accept(self.client.post(source_path + f'/{restored["id"]}/revoke',
            json={'revision': restored['revision'], 'reason': '本人撤回原口述'}))
        self.assertEqual(withdrawn['confirmation'], 'withdrawn')
        self.assertNotIn(CORRECTED_HISTORY, self.question()[1]['content'])
        self.assertEqual(self.fixture.preview(self.source, '父亲以前的病史')['items'], [])

    def test_conflicting_statements_remain_auditable_and_out_of_current_context(self):
        source = self.fixture.revise(self.fixture.candidate())
        self.fixture.accept(self.fixture.link(source))
        match = f'{fixtures.DISEASE}病史'
        self.assertEqual(len(self.fixture.preview(self.target, match)['items']), 1)
        denial = self.fixture.accept(self.client.post(self.archive_path(self.target), json={
            'kind': 'history', 'record_type': 'denied_history', 'confirm': True,
            'data': {'name': fixtures.DISEASE}, 'source': {'kind': 'self_report'},
        }))
        target_facts = self.fixture.facts(self.target)
        self.assertEqual({row['record_type'] for row in target_facts}, {'reported_history', 'denied_history'})
        self.assertTrue(all(row['conflicting_ids'] for row in target_facts))
        context = self.fixture.preview(self.target, match)
        self.assertTrue(context['needs_review'])
        self.assertEqual(context['items'], [])

        self.fixture.accept(self.client.post(self.archive_path(self.target) + f'/{denial["id"]}/revoke',
            json={'revision': denial['revision'], 'reason': '合成场景复核完毕'}))
        self.assertEqual(len(self.fixture.preview(self.target, match)['items']), 1)
        self.fixture.accept(self.client.post(self.archive_path(self.source) + f'/{source["id"]}/revoke',
            json={'revision': source['revision'], 'reason': '撤回家族病史来源'}))
        invalidated = self.fixture.preview(self.target, match)
        self.assertTrue(invalidated['needs_review'])
        self.assertEqual(invalidated['items'], [])

    def test_rejected_attempts_create_no_confirmed_or_unauthorized_facts(self):
        pending = self.fixture.candidate()
        self.assertEqual([row['confirmation'] for row in self.fixture.facts()], ['pending'])
        self.assertIn(self.fixture.link(pending).status_code, (403, 404, 409, 422))
        self.assertEqual(self.fixture.facts(self.target), [])

        confirmed = self.fixture.revise(pending)
        self.assertEqual(self.fixture.link(confirmed, confirm=False).status_code, 422)
        self.assertEqual(self.fixture.facts(self.target), [])
        outsider, _ = self.fixture.new_account()
        foreign_target = self.fixture.new_member(outsider, '异账号合成父亲', '父亲')
        self.assertIn(self.fixture.link(confirmed, target=foreign_target).status_code, (403, 404, 409, 422))
        direct = self.client.post(self.archive_path(foreign_target), json={
            'kind': 'history', 'record_type': 'reported_history', 'confirm': True,
            'data': {'name': fixtures.DISEASE}, 'source': {'kind': 'caregiver_report'},
        })
        self.assertEqual(direct.status_code, 403)
        self.assertEqual(self.fixture.facts(self.target), [])
        with fixtures.health.Session(fixtures.health.engine) as db:
            facts = fixtures.health.health_fact_payload(db, db.get(fixtures.health.Member, foreign_target))
            self.assertEqual(facts, [])

    def test_target_permissions_are_rechecked_and_regrant_does_not_revive_old_link(self):
        _, username = self.fixture.new_account()
        delegate = TestClient(fixtures.health.app)
        self.addCleanup(delegate.close)
        self.fixture.accept(fixtures.sign_in(delegate, username, 'Health2026!'))
        confirmed = self.fixture.revise(self.fixture.candidate())
        source_grants = self.fixture.member_path(self.source) + '/grants'
        target_grants = self.fixture.member_path(self.target) + '/grants'
        for path, scope in ((source_grants, 'read'), (source_grants, 'write'), (target_grants, 'read')):
            self.fixture.accept(self.client.post(path, json={'username': username, 'scope': scope}))
        self.assertIn(self.fixture.link(confirmed, client=delegate).status_code, (403, 404, 409, 422))
        self.assertEqual(self.fixture.facts(self.target), [])

        self.fixture.accept(self.client.post(target_grants, json={'username': username, 'scope': 'write'}))
        self.fixture.accept(self.fixture.link(confirmed, client=delegate))
        self.assertEqual(len(self.fixture.facts(self.target)), 1)
        writes = next(row for row in self.fixture.accept(self.client.get(target_grants)) if row['scope'] == 'write')
        self.fixture.accept(self.client.delete(target_grants + f'/{writes["id"]}'))
        with_read = self.fixture.facts(self.target, client=delegate)
        self.assertFalse(with_read[0]['source_available'])
        self.assertIn(self.fixture.link(confirmed, client=delegate).status_code, (403, 404, 409, 422))
        self.fixture.accept(self.client.post(target_grants, json={'username': username, 'scope': 'write'}))
        self.assertFalse(self.fixture.facts(self.target)[0]['source_available'])
        self.assertEqual(self.fixture.preview(self.target, f'{fixtures.DISEASE}病史')['items'], [])


if __name__ == '__main__':
    main()
