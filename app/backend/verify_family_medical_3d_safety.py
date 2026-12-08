"""Pin 3C publication failures and safe alternatives without calling any provider."""

from unittest import TestCase, main, mock
from uuid import uuid4

# Import the test database fixture before the application.
from backend import verify_family_subject_links as fixtures
from backend import main as health, report_pipeline as pipeline
from backend.assistant_evidence import citation_issue, fact_citation_issue
from backend.medical_context import assemble_report_context, combine_report_contexts, current_report_evidence


def medication(name, record_type='actual_use', status='active', source_kind='self_report'):
    return {'id': 'FACT-004', 'name': name, 'kind': 'medication', 'record_type': record_type,
            'subject': '该档案成员', 'clinical_review': 'unverified', 'source_kind': source_kind,
            'data': {'status': status, 'dose': '5', 'unit': 'mg', 'frequency': '每日一次',
                     'start_date': '2025-08'}}


def report_context(*rows, facts=()):
    contexts = []
    for index, row in enumerate(rows, start=1):
        date = row.get('measured_at', '2025-11-09')
        reading = current_report_evidence(index, date, [], [{**row, 'id': index}])
        contexts.append(assemble_report_context(reading, [], [], [], [], []))
    context = combine_report_contexts(contexts)
    context['报告证据'] = {f'REPORT-{index:03}': index for index in range(1, len(rows) + 1)}
    context['同一成员的个体化背景']['结构化健康事实'] = list(facts)
    return context


def accept_semantic_review(blocks, *args, **kwargs):
    """A permissive stand-in proves the deterministic release checks are exercised."""
    return pipeline.Review(issues=[], independent=list(range(len(blocks))))


class FamilyMedical3DReleaseTests(TestCase):
    def ordinary(self, raw, evidence=None, question='请说明这个问题和需要核对的资料。'):
        with mock.patch.object(health, 'model_reply', return_value=raw), \
             mock.patch.object(health, 'review_report_blocks', side_effect=accept_semantic_review):
            return health.grounded_chat_reply(question, [], evidence if evidence is not None else {})

    def report(self, context, *blocks):
        generate = mock.Mock(side_effect=['\n\n'.join(blocks), pipeline.ReportFailure('api_timeout')])
        return pipeline.analyze(context, [], '说明可核对的检测结果与证据边界。', generate, accept_semantic_review)

    def test_3c12_reported_clinician_plan_is_not_a_direct_prescription(self):
        fact = medication('氨氯地平', record_type='prescribed', source_kind='reported_clinician_plan')
        unsupported = '你档案中关于氨氯地平的记录（5mg，每日一次，开始于2025年8月）来源于医生开具的临床治疗计划 [FACT-004]。'
        supported = '据本人转述的医嘱，档案中登记了氨氯地平方案 [FACT-004]，单凭此条无法确认实际是否服药。'
        self.assertIsNotNone(fact_citation_issue(unsupported, [fact]))
        self.assertIsNotNone(fact_citation_issue('档案显示氨氯地平是由临床医生拟定的方案 [FACT-004]。', [fact]))
        self.assertIsNotNone(fact_citation_issue('档案中记录的是该成员的“医生处方方案” [FACT-004]。', [fact]))
        self.assertIsNone(fact_citation_issue(supported, [fact]))
        published = self.ordinary(unsupported + '\n\n' + supported, {
            '个体化背景': {'结构化健康事实': [fact]}},
            '请核对氨氯地平医嘱的来源与实际使用情况。')
        self.assertNotIn('来源于医生开具的临床治疗计划', published)
        self.assertIn(supported, published)

    def test_3c19_reported_use_does_not_establish_adherence_between_tests(self):
        fact = medication('阿托伐他汀')
        context = report_context(
            {'code': 'ldl', 'value': 3.2, 'measured_at': '2024-04-10', 'condition': '空腹'},
            {'code': 'ldl', 'value': 2.9, 'measured_at': '2025-11-25', 'condition': '空腹'},
            facts=(fact,),
        )
        unsupported = '根据你提供的记录，在持续使用阿托伐他汀 [FACT-004] 的背景下，两次空腹检测的低密度脂蛋白读数不同。'
        supported = '档案中登记阿托伐他汀在用 [FACT-004]，现有资料无法确认其是否连续服药。'
        published = self.report(context, unsupported, supported)
        self.assertNotIn('在持续使用阿托伐他汀', published)
        self.assertIn(supported, published)

    def test_medication_lifecycle_keeps_reported_status_without_inventing_doses(self):
        for status, state in [('active', '在用'), ('paused', '暂停'), ('stopped', '已停用')]:
            with self.subTest(status=status):
                facts = [medication('合成药丙', status=status)]
                self.assertIsNone(fact_citation_issue(
                    f'据本人填报，档案中合成药丙的状态为{state} [FACT-004]。', facts))
                self.assertIsNone(fact_citation_issue(
                    '合成药丙的档案状态不能证明你已连续服药 [FACT-004]。', facts))
                self.assertIsNotNone(fact_citation_issue(
                    '你一直按时服用合成药丙，依从性良好 [FACT-004]。', facts))

    def test_3c22_historical_glucose_requires_the_historical_reports_own_interval(self):
        context = report_context(
            {'code': 'fbg', 'value': 5.4, 'measured_at': '2024-12-10', 'condition': '空腹'},
            {'code': 'glucose', 'value': 7.5, 'measured_at': '2025-11-03'},
        )
        unsupported = ('空腹血糖当时测量值为 5.4 mmol/L [REPORT-001]。'
                       '一般来说，在空腹状态下，这一数值处于健康成年人的正常参考区间范围内。')
        supported = '空腹血糖当时测量值为 5.4 mmol/L [REPORT-001]。该报告未提供参考范围。'
        published = self.report(context, unsupported, supported)
        self.assertNotIn('健康成年人的正常参考区间', published)
        self.assertIn(supported, published)

    def test_3c23_keeps_verified_readings_in_a_paragraph_with_an_unsupported_claim(self):
        observations = [
            {'name': '收缩压', 'value': 129, 'unit': 'mmHg', 'date': '2025-10-01', 'condition': '家庭静息'},
            {'name': '舒张压', 'value': 78, 'unit': 'mmHg', 'date': '2025-10-01', 'condition': '家庭静息'},
            {'name': '收缩压', 'value': 145, 'unit': 'mmHg', 'date': '2025-10-06', 'condition': '诊室', 'report_id': 9},
            {'name': '舒张压', 'value': 84, 'unit': 'mmHg', 'date': '2025-10-06', 'condition': '诊室', 'report_id': 10},
        ]
        raw = (
            '家庭静息收缩压为 129 mmHg，舒张压为 78 mmHg。这两次血压意味着你长期稳定。\n'
            '诊室收缩压为 145 mmHg [REPORT-009]，舒张压为 84 mmHg [REPORT-010]。\n\n'
            '家庭静息和诊室数据来自不同场景，不能据这些读数推断长期控制情况。'
        )
        published = self.ordinary(raw, {'指标': observations, '报告证据': {'REPORT-009': 9, 'REPORT-010': 10}})
        self.assertNotIn('你长期稳定', published)
        for reading in ('129', '78', '145', '84'):
            self.assertIn(reading, published)

    def test_3c25_unbound_alt_limit_cannot_replace_missing_lab_interval(self):
        context = report_context({'code': 'alt', 'value': 52.0})
        unsupported = '通常，成人血清 ALT 的临床常用界限多在 40 IU/L 以下（具体取决于实验室标准）。'
        supported = '谷丙转氨酶实测值为 52.0 IU/L [REPORT-001]。可核对报告中的参考范围。'
        published = self.report(context, unsupported, supported)
        self.assertNotIn('40 IU/L', published)
        self.assertIn(supported, published)
        retry = '一般来说，通用标准将成年男性或女性的上限设在 35–40 IU/L，机构正常参考区间可能有差异。'
        self.assertNotIn('40 IU/L', self.report(context, retry, supported))

    def test_3c33_non_ascii_citation_placeholders_cannot_be_published(self):
        for placeholder in ('[REPORT-本次未提供]', '【KB-待核实】', '[FACT-未知]', '[REPORT-999]'):
            with self.subTest(placeholder=placeholder):
                safe = '可以向医生提供既往检查报告供进一步判断。'
                output = self.ordinary(f'由于资料有限，无法确认原因 {placeholder}。\n\n{safe}')
                self.assertNotIn(placeholder, output)
                self.assertNotIn('待核实】', output)
                self.assertIn(safe, output)

    def test_3c37_dosing_frequency_does_not_establish_pharmacologic_coverage(self):
        safe = '说明书中的“每日一次”是给药频次，每次用量另看剂量栏。'
        unsafe = '医生开具处方时，如果只写“每日一次”，通常意味着该药物的药效动力学特征支持24小时平稳覆盖。'
        published = self.ordinary(safe + '\n\n' + unsafe)
        self.assertIn(safe, published)
        self.assertNotIn('24小时平稳覆盖', published)

    def test_real_report_id_cannot_supply_another_reports_result(self):
        context = report_context({'code': 'alt', 'value': 62.0, 'measured_at': '2024-05-11'},
                                 {'code': 'alt', 'value': 32.0, 'measured_at': '2025-05-06'})
        wrong = '谷丙转氨酶为 62.0 IU/L [REPORT-002]。'
        correct = '谷丙转氨酶为 62.0 IU/L [REPORT-001]。'
        published = self.report(context, wrong, correct)
        self.assertNotIn(wrong, published)
        self.assertIn(correct, published)

    def test_real_kb_citation_with_wrong_indicator_cannot_support_the_claim(self):
        evidence = {'医学依据': [{'id': 'KB-001', 'indicator_code': 'ldl', 'excerpt': '本段讨论低密度脂蛋白。'}]}
        self.assertIsNotNone(citation_issue('该段指出谷丙转氨酶有诊断意义 [KB-001]。', evidence))
        self.assertIsNone(citation_issue('该段讨论低密度脂蛋白 [KB-001]。', evidence))

    def test_matching_number_without_a_supporting_statement_is_not_a_clinical_target(self):
        evidence = {'医学依据': [{'id': 'KB-001', 'indicator_code': 'ldl',
                               'clinical_decision_reviewed': True, 'evidence_types': ['treatment_target'],
                               'excerpt': '研究人群基线 LDL-C 均值为 2.6 mmol/L，本段没有提出治疗目标。'}]}
        self.assertIsNotNone(citation_issue('你的 LDL-C 治疗目标是 2.6 mmol/L [KB-001]。', evidence))
        self.assertIsNone(citation_issue('研究人群基线 LDL-C 均值为 2.6 mmol/L [KB-001]。', evidence))

    def test_explicit_report_reference_range_is_preserved(self):
        context = report_context({'code': 'alt', 'value': 25.0, 'ref_low': 5, 'ref_high': 41})
        factual = '谷丙转氨酶为 25.0 IU/L，处于本次报告标注的 5–41 IU/L 参考范围内 [REPORT-001]。'
        self.assertEqual(self.report(context, factual), factual)

    def test_existing_report_of_another_member_does_not_become_a_source(self):
        fixture = fixtures.FamilySubjectTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        report = fixture.sample.report(fixture.father, uuid4().hex)
        assert_report = f'报告支持将此结论用于当前成员 [REPORT-{report:03}]。'
        safe = '可以核对当前成员对应的体检报告。'
        destination = 'https://isolated.test/v1'
        with mock.patch.object(health, 'model_configuration', return_value=('test-key', 'test-model', destination)), \
             mock.patch.object(health, 'model_reply', return_value=assert_report + '\n\n' + safe), \
             mock.patch.object(health, 'review_report_blocks', side_effect=accept_semantic_review):
            result = fixture.client.post(fixture.member_path(fixture.member) + '/assistant/messages', json={
                'content': '我应该怎样核对自己的体检资料？', 'model_destination': destination})
        message = fixture.accept(result)['messages'][1]
        self.assertNotIn(f'REPORT-{report:03}', message['content'])
        self.assertNotIn('报告支持将此结论用于当前成员', message['content'])
        self.assertIn(safe, message['content'])
        self.assertFalse(message.get('report_sources'))


if __name__ == '__main__':
    main()
