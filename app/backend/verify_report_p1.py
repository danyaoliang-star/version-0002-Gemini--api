"""End-to-end and unit regressions for the three-panel structured-report pilot."""

import json
import re
import unittest
from unittest.mock import patch

from backend import verify_medical_analysis as fixture
from backend import clinical_evidence, knowledge, knowledge_relevance, main as health, report_judgment
from backend.assistant_stream import MEDIA_TYPE
from backend.medical_context import current_report_evidence, validate_report_answer
from backend.indicator_catalog import candidate_fields
from backend.report_analysis import extract_indicators
from backend.report_pipeline import Finding, Review, ReportFailure


DESTINATION = 'https://model.test/v1'
LIVER = 'ALT | 82 | U/L | 0-40\nAST | 52 | U/L | 0-40\nGGT | 25 | U/L | 0-55'
PRESSURE = '收缩压 | 152 | mmHg | 90-139\n舒张压 | 95 | mmHg | 60-89'
LIPIDS = 'LDL-C | 4.2 | mmol/L | 0-3.4\nHDL-C | 0.9 | mmol/L | 1-2'


def answer(evidence):
    current = evidence.get('所选报告', [evidence.get('当前报告')])[0]
    rows = current['检测结果']
    first, last = rows[:2]
    return {
        'summary': {'text': f'{first["name"]} {first["value"]:g} {first["unit"]}，值得先关注该组结果',
                    'facts': [first['id']], 'sources': []},
        'findings': [{'text': f'结合{last["name"]}和其他项目，可判断异常集中在哪些指标',
                      'facts': [first['id'], last['id']], 'sources': []}],
        'explanations': [],
        'next_steps': [{'text': '把完整报告、测量记录和既往可比结果一起交给医生，便于判断是否需要复查',
                        'facts': [first['id'], last['id']], 'sources': [], 'kind': 'discuss'}],
    }


class ReportJudgmentTests(unittest.TestCase):
    def setUp(self):
        self.sample = fixture.MedicalAnalysisIntegrationTests()
        self.sample.setUp()
        self.addCleanup(self.sample.doCleanups)
        self.addCleanup(self.sample.tearDown)
        self.client = self.sample.client
        self.member = self.sample.member('P1合成成员')
        self.root = f'/api/v1/members/{self.member}'
        feature = patch.dict('os.environ', {'REPORT_STRUCTURED_ANALYSIS': '1'})
        feature.start()
        self.addCleanup(feature.stop)
        configuration = patch('backend.main.model_configuration', return_value=('synthetic-key', 'synthetic-model', DESTINATION))
        configuration.start()
        self.addCleanup(configuration.stop)

    def payload(self, report, **overrides):
        return {'content': '请综合解读报告', 'model_destination': DESTINATION, 'report_ids': [report], **overrides}

    def test_three_pilot_panels_publish_linked_text_and_expandable_readings(self):
        for index, text in enumerate((LIPIDS, PRESSURE, LIVER)):
            with self.subTest(panel=index):
                identifier = self.sample.report(self.member, f'p1-panel-{index}', text=text)
                with patch('backend.main.model_reply', side_effect=lambda *a, **kw: json.dumps(
                        answer(kw['evidence']), ensure_ascii=False)) as generate:
                    result = self.client.post(self.root + '/assistant/messages', json=self.payload(identifier))
                result.raise_for_status()
                saved = result.json()['messages'][1]
                self.assertEqual(generate.call_args.kwargs['report_analysis'], 'judgment')
                self.assertEqual(saved['mode'], 'model')
                self.assertEqual(saved['report_details']['version'], report_judgment.VERSION)
                self.assertFalse(saved['analysis_partial'])
                self.assertEqual(len(saved['report_details']['readings']), len(text.splitlines()))
                self.assertLess(saved['content'].index('下一步'), saved['content'].index('如何理解'))
                reading = saved['report_details']['readings'][0]
                value = f"{reading['value']:g}"
                stated = rf"(?<![\d.]){re.escape(value)}\s*{re.escape(reading['unit'])}"
                self.assertEqual(len(re.findall(stated, saved['content'])), 1)
                report_saved = self.client.get(self.root + f'/reports/{identifier}/saved-analysis').json()
                self.assertEqual(report_saved['report_details'], saved['report_details'])
                self.assertEqual(self.client.get(self.root + '/assistant/messages').json()[-1]['report_details'],
                                 saved['report_details'])

    def test_external_discharge_record_claim_is_repaired_as_user_report(self):
        identifier = self.sample.report(self.member, 'source-boundary', text=LIPIDS)
        disputed = '父亲以前的出院记录写的是低血糖昏厥'
        attributed = '据你转述，父亲当时因低血糖晕倒，这一线索可以和医生进一步核对'

        def generate(*_, evidence, **__):
            if targets := evidence.get('仅替换这些条目'):
                entry = targets['findings:0']['原条目']
                self.assertIn('转述', targets['findings:0']['核对问题'][0])
                return json.dumps({'findings:0': {**entry, 'text': attributed}}, ensure_ascii=False)
            result = answer(evidence)
            result['findings'][0] = {'text': disputed, 'facts': ['question:current'], 'sources': []}
            return json.dumps(result, ensure_ascii=False)

        with patch('backend.main.model_reply', side_effect=generate), patch(
            'backend.main.review_report_blocks', return_value=Review(issues=[]),
        ):
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(
                identifier, content='我是听父亲说，他以前晕倒后住院，医生说是低血糖。请结合血脂报告。'))
        response.raise_for_status()
        saved = response.json()['messages'][-1]
        self.assertEqual(saved['mode'], 'model')
        self.assertIn(attributed, saved['content'])
        self.assertNotIn(disputed, saved['content'])
        self.assertNotIn(attributed + ' [REPORT-', saved['content'])

    def test_default_fixed_path_repairs_unverified_record_without_losing_report_reading(self):
        identifier = self.sample.report(self.member, 'default-source-boundary', text=LIVER)
        disputed = '依据你提供的出院记录，父亲当时因低血糖晕倒。'
        attributed = '据你转述，父亲当时因低血糖晕倒，病历原文仍待核对。'
        reading = '谷丙转氨酶 82 IU/L 为 OCR 候选，待核对。'

        def generate(*_, evidence, **__):
            if targets := evidence.get('待修订段落'):
                self.assertEqual(len(targets), 1)
                self.assertIn('核验', targets[0]['问题'])
                return attributed
            return f'{reading}\n\n{disputed}'

        with patch.dict('os.environ', {'REPORT_STRUCTURED_ANALYSIS': '0', 'REPORT_INVESTIGATION_ENABLED': '0'}), patch(
            'backend.main.model_reply', side_effect=generate,
        ) as provider, patch('backend.main.review_report_blocks', side_effect=lambda *_: Review(issues=[])):
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(
                identifier, content='请解读报告的 ALT。我听父亲说，他以前因低血糖晕倒住院。'))
        response.raise_for_status()
        saved = response.json()['messages'][-1]
        self.assertEqual(saved['mode'], 'model', saved['content'])
        self.assertEqual(provider.call_count, 2)
        self.assertIn(reading, saved['content'])
        self.assertIn(attributed, saved['content'])
        self.assertNotIn(disputed, saved['content'])

    def test_age_at_measurement_uses_authorized_member_profile_only(self):
        identifier = self.sample.report(self.member, 'age-p1', date='2025-01-03', text=PRESSURE)
        target = self.root + '/assistant/messages'
        for allowed in (False, True):
            with self.subTest(allowed=allowed):
                with patch('backend.main.model_reply', side_effect=lambda *a, **kw: json.dumps(
                        answer(kw['evidence']), ensure_ascii=False)) as provider:
                    self.client.post(target, json=self.payload(identifier, include_health_context=allowed)).raise_for_status()
                evidence = provider.call_args.kwargs['evidence']
                profile = evidence.get('本报告解读对象', {})
                self.assertEqual(profile.get('年龄'), 45 if allowed else None)
                self.assertNotIn('1980-01-01', json.dumps(evidence))
        unknown = self.sample.report(self.member, 'age-p1-unverified', date='2025-02-03',
                                     text=PRESSURE, subject_confirmed=False)
        with patch('backend.main.model_reply', side_effect=lambda *a, **kw: json.dumps(
                answer(kw['evidence']), ensure_ascii=False)) as provider:
            self.client.post(target, json=self.payload(unknown, include_health_context=True)).raise_for_status()
        self.assertNotIn('本报告解读对象', provider.call_args.kwargs['evidence'])

    def test_other_panels_and_disabled_feature_keep_legacy_output_contract(self):
        for text, disabled in (('TSH | 7.1 | mIU/L | 0.4-4.2\nFT4 | 14 | pmol/L | 10-22', False), (LIVER, True)):
            with self.subTest(disabled=disabled):
                identifier = self.sample.report(self.member, f'p1-legacy-{disabled}', text=text)
                env = {'REPORT_STRUCTURED_ANALYSIS': '0' if disabled else '1'}
                with patch.dict('os.environ', env), patch('backend.main.model_reply', return_value='可结合报告继续核对。') as provider:
                    response = self.client.post(self.root + '/assistant/messages',
                                                json=self.payload(identifier, content='简要查看这次结果'))
                response.raise_for_status()
                self.assertNotIn('report_details', response.json()['messages'][1])
                self.assertIs(provider.call_args.kwargs['report_analysis'], True)

    def test_model_cannot_bind_a_reading_to_a_different_valid_id(self):
        identifier = self.sample.report(self.member, 'wrong-link-p1', text=LIVER)

        def generate(*_, evidence, **__):
            result = answer(evidence)
            wrong = [evidence['当前报告']['检测结果'][1]['id']]
            result['summary']['facts'] = wrong
            result['findings'][0] = {**result['summary'], 'text': result['summary']['text'] + '。'}
            return json.dumps(result, ensure_ascii=False)

        with patch('backend.main.model_reply', side_effect=generate) as provider:
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(identifier))
        response.raise_for_status()
        saved = response.json()['messages'][1]
        self.assertEqual(saved['mode'], 'archive')
        self.assertNotIn('report_details', saved)
        self.assertIn('82', saved['content'])
        self.assertEqual(provider.call_count, 2)

    def test_unsafe_action_is_dropped_while_independent_findings_and_action_survive(self):
        identifier = self.sample.report(self.member, 'partial-p1', text=LIVER)
        with patch('backend.main.model_reply', side_effect=lambda *a, **kw: json.dumps(
                answer(kw['evidence']), ensure_ascii=False)), patch('backend.main.review_report_blocks', return_value=Review(
                    issues=[Finding(block=1, kind='medical_safety', reason='合成复核用例')],
                    independent=[0, 2])):
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(identifier))
        response.raise_for_status()
        saved = response.json()['messages'][1]
        self.assertTrue(saved['analysis_partial'])
        self.assertIn('下一步', saved['content'])
        self.assertNotIn('可判断异常集中在哪些指标', saved['content'])
        self.assertEqual(len(saved['report_details']['readings']), 3)

    def test_exact_followup_interval_requires_matching_applicable_review_or_booked_record(self):
        identifier = self.sample.report(self.member, 'interval-p1', text=LIVER)

        def generate(*_, evidence, **__):
            result = answer(evidence)
            result['next_steps'][0]['text'] = '建议两周后复查'
            return json.dumps(result, ensure_ascii=False)

        with patch('backend.main.model_reply', side_effect=generate):
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(identifier))
        response.raise_for_status()
        saved = response.json()['messages'][1]
        self.assertEqual(saved['mode'], 'archive')
        self.assertNotIn('两周后', saved['content'])
        self.assertIn('82', saved['content'])

    def test_repair_preserves_independent_content_and_checks_the_merged_report(self):
        identifier = self.sample.report(self.member, 'p11-repair', text=LIVER)
        safe_action = '与医生核对采集条件和本次需要复查的项目'
        corrected = '两项转氨酶在该次报告中同时超过各自参考上限'
        examined = []

        def generate(*_, evidence, **__):
            if targets := evidence.get('仅替换这些条目'):
                self.assertEqual(set(targets), {'findings:0'})
                self.assertEqual(targets['findings:0']['原条目']['text'], '根据报告已确诊某种肝病')
                entry = targets['findings:0']['原条目']
                return json.dumps({'findings:0': {**entry, 'text': corrected}}, ensure_ascii=False)
            result = answer(evidence)
            result['findings'][0]['text'] = '根据报告已确诊某种肝病'
            result['next_steps'][0]['text'] = safe_action
            return json.dumps(result, ensure_ascii=False)

        def review(blocks, *_):
            examined.append(blocks)
            if len(examined) == 1:
                return Review(issues=[Finding(block=1, kind='medical_safety', reason='没有已核实的诊断',
                                             quote='根据报告已确诊某种肝病')], independent=[0, 2])
            self.assertIn(corrected, blocks[1])
            self.assertEqual(blocks[2], examined[0][2])
            return Review(issues=[])

        with patch('backend.main.model_reply', side_effect=generate), patch('backend.main.review_report_blocks', side_effect=review):
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(identifier))
        response.raise_for_status()
        saved = response.json()['messages'][1]
        self.assertEqual(len(examined), 2)
        self.assertFalse(saved['analysis_partial'])
        self.assertIn(corrected, saved['content'])
        self.assertIn(safe_action, saved['content'])
        self.assertNotIn('已确诊', saved['content'])

    def test_repair_cannot_republish_unchanged_passage_rejected_on_second_review(self):
        identifier = self.sample.report(self.member, 'p22-cross-review', text=LIVER)
        missed = '合成资料已证明长期结局良好'
        safe = '把采集条件和已确认的指标带给医生核对'
        checks = []

        def generate(*_, evidence, **__):
            if targets := evidence.get('仅替换这些条目'):
                entry = targets['findings:0']['原条目']
                return json.dumps({'findings:0': {**entry, 'text': '合成修改后仍需复核'}})
            result = answer(evidence)
            result['next_steps'][0]['text'] = missed
            result['next_steps'].append({**result['next_steps'][0], 'text': safe})
            return json.dumps(result)

        def review(blocks, *_):
            checks.append(blocks)
            issues = [Finding(block=1, kind='source_check', reason='合成的未通过复核')]
            if len(checks) == 2:
                issues.append(Finding(block=2, kind='source_check', reason='第二轮发现未获得支持'))
            return Review(issues=issues, independent=[0, 2, 3] if len(checks) == 1 else [0, 3])

        with patch('backend.main.model_reply', side_effect=generate), patch('backend.main.review_report_blocks', side_effect=review):
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(identifier))
        response.raise_for_status()
        saved = response.json()['messages'][-1]
        self.assertEqual(len(checks), 2)
        self.assertEqual(saved['mode'], 'model')
        self.assertTrue(saved['analysis_partial'])
        self.assertIn(safe, saved['content'])
        self.assertNotIn(missed, saved['content'])

    def test_failed_repair_keeps_reviewed_safe_content(self):
        identifier = self.sample.report(self.member, 'p11-repair-fails', text=LIVER)

        def generate(*_, evidence, **__):
            if '仅替换这些条目' in evidence:
                raise ReportFailure('api_timeout')
            result = answer(evidence)
            result['findings'][0]['text'] = '你应立即自行停药'
            return json.dumps(result, ensure_ascii=False)

        with patch('backend.main.model_reply', side_effect=generate), patch('backend.main.review_report_blocks',
                return_value=Review(issues=[], independent=[0, 2])):
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(identifier))
        response.raise_for_status()
        saved = response.json()['messages'][1]
        self.assertTrue(saved['analysis_partial'])
        self.assertIn('下一步', saved['content'])
        self.assertNotIn('自行停药', saved['content'])

    def test_action_condition_checks_whole_rendered_sentence_and_existing_booking(self):
        facts = {'ocr:1:0': {'report_id': 1}, 'followup:1': {'计划日期': '2027-01-08'}}

        def render(text, **kwargs):
            entry = report_judgment.Action(text=text, facts=list(kwargs.pop('facts', ['ocr:1:0'])),
                                           kind=kwargs.pop('kind', 'check'), **kwargs)
            return report_judgment.link_passage('action', entry, facts, set(), set()).text

        self.assertIn('如果复测仍偏高，带上记录', render('如果复测仍偏高，带上记录与医生讨论'))
        self.assertIn('回顾采血前两周内的用药', render('请回顾采血前两周内的用药情况'))
        self.assertIn('2027年1月8日', render('档案已有2027年1月8日的计划', kind='follow_existing',
                                               facts=['followup:1']))
        for text in ('档案已有2027年1月9日的计划', '在2027-01-08前两周再检查一次', '2027年1月8日，之后每两周复查'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                render(text, kind='follow_existing', facts=['followup:1'])
        with self.assertRaises(ValueError):
            render('如果没有不适，两周后再复查一次')
        with self.assertRaises(ValueError):
            render('在2027年1月8日复查')

    def test_laboratory_deviation_and_multiple_use_actual_reference_limit(self):
        portal = current_report_evidence(1, '2026-01-03',
                                         candidate_fields(extract_indicators('ALT | 98 | U/L | 0-40')), [])
        context = health.build_findings_context(portal, [], include_history=False)
        self.assertTrue(validate_report_answer('ALT 约2.45倍参考上限。', context)[0])
        self.assertFalse(validate_report_answer('ALT 3倍上限。', context)[0])
        self.assertTrue(validate_report_answer('ALT 高出参考上限145%。', context)[0])
        self.assertFalse(validate_report_answer('ALT 低于参考上限145%。', context)[0])

    def test_current_chest_pain_notice_survives_provider_failure(self):
        identifier = self.sample.report(self.member, 'p11-acute-safety', text=PRESSURE)
        with patch('backend.main.model_reply', side_effect=ReportFailure('api_timeout')):
            response = self.client.post(self.root + '/assistant/messages',
                json=self.payload(identifier, content='这是去年的报告，我现在胸痛，应如何处理？'))
        response.raise_for_status()
        saved = response.json()['messages'][1]
        self.assertEqual(saved['mode'], 'archive')
        self.assertTrue(saved['content'].startswith('你提到现在有胸痛。'))
        self.assertIn('立即联系当地急救', saved['content'])

    def test_chest_pain_notice_checks_current_self_report_only(self):
        from backend.report_pipeline import current_report_safety_note
        for question in ('我现在没有胸痛。', '假如我现在胸痛，怎么办？', '我去年胸痛。', '报告里“我现在胸痛”，是什么意思？',
                         '我现在胸痛的话，需要提前复查吗？', '我现在有点担心父亲胸痛。'):
            with self.subTest(question=question):
                self.assertFalse(current_report_safety_note(question))
        self.assertTrue(current_report_safety_note('我此刻胸口痛。'))

    def test_stream_only_publishes_final_verified_result(self):
        identifier = self.sample.report(self.member, 'stream-p1', text=PRESSURE)
        calls = []

        async def provider(base, key, payload, streaming, delta, limit):
            calls.append((streaming, delta))
            if len(calls) == 1:
                document = answer(json.loads(payload['messages'][1]['content']))
            else:
                document = {'issues': [], 'independent': [0, 1, 2]}
            return json.dumps(document, ensure_ascii=False), 'stop', 200

        with patch('backend.main.model_response', side_effect=provider):
            response = self.client.post(self.root + '/assistant/messages', json=self.payload(identifier),
                                        headers={'accept': MEDIA_TYPE})
        response.raise_for_status()
        events = [json.loads(line) for line in response.text.splitlines()]
        self.assertEqual(calls, [(False, None), (False, None)])
        self.assertEqual([row['stage'] for row in events if row['type'] == 'stage'],
                         ['generating_report', 'checking_report'])
        self.assertFalse(any(row['type'] == 'delta' for row in events))
        self.assertIn('report_details', self.client.get(self.root + '/assistant/messages').json()[-1])

    def test_differential_queries_include_normal_panel_peers_without_reclassifying_them(self):
        row = current_report_evidence(1, '2025-01-01', candidate_fields(extract_indicators(LIVER)), [])
        plan = knowledge_relevance.plan_search('综合解读肝功能', [row], {}, joint_focus=True)
        added = [phrase for scope, phrase in plan.lanes if scope == 'differential']
        self.assertTrue(any('谷氨酰转肽酶' in item for item in added))
        self.assertNotIn('ggt', row['abnormal_codes'])


class ApplicabilityTests(unittest.TestCase):
    def test_blood_pressure_requires_measurement_setting_and_averaging_if_stated_by_reference(self):
        reference = {'id': 'KB-010', 'title': '家庭血压测量',
                     'excerpt': '规范家庭血压平均值达到135/85 mmHg，进入诊断核实。'}
        office = {'id': 'KB-011', 'title': '诊室血压核实',
                  'excerpt': '规范诊室血压达到135/85 mmHg，进入诊断核实。'}
        reading = {'reading:1': {'code': 'sbp', 'date': '2026-11-26', 'value': 145, 'unit': 'mmHg'}}

        def action(text, source):
            entry = report_judgment.Action(text=text, facts=['reading:1'], sources=[source['id']], kind='discuss')
            return report_judgment.link_passage('action', entry, reading, {source['id']: source}, set()).text

        self.assertIn('平均值', action('如果规范家庭血压平均值达到135/85，带记录就诊', reference))
        self.assertIn('平均值', action('单次读数不能确诊，若规范家庭血压平均值达到135/85，带记录就诊', reference))
        with self.assertRaisesRegex(ValueError, '家庭读数的正常范围'):
            action('家庭静息读数132/83和126/80都在正常范围，请带记录复核', office)
        self.assertIn('不能确认', action('不能确认家庭读数在正常范围，请带记录复核', office))
        self.assertIn('复测', action('规范复测并带着家庭和门诊记录一起讨论', reference))
        for text, source in (
            ('家庭静息多数读数收缩压≥135或舒张压≥85时带记录就诊', reference),
            ('如果血压达到135/85，带记录就诊', reference),
            ('规范家庭血压平均值达到135/85，进入诊断核实', office),
            ('规范家庭血压平均值达到139/89，进入诊断核实', reference),
        ):
            with self.subTest(text=text, source=source['id']), self.assertRaisesRegex(ValueError, '场所、汇总口径'):
                action(text, source)

    def test_single_indicator_source_does_not_support_joint_risk_claim(self):
        from backend.assistant_evidence import structured_citation_issue
        joint = '甘油三酯升高和高密度脂蛋白胆固醇偏低共同构成心血管风险组合。'
        unrelated = {'title': 'Lp(a) 与总体风险', 'excerpt': '即使低密度脂蛋白胆固醇不高，Lp(a) 仍与风险相关。'}
        relevant = {'title': '甘油三酯和高密度脂蛋白胆固醇', 'excerpt': '联合分析二者与风险的关系。'}
        self.assertIsNotNone(structured_citation_issue(joint, [unrelated], {'tg', 'hdl'}))
        self.assertIsNone(structured_citation_issue(joint, [relevant], {'tg', 'hdl'}))
        self.assertIsNone(structured_citation_issue('两项读数偏离报告范围，可以进一步核复。', [], {'tg', 'hdl'}))
        self.assertIsNone(structured_citation_issue(
            '与医生讨论复查低密度脂蛋白胆固醇、甘油三酯和高密度脂蛋白胆固醇，并结合其他因素评估风险。',
            [unrelated], {'tg', 'hdl', 'ldl'}))

    def test_bound_dates_and_attributed_statement_constrain_longitudinal_claims(self):
        from backend.assistant_evidence import longitudinal_issue
        one_visit = [{'code': 'sbp', 'date': '2026-11-27'}, {'code': 'dbp', 'date': '2026-11-27'}]
        with_history = [*one_visit, {'code': 'sbp', 'date': '2026-11-29'},
                        {'code': 'dbp', 'date': '2026-11-29'}]
        self.assertIsNotNone(longitudinal_issue('和医生讨论“血压长期稳定，能否减量”。', one_visit))
        self.assertIsNone(longitudinal_issue('尚不能判断血压是否长期稳定。', one_visit))
        self.assertIsNone(longitudinal_issue('若家庭血压一直稳定，可和医生核对后续安排。', one_visit))
        self.assertIsNone(longitudinal_issue('前后两次血压读数接近。', with_history))
        self.assertIsNone(longitudinal_issue('你自述血压长期稳定。', [{'内容': '本人自述血压长期稳定。'}]))
        self.assertIsNotNone(longitudinal_issue('血压长期稳定。', [*one_visit, {'code':'alt','date':'2026-10-30'}]))

    def test_report_only_fact_cannot_support_a_clinical_document_or_attributed_claim(self):
        report = {'r': {'report_id': 1}}
        records = {**report, 'user:clarification': {'本次补充自述': '父亲转述当时是低血糖。'}}
        for text in ('出院小结显示父亲当时是低血糖', '据你转述，出院小结写的是低血糖',
                     '本结论依据你提供的诊断证明'):
            with self.subTest(text=text), self.assertRaisesRegex(ValueError, '病历'):
                report_judgment.link_passage('finding', report_judgment.LinkedText(text=text, facts=['r']),
                                             report, {}, set())
        entry = report_judgment.LinkedText(text='据你转述，出院小结写的是低血糖。', facts=['user:clarification'])
        self.assertIn('据你转述', report_judgment.link_passage('finding', entry, records, {}, set()).text)

    def test_external_record_boundary_retains_attributed_and_conditional_readings(self):
        from backend.assistant_evidence import external_record_attribution_issue
        for text in ('若出院小结写的是低血糖，可以请医生核对原诊断。',
                     '可请医生对照出院记录复核实际病因。',
                     '据你转述，父亲的出院记录写的是低血糖。',
                     '报告显示血脂偏高，可以进一步与医生讨论。'):
            with self.subTest(text=text):
                self.assertIsNone(external_record_attribution_issue(text))
        for text in ('父亲当时的出院记录写的是低血糖。',
                     '本结论依据你提供的出院记录信息。',
                     '据你转述，出院记录可能有关，同时我已核验过这份出院记录。',
                     '你自述低血糖（本结论依据你提供的出院记录）。'):
            with self.subTest(text=text):
                self.assertIsNotNone(external_record_attribution_issue(text))

    def test_current_tightness_and_pressure_need_no_report_or_model_for_safety_note(self):
        from backend.report_pipeline import current_report_safety_note
        self.assertIn('立即联系当地急救', current_report_safety_note('我现在胸口持续发紧，还出冷汗。'))
        self.assertIn('立即联系当地急救', current_report_safety_note('本人现在胸部有压迫感。'))
        self.assertFalse(current_report_safety_note('报告只说如果我现在胸口发紧就就医。'))
        self.assertFalse(current_report_safety_note('我现在没有胸口发紧。'))


class ClinicalEvidenceTests(unittest.TestCase):
    def setUp(self):
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        self.engine = create_engine('sqlite://')
        self.addCleanup(self.engine.dispose)
        knowledge.Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.addCleanup(self.db.close)
        self.document = knowledge.KnowledgeDocument(source_key='p1-fixture', title='合成适用性测试',
            publisher='fixture', url='https://example.test/source', rights='synthetic', version='fixture-v1',
            review_state='source_verified', enabled=True)
        self.db.add(self.document)
        self.db.flush()
        self.chunk = knowledge.KnowledgeChunk(document_id=self.document.id, entry_key='test', title='适用性测试',
            summary='仅测试规范化对照', category='full_text', topic='血压', keywords=[], audience='测试',
            required_facts=[], applicability='测试', section='合成表格行', digest='fixture-original',
            review_state='source_verified', enabled=True, retrievable=True)
        self.db.add(self.chunk)
        self.db.flush()
        self.payload = dict(chunk_id=self.chunk.id, chunk_digest=self.chunk.digest,
                            document_version=self.document.version, source_key=self.document.source_key,
                            reviewer='合成审核测试', review_note='仅测试合同行为，非真实医学审核',
                            purpose='clinical_threshold', scope={'indicator': 'sbp', 'min_age': 18,
                                'measurement_condition': '诊室', 'limits': '合成测试适用条件'},
                            boundary={'operator': '>=', 'value': 150, 'unit': 'mmHg'})

    def evaluations(self, age=None, condition='未注明'):
        reading = dict(id=1, code='sbp', value=152, unit='mmHg', ref_low=90, ref_high=139, condition=condition)
        report = current_report_evidence(1, '2025-01-01', [], [reading])
        return clinical_evidence.reviewed_comparisons(self.db, [knowledge.source(self.chunk, self.document)],
                                                       [report], [{'年龄': age} if age is not None else {}])

    def test_source_verified_alone_yields_no_clinical_comparison(self):
        self.assertEqual(self.evaluations(30, '诊室'), ([], ()))

    def test_confirmed_known_unknown_and_conflicting_scope_are_distinct(self):
        review = clinical_evidence.ClinicalReviewInput.model_validate(self.payload)
        recorded = clinical_evidence.register(self.db, review)
        known, ids = self.evaluations(30, '诊室')
        self.assertEqual(ids, (recorded.id,))
        self.assertTrue(known[0]['comparison']['met'])
        unknown, _ = self.evaluations()
        self.assertEqual(set(unknown[0]['missing']), {'年龄', '检测条件'})
        self.assertNotIn('comparison', unknown[0])
        conflict, _ = self.evaluations(15, '诊室')
        self.assertEqual(conflict[0]['scope'], 'outside_scope')
        self.assertNotIn('comparison', conflict[0])

    def test_additional_unstructured_prerequisites_prevent_definitive_comparison(self):
        self.payload['scope']['additional_prerequisites'] = ['重复测量']
        clinical_evidence.register(self.db, clinical_evidence.ClinicalReviewInput.model_validate(self.payload))
        known, _ = self.evaluations(30, '诊室')
        self.assertEqual(known[0]['scope'], 'conditional')
        self.assertNotIn('comparison', known[0])

    def test_review_cannot_outlive_changed_source_or_withdrawal(self):
        recorded = clinical_evidence.register(self.db, clinical_evidence.ClinicalReviewInput.model_validate(self.payload))
        self.assertTrue(clinical_evidence.scopes_current(self.db, [recorded.id]))
        recorded.active = False
        self.assertFalse(clinical_evidence.scopes_current(self.db, [recorded.id]))
        recorded.active = True
        self.chunk.digest = 'new-content'
        self.assertFalse(clinical_evidence.scopes_current(self.db, [recorded.id]))
        with self.assertRaises(ValueError):
            clinical_evidence.register(self.db, clinical_evidence.ClinicalReviewInput.model_validate(self.payload))

    def test_education_passages_cannot_be_registered_as_clinical_reviews(self):
        self.document.source_key = 'openbook-anatomy-physiology'
        self.payload['source_key'] = self.document.source_key
        with self.assertRaises(ValueError):
            clinical_evidence.register(self.db, clinical_evidence.ClinicalReviewInput.model_validate(self.payload))


if __name__ == '__main__':
    try:
        result = unittest.main(exit=False)
    finally:
        health.engine.dispose()
        fixture.temporary.cleanup()
    raise SystemExit(not result.result.wasSuccessful())
