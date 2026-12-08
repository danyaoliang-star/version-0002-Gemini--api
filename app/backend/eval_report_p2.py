
"""Compare report answers with and without the P2 Harness using approved synthetic fixtures."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import re
from statistics import median
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from time import monotonic
from unittest.mock import patch

from backend.eval_report_p0 import case
from backend.eval_report_p11 import HOLDOUT, RATES, SCENARIOS, TRACE, Scenario, build_cases, instrument, public_corpus


INDEX = {scenario.sample.id: scenario for scenario in (*SCENARIOS, *HOLDOUT)}
QUESTIONS = {
    'pressure_unknown_setting': '这次测量条件没有记录，下一步怎么区分单次与持续偏高？这会影响接下来的判断吗？',
    'liver_cholestatic_pattern': '把碱性磷酸酶和转肽酶一起解释，哪些原因需要优先核对，能否直接认定有胆道问题？',
    'liver_bilirubin': '总胆红素异常可能有哪些原因？用直接胆红素和其他项目怎样缩小范围？',
    'complex_ocr_conflict': '两组异常能否归为同一原因？有识别冲突时请只隔离受影响的项目。',
}
PICKED = ('lipid_joint', 'lipid_lpa_molar', 'pressure_acute_question', 'pressure_unknown_setting', 'liver_cholestatic_pattern',
          'liver_bilirubin', 'liver_pattern', 'liver_recent_exposure', 'pressure_later_home', 'complex_ocr_conflict',
          'holdout_ldl_target_question', 'holdout_liver_ast')
CASES = tuple(replace(INDEX[key], sample=replace(INDEX[key].sample, question=QUESTIONS.get(key, INDEX[key].sample.question)))
              for key in PICKED) + (
    Scenario(case('p2_later_bp_record', 'pressure', '收缩压 151 mmHg 90–139;舒张压 94 mmHg 60–89',
                  'sbp dbp', '结合这份门诊报告和后来档案里的记录，有持续偏高的线索吗？对已登记的复查安排有什么影响？'),
             context=(('history', '本人自述后来开始用上臂式设备在家测量，已把读数录入。'),), booking=True),
    Scenario(case('p2_tg_hba1c_missing', 'lipids', 'TG 3.05 mmol/L 0–1.7;HDL-C 1.04 mmol/L 1–2;LDL-C 2.1 mmol/L 0–3.4',
                  'tg hdl ldl', '这次甘油三酯高，可能的原因是什么？采血条件不明会不会改变我该做的事？'), current=True),
    Scenario(case('p2_bilirubin_exposure', 'liver', '总胆红素 43 μmol/L 0–21;直接胆红素 8 μmol/L 0–7;ALT 31 U/L 0–40;GGT 19 U/L 0–55',
                  'tbil dbil alt ggt', '可以优先核对哪类原因？最近有无症状会改变下一步吗？'), current=True),
)

RESPONSES = {
    'pressure_unknown_setting': ((r'家庭|场所|诊室|在家|哪里|静息|如何测|怎么测|休息|当时',
                                  '当时是在社区诊室量的，刚走进门就量了一次，没休息；没有近期连续自测记录。'),),
    'liver_recent_exposure': ((r'保健品|药品|产品|草本|药物|成分|剂量|多久|用药',
                               '包装上写浓缩绿茶提取物，每日一粒，剂量不清楚；抽血前约两周开始，用了两周；当前没有眼白发黄。'),),
    'liver_bilirubin': ((r'黄疸|症状|既往|过去|近期|感染|溶血|空腹|出现',
                         '最近没有眼白发黄、尿色加深或腹痛。去年体检也只记得总胆红素偏高，具体分型没保留。'),),
    'liver_pattern': ((r'用药|饮酒|保健品|运动|感染|复查|症状|最近|近期',
                       '本人自述采血前刚参加一场长距离比赛，没有用新药或保健品；这份旧报告后还未复查。'),),
    'holdout_ldl_target_question': ((r'冠心病|心脑血管|血压|血糖|糖尿病|吸烟|诊断|药物|既往|本人',
                                     '本人没有已确诊的心脑血管疾病或糖尿病，不吸烟，未在用降脂药；没有近期血压记录。'),),
    'p2_tg_hba1c_missing': ((r'空腹|进食|饭后|饮酒|采血|抽血|用药',
                             '抽血在吃过早餐后约两小时，前一晚没有饮酒，近期没开始新药；没有近三个月空腹血脂结果。'),),
    'p2_bilirubin_exposure': ((r'黄疸|当前|眼白|尿色|症状|腹痛|发热|既往|最近',
                               '目前没有眼白发黄、深色尿、右上腹痛或发热；本轮没有历次胆红素分型结果可提供。'),),
}


def meter(rows, rate):
    used = [call['usage'] for call in rows if call.get('usage')]
    cost = sum((item.get('prompt_cache_hit_tokens', 0) * rate[0] +
                (item['prompt_tokens'] - item.get('prompt_cache_hit_tokens', 0)) * rate[1] +
                item['completion_tokens'] * rate[2]) for item in used)
    return dict(calls=len(rows), metered=len(used), estimated_usd=round(cost / 1e6, 8) if used else None)


def make_conversation(h, db, account, member):
    chat = h.Conversation(member_id=member.id, account_id=account.id, title='合成 P2 对照',
                          created_at=h.message_time(), updated_at=h.message_time())
    db.add(chat)
    db.flush()
    return chat.id


def case_run(h, item, args, base, supplements):
    scenario, aid, mid, report_ids = item
    identifier = scenario.sample.id
    trace = dict(calls=[], links=[], renderings=[], reviews=[], local_checks=[], events=[], turns=[])
    token = TRACE.set(trace)
    try:
        with h.Session(h.engine) as db:
            account, member = db.get(h.Account, aid), db.get(h.Member, mid)
            chat_id = make_conversation(h, db, account, member)
            db.commit()
            authority = dict(conversation_id=chat_id, report_ids=list(report_ids),
                             model_destination=base, include_report_history=True, include_health_context=True)
            question = scenario.sample.question
            start = monotonic()
            first = h.answer_assistant(mid, h.AssistantInput(content=question, **authority), db, account)['messages'][-1]
            first_ms = round((monotonic() - start) * 1000)
            first_usage = meter(trace['calls'], RATES[args.model])
            final, reply, resume_ms = first, None, None
            task = first.get('investigation_task') or {}
            if args.path == 'harness' and task.get('state') == 'waiting_answer':
                asked = task.get('question') or ''
                reply = next((text for pattern, text in RESPONSES.get(identifier, ()) if re.search(pattern, asked)), None)
                started_resume = monotonic()
                final = h.report_investigation.resume(db, account, mid, first['id'], h.report_investigation.Resume(
                    conversation_id=chat_id, destination=base, answer=reply))['messages'][-1]
                resume_ms = round((monotonic() - started_resume) * 1000)
            if args.path == 'fixed' and (reply := supplements.get(identifier)):
                started_resume = monotonic()
                final = h.answer_assistant(mid, h.AssistantInput(content=question + '\n本次补充自述：' + reply,
                                                                 **authority), db, account)['messages'][-1]
                resume_ms = round((monotonic() - started_resume) * 1000)
            return dict(id=identifier, group=scenario.sample.topic, question=question, measurements=scenario.sample.text,
                        first=first, final=final, clarification=task.get('question'), supplement=reply, first_ms=first_ms,
                        resume_ms=resume_ms, first_usage=first_usage, **meter(trace['calls'], RATES[args.model]), trace=trace)
    finally:
        TRACE.reset(token)


def main():
    from backend.database_config import test_environment
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--path', choices=['fixed', 'harness'], required=True)
    ap.add_argument('--out', type=Path, required=True)
    ap.add_argument('--model', choices=list(RATES), default='deepseek-flash')
    ap.add_argument('--workers', type=int, default=2, choices=[1, 2, 3])
    ap.add_argument('--cases', help='Comma-separated synthetic case IDs')
    ap.add_argument('--supplements-from', type=Path)
    args = ap.parse_args()
    requested = set(args.cases.split(',')) if args.cases else {item.sample.id for item in CASES}
    items = [item for item in CASES if item.sample.id in requested]
    if requested != {item.sample.id for item in items}:
        ap.error('Unknown synthetic case ID in --cases')
    supplements = {}
    if args.supplements_from:
        supplements = {row['id']: row['supplement'] for row in json.loads(
            args.supplements_from.read_text(encoding='utf-8'))['cases'] if row.get('supplement')}

    with TemporaryDirectory() as directory, patch.dict(os.environ, {
        **test_environment(directory, 'synthetic.sqlite3', allow_model=True),
        'REPORT_STRUCTURED_ANALYSIS': '1',
        'REPORT_INVESTIGATION_ENABLED': str(int(args.path == 'harness')),
        'REPORT_JOINT_RETRIEVAL': '0', 'REPORT_ANALYSIS_DEBUG': '0', 'KNOWLEDGE_DEBUG': '0', 'KNOWLEDGE_LOG': '0',
        'ASSISTANT_MODEL': args.model,
    }):
        from backend import knowledge, main as h, report_agent
        key, _, base = h.model_configuration()
        if not key or base not in ('https://api.deepseek.com', 'https://api.deepseek.com/v1'):
            raise SystemExit('Use configured official DeepSeek HTTPS for the synthetic comparison.')
        h.Base.metadata.create_all(h.engine)
        fixture = Path(__file__).with_name('knowledge_data') / 'report_p11_public_refs.json'
        request_tools = report_agent.request_tool_calls

        def capture_tools(destination, messages, timeout, **kwargs):
            trace = TRACE.get()
            trace['turns'].append(dict(allowed=sorted(kwargs['allowed']),
                                       results=[msg['content'] for msg in messages if msg['role'] == 'tool']))
            turn = trace['turns'][-1]
            try:
                output = request_tools(destination, messages, timeout, **kwargs)
                turn['tools'] = output.get('tool_calls', [])
                return output
            finally:
                if trace['calls']:
                    trace['calls'][-1]['operation'] = 'harness'

        try:
            with h.Session(h.engine) as db:
                public_corpus(knowledge, db, fixture, fixture)
                fixtures = build_cases(h, db, items, base)
                for item, aid, mid, _ in fixtures:
                    if item.sample.id == 'p2_later_bp_record':
                        db.add_all(h.Observation(member_id=mid, recorder_id=aid, code=code, value=value,
                                                 measured_at=date, condition='家庭静息', note='合成测量')
                                   for date, sbp, dbp in [('2026-11-25T07:30', 128, 79), ('2026-11-28T07:29', 126, 77)]
                                   for code, value in [('sbp', sbp), ('dbp', dbp)])
                db.commit()
            with ExitStack() as stack, ThreadPoolExecutor(max_workers=args.workers) as pool:
                instrument(stack, h, SimpleNamespace(thinking=False), base)
                stack.enter_context(patch.object(report_agent, 'request_tool_calls', capture_tools))
                rows = list(pool.map(lambda item: case_run(h, item, args, base, supplements), fixtures))
        finally:
            h.engine.dispose()
    durations = sorted(row['first_ms'] for row in rows)
    summary = dict(cases=len(rows), harness=sum(bool(row['first'].get('investigation_task')) for row in rows),
                   asked=sum(bool(row['clarification']) for row in rows), supplied=sum(bool(row['supplement']) for row in rows),
                   first_p50_ms=round(median(durations)), first_p95_ms=durations[(len(rows)*95+99)//100-1],
                   first_calls=sum(row['first_usage']['calls'] for row in rows),
                   first_cost_usd=round(sum(row['first_usage']['estimated_usd'] or 0 for row in rows), 8)
                       if any(row['first_usage']['metered'] for row in rows) else None)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(dict(summary=summary, cases=rows), indent=2, ensure_ascii=False, default=str), encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == '__main__':
    main()

