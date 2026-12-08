"""Verify clinical publication binding without using the provider."""

import json
import unittest
from unittest.mock import patch

from backend import verify_medical_analysis as isolated_database
from backend import assistant_evidence as checks, main as health, report_pipeline as reports
from backend.clinical_applicability import VERSION


class ClinicalPublicationTests(unittest.TestCase):
    def test_unknown_protocol_does_not_support_a_hypothetical_personal_classification(self):
        evidence = {'适用性版本': VERSION, '指标': [{'id': 'observation:4', 'code': 'glucose',
                    'name': '葡萄糖', 'value': 6.8, 'unit': 'mmol/L', '检测方案': 'unknown'}]}
        self.assertIsNotNone(checks.citation_issue('6.8 mmol/L 既可能是进餐后的正常波动，也可能是空腹升高。', evidence))
        self.assertIsNone(checks.citation_issue('葡萄糖读数为 6.8 mmol/L，采血条件未知，不能据此判断异常。', evidence))
        self.assertIsNotNone(checks.citation_issue('餐后状态并不能由报告核实；若达到 9.9 mmol/L，才达到糖尿病的诊断界值。', evidence))

    def test_reviewed_number_requires_its_own_purpose_and_scope(self):
        number = '根据 [KB-007]，诊断界值为 2.1 mmol/L。'
        literature = [{'id': 'KB-007', 'title': '临床诊断界值', 'excerpt': '诊断界值为 2.1 mmol/L。'}]
        binding = {'source': 'KB-007', 'purpose': 'clinical_threshold', 'scope': 'applicable',
                   'indicator': 'ldl', 'boundary_spec': {'operator': '>=', 'boundary': 2.1, 'unit': 'mmol/L'}}
        args = {'医学依据': literature, '临床审核与对照': [binding]}
        self.assertIsNone(checks.citation_issue(number, args))
        for change in ({'scope': 'conditional'}, {'purpose': 'population_reference'}, {'source': 'KB-008'}):
            self.assertIsNotNone(checks.citation_issue(number, {**args, '临床审核与对照': [{**binding, **change}]}))
        self.assertIsNotNone(checks.classified_decision_issue('risk_tier', '你已属于低危 [KB-007]。', args))
        self.assertIsNone(checks.classified_decision_issue('threshold', '达到 2.1 mmol/L 是诊断界值 [KB-007]。', args))
        for bad in ('低于 2.1 mmol/L 是诊断界值 [KB-007]。',
                    '达到 2.1 mmol/L 或 11.2 mmol/L 都能作为诊断标准 [KB-007]。'):
            self.assertIsNotNone(checks.classified_decision_issue('threshold', bad, args))

    def test_exact_repeat_interval_needs_matching_applicable_review(self):
        evidence = {'医学依据': [{'id': 'KB-007', 'excerpt': '对对应人群建议每三个月复查。'}],
                    '临床审核与对照': [{'source': 'KB-007', 'purpose': 'followup', 'scope': 'applicable'}]}
        self.assertIsNone(checks.citation_issue('建议每三个月复查 [KB-007]。', evidence))
        self.assertIsNotNone(checks.citation_issue('建议每年复查 [KB-007]。', evidence))
        self.assertIsNone(checks.citation_issue('建议带上近期检查请医生确认是否复查。', evidence))
        evidence['临床审核与对照'][0]['indicator'] = 'alt'
        blood_pressure = '关于血压，建议每三个月复查 [KB-007]。'
        self.assertIsNotNone(checks.citation_issue(blood_pressure, evidence))
        self.assertIsNotNone(checks.classified_decision_issue('followup_interval', blood_pressure, evidence))
        self.assertIsNone(checks.classified_decision_issue('followup_interval', '带上记录请医生确认是否复查。', evidence))

    def test_sentences_depending_on_a_rejected_claim_cannot_be_retained(self):
        text = '存在近期实测记录。原稿结论。由此可以停止定期检查。另有一次旧测量。'
        self.assertEqual(checks.retain_checked_fragments(text, lambda _: None, rejected_quotes=['原稿结论']),
                         '存在近期实测记录。另有一次旧测量。')

    def test_uncited_decision_is_reviewed_once_and_the_independent_observation_remains(self):
        raw = '本次实测葡萄糖为 6.8 mmol/L。根据现有资料，这可以直接定为糖尿病。'
        response = {'issues': [], 'independent': [0], 'clinical_uses': [
            {'block': 0, 'kind': 'diagnosis', 'quote': '这可以直接定为糖尿病'}]}
        evidence = {'指标': [{'id': 'observation:4', 'name': '葡萄糖', 'code': 'glucose',
                              'value': 6.8, 'unit': 'mmol/L', 'date': '2024-03-01', 'condition': '未知'}]}
        with patch.object(health, 'model_reply', side_effect=[raw, json.dumps(response, ensure_ascii=False)]) as model:
            answer = health.grounded_chat_reply('怎样理解我的葡萄糖结果？', [], evidence)
        self.assertIn('本次实测葡萄糖为 6.8 mmol/L。', answer)
        self.assertNotIn('直接定为糖尿病', answer)
        self.assertEqual(model.call_count, 2)

    def test_review_cannot_turn_a_nonexistent_span_into_a_rejection(self):
        response = {'issues': [], 'independent': [0], 'clinical_uses': [
            {'block': 0, 'kind': 'diagnosis', 'quote': '不在原稿中的结论'}]}
        with patch.object(health, 'model_reply', return_value=json.dumps(response, ensure_ascii=False)) as model:
            result = reports.review_blocks(['现有资料无法确诊。'], {}, {}, {}, model)
        self.assertFalse(result.issues)

    def test_latex_comparison_uses_the_same_evidence_rules_as_plain_text(self):
        draft = r'空腹血糖 $\ge 9.9 \text{ mmol/L}$ 是诊断界值。复核公式 $x^2$。'
        normalized = checks.validated_model_text(draft)
        self.assertIn('空腹血糖 ≥ 9.9 mmol/L 是诊断界值。', normalized)
        self.assertIn('$x^2$', normalized)
        evidence = {'适用性版本': VERSION, '指标': [{'id': 'observation:1', 'code': 'fbg',
                    'name': '空腹血糖', 'value': 5.4, 'unit': 'mmol/L', '检测方案': 'fasting_glucose'}]}
        self.assertIsNotNone(checks.citation_issue(normalized, evidence))

    def test_failed_repair_does_not_republish_a_claim_rejected_in_the_second_review(self):
        shared = '有一条可核对的原始观测。另一个界值被误用于本次。'
        blocks = [shared, '无法证实的诊断。', '其他已核对的背景。']
        initial = reports.Review(issues=[reports.Finding(block=1, kind='medical_safety', reason='证据不足')],
                                 independent=[0, 2])
        repaired = reports.Review(issues=[reports.Finding(block=0, kind='source_check', reason='界值用途不符',
                                                         quote='另一个界值被误用于本次。')], independent=[2])
        reviews = iter((initial, repaired))
        with patch.object(reports, 'event'), patch.object(reports, 'missing_readings', return_value=[]):
            answer = reports.finalize_report_passages(blocks, '\n\n'.join(blocks), {}, '', [], '',
                                                       lambda *a, **kw: '替换说明。',
                                                       lambda _: next(reviews))
        self.assertIn('有一条可核对的原始观测', answer)
        self.assertNotIn('另一个界值被误用于本次', answer)


if __name__ == '__main__':
    unittest.main()
