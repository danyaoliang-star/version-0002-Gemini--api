"""Isolated API fixtures for memory extraction, consent and contextual retrieval."""

from unittest import main, mock

import httpx
from sqlalchemy import update

from backend import verify_family_health_stage3a as base
from backend import main as health
from backend import health_memory_foundation as foundation


class HealthMemoryFoundationTests(base.HealthFactTests):
    def setUp(self):
        super().setUp()
        with health.Session(health.engine) as db:
            db.execute(update(health.Member).where(health.Member.owner_id == 1, health.Member.relation == '本人')
                       .values(relation='测试成员'))
            db.get(health.Member, self.member).relation = '本人'
            db.commit()
        self.extraction = self.member_url + '/health-memory/extraction'
        config = mock.patch.object(foundation, 'configuration', return_value=('test-key', 'gemini-test'))
        config.start()
        self.addCleanup(config.stop)

    def consent(self, enabled=True):
        settings = self.accepted(self.owner.get(self.extraction))
        return self.accepted(self.owner.put(self.extraction, json={
            'enabled': enabled, 'revision': settings['revision'],
            'destination': settings['destination'], 'model': settings['model'],
        }))

    def message(self, content, *, member=None, account=1, role='user'):
        with health.Session(health.engine) as session:
            row = health.AssistantMessage(member_id=member or self.member, account_id=account,
                                          role=role, required_scope='read', content=content)
            session.add(row)
            session.flush()
            session.add(health.MessageMetadata(message_id=row.id, created_at=health.message_time()))
            identifier = row.id
            session.commit()
            return identifier

    def extract(self, message_id, excerpt, consent, *, client=None):
        return (client or self.owner).post(self.extraction + '/candidates', json={
            'message_id': message_id, 'excerpt': excerpt, 'consent_revision': consent['revision'], 'confirmed_send': True,
        })

    def preview(self, query, **params):
        return self.accepted(self.owner.post(self.member_url + '/health-context/preview', json={'query': query, **params}))

    def test_extraction_never_sends_a_local_only_turn_or_attributes_self_to_another_member(self):
        statement = '我曾有合成病史甲。'
        consent = self.consent()
        private = self.message(statement + '只在本地处理。')
        with mock.patch.object(foundation, 'extract_from_gemini') as model:
            self.assertEqual(self.extract(private, statement, consent).status_code, 422)
            other = self.sample.member('另一个合成档案')
            with health.Session(health.engine) as db:
                db.add(foundation.MemoryExtractionConsent(member_id=other, enabled=True, revision=1,
                    destination=foundation.GEMINI_DESTINATION, model='gemini-test', actor_id=1,
                    updated_at=health.message_time()))
                db.commit()
            other_message = self.message(statement, member=other)
            response = self.owner.post(f'/api/v1/members/{other}/health-memory/extraction/candidates', json={
                'message_id': other_message, 'excerpt': statement, 'consent_revision': 1, 'confirmed_send': True})
            self.assertTrue(self.accepted(response)['needs_self_profile'])
            model.assert_not_called()

    def test_fact_source_link_is_only_returned_to_conversation_author(self):
        text = '我曾有合成病史甲。'
        consent = self.consent()
        chat = self.accepted(self.owner.post(self.member_url + '/assistant/conversations', json={}))
        self.accepted(self.owner.post(self.member_url + '/assistant/messages',
                      json={'content': text, 'conversation_id': chat['id']}))
        saved = self.accepted(self.owner.get(self.member_url + f"/assistant/messages?conversation_id={chat['id']}"))
        with mock.patch.object(foundation, 'extract_from_gemini', return_value=
                '{"candidates":[{"record_type":"reported_history","name":"合成病史甲","quote":"我曾有合成病史甲。"}]}'):
            [fact] = self.accepted(self.extract(saved[0]['id'], text, consent))['created']
        [listed] = self.accepted(self.owner.get(self.url))['facts']
        self.assertEqual(listed['source']['conversation_id'], chat['id'])
        path = self.url + f"/{fact['id']}/history"
        self.assertEqual(self.accepted(self.owner.get(path))['history'][0]['source']['conversation_id'], chat['id'])
        grant = self.grant('read')
        guest = self.guest()
        guest_fact = self.accepted(guest.get(path))['history'][0]
        self.assertNotIn('conversation_id', guest_fact['source'])
        self.assertNotIn('quote', guest_fact['source'])
        self.assertNotIn('detail', guest_fact['data'])
        self.revoke_grant(grant)
        self.assertEqual(guest.get(path).status_code, 403)

    def test_3b_clinical_types_source_and_family_subject(self):
        history = self.accepted(self.create('history', 'suspected_history', {'name': '合成病情', 'occurred_on': '2024'}))
        family = self.accepted(self.create('family_history', 'family_condition', {'name': '合成亲属情况', 'relationship': '母亲'}))
        event = self.accepted(self.create('event', 'visit', {'name': '合成就诊', 'occurred_on': '2025-01'}))
        self.assertEqual(self.preview('家族病史')['items'][0]['id'], family['id'])
        self.assertEqual(self.preview('我的既往病史')['items'][0]['id'], history['id'])
        self.assertEqual(self.preview('就诊')['items'][0]['id'], event['id'])
        self.assertEqual(self.create('event', 'reported_history', {'name': '错误分类'}).status_code, 422)

    def test_3b_expiry_revision_and_withdrawal_remove_old_context(self):
        self.accepted(self.create('habit', 'habit', {'name': '早班', 'valid_until': '2021-01-01'}))
        active = self.accepted(self.create('habit', 'habit', {'name': '晚班', 'detail': '仅工作日'}))
        self.assertEqual([item['id'] for item in self.preview('轮班作息')['items']], [active['id']])
        saved = self.accepted(self.edit(active, data={'name': '晚班', 'detail': '每周两次'}))
        self.assertEqual(self.preview('晚班作息')['items'][0]['data']['detail'], '每周两次')
        self.assertEqual(self.history(saved)[1]['data']['detail'], '仅工作日')
        self.accepted(self.withdraw(saved))
        self.assertEqual(self.preview('轮班作息')['items'], [])

    def test_3b_context_bounds_relevance_and_conflict(self):
        a = self.accepted(self.create('history', 'reported_history', {'name': '合成甲病'}))
        self.accepted(self.create('history', 'reported_history', {'name': '合成乙病', 'detail': '乙' * 100}))
        self.assertEqual([item['id'] for item in self.preview('核对合成甲病病史')['items']], [a['id']])
        short = self.preview('核对合成乙病病史', budget=128)
        self.assertEqual(short['items'], [])
        self.assertTrue(short['truncated'])
        b = self.accepted(self.create('history', 'suspected_history', {'name': '合成甲病'}))
        result = self.preview('合成甲病病史')
        self.assertTrue(result['needs_review'])
        self.assertEqual(result['items'], [])
        self.accepted(self.withdraw(b))
        self.assertFalse(self.preview('合成甲病病史')['needs_review'])

    def test_3b_explicit_consent_minimized_send_pending_and_deduplication(self):
        original = '我有合成病史甲。此后还有未选中的说明。'
        quote = '我有合成病史甲。'
        message = self.message(original)
        consent = self.consent()
        raw = '{"candidates":[{"kind":"history","record_type":"reported_history","name":"合成病史甲","quote":"我有合成病史甲。"}]}'
        with mock.patch.object(foundation, 'extract_from_gemini', return_value=raw) as provider:
            row = self.accepted(self.extract(message, quote, consent))['created'][0]
            self.assertEqual((row['confirmation'], row['source']['kind']), ('pending', 'ai_candidate'))
            provider.assert_called_once_with('test-key', 'gemini-test', quote)
            self.assertEqual(self.preview('合成病史甲病史')['items'], [])
            self.assertEqual(self.accepted(self.extract(message, quote, consent))['created'], [])
            self.assertEqual(provider.call_count, 1)
        confirmed = self.accepted(self.edit(row))
        self.assertEqual(confirmed['source']['origin'], 'ai_candidate')
        self.assertEqual(self.preview('合成病史甲病史')['items'][0]['id'], confirmed['id'])

    def test_3b_stopping_candidate_merges_existing_medication_and_keeps_dose(self):
        current = self.medication(start_date='2024-01-01')
        quote = '我已停用合成药物甲。'
        raw = '{"candidates":[{"kind":"medication","record_type":"actual_use","name":"合成药物甲","quote":"我已停用合成药物甲。","medication_status":"stopped"}]}'
        with mock.patch.object(foundation, 'extract_from_gemini', return_value=raw):
            draft = self.accepted(self.extract(self.message(quote), quote, self.consent()))['created'][0]
        self.assertEqual(draft['source']['target_fact_id'], current['id'])
        self.assertEqual(self.edit(draft).status_code, 409)
        revised = self.accepted(self.edit(draft, apply_to_existing=True))
        self.assertEqual(revised['id'], current['id'])
        self.assertEqual((revised['data']['status'], revised['data']['dose']), ('stopped', '5'))
        self.assertEqual(self.history(revised)[1]['data']['status'], 'active')
        self.assertEqual(self.fact(draft['id'])['confirmation'], 'withdrawn')
        self.assertEqual(self.preview('合成药物甲用药')['items'], [])
        self.assertEqual(self.preview('合成药物甲停用')['items'][0]['id'], current['id'])

    def test_3b_distant_member_messages_guest_and_identifiers_never_sent(self):
        other = self.sample.member('另一位合成成员')
        quote = '我有一项病史。'
        consent = self.consent()
        self.grant('read')
        self.grant('write')
        guest = self.guest()
        with mock.patch.object(foundation, 'extract_from_gemini') as provider:
            self.assertEqual(self.extract(self.message(quote, member=other), quote, consent).status_code, 422)
            self.assertEqual(self.extract(self.message(quote, role='assistant'), quote, consent).status_code, 422)
            self.assertEqual(self.extract(self.message(quote, account=2), quote, consent).status_code, 422)
            phone = '我手机号：13800000000，附合成病史。'
            self.assertEqual(self.extract(self.message(phone), phone, consent).status_code, 422)
            self.assertEqual(self.extract(self.message(quote), quote, consent, client=guest).status_code, 403)
            provider.assert_not_called()
        self.assertFalse(self.accepted(guest.get(self.extraction))['owner'])

    def test_3b_withdrawal_and_model_rotation_prevent_dispatch(self):
        quote = '我有一项病史。'
        identifier = self.message(quote)
        consent = self.consent()
        with mock.patch.object(foundation, 'extract_from_gemini') as provider:
            with mock.patch.object(foundation, 'configuration', return_value=('other-key', 'gemini-next')):
                self.assertEqual(self.extract(identifier, quote, consent).status_code, 409)
            self.consent(False)
            self.assertEqual(self.extract(identifier, quote, consent).status_code, 409)
            provider.assert_not_called()

    def test_3b_revocation_during_request_discards_result(self):
        quote = '我有合成旧病史。'
        raw = '{"candidates":[{"kind":"history","record_type":"reported_history","name":"合成旧病史","quote":"我有合成旧病史。"}]}'
        consent = self.consent()
        identifier = self.message(quote)
        def revoke_while_waiting(*args):
            self.consent(False)
            return raw
        with mock.patch.object(foundation, 'extract_from_gemini', side_effect=revoke_while_waiting):
            self.assertEqual(self.extract(identifier, quote, consent).status_code, 409)
        self.assertEqual(self.facts(), [])

    def test_3b_revoked_reader_cannot_fetch_context(self):
        self.accepted(self.create('event', 'visit', {'name': '合成就诊'}))
        grant = self.grant('read')
        guest = self.guest()
        path = self.member_url + '/health-context/preview'
        self.assertTrue(self.accepted(guest.post(path, json={'query': '就诊'}))['items'])
        self.revoke_grant(grant)
        denied = guest.post(path, json={'query': '就诊'})
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(denied.headers['Cache-Control'], 'private, no-store')

    def test_3b_429_and_malformed_model_results_leave_existing_facts(self):
        existing = self.medication()
        quote = '我有一项病史。'
        consent = self.consent()
        identifier = self.message(quote)
        request = httpx.Request('POST', foundation.GEMINI_DESTINATION)
        limit = httpx.HTTPStatusError('rate limit', request=request, response=httpx.Response(429, request=request))
        with mock.patch.object(foundation, 'extract_from_gemini', side_effect=limit):
            self.assertEqual(self.extract(identifier, quote, consent).status_code, 429)
        with mock.patch.object(foundation, 'extract_from_gemini', return_value='bad-json'):
            self.assertEqual(self.extract(identifier, quote, consent).status_code, 502)
        self.assertEqual([row['id'] for row in self.facts()], [existing['id']])

    def test_3b_candidate_validation_discards_non_literal_and_cross_subject(self):
        source = '我爸有合成病史。'
        import json
        raw = json.dumps({'candidates': [
            {'kind': 'history', 'record_type': 'reported_history', 'name': '合成病史', 'quote': source},
            {'kind': 'family_history', 'record_type': 'family_condition', 'name': '合成病史',
             'quote': source, 'relationship': '父亲'},
            {'kind': 'family_history', 'record_type': 'family_condition', 'name': '编造诊断',
             'quote': source, 'relationship': '父亲'},
        ]})
        result = foundation.validated_candidates(raw, source, health.weekly_today())
        self.assertEqual([row['kind'] for row in result], ['family_history'])

    def test_3b_model_cannot_drop_hypothetical_or_question_prefix(self):
        raw = '{"candidates":[{"kind":"allergy","record_type":"suspected","name":"花生","quote":"我对花生过敏"}]}'
        for excerpt in ('如果我对花生过敏，应该怎么登记？', '我对花生过敏吗？', '假设：我对花生过敏。'):
            with self.subTest(excerpt=excerpt):
                self.assertEqual(foundation.validated_candidates(raw, excerpt, health.weekly_today()), [])
        self.assertEqual(len(foundation.validated_candidates(raw, '我对花生过敏。', health.weekly_today())), 1)

    def test_3b_conflicting_barriers_are_excluded_until_checked(self):
        first = self.accepted(self.create('habit', 'barrier', {'name': '晚间执行', 'detail': '夜班'}))
        second = self.accepted(self.create('habit', 'barrier', {'name': '晚间执行', 'detail': '接送孩子'}))
        self.assertTrue(self.preview('晚间执行困难')['needs_review'])
        self.accepted(self.withdraw(second))
        self.assertEqual(self.preview('晚间执行困难')['items'][0]['id'], first['id'])


if __name__ == '__main__':
    main()
