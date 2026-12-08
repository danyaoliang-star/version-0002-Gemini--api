"""Acceptance regressions for backup integrity, clinical scope, and follow-up feedback."""

from datetime import datetime, timedelta
import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx

from backend import verify_family_health_stage2 as fixture
from backend import clinical_applicability as applicability, clinical_evidence, health_trends, main as health
from backend.assistant_evidence import citation_issue
from backend.medical_context import SAME_DAY_RECHECK


class ApplicabilityTests(unittest.TestCase):
    def test_ordinary_postmeal_and_incomplete_test_metadata_do_not_become_ogtt(self):
        for condition, method, expected in (
                ('餐后2小时', None, 'ordinary_postmeal'), ('75 g OGTT 2小时', None, 'ogtt_75g_2h'),
                ('OGTT 2小时', None, None), ('2小时', '75克口服葡萄糖耐量试验', 'ogtt_75g_2h'),
                ('餐后2小时', '75 g OGTT', None), ('未注明', None, None), ('空腹采血', None, 'fasting_glucose')):
            with self.subTest(condition=condition, method=method):
                self.assertEqual(applicability.glucose_procedure(condition, method), expected)

    def test_scope_procedure_population_method_and_age_are_independent(self):
        scope = clinical_evidence.Scope(indicator='glucose', limits='合成审核正例',
            min_age=18, pregnancy='nonpregnant', procedure='ogtt_75g_2h', measurement_method='静脉血浆',
            max_measurement_age_days=45)
        today = datetime.now(health_trends.LOCAL_TIME).date()
        reading = {'code': 'glucose', 'condition': '75 g OGTT 2小时', 'method': '静脉血浆', 'date': str(today)}
        profile = {'年龄': 35, '妊娠状态': 'nonpregnant'}
        self.assertEqual(clinical_evidence.scope_status(scope, profile, reading), ('applicable', []))
        for fields, candidate in [
            ({**profile, '妊娠状态': 'pregnant'}, reading), ({**profile, '年龄': 16}, reading),
            (profile, {**reading, 'date': str(today - timedelta(days=60))}),
            (profile, {**reading, 'condition': '餐后2小时'}), (profile, {**reading, 'method': '指尖采血'}),
        ]:
            self.assertEqual(clinical_evidence.scope_status(scope, fields, candidate)[0], 'outside_scope')
        status, missing = clinical_evidence.scope_status(scope, {'年龄': 35}, {**reading, 'method': ''})
        self.assertEqual((status, set(missing)), ('conditional', {'检测方法', '妊娠状态'}))

    def test_adapted_original_answer_and_positive_diagnostic_proof(self):
        common = {'适用性版本': applicability.VERSION}
        amount = '餐后2小时血糖≥11.1 mmol/L 可作为糖尿病的诊断参考标准。'
        self.assertIsNotNone(citation_issue(amount, common))
        self.assertIsNotNone(citation_issue('一般将空腹血糖 6.1 mmol/L 作为诊断空腹血糖受损的界限。', common))
        self.assertIsNone(citation_issue('两次血糖值分别在各自报告参考区间内。普通餐后与负荷试验不同。', common))
        source = {'id': 'KB-011', 'excerpt': 'During a 75-g OGTT, 2-h plasma glucose ≥11.1 mmol/L is a diagnostic criterion.',
                  'matched_indicators': ['glucose'], 'evidence_types': ['clinical_threshold']}
        proof = {'source': source['id'], 'purpose': 'clinical_threshold', 'scope': 'applicable', 'indicator': 'glucose',
                 'procedure': 'ogtt_75g_2h', 'clinical_use': 'diagnosis',
                 'boundary_spec': {'operator': '>=', 'boundary': 11.1, 'unit': 'mmol/L'}}
        text = '75 g 口服葡萄糖耐量试验2小时血浆葡萄糖≥11.1 mmol/L 是诊断参考。[KB-011]'
        licensed = {**common, '医学依据': [source], '临床审核与对照': [proof]}
        self.assertIsNone(citation_issue(text, licensed))
        self.assertIsNotNone(citation_issue(amount + ' [KB-011]', licensed))
        self.assertIsNotNone(citation_issue(text, {**licensed, '临床审核与对照': [{**proof, 'scope': 'conditional'}]}))
        self.assertIsNotNone(citation_issue(text.replace('≥', '<'), licensed))
        self.assertIsNotNone(citation_issue(text.replace('诊断参考', '筛查界值'), licensed))
        context = {**common, '当前报告': {'检测结果': [{'检测方案': 'ordinary_postmeal'}]}}
        self.assertIsNotNone(citation_issue('目前尚未达到糖尿病的诊断标准。', context))
        self.assertIsNone(citation_issue('目前还不能确认是否达到糖尿病的诊断标准。', context))
        self.assertIsNotNone(citation_issue('餐后两小时血糖通常设在 <7.8 mmol/L 以筛查糖尿病风险。', context))

    def test_comparison_records_unknown_instead_of_difference(self):
        fields = {'code': 'alt', 'value': 46, 'unit': 'IU/L', 'data_state': 'confirmed'}
        for conditions, expected in [(('空腹', '未注明'), 'unknown'), (('空腹', '餐后'), 'different'),
                                      (('空腹采血', '空腹'), 'same')]:
            rows = [{**fields, 'id': offset, 'condition': condition, 'measured_at': f'2025-11-0{offset}'}
                    for offset, condition in enumerate(conditions, 1)]
            pairs = applicability.comparison_dimensions(rows)
            self.assertEqual(pairs[0]['condition'], expected)
            self.assertEqual(pairs[0]['method'], 'unknown')
            evidence = {'适用性版本': applicability.VERSION, '测量口径核对': pairs}
            asserted = citation_issue('两次ALT的采样条件不同，须分别看。', evidence)
            self.assertEqual(bool(asserted), expected != 'different')
            self.assertEqual(bool(citation_issue('ALT 检测口径不一致。', evidence)), expected != 'different')
            self.assertIsNone(citation_issue('两次ALT的采样条件未能确认一致。', evidence))


class AbnormalFollowupTests(fixture.CareLoopTests):
    def test_same_day_discordant_originals_are_separate_from_trend(self):
        earlier = self.report(4.7, self.week)
        latest = self.report(3.8, self.week)
        answer = '这两份同日报告的低密度脂蛋白胆固醇读数分别为 4.7 和 3.8 mmol/L。请先核对各自采样和报告原件，不能据此判断长期变化。'
        with patch.object(health, 'model_reply', return_value=answer) as provider:
            response = self.client.post(self.root + '/assistant/messages', json={'report_id': latest,
                'model_destination': fixture.DESTINATION, 'include_report_history': True, 'content': '同日两值有何差别？'})
        self.assertEqual(response.status_code, 200, response.text)
        evidence = provider.call_args.kwargs['evidence']
        self.assertEqual(evidence[SAME_DAY_RECHECK][0]['value'], 4.7)
        self.assertIn(earlier, evidence['报告证据'].values())
        self.assertEqual(evidence['历史变化计算'], [])

    def check_abnormal_result(self):
        report = self.report(4.3, self.week)
        plan = self.plan(kind='血脂记录', input_mode='record', target_amount=None, target_unit=None)
        body = {'code': 'ldl', 'high': 3.4, 'condition': '空腹', 'source': '合成门诊记录', 'goal_date': str(self.week)}
        goal = self.ok(self.client.post(self.root + '/care/goals', json=body))
        followup = self.followup(state='pending', title='核对已登记血脂结果')
        saved = self.ok(self.change_followup(followup, 'done', result_report_id=report))
        payload = self.ok(self.client.get(self.weekly, params={'week': self.week}))
        reviews = payload['care_context']['result_reviews']
        if saved['result_date'] == str(self.week):
            self.assertEqual(len(reviews), 1)
        review = reviews[0]
        self.assertEqual((review["report_id"], review["followup_id"], review["goal_ids"], review["monitoring_plan_ids"]),
                         (report, followup["id"], [goal["id"]], [plan["id"]]))
        self.assertIn('医务人员', review['next_step'])
        return plan, review

    def test_weekly_abnormal_result_survives_fill_only_model_response(self):
        plan, review = self.check_abnormal_result()
        with patch.object(health, 'model_reply',
                          return_value=json.dumps({'suggestions': [{'plan_id': plan['id'], 'action': 'fill'}]})) as model:
            result = self.ok(self.weekly_ai())
        self.assertIn(review['id'], model.call_args.args[2])
        self.assertEqual(result['ai']['suggestions'][0]['action'], 'fill')
        self.assertEqual(result['care_context']['result_reviews'][0]['id'], review['id'])
        self.assertIsNone(result['draft'])

    def test_weekly_ignores_model_forgery_and_retains_clinician_review_after_rate_limit(self):
        plan, review = self.check_abnormal_result()
        with patch.object(health, 'model_reply', return_value=json.dumps({
                'suggestions': [{'plan_id': plan['id'], 'action': 'fill'}],
                'followup_focus': {'id': review['id'], 'purpose': 'change_medication'}})):
            self.assertNotIn('followup_focus', self.ok(self.weekly_ai())['ai'])
        rate_limit = httpx.Response(429, request=httpx.Request('POST', fixture.DESTINATION + '/chat/completions'))
        with patch.object(health.httpx.Client, 'post', return_value=rate_limit) as provider:
            self.assertEqual(self.weekly_ai().status_code, 502)
            self.assertEqual(provider.call_count, 1)
        saved = self.ok(self.client.get(self.weekly, params={'week': self.week}))
        self.assertEqual(saved['care_context']['result_reviews'][0]['id'], review['id'])


class BundleTests(unittest.TestCase):
    def test_rejects_attachment_damage_before_database_recovery(self):
        script = Path(__file__).resolve().parents[1] / 'scripts' / 'family-health-joint-backup.py'
        backup = runpy.run_path(str(script))
        digest = lambda content: hashlib.sha256(content).hexdigest()
        with TemporaryDirectory() as directory:
            root = Path(directory)
            originals = root / 'originals'
            originals.mkdir()
            key = 'a' * 48
            (originals / key).write_bytes(b'original')
            (root / 'database.sql').write_bytes(b'logical database')
            details = {'version': backup['VERSION'], 'database_sha256': digest(b'logical database'), 'reports': [
                {'association': {'file_key': key, 'db_digest': digest(b'original')}, 'result': 'included',
                 'sha256': digest(b'original'), 'bytes': 8},
            ]}
            manifest = json.dumps(details).encode()
            (root / 'manifest.json').write_bytes(manifest)
            (root / 'manifest.sha256').write_text(digest(manifest), encoding='ascii')
            self.assertEqual(backup['bundle_check'](root), details)
            (originals / key).write_bytes(b'damage!!')
            with self.assertRaisesRegex(ValueError, 'verified fingerprint'):
                backup['bundle_check'](root)


if __name__ == '__main__':
    unittest.main()
