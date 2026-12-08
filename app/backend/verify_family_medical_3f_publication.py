"""Deterministic tests for anchored review and bounded report repair."""

import json
import unittest
from unittest.mock import Mock

from backend import assistant_evidence as evidence, report_pipeline as reports


class ConvergentPublicationTests(unittest.TestCase):
    def test_classified_schedule_checks_cadence_without_reclassifying_the_action(self):
        sentence = '家庭血压在接下来一周晨晚各测两次。'
        determination = evidence.classified_decision_issue('followup_interval', sentence, {})
        self.assertIsNotNone(determination)
        self.assertIsNotNone(evidence.classified_decision_issue('followup_interval', '下周去抽血。', {}))
        self.assertIsNotNone(evidence.classified_decision_issue('followup_interval', '上午8–10点去抽血。', {}))
        self.assertIsNone(evidence.classified_decision_issue('followup_interval', '带上报告问医生是否需要检查。', {}))

    def test_count_duration_and_indicator_have_to_share_an_applicable_source(self):
        claim = '家庭血压在接下来一周早晚各测两次 [KB-001]。'
        row = {'source': 'KB-001', 'purpose': 'followup', 'scope': 'applicable', 'indicator': 'sbp'}
        ledger = {'医学依据': [{'id': 'KB-001', 'excerpt': '接下来一周早晚各测两次。'}],
                  '临床审核与对照': [row]}
        self.assertIsNone(evidence.classified_decision_issue('followup_interval', claim, ledger))
        self.assertIsNotNone(evidence.classified_decision_issue('followup_interval', claim.replace('两次', '三次'), ledger))
        self.assertIsNotNone(evidence.classified_decision_issue('followup_interval', claim.replace('家庭血压', '肝功能 ALT'), ledger))

    def test_review_locations_use_statement_indices_when_quotes_are_reformatted(self):
        statements = ['一次测量不支持长期趋势。家庭血压下周早晚各测两次。']
        response = {'issues': [], 'independent': ['0'], 'clinical_uses': [
            {'block': '0', 'claim': '1', 'quote': '家庭血压下周……', 'kind': 'followup'}]}
        model = Mock(return_value=json.dumps(response, ensure_ascii=False))
        review = reports.review_blocks(statements, {}, {}, {}, model)
        self.assertEqual([finding.quote for finding in review.issues], ['家庭血压下周早晚各测两次。'])
        self.assertEqual(len(model.call_args_list), 1)
        self.assertEqual(evidence.reviewed_fragments(statements, {0: [review.issues[0].quote]}, lambda _: None),
                         ['一次测量不支持长期趋势。'])

    def test_unknown_intent_keeps_an_anchored_review_finding(self):
        blocks = ['先核对原报告。研究编号为内部待核。']
        response = {'issues': [], 'independent': [0], 'clinical_uses': [
            {'block': 0, 'claim': 1, 'kind': 'undefined'}]}
        review = reports.review_blocks(blocks, {}, {}, {}, Mock(return_value=json.dumps(response)))
        self.assertEqual([finding.quote for finding in review.issues], ['研究编号为内部待核。'])

    def test_partial_report_restores_actual_readout_with_its_context(self):
        block = '本次可断定病情长期稳定。请在就诊时核对原件与实际采样条件。'
        observed = {'id': 'observation:1', 'code': 'glucose', 'name': '葡萄糖', 'value': 6.8, 'unit': 'mmol/L',
                    'report_id': 9, 'date': '2026-09-07', 'condition': '餐后约两小时',
                    'reference_low': 3.9, 'reference_high': 6.1}
        review = reports.Review(issues=[reports.Finding(block=0, kind='source_check', reason='没有长期观测',
                                                       quote='本次可断定病情长期稳定。')], independent=[0])
        generate = Mock()
        answer = reports.finalize_report_passages([block], block, {'报告证据': {'REPORT-009': 9}}, '', [], '',
                                                  generate, Mock(return_value=review), observations=[observed])
        self.assertIn('葡萄糖 6.8 mmol/L', answer)
        self.assertIn('餐后约两小时', answer)
        self.assertIn('3.9–6.1 mmol/L [REPORT-009]', answer)
        self.assertIn('核对原件与实际采样条件', answer)
        self.assertNotIn('病情长期稳定', answer)
        generate.assert_not_called()

    def test_cannot_read_back_quarantined_or_conflicting_observations(self):
        rows = [{'name': '葡萄糖', 'value': 6.8, 'status': 'suspicious'},
                {'name': '葡萄糖', 'value': 22., 'conflicts_with': ['observation:1']}]
        self.assertEqual(evidence.observation_readback(rows, {}), [])

    def test_time_attestation_is_required_for_unverified_interval_not_every_paragraph(self):
        blocks = ['带上报告与医生核对。', '建议两周后复查。']
        output = {'issues': [], 'independent': [0, 1]}
        ledger = {'时间证据版本': reports.report_time_support.VERSION}
        review = reports.review_blocks(blocks, ledger, {}, {}, Mock(return_value=json.dumps(output)))
        self.assertEqual([(finding.block, finding.quote) for finding in review.issues], [(1, blocks[1])])
        self.assertFalse(list(reports.report_time_support.intervals('测量日期为 2026 年 10 月 5 日。')))


if __name__ == '__main__':
    unittest.main()
