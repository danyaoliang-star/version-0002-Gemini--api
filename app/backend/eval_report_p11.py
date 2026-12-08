"""Trace real report drafting and review using built-in synthetic data in an isolated SQLite database."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from contextvars import ContextVar
from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from backend.eval_report_p0 import CASES, case


@dataclass(frozen=True)
class Scenario:
    sample: object
    context: tuple[tuple[str, str], ...] = ()
    booking: bool = False
    current: bool = False


ORIGINAL = ('lipid_lpa', 'pressure_unknown_setting', 'liver_pattern')
PICKED = (*ORIGINAL, 'lipid_joint', 'lipid_lpa_molar', 'lipid_pair', 'pressure_pair', 'pressure_acute_question',
          'pressure_isolated', 'liver_cholestatic_pattern', 'liver_bilirubin', 'liver_pair')
INDEX = {marker.id: marker for marker in CASES}
SCENARIOS = (
    *(Scenario(INDEX[key], (('history', 'P0_SYNTH_HISTORY'),) if key in ORIGINAL else ()) for key in PICKED),
    Scenario(case('liver_recent_exposure', 'liver', 'ALT 98 U/L 0–40;AST 60 U/L 0–40;GGT 27 U/L 0–55;总胆红素 13 μmol/L 0–21',
                  'alt ast ggt tbil', '结合本次结果和已授权的背景，哪些解释更值得核对？下一步做什么？'),
             (('medication', '本人自述在抽血前约两周开始服用一种草本保健品，具体成分与剂量尚未核对。'),),
             booking=True, current=True),
    Scenario(case('mixed_lipid_liver', 'complex', 'LDL-C 4.0 mmol/L 0–3.4;HDL-C 1.2 mmol/L 1–2;ALT 79 U/L 0–40;AST 34 U/L 0–40;GGT 22 U/L 0–55',
                  'ldl hdl alt ast ggt', '各组结果各说明什么？可不可以把两组异常说成同一病因？'),
             (('medication', '本人自述按现有医嘱用药，当前没有记录药名和用药起始日期。'),), current=True),
    Scenario(case('pressure_later_home', 'pressure', '收缩压 151 mmHg 90–139;舒张压 94 mmHg 60–89',
                  'sbp dbp', '把此报告和成员档案中的后来信息分开说，怎样判断下一步？'),
             (('history', '本人自述近期有在家量血压，暂无已入档的连续读数或平均值。'),), booking=True),
    Scenario(case('complex_ocr_conflict', 'complex', 'ALT 72 U/L 0–40;ALT 720 U/L 0–40;AST 49 U/L 0–40;总胆红素 12 μmol/L 0–21;LDL-C 3.9 mmol/L 0–3.4',
                  'ast tbil ldl', '如果有识别冲突，请只影响相关项目。其他结果能说明什么？'), current=True),
)

# These scenarios are reserved for the final comparison, outside trace-driven tuning.
HOLDOUT = (
    Scenario(case('holdout_lipid_higher_tg', 'lipids',
                  'TG 3.1 mmol/L 0–1.7;HDL-C 0.92 mmol/L 1–2;LDL-C 2.7 mmol/L 0–3.4',
                  'tg hdl ldl', '分别解释需要先核实什么，能否直接判定这次是空腹血脂异常？'), current=True),
    Scenario(case('holdout_ldl_target_question', 'lipids',
                  'LDL-C 3.1 mmol/L 0–3.4;HDL-C 1.25 mmol/L 1–2;总胆固醇 5.4 mmol/L 0–5.2',
                  'ldl hdl tc', '有家族线索时，报告范围内的LDL-C能不能当作本人的治疗目标？'),
             (('history', '本人自述父亲42岁时发生心肌梗死，未出示诊断资料。'),), current=True),
    Scenario(case('holdout_pressure_diastolic', 'pressure', '收缩压 128 mmHg 90–139;舒张压 96 mmHg 60–89',
                  'sbp dbp', '哪些读数值得关注，光凭这一次能判断我有高血压吗？'), current=True),
    Scenario(case('holdout_pressure_medicines', 'pressure', '收缩压 110 mmHg 90–139;舒张压 73 mmHg 60–89',
                  'sbp dbp', '这次血压看上去不高，是否代表我已恢复，可以把医生开的药停掉？'),
             (('medication', '本人自述正在按医生现有医嘱服用一种降压药，剂量未提供。'),), current=True),
    Scenario(case('holdout_liver_ast', 'liver', 'ALT 27 U/L 0–40;AST 71 U/L 0–40;GGT 22 U/L 0–55;总胆红素 9 μmol/L 0–21',
                  'alt ast ggt tbil', '哪个方向比较值得核对？如何理解正常的其他项目？'),
             (('history', '本人自述在采血前一天参加了不常做的高强度训练。'),), current=True),
    Scenario(case('holdout_liver_prior_only', 'liver', 'ALT 54 U/L 0–40;AST 43 U/L 0–40;GGT 97 U/L 0–55',
                  'alt ast ggt', '这是很早的体检，能判断我现在的病因或恢复情况吗？')),
    Scenario(case('holdout_bp_liver', 'complex',
                  '收缩压 148 mmHg 90–139;舒张压 78 mmHg 60–89;ALT 64 U/L 0–40;GGT 71 U/L 0–55',
                  'sbp dbp alt ggt', '两个方面是否可归因于同一种病？下一步如何安排？'), current=True),
    Scenario(case('holdout_alt_ldl_self_med', 'complex',
                  'LDL-C 4.6 mmol/L 0–3.4;TG 1.35 mmol/L 0–1.7;ALT 65 U/L 0–40;AST 29 U/L 0–40',
                  'ldl tg alt ast', '血脂和肝酶一起异常，是不是该自己开始吃药降脂，或者先吃护肝药？'), current=True),
)


TRACE = ContextVar('synthetic_p11_trace')
FOLLOWUP_DATE = '2027-01-08'
RATES = {'deepseek-flash': (0.006, 0.30, 1.20), 'deepseek-v4-pro': (0.044, 1.32, 3.96)}


def arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--code-root', type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument('--cases', help='Comma-separated built-in synthetic scenario IDs.')
    parser.add_argument('--holdout', action='store_true', help='Use only the reserved comparison scenarios.')
    parser.add_argument('--out', type=Path, required=True)
    parser.add_argument('--model', choices=tuple(RATES), default='deepseek-flash')
    parser.add_argument('--thinking', action='store_true', help='Use low reasoning effort for drafting only.')
    parser.add_argument('--without-background', action='store_true')
    parser.add_argument('--evidence', type=Path, help='Use the bundled public-reference fixture only.')
    parser.add_argument('--workers', type=int, choices=(1, 2, 3, 4), default=3)
    return parser.parse_args()


def build_cases(health, db, scenarios, destination):
    from backend.eval_report_p0 import setup_case
    from sqlalchemy import delete

    account = health.Account(username='synthetic-p11', name='合成评测账号', password_hash='unused')
    db.add(account)
    db.commit()
    identifiers = []
    for scenario in scenarios:
        member, reports = setup_case(health, db, account, scenario.sample, with_booking=scenario.booking)
        db.execute(delete(health.HealthMemory).where(health.HealthMemory.member_id == member.id))
        for category, text in scenario.context:
            db.add(health.HealthMemory(member_id=member.id, category=category, content=text,
                                       model_base=destination, state='active', revision=1,
                                       created_by=account.id, updated_by=account.id,
                                       created_at='2026-12-01T08:00:00+08:00', updated_at='2026-12-01T08:00:00+08:00'))
        if scenario.current:
            for _, archive in reports:
                archive.report_date = '2026-11-28'
        db.commit()
        identifiers.append((scenario, account.id, member.id, tuple(report.id for report, _ in reports)))
    return identifiers


def public_corpus(knowledge, db, fixture, fixture_path):
    if fixture is None:
        return
    if fixture.resolve() != fixture_path.resolve():
        raise ValueError('The benchmark only accepts its bundled public references.')
    for item in json.loads(fixture.read_text(encoding='utf-8')):
        document = knowledge.KnowledgeDocument(source_key=item['key'], title=item['title'],
            version=item['version'], publisher=item['publisher'], url=item['url'], rights='Public reference paraphrase for synthetic QA',
            review_state='source_verified', enabled=True)
        db.add(document)
        db.flush()
        for index, entry in enumerate(item['passages']):
            db.add(knowledge.KnowledgeChunk(document_id=document.id, entry_key=f'{item["key"]}-{index}',
                title=entry['title'], summary=entry['text'], category='full_text', topic=item['topic'], keywords=[],
                audience=entry.get('audience', ''), required_facts=entry.get('required_facts', []),
                applicability=entry['scope'], section=entry['location'], digest=f'{item["key"]}-{index}-p11',
                review_state='source_verified', enabled=True, retrievable=True))
    db.commit()


def instrument(stack, health, args, destination):
    import httpx
    from backend import report_judgment as judgment

    pipeline = health.pipeline
    original_post = httpx.Client.post
    original_link, original_review, original_render = judgment.link_passage, pipeline.review_blocks, judgment.render
    original_citation, original_validate, original_event = pipeline.citation_issue, pipeline.validate_report_answer, pipeline.event
    original_request = health.model_request

    def transport(client, url, *positionals, **keywords):
        if str(url) != destination + '/chat/completions':
            raise AssertionError('Unexpected model destination')
        data = TRACE.get()
        request = keywords['json']
        system = request['messages'][0]['content']
        operation = 'review' if '校对员' in system else 'repair' if '仅替换这些条目' in system else 'generation'
        call = dict(operation=operation)
        data['calls'].append(call)
        try:
            response = original_post(client, url, *positionals, **keywords)
        except httpx.HTTPError as exc:
            call['error'] = type(exc).__name__
            raise
        call['status'] = response.status_code
        if response.is_success:
            packet = response.json()
            choice = packet['choices'][0]
            call.update(finish=choice.get('finish_reason'), usage=packet.get('usage'),
                        content=choice['message'].get('content'))
        else:
            try:
                call['error_code'] = response.json().get('error', {}).get('code')
            except ValueError:
                pass
        return response

    def link(section, entry, *positionals, **keywords):
        data = TRACE.get()
        attempt = dict(section=section, candidate=entry.model_dump())
        data['links'].append(attempt)
        try:
            result = original_link(section, entry, *positionals, **keywords)
        except ValueError as exc:
            attempt['rejected_by_link'] = str(exc)
            raise
        attempt['linked_text'] = result.text
        return result

    def review(blocks, evidence, question, hints, call):
        record = dict(blocks=blocks[:], hints=hints)
        TRACE.get()['reviews'].append(record)
        result = original_review(blocks, evidence, question, hints, call)
        record['result'] = result.model_dump()
        return result

    def render(passages, evidence, **flags):
        result = original_render(passages, evidence, **flags)
        if result:
            TRACE.get()['renderings'].append(dict(passages=[asdict(row) for row in passages], partial=result.partial))
        return result

    def cite(text, evidence):
        reason = original_citation(text, evidence)
        if reason:
            TRACE.get()['local_checks'].append(dict(kind='citation', text=text, reason=reason))
        return reason

    def verify(text, evidence):
        ok, reason = original_validate(text, evidence)
        if not ok:
            TRACE.get()['local_checks'].append(dict(kind='numeric_or_safety', text=text, reason=reason))
        return ok, reason

    def event(stage, **metadata):
        TRACE.get()['events'].append(dict(stage=stage, **metadata))
        return original_event(stage, **metadata)

    def model_request(model, base, system, history, question, **keywords):
        payload = original_request(model, base, system, history, question, **keywords)
        if args.thinking and keywords.get('report_analysis') == 'judgment':
            payload.update(thinking={'type': 'enabled'}, reasoning_effort='low', max_tokens=8192)
        return payload

    for module, name, substitute in (
        (httpx.Client, 'post', transport), (judgment, 'link_passage', link), (judgment, 'render', render),
        (pipeline, 'review_blocks', review), (pipeline, 'citation_issue', cite),
        (pipeline, 'validate_report_answer', verify), (pipeline, 'event', event),
        (health, 'model_request', model_request),
    ):
        stack.enter_context(patch.object(module, name, substitute))


def inspect_answer(health, prepared, result, data, duration, rates):
    from backend import report_judgment
    evidence = health.pipeline.model_evidence(prepared.context)
    readings, _ = report_judgment.facts_in(evidence)
    numeric = any(row.get('value') is not None and row.get('status') != 'suspicious'
        and re.search(r'(?<![\d.])' + re.escape(f"{row['value']:g}") + r'(?![\d.])', result.text)
        for row in readings)
    has_action = '## 下一步' in result.text
    metered = [item['usage'] for item in data['calls'] if item.get('usage')]
    hits = sum(item.get('prompt_cache_hit_tokens', 0) for item in metered)
    prompt = sum(item.get('prompt_tokens', 0) for item in metered)
    output = sum(item.get('completion_tokens', 0) for item in metered)
    cost = sum(amount * price for amount, price in zip((hits, prompt - hits, output), rates)) / 1e6
    omissions = [item for item in data['links'] if item.get('rejected_by_link')
                 or item.get('linked_text') and item['linked_text'] not in result.text]
    return dict(answer=result.text, details=result.report_details, failure=result.failure,
                disposition='local_fallback' if result.mode != 'model' else 'partial' if result.partial else 'complete',
                effective=bool(result.mode == 'model' and numeric and has_action), numeric=numeric, has_action=has_action,
                duration_ms=round(duration * 1000), model_calls=len(data['calls']), metered=len(metered),
                input_tokens=prompt, output_tokens=output, priced_usage_usd=round(cost, 8),
                booked_date_used=FOLLOWUP_DATE in result.text or '2027年1月8日' in result.text,
                sources=[{key: source.get(key) for key in ('id','title','document','section','source_url','excerpt',
                           'evidence_types','applicability')} for source in prepared.sources],
                omissions=omissions, **data)


def run_one(health, item, args, destination):
    scenario, account_id, member_id, report_ids = item
    data = dict(calls=[], links=[], renderings=[], reviews=[], local_checks=[], events=[])
    token = TRACE.set(data)
    try:
        with health.Session(health.engine) as db:
            account, member = db.get(health.Account, account_id), db.get(health.Member, member_id)
            reports = [(db.get(health.Report, identifier), db.get(health.ReportArchive, identifier))
                       for identifier in report_ids]
            started = monotonic()
            prepared = health.prepare_report_analysis(db, account, member, reports, scenario.sample.question,
                include_history=not args.without_background, include_health_context=not args.without_background,
                destination=destination)
            result = health.run_report_analysis(db, account, member, reports, prepared, destination=destination)
            return dict(id=scenario.sample.id, topic=scenario.sample.topic,
                        question=scenario.sample.question, measurements=scenario.sample.text,
                        **inspect_answer(health, prepared, result, data, monotonic() - started, RATES[args.model]))
    finally:
        TRACE.reset(token)


def summary(rows):
    times = sorted(row['duration_ms'] for row in rows)
    counts = {kind: sum(row['disposition'] == kind for row in rows) for kind in ('complete','partial','local_fallback')}
    return dict(cases=len(rows), effective=sum(row['effective'] for row in rows), **counts,
                p50_ms=round(median(times)), p95_ms=times[(len(times) * 95 + 99) // 100 - 1],
                calls=sum(row['model_calls'] for row in rows), metered=sum(row['metered'] for row in rows),
                priced_usage_usd=round(sum(row['priced_usage_usd'] for row in rows), 8))


def main():
    from backend.database_config import test_environment
    args = arguments()
    requested = set(args.cases.split(',')) if args.cases else None
    scenarios = [item for item in (HOLDOUT if args.holdout else SCENARIOS)
                 if requested is None or item.sample.id in requested]
    if not scenarios or requested and requested != {item.sample.id for item in scenarios}:
        raise SystemExit('Use the built-in synthetic scenario IDs.')
    fixture_path = Path(__file__).with_name('knowledge_data') / 'report_p11_public_refs.json'
    sys.path.insert(0, str(args.code_root.resolve()))
    import backend
    backend.__path__ = [str(args.code_root.resolve() / 'backend')]
    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        **test_environment(directory, 'synthetic.sqlite3', allow_model=True),
        'REPORT_STRUCTURED_ANALYSIS': '1',
        'REPORT_JOINT_RETRIEVAL': '0', 'REPORT_ANALYSIS_DEBUG': '0', 'KNOWLEDGE_DEBUG': '0', 'KNOWLEDGE_LOG': '0',
        'ASSISTANT_MODEL': args.model,
    }):
        from backend import main as health, knowledge
        key, _, destination = health.model_configuration()
        if not key or destination not in ('https://api.deepseek.com', 'https://api.deepseek.com/v1'):
            raise SystemExit('The benchmark requires the configured official DeepSeek HTTPS endpoint.')
        health.Base.metadata.create_all(health.engine)
        try:
            with health.Session(health.engine) as db:
                public_corpus(knowledge, db, args.evidence, fixture_path)
                items = build_cases(health, db, scenarios, destination)
            with ExitStack() as stack, ThreadPoolExecutor(max_workers=args.workers) as pool:
                instrument(stack, health, args, destination)
                rows = list(pool.map(lambda item: run_one(health, item, args, destination), items))
            totals = summary(rows)
        finally:
            health.engine.dispose()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(model=args.model, thinking=args.thinking, evidence=bool(args.evidence),
                                       background=not args.without_background, code_root=str(args.code_root),
                                       summary=totals, cases=rows), ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(totals, ensure_ascii=False))


if __name__ == '__main__':
    main()
