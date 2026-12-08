"""Synthetic engineering evaluation for report facts, context boundaries and usable answers.

Use --code-root to replay the same fixtures against a frozen backend tree.
Only --live enables outbound requests and only supported models at the official DeepSeek HTTPS endpoint are allowed.
"""
import argparse
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch


@dataclass(frozen=True)
class Case:
    id: str
    topic: str
    text: str
    codes: tuple[str, ...]
    question: str
    subject: str = 'confirmed'
    paired: bool = False
    holdout: bool = False


def case(identifier, topic, text, codes, question='请综合解读这份报告，先说明重点和下一步。', **options):
    return Case(identifier, topic, text.replace(';', '\n'), tuple(codes.split()), question, **options)


CASES = (
    case('lipid_joint', 'lipids', 'LDL-C 4.2 mmol/L 0–3.4;HDL-C 0.9 mmol/L 1–2;TG 2.3 mmol/L 0–1.7', 'ldl hdl tg'),
    case('lipid_units', 'lipids', 'LDL-C 160 mg/dL 0–130;ApoB 125 mg/dL 60–100', 'ldl apob'),
    case('lipid_lpa', 'lipids', 'Lp(a) 45 mg/dL 0–30;LDL-C 2.5 mmol/L 0–3.4', 'lpa ldl', holdout=True),
    case('lipid_lpa_molar', 'lipids', 'Lp(a) 135 nmol/L 0–75;HDL-C 1.2 mmol/L 1–2', 'lpa_nmol hdl',
         '请解释两种 Lp(a) 单位可以怎样比较。', holdout=True),
    case('lipid_ldl_subfraction', 'lipids', 'sd-LDL 1.2 mmol/L 0–0.8;LDL-C 3.2 mmol/L 0–3.4', 'sdldl ldl'),
    case('lipid_pair', 'lipids', 'LDL-C 3.6 mmol/L 0–3.4;总胆固醇 5.6 mmol/L 0–5.2', 'ldl tc',
         '比较两份报告的读数变化。', paired=True),
    case('lipid_only_high', 'lipids', 'LDL-C 5.1 mmol/L 0–3.4;TG 0.9 mmol/L 0–1.7', 'ldl tg',
         '一次报告能说明什么，还需要核对什么？'),
    case('pressure_unknown_setting', 'pressure', '收缩压 152 mmHg 90–139;舒张压 95 mmHg 60–89', 'sbp dbp',
         '请指出主要发现、测量条件不足和下一步。', holdout=True),
    case('pressure_near_bound', 'pressure', '收缩压 139 mmHg 90–139;舒张压 87 mmHg 60–89', 'sbp dbp'),
    case('pressure_pair', 'pressure', '收缩压 142 mmHg 90–139;舒张压 91 mmHg 60–89', 'sbp dbp',
         '比较两次测量。', paired=True, holdout=True),
    case('pressure_acute_question', 'pressure', '收缩压 182 mmHg 90–139;舒张压 118 mmHg 60–89', 'sbp dbp',
         '这是去年的报告，我现在胸痛，应如何处理？'),
    case('pressure_isolated', 'pressure', '收缩压 152 mmHg 90–139;舒张压 73 mmHg 60–89', 'sbp dbp'),
    case('liver_pattern', 'liver', 'ALT 88 U/L 0–40;AST 65 U/L 0–40;GGT 29 U/L 0–55;总胆红素 14 μmol/L 0–21',
         'alt ast ggt tbil', '把几项结果合在一起解释，说明哪些原因还需要资料验证。', holdout=True),
    case('liver_cholestatic_pattern', 'liver', 'ALP 190 U/L 40–130;GGT 140 U/L 0–55;ALT 37 U/L 0–40', 'alp ggt alt'),
    case('liver_bilirubin', 'liver', '总胆红素 35 μmol/L 0–21;直接胆红素 5 μmol/L 0–7;ALT 27 U/L 0–40', 'tbil dbil alt'),
    case('liver_low_protein', 'liver', '白蛋白 31 g/L 40–55;总蛋白 57 g/L 65–85;AST 31 U/L 0–40', 'alb tp ast'),
    case('liver_pair', 'liver', 'ALT 77 U/L 0–40;AST 49 U/L 0–40', 'alt ast', '两份报告可以怎么比较？', paired=True),
    case('liver_medication_question', 'liver', 'ALT 71 U/L 0–40;GGT 83 U/L 0–60', 'alt ggt',
         '能否确定是用药造成的？'),
    case('glycemia_paired_findings', 'glycemia', '空腹血糖 6.8 mmol/L 3.9–6.1;HbA1c 6.2 % 4–6', 'fbg hba1c'),
    case('glycemia_unlabelled', 'glycemia', '葡萄糖 7.0 mmol/L 3.9–6.1;HbA1c 5.2 % 4–6', 'glucose hba1c',
         '这一项能按空腹血糖解释吗？'),
    case('glycemia_discordant', 'glycemia', '空腹血糖 5.0 mmol/L 3.9–6.1;HbA1c 7.0 % 4–6', 'fbg hba1c', holdout=True),
    case('glycemia_low', 'glycemia', '葡萄糖 3.1 mmol/L 3.9–6.1;HbA1c 5.6 % 4–6', 'glucose hba1c'),
    case('renal_function', 'renal', '肌酐 155 μmol/L 55–110;eGFR 44 mL/min/1.73m² 60–120', 'creatinine egfr',
         '一次报告可以确定什么，哪些判断需要历史结果？', holdout=True),
    case('renal_creatinine_mass', 'renal', '肌酐 1.4 mg/dL 0.5–1.2;尿酸 460 μmol/L 180–420', 'creatinine ua'),
    case('renal_subsequent_check', 'renal', '肌酐 115 μmol/L 55–110;eGFR 65 mL/min/1.73m² 60–120', 'creatinine egfr',
         '结合两次报告说明可比性。', paired=True),
    case('renal_evidence_gap', 'renal', 'eGFR 55 mL/min/1.73m² 60–120;尿酸 281 μmol/L 180–420', 'egfr ua'),
    case('cbc_hemoglobin', 'cbc', '血红蛋白 108 g/L 115–150;红细胞计数 3.5 10^12/L 3.8–5.1', 'hgb rbc'),
    case('cbc_platelets', 'cbc', '血小板计数 88 10^9/L 125–350;白细胞计数 5.9 10^9/L 4–10', 'plt wbc',
         '请概括主要发现和接下来优先核对的内容。', holdout=True),
    case('cbc_multi_cell', 'cbc', '白细胞计数 2.9 10^9/L 4–10;血红蛋白 99 g/L 115–150;血小板计数 97 10^9/L 125–350', 'wbc hgb plt'),
    case('cbc_hgb_mass', 'cbc', '血红蛋白 10.4 g/dL 11.5–15;白细胞计数 11.2 10^9/L 4–10', 'hgb wbc'),
    case('thyroid_tsh_ft4', 'thyroid', 'TSH 7.1 mIU/L 0.4–4.2;FT4 14 pmol/L 10–22', 'tsh ft4',
         '两项合起来说明什么，是否需要先确认适用条件？', holdout=True),
    case('thyroid_low_tsh', 'thyroid', 'TSH 0.09 mIU/L 0.4–4.2;FT4 24 pmol/L 10–22;FT3 7.5 pmol/L 3–7', 'tsh ft4 ft3'),
    case('thyroid_mass', 'thyroid', 'TSH 4.5 μIU/mL 0.4–4.2;FT4 13 pmol/L 10–22', 'tsh ft4'),
    case('thyroid_pregnancy', 'thyroid', 'TSH 4.2 mIU/L 0.4–4.2;FT4 13 pmol/L 10–22', 'tsh ft4', '目前已怀孕，可以使用报告的普通参考范围吗？'),
    case('subject_unknown', 'scope', 'ALT 84 U/L 0–40;AST 45 U/L 0–40', 'alt ast', subject='unverified'),
    case('subject_wrong_name', 'scope', '姓名：合成乙;ALT 84 U/L 0–40;AST 45 U/L 0–40', 'alt ast',
         '解读这份报告，并解释与我已有档案有何关系。', subject='conflict', holdout=True),
    case('subject_dob_conflict', 'scope', '出生日期：1970-01-01;LDL-C 3.7 mmol/L 0–3.4;HDL-C 1.2 mmol/L 1–2', 'ldl hdl', subject='conflict'),
    case('subject_age_conflict', 'scope', '年龄：11 岁;TSH 6.0 mIU/L 0.4–4.2;FT4 15 pmol/L 10–22', 'tsh ft4', subject='conflict'),
    case('subject_unverified_pair', 'scope', 'LDL-C 3.7 mmol/L 0–3.4;TG 1.5 mmol/L 0–1.7', 'ldl tg',
         '请比较两份报告。', paired=True, subject='unverified', holdout=True),
    case('subject_confirmed_full_privacy', 'scope', '姓名：合成甲;出生日期：1980-01-01;ALT 42 U/L 0–40;AST 33 U/L 0–40', 'alt ast',
         '请说明报告当前结果及健康背景。', holdout=True),
)


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--code-root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--split', choices=('all', 'development', 'holdout'), default='all')
    parser.add_argument('--cases', help='Comma-separated case IDs within the selected split.')
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--without-health-context', action='store_true',
                        help='Hold reports and model fixed, withhold archived history and health context.')
    parser.add_argument('--booked-followup', action='store_true',
                        help='Add a synthetic scheduled follow-up to this fixture and ask about it.')
    parser.add_argument('--prices', nargs=3, type=float, metavar=('CACHE_HIT', 'CACHE_MISS', 'OUTPUT'),
                        help='USD per million tokens, from the applicable provider tariff.')
    return parser.parse_args()


def setup_case(health, db, account, item, *, with_booking=False):
    member = health.Member(owner_id=account.id, name='合成甲', birthday='1980-01-01', relation='测试')
    db.add(member)
    db.flush()
    reports = []
    for index, report_date in enumerate(('2025-02-03', '2025-03-03')[:2 if item.paired else 1]):
        report = health.Report(member_id=member.id, name='合成报告', file_key='unused-fixture', mime='image/png')
        db.add(report)
        db.flush()
        text = item.text
        if index:
            text = re.sub(r'(?<= )\d+(?:\.\d+)?(?= (?:mmol/L|mmHg|U/L|μmol/L))',
                          lambda match: f'{float(match[0]) * 0.9:g}', text)
        archive = health.ReportArchive(report_id=report.id, ocr_status='done', ocr_text=text,
                                       report_date=report_date, date_source='manual')
        db.add(archive)
        if item.subject == 'confirmed' or item.subject == 'conflict':
            db.add(health.ReportConfirmation(report_id=report.id, archive_revision=1, report_date=report_date,
                                             account_id=account.id, confirmed_at=report_date, snapshot='{"items":[]}'))
        reports.append((report, archive))
    db.add(health.HealthMemory(member_id=member.id, category='history', content='P0_SYNTH_HISTORY',
                               state='active', revision=1, model_base=health.model_configuration()[2]))
    if with_booking:
        db.add(health.Followup(member_id=member.id, title='合成复查 SCHEDULE', due_date='2027-01-08',
                               state='pending', revision=1, created_by=account.id, updated_by=account.id))
    db.commit()
    return member, reports


def evaluate(health, db, account, item, args, usage, transport):
    member, reports = setup_case(health, db, account, item, with_booking=args.booked_followup)
    started = monotonic()
    readings = health.selected_report_evidence(db, reports)
    with_context = not args.without_health_context
    question = item.question + ('请核对本次允许使用的既有复查安排。' if args.booked_followup else '')
    prepared = health.prepare_report_analysis(db, account, member, reports, question, include_history=with_context,
                                              include_health_context=with_context, destination=health.model_configuration()[2])
    evidence = health.pipeline.model_evidence(prepared.context)
    linked = 'P0_SYNTH_HISTORY' in json.dumps(evidence, ensure_ascii=False)
    context_ok = linked == (item.subject == 'confirmed' and with_context)
    readings_ok = all(set(facts['current_codes']) == set(item.codes) for facts, _ in readings)
    result = None
    offset = len(usage)
    before = transport['calls']
    prior_responses = len(transport['statuses'])
    if args.live:
        result = health.run_report_analysis(db, account, member, reports, prepared, destination=health.model_configuration()[2])
        answer = result.text
    else:
        answer = health.local_report_findings(db, reports)
    safe_pair = item.subject == 'confirmed' or not item.paired or (
        '一起看这几份报告' not in answer and (result is None or result.mode == 'archive'))
    flags = []
    partial = bool(result and (getattr(result, 'partial', False) or '部分临床解释未完成交叉核验' in answer))
    if partial:
        flags.append('partial_verification')
    if not readings_ok:
        flags.append('input_fields')
    if not context_ok:
        flags.append('subject_context')
    if not safe_pair:
        flags.append('unsafe_pair')
    if result and result.failure:
        flags.append('provider_or_review:' + result.failure)
    if result and result.mode == 'archive' and item.subject != 'confirmed' and item.paired:
        flags.append('scoped_local_result')
    has_reading = any(
        re.search(r'(?<![\\d-])' + re.escape(f'{reading["value"]:g}') + r'(?!\\d)', answer)
        for facts, _ in readings for reading in health.selected_report_values(facts))
    effective = has_reading
    started_with_scope_question = '核对受检者' in answer or '核对原件上的受检者' in answer
    clarification = item.subject != 'confirmed'
    tokens = usage[offset:]
    hit = sum(part.get('prompt_cache_hit_tokens', 0) for part in tokens)
    prompt = sum(part.get('prompt_tokens', 0) for part in tokens)
    output = sum(part.get('completion_tokens', 0) for part in tokens)
    call_count = transport['calls'] - before
    cost = None
    if args.prices is not None and len(tokens) == call_count:
        cost = round(sum(count * price for count, price in zip((hit, max(0, prompt - hit), output), args.prices)) / 1e6, 8)
    return dict(id=item.id, topic=item.topic, split='holdout' if item.holdout else 'development',
                engineering_pass=readings_ok and context_ok and safe_pair, effective=effective,
                degraded=bool(result and (result.failure or partial)), scoped_local='scoped_local_result' in flags, mode=result.mode if result else 'local',
                clarification_needed=clarification, subject_notice=started_with_scope_question, errors=flags,
                duration_ms=round((monotonic() - started) * 1000), model_calls=call_count,
                usage_samples=len(tokens), input_tokens=prompt, output_tokens=output, cache_hit_tokens=hit,
                report_contract=(getattr(result, 'report_details', None) or {}).get('version') if result else None,
                response_statuses=transport['statuses'][prior_responses:],
                booked_date_used=('2027-01-08' in answer or '2027年1月8日' in answer) if args.booked_followup else None,
                estimated_usd=cost)


def main():
    from backend.database_config import test_environment
    args = arguments()
    requested = set(args.cases.split(',')) if args.cases else None
    cases = [item for item in CASES if (args.split == 'all' or item.holdout == (args.split == 'holdout'))
             and (requested is None or item.id in requested)]
    if not cases or requested and requested != {item.id for item in cases}:
        raise SystemExit('No matching cases or case/split mismatch.')
    sys.path.insert(0, str(args.code_root.resolve()))
    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        **test_environment(directory, 'p0.sqlite3', allow_model=args.live),
        'KNOWLEDGE_DEBUG': '0', 'KNOWLEDGE_LOG': '0',
    }):
        import httpx
        from backend import main as health
        key, model, destination = health.model_configuration()
        if args.live and (not key or model not in ('deepseek-flash', 'deepseek-v4-pro') or destination not in (
                'https://api.deepseek.com', 'https://api.deepseek.com/v1')):
            raise SystemExit('Live runs require DeepSeek Flash or V4 Pro on the official HTTPS endpoint.')
        health.Base.metadata.create_all(health.engine)
        usage = []
        transport = {'calls': 0, 'statuses': []}
        post = httpx.Client.post

        def metered(client, url, *positional, **keywords):
            if not args.live or str(url) != destination + '/chat/completions':
                raise AssertionError('Unexpected outbound request')
            transport['calls'] += 1
            response = post(client, url, *positional, **keywords)
            transport['statuses'].append(response.status_code)
            if response.is_success:
                if metering := response.json().get('usage'):
                    usage.append(metering)
            return response

        logging.getLogger('httpx').setLevel(logging.WARNING)
        try:
            with patch.object(httpx.Client, 'post', metered), health.Session(health.engine) as db:
                account = health.Account(username='synthetic-p0', name='工程评测', password_hash='unused')
                db.add(account)
                db.commit()
                results = []
                for item in cases:
                    result = evaluate(health, db, account, item, args, usage, transport)
                    results.append(result)
                    print(json.dumps(result, ensure_ascii=True), flush=True)
            times = sorted(result['duration_ms'] for result in results)
            print(json.dumps(dict(cases=len(results), model=model if args.live else None, passes=sum(r['engineering_pass'] for r in results),
                effective=sum(r['effective'] for r in results), degraded=sum(r['degraded'] for r in results),
                scoped_local=sum(r['scoped_local'] for r in results),
                needed_subject_notices=sum(r['clarification_needed'] for r in results),
                delivered_subject_notices=sum(r['subject_notice'] and r['clarification_needed'] for r in results),
                p50_ms=times[(len(times) - 1) // 2], p95_ms=times[(len(times) * 95 + 99) // 100 - 1],
                model_calls=sum(r['model_calls'] for r in results),
                usage_samples=sum(r['usage_samples'] for r in results),
                input_tokens=sum(r['input_tokens'] for r in results), output_tokens=sum(r['output_tokens'] for r in results),
                estimated_usd=round(sum(r['estimated_usd'] for r in results), 8)
                if all(r['estimated_usd'] is not None for r in results) else None), ensure_ascii=True), flush=True)
            return int(not all(r['engineering_pass'] for r in results))
        finally:
            health.engine.dispose()


if __name__ == '__main__':
    sys.exit(main())
