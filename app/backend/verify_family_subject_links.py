"""Regression cases for separately confirmed family health fact links."""

import json
from pathlib import Path
from unittest import TestCase, main, mock
from uuid import uuid4

from backend import verify_medical_analysis as fixture
from backend import main as health
from backend import health_memory_foundation as memory
from backend.verification_login import sign_in
from fastapi.testclient import TestClient


DISEASE = '合成家族病史乙'
QUOTE = f'我父亲患有{DISEASE}。'


class FamilySubjectTests(TestCase):
    def setUp(self):
        settings = health.database_settings()
        self.assertEqual(settings.mode, 'test')
        self.assertEqual(health.engine.dialect.name, 'sqlite')
        self.assertEqual(Path(health.engine.url.database).resolve().parent, Path(fixture.temporary.name).resolve())
        self.sample = fixture.MedicalAnalysisIntegrationTests()
        self.sample.setUp()
        self.addCleanup(self.sample.doCleanups)
        self.addCleanup(self.sample.tearDown)
        self.actor, self.username = self.new_account()
        self.client = self.sample.client
        self.accept(sign_in(self.client, self.username, 'Health2026!'))
        self.member = self.new_member(self.actor, '测试本人', '本人')
        self.father = self.new_member(self.actor, '测试父亲', '父亲')
        self.extraction = self.member_path(self.member) + '/health-memory/extraction'
        config = mock.patch.object(memory, 'configuration', return_value=('fixture-key', 'gemini-test'))
        config.start()
        self.addCleanup(config.stop)

    def new_account(self):
        username = 'family-subject-' + uuid4().hex[:12]
        with health.Session(health.engine) as db:
            account = health.Account(username=username, name='合成记录人', password_hash=health.password_hash('Health2026!'))
            db.add(account)
            db.flush()
            identifier = account.id
            db.commit()
        return identifier, username

    def new_member(self, owner, name, relation):
        birthday = '1960-01-01' if relation in ('父亲', '爸爸') else '1990-01-01'
        with health.Session(health.engine) as db:
            row = health.Member(owner_id=owner, name=name, relation=relation, birthday=birthday)
            db.add(row)
            db.flush()
            identifier = row.id
            db.commit()
        return identifier

    def add_relationship(self, other):
        with health.Session(health.engine) as db:
            low, high = sorted((self.member, other))
            row = health.FamilyRelationship(first_member_id=low, second_member_id=high,
                kind='parent_child', revision=1, confirmed_by=self.actor, confirmed_at=health.message_time())
            db.add(row)
            db.flush()
            identifier = row.id
            db.commit()
        return identifier

    @staticmethod
    def member_path(member):
        return f'/api/v1/members/{member}'

    def accept(self, response):
        self.assertIn(response.status_code, (200, 201), response.text)
        return response.json()

    def facts(self, member=None, *, client=None):
        return self.accept((client or self.client).get(self.member_path(member or self.member) + '/health-facts'))['facts']

    def preview(self, member, query, *, client=None):
        return self.accept((client or self.client).post(self.member_path(member) + '/health-context/preview',
                                                       json={'query': query}))

    def local_message(self, content=QUOTE, *, mode=None):
        with health.Session(health.engine) as db:
            row = health.AssistantMessage(member_id=self.member, account_id=self.actor,
                                          role='user', required_scope='read', content=content, mode=mode)
            db.add(row)
            db.flush()
            identifier = row.id
            db.add(health.MessageMetadata(message_id=identifier, created_at=health.message_time()))
            db.commit()
        return identifier

    def candidate(self, message=None):
        original = self.accept(self.client.get(self.extraction))
        consent = self.accept(self.client.put(self.extraction, json={'enabled': True, 'revision': original['revision'],
            'destination': original['destination'], 'model': original['model']}))
        message = message or self.local_message()
        text = json.dumps({'candidates': [{'kind': 'family_history', 'record_type': 'family_condition',
            'name': DISEASE, 'quote': QUOTE, 'relationship': '父亲'}]}, ensure_ascii=False)
        with mock.patch.object(memory, 'extract_from_gemini', return_value=text) as provider:
            result = self.accept(self.client.post(self.extraction + '/candidates', json={'message_id': message,
                'excerpt': QUOTE, 'consent_revision': consent['revision'], 'confirmed_send': True}))
            provider.assert_called_once_with('fixture-key', 'gemini-test', QUOTE)
        self.assertEqual(len(result['created']), 1)
        return result['created'][0]

    def revise(self, row, **changes):
        return self.accept(self.client.put(self.member_path(self.member) + f'/health-facts/{row["id"]}', json={
            'revision': row['revision'], 'record_type': row['record_type'],
            'data': {**row['data'], **changes}, 'confirm': True, 'reason': '合成测试核对原句',
        }))

    def link(self, row, *, target=None, confirm=True, client=None):
        path = self.member_path(self.member) + f'/health-memory/family-history/{row["id"]}/target'
        return (client or self.client).post(path, json={'revision': row['revision'], 'target_member_id': target or self.father,
                                            'confirm': confirm})

    def test_provider_candidate_and_first_confirmation_never_write_other_member(self):
        row = self.candidate()
        self.assertEqual(row['confirmation'], 'pending')
        self.assertEqual((row['kind'], row['data']['relationship'], row['data']['name']), ('family_history', '父亲', DISEASE))
        self.assertFalse(row['data'].get('occurred_on'))
        self.assertFalse(row['data'].get('diagnosis_type'))
        self.assertEqual(row['source']['quote'], QUOTE)
        self.assertEqual(self.preview(self.member, DISEASE)['items'], [])
        self.assertEqual(self.facts(self.father), [])
        self.assertNotIn(self.link(row).status_code, (200, 201))

        row = self.revise(row)
        latest = self.facts()[0]
        self.assertEqual(latest['family_link']['status'], 'available')
        self.assertEqual(latest['family_link']['target']['id'], self.father)
        self.assertEqual(self.facts(self.father), [])
        self.assertEqual(self.preview(self.member, f'我自己的{DISEASE}')['items'], [])
        self.assertEqual(self.preview(self.member, f'父亲的{DISEASE}')['items'][0]['kind'], 'family_history')

    def test_model_cannot_choose_a_member_or_fabricate_a_fact_attribute(self):
        prompt_item = {'kind': 'family_history', 'record_type': 'family_condition', 'name': DISEASE,
                       'quote': QUOTE, 'relationship': '父亲'}
        injected = json.dumps({'candidates': [{**prompt_item, 'target_member_id': self.father}]})
        with self.assertRaises(ValueError):
            memory.validated_candidates(injected, QUOTE, health.weekly_today())
        guessed = json.dumps({'candidates': [{**prompt_item, 'occurred_on': '2024-01-01'}]})
        row = memory.validated_candidates(guessed, QUOTE, health.weekly_today())[0]
        self.assertFalse(row['data'].get('occurred_on'))

    def test_separate_confirmation_whitelists_target_and_is_idempotent(self):
        row = self.revise(self.candidate())
        other = self.new_member(self.actor, '合成非父亲档案', '兄弟')
        self.assertEqual(self.link(row, confirm=False).status_code, 422)
        self.assertNotIn(self.link(row, target=other).status_code, (200, 201))
        self.assertEqual(self.facts(other), [])
        self.assertEqual(self.facts(self.father), [])

        self.assertEqual(self.accept(self.link(row))['status'], 'saved')
        result = self.link(row)
        self.assertIn(result.status_code, (200, 409), result.text)
        self.assertEqual(len(self.facts(self.father)), 1)
        personal = self.facts(self.father)[0]
        self.assertEqual((personal['kind'], personal['record_type'], personal['data']['name']),
                         ('history', 'reported_history', DISEASE))
        self.assertEqual(personal['source']['kind'], 'caregiver_report')
        self.assertEqual(personal['source']['origin'], 'family_history_link')
        self.assertNotIn('message_id', personal['source'])
        self.assertNotIn('quote', personal['source'])
        self.assertNotIn(QUOTE, json.dumps(personal, ensure_ascii=False))
        self.assertFalse(personal['data'].get('occurred_on'))
        self.assertTrue(personal['recorded_at'])
        self.assertEqual(self.facts()[0]['family_link']['status'], 'saved')

    def test_ambiguous_or_absent_match_never_links(self):
        row = self.revise(self.candidate())
        another = self.new_member(self.actor, '第二个合成父亲', '爸爸')
        latest = self.facts()[0]
        self.assertNotEqual(latest.get('family_link', {}).get('status'), 'available')
        self.assertNotIn('target', latest.get('family_link', {}))
        self.assertNotIn(self.link(row).status_code, (200, 201))
        self.assertEqual(self.facts(self.father), [])
        self.assertEqual(self.facts(another), [])
        with health.Session(health.engine) as db:
            for identifier in (another, self.father):
                db.get(health.Member, identifier).relation = '亲友'
            db.commit()
        self.assertNotIn('target', self.facts()[0].get('family_link', {}))
        self.assertEqual(self.preview(self.member, '家族病史')['items'][0]['data']['name'], DISEASE)

    def test_selected_relative_profile_cannot_take_over_the_actors_family_history(self):
        # The actor's first-person utterance is not relative to the selected father's profile.
        self.member = self.father
        self.extraction = self.member_path(self.member) + '/health-memory/extraction'
        consent = self.accept(self.client.get(self.extraction))
        consent = self.accept(self.client.put(self.extraction, json={'enabled': True, 'revision': consent['revision'],
            'destination': consent['destination'], 'model': consent['model']}))
        raw = json.dumps({'candidates': [{'kind': 'family_history', 'record_type': 'family_condition',
            'name': DISEASE, 'quote': QUOTE, 'relationship': '父亲'}]})
        with mock.patch.object(memory, 'extract_from_gemini', return_value=raw):
            response = self.client.post(self.extraction + '/candidates', json={'message_id': self.local_message(),
                'excerpt': QUOTE, 'consent_revision': consent['revision'], 'confirmed_send': True})
        if response.status_code == 200:
            self.assertEqual(response.json()['created'], [])
        else:
            self.assertIn(response.status_code, (403, 409, 422), response.text)
        self.assertEqual(self.facts(self.father), [])

    def test_natural_chat_entry_can_fetch_exact_older_message_only_in_its_member_scope(self):
        older = self.local_message()
        for index in range(26):
            self.local_message(f'仅用于验证选句的合成对话 {index}')
        address = self.extraction + '/messages'
        self.assertNotIn(older, [entry['id'] for entry in self.accept(self.client.get(address))['messages']])
        picked = self.accept(self.client.get(address, params={'message_id': older}))['messages']
        self.assertEqual([(entry['id'], entry['excerpt']) for entry in picked], [(older, QUOTE)])
        other = self.client.get(self.member_path(self.father) + '/health-memory/extraction/messages',
                                params={'message_id': older})
        if other.status_code == 200:
            self.assertEqual(other.json()['messages'], [])
        else:
            self.assertIn(other.status_code, (403, 404, 422), other.text)

    def test_correction_and_withdrawal_preserve_other_member_revision(self):
        row = self.revise(self.candidate())
        self.accept(self.link(row))
        original = self.facts(self.father)[0]
        corrected = self.revise(row, name='合成家族病史更正后')
        self.assertNotIn(self.link(row).status_code, (200, 201))
        old = self.facts(self.father)[0]
        self.assertEqual((old['id'], old['revision'], old['data']['name']), (original['id'], original['revision'], DISEASE))
        self.assertFalse(old['source_available'])
        context = self.preview(self.father, f'{DISEASE}病史')
        self.assertEqual(context['items'], [])
        self.assertTrue(context['needs_review'])
        self.accept(self.client.post(self.member_path(self.member) + f'/health-facts/{corrected["id"]}/revoke',
            json={'revision': corrected['revision'], 'reason': '合成测试撤销原陈述'}))
        self.assertEqual(self.preview(self.member, '家族病史')['items'], [])
        self.assertFalse(self.facts(self.father)[0]['source_available'])

    def test_explicit_target_denial_keeps_two_revisions_and_blocks_context(self):
        row = self.revise(self.candidate())
        self.accept(self.link(row))
        self.accept(self.client.post(self.member_path(self.father) + '/health-facts', json={
            'kind': 'history', 'record_type': 'denied_history', 'data': {'name': DISEASE},
            'source': {'kind': 'self_report'}, 'confirm': True,
        }))
        records = self.facts(self.father)
        self.assertEqual({item['record_type'] for item in records}, {'reported_history', 'denied_history'})
        self.assertTrue(all(item['conflicting_ids'] for item in records))
        disputed = self.preview(self.father, f'{DISEASE}病史')
        self.assertTrue(disputed['needs_review'])
        self.assertEqual(disputed['items'], [])

    def test_deactivation_and_restore_require_a_new_link_confirmation(self):
        row = self.revise(self.candidate())
        self.accept(self.link(row))
        path = self.member_path(self.member) + f'/health-facts/{row["id"]}/state'
        paused = self.accept(self.client.post(path, json={'revision': row['revision'], 'active': False,
                                                        'reason': '撤回当前依据'}))
        self.assertEqual(paused['confirmation'], 'inactive')
        self.assertFalse(self.facts(self.father)[0]['source_available'])
        restored = self.accept(self.client.post(path, json={'revision': paused['revision'], 'active': True,
                                                          'reason': '再次核对来源'}))
        self.assertFalse(self.facts(self.father)[0]['source_available'])
        first = self.facts(self.father)[0]
        self.accept(self.link(restored))
        now = self.facts(self.father)[0]
        self.assertEqual(now['id'], first['id'])
        self.assertEqual(now['revision'], first['revision'] + 1)
        self.assertTrue(now['source_available'])

    def test_wrong_subject_and_unrelated_date_are_not_transferred(self):
        snippets = (
            ('我父亲陪朋友看糖尿病。', None, False),
            ('我父亲有糖尿病风险。', None, False),
            ('我父亲有糖尿病，1960年出生。', '1960', True),
            ('我父亲2020-06确诊糖尿病。', '2020-06', True),
        )
        for text, date, expected in snippets:
            with self.subTest(text=text):
                response = json.dumps({'candidates': [{'kind': 'family_history', 'record_type': 'family_condition',
                    'name': '糖尿病', 'quote': text, 'relationship': '父亲', 'occurred_on': date}]})
                result = memory.validated_candidates(response, text, health.weekly_today())
                self.assertEqual(bool(result), expected)
                if result:
                    self.assertEqual(result[0]['data'].get('occurred_on'), '2020-06' if date == '2020-06' else None)

    def test_undirected_relationship_across_accounts_does_not_authorize_matching(self):
        other_account, other_username = self.new_account()
        with health.Session(health.engine) as db:
            db.get(health.Member, self.father).relation = '配偶'
            db.commit()
        third_party_father = self.new_member(other_account, '外部合成父亲', '父亲')
        self.add_relationship(third_party_father)
        row = self.revise(self.candidate())
        owner_client = TestClient(health.app)
        self.addCleanup(owner_client.close)
        self.accept(sign_in(owner_client, other_username, 'Health2026!'))
        self.assertNotIn('target', self.facts()[0].get('family_link', {}))
        self.assertNotIn(self.link(row, target=third_party_father).status_code, (200, 201))
        grant_path = self.member_path(third_party_father) + '/grants'
        self.accept(owner_client.post(grant_path, json={'username': self.username, 'scope': 'read'}))
        self.accept(owner_client.post(grant_path, json={'username': self.username, 'scope': 'write'}))
        self.assertNotIn('target', self.facts()[0].get('family_link', {}))
        self.assertNotIn(self.link(row, target=third_party_father).status_code, (200, 201))
        self.assertEqual(self.facts(third_party_father, client=owner_client), [])

    def test_delegated_actor_requires_both_edit_grants_and_revocation_invalidates_derived_record(self):
        _, helper = self.new_account()
        row = self.revise(self.candidate())
        delegate = TestClient(health.app)
        self.addCleanup(delegate.close)
        self.accept(sign_in(delegate, helper, 'Health2026!'))
        source_grants = self.member_path(self.member) + '/grants'
        target_grants = self.member_path(self.father) + '/grants'
        for path, scope in ((source_grants, 'read'), (source_grants, 'write'), (target_grants, 'read')):
            self.accept(self.client.post(path, json={'username': helper, 'scope': scope}))
        self.assertNotIn('target', self.facts(client=delegate)[0].get('family_link', {}))
        self.assertNotIn(self.link(row, client=delegate).status_code, (200, 201))
        self.accept(self.client.post(target_grants, json={'username': helper, 'scope': 'write'}))
        self.assertEqual(self.accept(self.link(row, client=delegate))['status'], 'saved')
        self.assertTrue(self.facts(self.father)[0]['source_available'])
        grants = self.accept(self.client.get(target_grants))
        write = next(grant for grant in grants if grant['scope'] == 'write')
        self.accept(self.client.delete(target_grants + f'/{write["id"]}'))
        available = self.facts(self.father)[0]
        self.assertFalse(available['source_available'])
        self.assertTrue(self.preview(self.father, '个人病史')['needs_review'])
        self.assertNotIn('target', self.facts(client=delegate)[0].get('family_link', {}))

    def test_structured_confirmation_shadows_legacy_copy_of_same_source_message(self):
        identifier = self.local_message('帮我记住：' + QUOTE, mode='memory')
        address = self.member_path(self.member) + '/memories'
        created = self.accept(self.client.post(address, json={'category': 'history', 'content': QUOTE,
                                                              'source_message_id': identifier, 'confirmed': True}))
        legacy_id = created['item']['id']
        row = self.candidate(message=identifier)
        with health.Session(health.engine) as db:
            self.assertIn(legacy_id, [entry.id for entry in health.active_memories(db, self.member)])
        self.revise(row)
        with health.Session(health.engine) as db:
            self.assertNotIn(legacy_id, [entry.id for entry in health.active_memories(db, self.member)])
            self.assertEqual(db.get(health.HealthMemory, legacy_id).content, QUOTE)
        retained = next(item for item in self.accept(self.client.get(address))['items'] if item['id'] == legacy_id)
        self.assertEqual(retained['effective_state'], 'superseded')
        self.assertEqual(self.preview(self.member, '家族病史')['items'][0]['kind'], 'family_history')


if __name__ == '__main__':
    main()
