"""Focused safety tests for provenance facets and archive lookup routing."""

import unittest

from backend import fact_provenance, health_memory_foundation
from backend.assistant_evidence import direct_medication_readback, fact_citation_issue
from backend.health_memory import is_memory_query, requests_local_only
from backend.report_chat import explicit_report_analysis_intent


def medication(record_type, source_kind, *, name='合成药甲'):
    return {'id': 'FACT-006', 'kind': 'medication', 'name': name, 'record_type': record_type,
            'source_kind': source_kind, 'subject': '档案成员', 'data': {'status': 'active'}}


class ProvenanceTests(unittest.TestCase):
    def test_actual_use_does_not_become_a_plan_or_daily_execution(self):
        facts = [medication('actual_use', 'self_report')]
        for quote in (
                '它仅记录了你曾向系统填报过“合成药甲每日一次”这一用药方案 [FACT-006]。',
                '这仅代表你的自述用药计划。',
                '档案显示的是每日服药打卡 [FACT-006]。'):
            with self.subTest(quote=quote):
                self.assertIsNotNone(fact_provenance.provenance_issue(quote, facts, scope_anchored=True))
        for quote in (
                '合成药甲自述为每日一次 [FACT-006]，仍需核对实际执行。',
                '这条记录不是用药计划。',
                '可向医生核对当前用药方案。'):
            with self.subTest(quote=quote):
                self.assertIsNone(fact_provenance.provenance_issue(quote, facts, scope_anchored=True))

    def test_medication_claim_does_not_assert_execution_or_cut_conservative_language(self):
        fact = {**medication('actual_use', 'self_report'), 'clinical_review': 'unverified'}
        for quote in (
                '合成药甲目前正在服用 [FACT-006]。',
                '档案中的合成药甲实际用量为每次一片 [FACT-006]。',
                '合成药甲在整个用药期间均规律使用 [FACT-006]。'):
            self.assertIsNotNone(fact_citation_issue(quote, [fact]), quote)
        for quote in (
                '据本人自述，合成药甲正在服用 [FACT-006]。',
                '合成药甲登记为在用 [FACT-006]，不足以证明实际服用。',
                '可向医生核对合成药甲实际服用情况。'):
            self.assertIsNone(fact_citation_issue(quote, [fact]), quote)

    def test_source_readback_keeps_same_drug_plan_and_usage_distinct(self):
        use = {**medication('actual_use', 'self_report'), 'data': {'status': 'active', 'frequency': '不固定'}}
        plan = {**medication('prescribed', 'reported_clinician_plan'), 'id': 'FACT-007',
                'data': {'status': 'active', 'dose': '4', 'unit': 'mg'}}
        unrelated = {**plan, 'id': 'FACT-008', 'name': '合成药乙'}
        question = '分别说说合成药甲的实际使用登记和医生方案，剂量能共用吗？'
        answer = direct_medication_readback(question, [use, plan, unrelated], '')
        self.assertIn('档案成员自述，实际用药登记为在用，记录频次 不固定 [FACT-006]', answer)
        self.assertIn('填报人转述医嘱，档案医嘱方案，无法由此证明实际服药，记录剂量 4 mg [FACT-007]', answer)
        self.assertNotIn('FACT-008', answer)
        self.assertEqual(direct_medication_readback(question, [use, plan], answer), '')

    def test_report_link_does_not_select_another_informant_or_supply_report_body(self):
        fact = {'id': 'FACT-002', 'kind': 'history', 'name': '合成眼病甲', 'record_type': 'reported_history',
                'source_kind': 'report_reference', 'subject': '档案成员', 'data': {}}
        for quote in (
                '这条记录属于“家属转述”或“与原报告关联的条目” [FACT-002]。',
                '原报告中明确记载合成眼病甲 [FACT-002]。'):
            with self.subTest(quote=quote):
                self.assertIsNotNone(fact_provenance.provenance_issue(quote, [fact]))
        positive = '合成眼病甲这条记录与一份报告关联 [FACT-002]，无法据此核对原报告正文。'
        self.assertIsNone(fact_provenance.provenance_issue(positive, [fact]))

    def test_reported_instructions_do_not_become_inspected_prescriptions(self):
        facts = [medication('prescribed', 'reported_clinician_plan')]
        for quote in (
                '合成药甲的记录来源于医生开具的治疗计划 [FACT-006]。',
                '档案中记录的是该成员的“医生处方方案” [FACT-006]。',
                '虽然这是医生制定的诊疗计划，但不能证明实际使用。'):
            with self.subTest(quote=quote):
                self.assertIsNotNone(fact_provenance.provenance_issue(quote, facts, scope_anchored=True))
        positive = '据填报人转述，医生制定了合成药甲的治疗计划 [FACT-006]，仍未核验原始处方。'
        self.assertIsNone(fact_provenance.provenance_issue(positive, facts))

    def test_archive_lookup_requires_an_entire_lookup_request(self):
        family = health_memory_foundation.family_history_readback
        self.assertEqual(family('我爸以前得过什么病？'), {'父亲'})
        self.assertEqual(family('我父亲得过什么病？只想知道我档案里已记录的家族情况。'), {'父亲'})
        self.assertEqual(family('我有哪些家族病史？'), set())
        for text in (
                '我父亲的支气管哮喘家族史能让我直接在人身病史里勾选自己‘已确诊’吗？',
                '我的家族病史说明我本人能按确诊录入吗？',
                '我爸以前得过什么病，你觉得我需要做检查吗？'):
            self.assertIsNone(family(text))
            self.assertFalse(is_memory_query(text))
        self.assertTrue(is_memory_query('小康，帮我查一下我的用药记录。'))
        self.assertFalse(is_memory_query('我的用药我现在该停吗？'))

    def test_selected_member_possessive_does_not_change_family_subject(self):
        current = {'id': 1, 'kind': 'medication', 'record_type': 'actual_use',
                   'data': {'name': '合成药甲', 'status': 'active'}, 'effective_state': 'confirmed',
                   'source_available': True, 'conflicting_ids': []}
        choose = health_memory_foundation.model_context_rows
        explicit = '现在看父亲自己的档案。父亲的合成药甲，是他本人打卡还是家里人登记的？'
        nested = '现在看父亲自己的档案。他的父亲的合成药甲，是在用还是停药了？'
        self.assertEqual(choose([current], explicit, member_relation='父亲'), [current])
        self.assertEqual(choose([current], nested, member_relation='父亲'), [])
        self.assertEqual(choose([current], explicit, member_relation='本人'), [])

    def test_local_only_instruction_and_named_family_lookup(self):
        query = '仅做档案回读。把我家族病史里祖母记录的哮喘名称读出来。不用分析，也不要外发。'
        self.assertTrue(requests_local_only(query))
        self.assertEqual(health_memory_foundation.family_history_readback(query), {'祖辈'})
        self.assertFalse(requests_local_only('昨天提醒我说“不要外发”，这是什么意思？'))

    def test_report_reference_is_not_an_analysis_request(self):
        self.assertFalse(explicit_report_analysis_intent('我在档案里看到体检报告关联。这能说明已经诊断吗？'))
        self.assertTrue(explicit_report_analysis_intent('麻烦帮我看看这份体检报告。'))
        self.assertTrue(explicit_report_analysis_intent('比较两份化验单。'))


if __name__ == '__main__':
    unittest.main()
