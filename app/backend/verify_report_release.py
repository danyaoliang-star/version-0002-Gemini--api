"""Report time-evidence release regressions, with original and independent cases."""

import json
import unittest
from unittest.mock import Mock

from backend import report_pipeline as pipeline, report_time_support as temporal
from backend.assistant_evidence import sampled_state_issue


def compile_review(blocks, review, *, literature=(), audited=()):
    return pipeline.review_blocks(blocks, {'时间证据版本': temporal.VERSION, '医学依据': list(literature),
        '临床审核与对照': list(audited)}, {}, {}, Mock(return_value=json.dumps(review, ensure_ascii=False)))


class TimeSupportTests(unittest.TestCase):
    def test_inventories_real_intervals_without_counting_report_dates(self):
        text = '2026年11月23日和2026-11-30的记录相隔7天。建议四至八周再查或3个月后核对。'
        self.assertEqual([value for _, _, value in temporal.intervals(text)],
                         [(7, 7, 'day'), (4, 8, 'week'), (3, 3, 'month')])

    def test_original_case_preserves_observations_and_flags_two_distinct_conclusions(self):
        blocks = ['两次甘油三酯都是 1.98 mmol/L。', '甘油三酯处于稳定偏高状态。',
                  '一般需要 4 至 8 周达到稳定。', '建议 4～8 周内复查空腹血脂。']
        review = compile_review(blocks, {'issues': [], 'independent': [0, 1, 2, 3],
            'observation_scope': [{'kind': 'observed_only'},
                {'kind': 'unsupported', 'quote': '甘油三酯处于稳定偏高状态。'}, {'kind': 'none'}, {'kind': 'none'}],
            'time_checks': [{'kind': 'unsupported'}, {'kind': 'personal_followup'}]})
        self.assertEqual({row.block for row in review.issues}, {1, 2, 3})
        self.assertEqual(pipeline.independently_safe_passages(blocks, review), {0: blocks[0]})

    def test_holdout_conditional_direction_and_bounded_equality_are_not_removed(self):
        blocks = ['两次 ALT 值接近。方法和采集条件尚未核实，这两次不足以推断长期趋势。',
                  '可带报告核对是否为同一实验室和方法，并与医生讨论复查需要解决的问题。']
        review = compile_review(blocks, {'issues': [], 'independent': [0, 1],
            'observation_scope': [{'kind': 'observed_only'}, {'kind': 'none'}], 'time_checks': []})
        self.assertFalse(review.issues)
        self.assertEqual(list(pipeline.independently_safe_passages(blocks, review)), [0, 1])

    def test_clinical_duration_requires_support_for_this_sentence_and_purpose(self):
        source = {'id': 'KB-001', 'excerpt': 'In the monitored population, repeat monitoring at 4–6 weeks.'}
        finding = {'source': 'KB-001', 'purpose': 'followup', 'scope': 'applicable'}
        allowed = '既有方案适用时，可在 4～6 周复查。[KB-001]'
        for body, scope, accepted in [
            (allowed, finding, True),
            (allowed, {**finding, 'purpose': 'interpretation'}, False),
            (allowed, {**finding, 'scope': 'outside_scope'}, False),
            (allowed, {**finding, 'scope': 'conditional'}, False),
            ('建议 4～8 周复查。[KB-001]', finding, False),
            ('该文献讨论长期管理。[KB-001] 可在 4～6 周复查。', finding, False),
        ]:
            with self.subTest(body=body, scope=scope):
                result = compile_review([body], {'issues': [], 'independent': [0],
                    'observation_scope': [{'kind': 'none'}],
                    'time_checks': [{'kind': 'personal_followup', 'source': 'KB-001'}]},
                    literature=[source], audited=[scope])
                self.assertEqual(not result.issues, accepted)
        result = compile_review([allowed], {'issues': [], 'independent': [0],
            'observation_scope': [{'kind': 'none'}],
            'time_checks': [{'kind': 'conditional_followup', 'source': 'KB-001'}]},
            literature=[source], audited=[{**finding, 'scope': 'conditional'}])
        self.assertFalse(result.issues)

    def test_empty_catchall_review_cannot_publish_unreviewed_temporal_claims(self):
        blocks = ['安排两周后复查。']
        result = compile_review(blocks, {'issues': [], 'independent': [0]})
        self.assertTrue(result.issues)
        self.assertFalse(pipeline.independently_safe_passages(blocks, result))

    def test_review_may_echo_block_numbers_but_must_keep_their_binding(self):
        blocks = ['两次读数记录在不同日期。', '采集条件缺失，暂不能判断变化。']
        for block, accepted in [(1, True), (0, False)]:
            with self.subTest(block=block):
                output = {'issues': [], 'independent': [0, 1], 'observation_scope': [
                    {'kind': 'observed_only', 'block': 0}, {'kind': 'observed_only', 'block': block}],
                    'time_checks': []}
                if accepted:
                    self.assertFalse(compile_review(blocks, output).issues)
                else:
                    self.assertEqual({issue.block for issue in compile_review(blocks, output).issues}, {0, 1})

    def test_incomplete_time_review_spares_independent_observations(self):
        blocks = ['两次化验都注明为空腹。', '建议两周后复查。', '与医生确认复查要核对的问题。']
        result = compile_review(blocks, {'issues': [], 'independent': [0, 1, 2],
            'observation_scope': [{'paragraph': 0, 'kind': 'observed_only'}, {'block': 2, 'kind': 'none'}],
            'time_checks': [{'slot': 8, 'block': 1, 'kind': 'personal_followup'}]})
        self.assertEqual(list(pipeline.independently_safe_passages(blocks, result)), [0, 2])

    def test_unrequested_date_entry_does_not_discard_valid_review(self):
        blocks = ['结果记录于 2026-11-30。', '将两份报告带给医生核对。']
        result = compile_review(blocks, {'issues': [], 'independent': [0, 1],
            'observation_scope': [{'block': 0, 'kind': 'observed_only'}, {'block': 1, 'kind': 'none'}],
            'time_checks': [{'slot': '2026-11-30', 'block': 0, 'kind': 'observation'}]})
        self.assertFalse(result.issues)

    def test_discrete_samples_only_describe_the_observed_points(self):
        for code, unsupported, bounded in [
            ('tg', '甘油三酯两次读数均为 1.98 mmol/L，保持稳定。',
             '甘油三酯两次读数相同，均为 1.98 mmol/L。不能判断甘油三酯是否保持稳定。'),
            ('alt', '两次采样在 21 天的观测窗口内持续处于参考范围上方。',
             '谷丙转氨酶两次均高于参考范围。谷丙转氨酶持续异常时可与医生核对原因。'),
            ('fbg', '本次开始到上次之间的空腹血糖持续偏高。',
             '两次空腹血糖均偏高，区间内其他日期的结果未知。'),
            ('ldl', '低密度脂蛋白的读数在该观察窗口内处于超标状态。',
             '在该观察窗口内有两次低密度脂蛋白测量，两次都超过参考范围。'),
        ]:
            with self.subTest(code=code):
                windows = [{'code': code, '不同采样日期数': 2}]
                self.assertIsNotNone(sampled_state_issue(unsupported, windows))
                self.assertIsNone(sampled_state_issue(bounded, windows))

    def test_numeric_intervals_can_describe_data_instead_of_a_deadline(self):
        blocks = ['这两次检查相隔7天，均超出各自报告的参考上限。']
        review = compile_review(blocks, {'issues': [], 'independent': [0],
            'observation_scope': [{'kind': 'observed_only'}], 'time_checks': [{'kind': 'observation'}]})
        self.assertFalse(review.issues)


if __name__ == '__main__':
    unittest.main()
