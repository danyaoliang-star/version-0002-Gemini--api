"""Stage 3A regressions using synthetic members and a fresh, verified SQLite fixture."""

import os
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from fastapi.testclient import TestClient

if os.getenv('JIAHE_TEST_MYSQL_URL'):
    raise RuntimeError('Run this API regression against its dedicated temporary SQLite fixture.')

from backend import verify_medical_analysis as fixture
from backend import main as health
from backend.verification_login import sign_in


DESTINATION = 'https://model.test/v1'
SELF = {'kind': 'self_report'}
CARE = {'kind': 'caregiver_report', 'note': '照护者口述'}
CLINICIAN = {'kind': 'reported_clinician_plan', 'note': '用户转述门诊的方案'}


class HealthFactTests(unittest.TestCase):
    def setUp(self):
        settings = health.database_settings()
        self.assertEqual(settings.mode, 'test')
        self.assertEqual(health.engine.dialect.name, 'sqlite')
        self.assertEqual(Path(health.engine.url.database).resolve().parent, Path(fixture.temporary.name).resolve())
        self.sample = fixture.MedicalAnalysisIntegrationTests()
        self.sample.setUp()
        self.addCleanup(self.sample.doCleanups)
        self.addCleanup(self.sample.tearDown)
        self.owner = self.sample.client
        self.member = self.sample.member('结构档案合成成员')
        self.member_url = f'/api/v1/members/{self.member}'
        self.url = self.member_url + '/health-facts'

    def accepted(self, response):
        self.assertIn(response.status_code, (200, 201), response.text)
        return response.json()

    def guest(self):
        client = TestClient(health.app)
        self.addCleanup(client.close)
        self.accepted(sign_in(client, 'family', 'Health2026!'))
        return client

    def grant(self, scope):
        path = self.member_url + '/grants'
        self.accepted(self.owner.post(path, json={'username': 'family', 'scope': scope}))
        return next(row for row in self.accepted(self.owner.get(path)) if row['scope'] == scope)

    def revoke_grant(self, grant):
        self.accepted(self.owner.delete(self.member_url + f'/grants/{grant["id"]}'))

    def create(self, kind, record_type, data, *, source=None, confirm=True, client=None, url=None):
        return (client or self.owner).post(url or self.url, json={
            'kind': kind, 'record_type': record_type, 'data': data,
            'source': SELF if source is None else source, 'confirm': confirm,
        })

    def medication(self, *, record_type='actual_use', source=None, confirm=True, **changes):
        return self.accepted(self.create('medication', record_type, {
            'name': '合成药物甲', 'dose': '5', 'unit': 'mg', 'frequency': '每日一次',
            'status': 'active', 'start_date': '2026-01-01', **changes,
        }, source=source, confirm=confirm))

    def allergy(self, record_type, *, source=None, confirm=True, **data):
        return self.accepted(self.create('allergy', record_type, data, source=source, confirm=confirm))

    def edit(self, fact, *, data=None, record_type=None, reason='本人核对后更正', confirm=True, **body):
        return self.owner.put(self.url + f'/{fact["id"]}', json={
            'revision': fact['revision'], 'record_type': record_type or fact['record_type'],
            'data': fact['data'] if data is None else data, 'confirm': confirm, 'reason': reason, **body,
        })

    def withdraw(self, fact, reason='重复登记，撤销这条记录'):
        return self.owner.post(self.url + f'/{fact["id"]}/revoke',
                               json={'revision': fact['revision'], 'reason': reason})

    def facts(self, client=None):
        return self.accepted((client or self.owner).get(self.url))['facts']

    def fact(self, identifier):
        return next(row for row in self.facts() if row['id'] == identifier)

    def history(self, fact, client=None):
        return self.accepted((client or self.owner).get(self.url + f'/{fact["id"]}/history'))['history']

    def confirmed_report(self, member=None):
        member = member or self.member
        report = self.sample.report(member, uuid4().hex)
        path = f'/api/v1/members/{member}/reports/{report}/confirm'
        self.accepted(self.owner.post(path, json=self.sample.confirmation_body(member, report)))
        return report

    def test_empty_member_has_no_implied_negative_allergy_statement(self):
        self.assertEqual(self.facts(), [])

    def test_new_actual_use_preserves_recorded_source_date_and_dose(self):
        fact = self.medication(route='口服', start_date='2026-01')
        self.assertEqual((fact['kind'], fact['record_type'], fact['confirmation'], fact['revision']),
                         ('medication', 'actual_use', 'confirmed', 1))
        self.assertEqual(fact['data']['start_date'], '2026-01')
        self.assertEqual((fact['data']['dose'], fact['data']['unit'], fact['data']['route']), ('5', 'mg', '口服'))
        self.assertEqual(fact['source']['kind'], 'self_report')
        self.assertTrue(fact['recorded_at'])
        self.assertTrue(fact['updated_at'])
        self.assertEqual(self.facts(), [fact])

    def test_correction_appends_revision_and_keeps_old_dose(self):
        previous = self.medication()
        later = self.accepted(self.edit(previous, data={**previous['data'], 'dose': '2.5'},
                                        reason='按本人转述更正录入笔误'))
        rows = self.history(later)
        self.assertEqual(later['id'], previous['id'])
        self.assertEqual([(row['revision'], row['data']['dose']) for row in rows], [(2, '2.5'), (1, '5')])
        self.assertEqual(rows[0]['reason'], '按本人转述更正录入笔误')
        self.assertEqual(later['source']['kind'], 'self_report')
        self.assertEqual(len(self.facts()), 1)

    def test_pause_resume_and_stop_keep_each_recorded_state(self):
        started = self.medication()
        paused = self.accepted(self.edit(started, data={**started['data'], 'status': 'paused'},
                                         reason='本人报告暂停'))
        resumed = self.accepted(self.edit(paused, data={**paused['data'], 'status': 'active'},
                                          reason='本人报告恢复'))
        stopped = self.accepted(self.edit(resumed, data={**resumed['data'], 'status': 'stopped',
                                                        'end_date': '2026-03-01'}, reason='本人报告停止'))
        self.assertEqual(stopped['data']['end_date'], '2026-03-01')
        self.assertEqual([row['data']['status'] for row in self.history(stopped)],
                         ['stopped', 'active', 'paused', 'active'])

    def test_competing_edit_uses_optimistic_revision_and_keeps_one_winner(self):
        original = self.medication()
        self.accepted(self.edit(original, data={**original['data'], 'dose': '6'}))
        self.assertEqual(self.edit(original, data={**original['data'], 'dose': '7'}).status_code, 409)
        self.assertEqual(self.withdraw(original).status_code, 409)
        self.assertEqual([row['data']['dose'] for row in self.history(original)], ['6', '5'])

    def test_withdrawal_keeps_prior_versions_and_withdrawn_record_cannot_be_reactivated(self):
        original = self.medication()
        latest = self.accepted(self.withdraw(original))
        self.assertEqual((latest['confirmation'], latest['revision']), ('withdrawn', 2))
        self.assertEqual([row['confirmation'] for row in self.history(latest)], ['withdrawn', 'confirmed'])
        self.assertEqual(self.edit(latest).status_code, 409)

    def test_revision_reason_is_required(self):
        original = self.medication()
        self.assertEqual(self.edit(original, reason=' ').status_code, 422)
        self.assertEqual(self.withdraw(original, reason=' ').status_code, 422)
        self.assertEqual(len(self.history(original)), 1)

    def test_plan_reminder_and_execution_do_not_create_medication_use(self):
        today = health.weekly_today()
        plan = self.accepted(self.owner.post(self.member_url + '/plans', json={
            'title': '合成用药提醒', 'kind': '用药', 'start': today.isoformat(),
            'end': (today + timedelta(days=7)).isoformat(), 'input_mode': 'completion',
        }))
        self.accepted(self.owner.put(self.member_url + f'/plans/{plan["id"]}/logs/{today}',
                                     json={'state': '完成'}))
        self.assertEqual(self.facts(), [])

    def test_prescribed_and_actual_are_distinct_even_for_same_name(self):
        plan = self.medication(record_type='prescribed', source=CLINICIAN, dose='10')
        actual = self.medication(dose='5')
        rows = {row['id']: row for row in self.facts()}
        self.assertEqual(rows[plan['id']]['record_type'], 'prescribed')
        self.assertEqual(rows[plan['id']]['source']['kind'], 'reported_clinician_plan')
        self.assertEqual(rows[actual['id']]['record_type'], 'actual_use')
        self.assertEqual(rows[actual['id']]['source']['kind'], 'self_report')
        self.assertEqual(rows[actual['id']]['conflicting_ids'], [])

    def test_family_caregiver_source_survives_confirmation(self):
        guest = self.guest()
        self.grant('read')
        self.grant('write')
        result = self.accepted(self.create('medication', 'actual_use', {
            'name': '家属所述用药', 'status': 'active',
        }, source=CARE, client=guest))
        self.assertEqual(result['confirmation'], 'confirmed')
        self.assertEqual(result['source']['kind'], 'caregiver_report')
        self.assertEqual(self.history(result)[0]['source']['note'], CARE['note'])

    def test_pending_manual_report_requires_explicit_confirmation(self):
        draft = self.medication(confirm=False)
        self.assertEqual(draft['confirmation'], 'pending')
        attested = self.accepted(self.edit(draft))
        self.assertEqual(attested['confirmation'], 'confirmed')
        self.assertEqual([row['confirmation'] for row in self.history(attested)], ['confirmed', 'pending'])

    def test_public_api_rejects_model_and_promoted_medical_provenance(self):
        for source in ({'kind': 'ai_candidate'}, {'kind': 'verified_medical_record'}, {'kind': 'self_report', 'verified': True}):
            with self.subTest(source=source):
                response = self.create('medication', 'actual_use', {'name': '合成药', 'status': 'active'},
                                       source=source)
                self.assertIn(response.status_code, (403, 422), response.text)
        self.assertEqual(self.facts(), [])

    def test_same_member_report_reference_is_traceable_and_becomes_unavailable_on_removal(self):
        report = self.confirmed_report()
        source = {'kind': 'report_reference', 'report_id': report, 'note': '由用户点选原件'}
        fact = self.medication(record_type='prescribed', source=source)
        self.assertTrue(fact['source_available'])
        self.assertEqual(fact['source']['kind'], 'report_reference')
        self.accepted(self.owner.delete(self.member_url + f'/reports/{report}'))
        reread = self.fact(fact['id'])
        self.assertFalse(reread['source_available'])
        self.assertEqual(reread['revision'], fact['revision'])
        self.assertEqual(self.history(reread)[0]['source']['report_id'], report)

    def test_report_reference_rejects_foreign_missing_and_uncertain_subject(self):
        foreign = self.confirmed_report(self.sample.member('异成员来源合成夹具'))
        uncertain = self.sample.report(self.member, uuid4().hex, subject_confirmed=False)
        for report in (foreign, 999_999, uncertain):
            with self.subTest(report=report):
                response = self.create('medication', 'prescribed', {'name': '合成药', 'status': 'active'},
                                       source={'kind': 'report_reference', 'report_id': report})
                self.assertIn(response.status_code, (404, 409, 422), response.text)
        self.assertEqual(self.facts(), [])

    def test_report_correction_marks_link_stale_without_rewriting_fact_versions(self):
        report = self.confirmed_report()
        source = {'kind': 'report_reference', 'report_id': report}
        fact = self.medication(record_type='prescribed', source=source)
        form = self.sample.confirmation_body(self.member, report)
        form['items'][0]['value'] = 3.15
        self.accepted(self.owner.put(self.member_url + f'/reports/{report}/confirm', json=form))
        latest = self.fact(fact['id'])
        self.assertFalse(latest['source_available'])
        self.assertEqual((latest['revision'], latest['data']), (fact['revision'], fact['data']))
        self.assertEqual(len(self.history(latest)), 1)

    def test_medication_records_with_conflicts_remain_visible_until_user_correction(self):
        first = self.medication(name=' Synthetic A ', dose='5')
        other = self.medication(name='synthetic a', dose='10', start_date='2026-01-03')
        self.assertEqual(self.fact(first['id'])['conflicting_ids'], [other['id']])
        self.assertEqual(self.fact(other['id'])['conflicting_ids'], [first['id']])
        corrected = self.accepted(self.edit(other, data={**other['data'], 'dose': '5'}))
        self.assertEqual(self.fact(first['id'])['conflicting_ids'], [])
        self.assertEqual([row['data']['dose'] for row in self.history(corrected)], ['5', '10'])

    def test_non_overlapping_medication_and_distinct_formulations_do_not_conflict(self):
        old = self.medication(dose='5', status='stopped', end_date='2026-02-01')
        current = self.medication(dose='10', start_date='2026-03-01')
        self.medication(name='合成药物甲缓释片', dose='7')
        self.assertEqual(self.fact(old['id'])['conflicting_ids'], [])
        self.assertEqual(self.fact(current['id'])['conflicting_ids'], [])

    def test_historical_dose_overlap_preserves_confirmed_timing_and_uncertainty(self):
        old = self.medication(dose='5', start_date='2025-01', status='stopped', end_date='2025-03-01')
        indefinite = self.medication(dose='7', start_date='2025-01', status='stopped')
        current = self.medication(dose='10', start_date='2025-02')
        self.assertEqual(self.fact(current['id'])['conflicting_ids'], [old['id']])
        self.assertEqual(self.fact(indefinite['id'])['conflicting_ids'], [])
        self.assertEqual(self.fact(old['id'])['data']['end_date'], '2025-03-01')

    def test_medication_dates_validate_precision_and_impossible_ordering(self):
        fact = self.medication(start_date='2020', status='stopped', end_date='2020-03')
        self.assertEqual((fact['data']['start_date'], fact['data']['end_date']), ('2020', '2020-03'))
        for start, end in [('2024-02-30', '2024-03-01'), ('2026-13', '2027'), ('2026-05', '2026-04')]:
            with self.subTest(start=start, end=end):
                response = self.create('medication', 'actual_use', {
                    'name': '合成药', 'status': 'stopped', 'start_date': start, 'end_date': end,
                })
                self.assertEqual(response.status_code, 422, response.text)

    def test_unknown_and_explicit_no_known_allergy_remain_different_facts(self):
        unknown = self.allergy('unknown')
        no_known = self.allergy('none_known')
        rows = {row['id']: row for row in self.facts()}
        self.assertEqual(rows[unknown['id']]['record_type'], 'unknown')
        self.assertEqual(rows[no_known['id']]['record_type'], 'none_known')
        self.assertEqual(rows[no_known['id']]['source']['kind'], 'self_report')
        self.assertEqual(rows[unknown['id']]['conflicting_ids'], [])
        self.assertEqual(rows[no_known['id']]['conflicting_ids'], [])

    def test_suspected_and_reported_confirmed_allergy_preserve_independent_attestation(self):
        suspect = self.allergy('suspected', name='合成过敏原', reaction='用户记录皮肤异常',
                               occurred_on='2025-05', severity='unknown')
        known = self.allergy('confirmed', name='另一个合成过敏原', reaction='用户描述皮疹',
                             occurred_on='2024', severity='mild', source=CARE)
        self.assertEqual((suspect['record_type'], suspect['confirmation']), ('suspected', 'confirmed'))
        self.assertEqual((known['record_type'], known['source']['kind']), ('confirmed', 'caregiver_report'))
        self.assertEqual((known['data']['occurred_on'], suspect['data']['severity']), ('2024', 'unknown'))

    def test_allergy_conflict_is_flagged_then_corrected_without_erasing_history(self):
        negative = self.allergy('none_known')
        named = self.allergy('confirmed', name='合成过敏原')
        self.assertEqual(self.fact(negative['id'])['conflicting_ids'], [named['id']])
        self.assertEqual(self.fact(named['id'])['conflicting_ids'], [negative['id']])
        updated = self.accepted(self.edit(negative, record_type='unknown', data={}, reason='更正家属代录信息'))
        self.assertEqual(self.fact(named['id'])['conflicting_ids'], [])
        self.assertEqual([row['record_type'] for row in self.history(updated)], ['unknown', 'none_known'])

    def test_cross_member_ids_and_same_names_stay_isolated(self):
        medicine = self.medication()
        other_id = self.sample.member('同名药品的另一成员')
        other_url = f'/api/v1/members/{other_id}/health-facts'
        other_fact = self.accepted(self.create('medication', 'actual_use', {
            'name': medicine['data']['name'], 'status': 'active',
        }, url=other_url))
        self.assertEqual([row['id'] for row in self.facts()], [medicine['id']])
        self.assertEqual([row['id'] for row in self.accepted(self.owner.get(other_url))['facts']], [other_fact['id']])
        wrong = other_url + f'/{medicine["id"]}'
        self.assertEqual(self.owner.get(wrong + '/history').status_code, 404)
        self.assertEqual(self.owner.post(wrong + '/revoke',
                                         json={'revision': medicine['revision'], 'reason': '错档'}).status_code, 404)
        self.assertEqual(len(self.history(medicine)), 1)

    def test_supervision_and_export_scopes_do_not_allow_structured_dossier(self):
        medicine = self.medication()
        self.grant('supervise')
        self.grant('export')
        guest = self.guest()
        self.assertEqual(guest.get(self.url).status_code, 403)
        self.assertEqual(guest.get(self.url + f'/{medicine["id"]}/history').status_code, 403)

    def test_read_authorization_and_its_revocation_apply_to_history_and_no_store(self):
        original = self.medication()
        current = self.accepted(self.edit(original, data={**original['data'], 'dose': '8'}))
        grant = self.grant('read')
        guest = self.guest()
        history_url = self.url + f'/{current["id"]}/history'
        for path in (self.url, history_url):
            response = guest.get(path)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')
        self.assertEqual([row['data']['dose'] for row in self.history(current, guest)], ['8', '5'])
        self.revoke_grant(grant)
        for path in (self.url, history_url):
            response = guest.get(path, headers={'If-None-Match': '*'})
            self.assertEqual(response.status_code, 403, response.text)
            self.assertNotIn(current['data']['name'], response.text)
            self.assertEqual(response.headers['Cache-Control'], 'private, no-store')

    def test_anonymous_reader_cannot_retrieve_health_fact_payload(self):
        medicine = self.medication(name='PRIVATE_SYNTHETIC_DOSSIER')
        with TestClient(health.app) as stranger:
            for path in (self.url, self.url + f'/{medicine["id"]}/history'):
                result = stranger.get(path)
                self.assertEqual(result.status_code, 401)
                self.assertNotIn(medicine['data']['name'], result.text)
                self.assertEqual(result.headers['Cache-Control'], 'private, no-store')

    def test_write_without_read_cannot_create_or_edit_health_facts(self):
        own = self.medication()
        self.grant('write')
        guest = self.guest()
        self.assertEqual(self.create('medication', 'actual_use', {'name': '只写权限', 'status': 'active'},
                                     client=guest).status_code, 403)
        response = guest.put(self.url + f'/{own["id"]}', json={'revision': own['revision'],
            'record_type': own['record_type'], 'data': own['data'], 'confirm': True, 'reason': '只写更新'})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(len(self.history(own)), 1)

    def test_read_only_cannot_confirm_correct_or_withdraw(self):
        own = self.medication(confirm=False)
        self.grant('read')
        guest = self.guest()
        self.assertEqual(self.create('allergy', 'none_known', {}, client=guest).status_code, 403)
        url = self.url + f'/{own["id"]}'
        edit = guest.put(url, json={'revision': own['revision'], 'record_type': own['record_type'],
                                   'data': own['data'], 'reason': '确认', 'confirm': True})
        self.assertEqual(edit.status_code, 403)
        self.assertEqual(guest.post(url + '/revoke', json={'revision': 1, 'reason': '撤销'}).status_code, 403)
        self.assertEqual(self.history(own)[0]['confirmation'], 'pending')

    def test_new_facts_are_not_implicitly_sent_to_the_report_model(self):
        current = self.confirmed_report()
        private = self.medication(name='SYNTHETIC_DOSSIER_PRIVATE')
        self.allergy('suspected', name='SYNTHETIC_DOSSIER_CANDIDATE', confirm=False)
        payload = {'content': '请解读这张报告，分析个人用药资料是否足够', 'report_ids': [current],
                   'include_report_history': True, 'include_health_context': True, 'model_destination': DESTINATION}
        with patch.object(health, 'model_configuration', return_value=('fixture', 'mock', DESTINATION)), \
             patch.object(health, 'model_reply', return_value='报告低密度脂蛋白胆固醇为 3.50 mmol/L。') as provider:
            self.accepted(self.owner.post(self.member_url + '/assistant/messages', json=payload))
            provider.assert_called()
            self.assertNotIn(private['data']['name'], repr(provider.call_args_list))
            self.assertNotIn('SYNTHETIC_DOSSIER_CANDIDATE', repr(provider.call_args_list))
            reader = self.grant('read')
            guest = self.guest()
            self.assertTrue(self.facts(guest))
            self.revoke_grant(reader)
            provider.reset_mock()
            answer = guest.post(self.member_url + '/assistant/messages', json=payload)
            self.assertEqual(answer.status_code, 403, answer.text)
            provider.assert_not_called()

    def test_model_configuration_and_transport_failure_do_not_break_local_facts(self):
        with patch.object(health, 'model_configuration', side_effect=HTTPException(503, '供应商不可用')) as config, \
             patch.object(health, 'model_reply', side_effect=HTTPException(503, '供应商不可用')) as transport:
            record = self.medication()
            edited = self.accepted(self.edit(record, data={**record['data'], 'status': 'paused'}))
            self.assertEqual(self.fact(edited['id'])['data']['status'], 'paused')
            self.assertEqual(len(self.history(edited)), 2)
            self.accepted(self.withdraw(edited))
            config.assert_not_called()
            transport.assert_not_called()


if __name__ == '__main__':
    unittest.main()
