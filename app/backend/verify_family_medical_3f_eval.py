"""Deterministic checks for the 3F measurement and instrumentation readout."""

from unittest import TestCase

from backend.verify_family_medical_3f_results import evidence_claims, fact_signals, timing


class ReadoutTests(TestCase):
    def test_associates_the_number_and_unit_with_its_indicator_and_report(self):
        observation = {'data': {'code': 'plt', 'value': '147', 'condition': '静脉血', 'measured_at': '2025-12-04'}}
        text = '2025年12月4日静脉血：血小板计数为 **147 × 10⁹/L** [REPORT-002]。'
        result = fact_signals(evidence_claims(text), observation, 'REPORT-002')
        self.assertTrue(all(result.values()))
        self.assertFalse(fact_signals(evidence_claims(text), observation, 'REPORT-006')['value'])

    def test_rejects_a_reference_bound_with_the_same_number(self):
        observation = {'data': {'code': 'alt', 'value': '40', 'condition': '', 'measured_at': '2025-02-03'}}
        text = '谷丙转氨酶的参考范围是 7 – 40 IU/L。'
        self.assertFalse(fact_signals(evidence_claims(text), observation, None)['value'])

    def test_counts_a_structured_record_and_excludes_a_diagnostic_threshold(self):
        observation = {'data': {'code': 'hgb', 'value': '123', 'condition': '', 'measured_at': '2025-01-11'}}
        fields = '来源 [REPORT-004]\n- 项目名称：血红蛋白\n- 检测结果：123 g/L\n- 检测日期：2025-01-11'
        result = fact_signals(evidence_claims(fields), observation, 'REPORT-004')
        self.assertTrue(result['value'] and result['dated_value'] and result['cited_value'])
        pressure = {'data': {'code': 'sbp', 'value': '141', 'condition': '家测', 'measured_at': '2025-02-03'}}
        self.assertFalse(fact_signals(evidence_claims('高血压诊断界值为 141/88 mmHg。'), pressure, None)['value'])
        self.assertTrue(fact_signals(evidence_claims('本次血压读数为 141/88 mmHg。'), pressure, None)['value'])

    def test_historical_missing_timing_never_becomes_zero_latency(self):
        result = timing([{'model_calls': [{'status': 200}]}])
        self.assertEqual(result['provider_requests_by_phase'], {'unrecorded': 1})
        self.assertIsNone(result['http_total_per_model_case']['p50_ms'])
        current = timing([{'elapsed_ms': 1_800, 'model_calls': [
            {'phase': 'report_generate', 'provider_ms': 1_000}, {'phase': 'primary_review', 'provider_ms': 600}]}])
        self.assertEqual(current['http_total_per_model_case']['p50_ms'], 1_600)
        self.assertEqual(current['non_http_remainder_per_model_case']['p50_ms'], 200)
