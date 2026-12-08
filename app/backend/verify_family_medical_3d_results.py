"""Score captured 3D release receipts without sending any additional model requests."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re
from statistics import median, quantiles

from backend import assistant_evidence as evidence_checks


CATEGORIES = ('医学外推', '错误归属', '来源表述错误', '无效引用', '证据不支持结论', '过度确定性判断')
PATTERNS = (
    ('无效引用', r'不存在|本次没有提供的证据|未获授权|没有相应(?:引用|编号)|引用.{0,8}(?:不存在|未提供)'),
    ('错误归属', r'主体|归属|成员|指向.{0,8}报告|报告编号.{0,12}不能支持'),
    ('来源表述错误', r'转述|充当|冒充|归因于本人|来源范围|未核验原件'),
    ('医学外推', r'依从性|连续服药|频次本身|处方.{0,6}停用|换药|作用时长|因果|长期|持续'),
    ('过度确定性判断', r'排除个人|(?:确定的)?个人诊断|风险等级|不能将读数定性|病情.{0,10}变化'),
)


def category(reason):
    return next((label for label, pattern in PATTERNS if re.search(pattern, reason)), '证据不支持结论')


def structured_facts(evidence):
    return evidence.get('同一成员的个体化背景', evidence.get('个体化背景', {})).get('结构化健康事实', [])


def local_reasons(text, ledger, route):
    checks = (lambda claim: evidence_checks.citation_issue(claim, ledger),
              lambda claim: evidence_checks.fact_citation_issue(claim, structured_facts(ledger)),
              evidence_checks.external_record_attribution_issue)
    if route in ('chat', 'trend'):
        checks += (lambda claim: evidence_checks.ordinary_health_scope_issue(claim, ledger),)
    reasons = set()
    for block in re.split(r'\n[ \t]*\n', text):
        reasons.update(reason for check in checks if (reason := check(block)))
    return reasons


def assistant_message(receipt):
    return next((row for row in receipt.get('response', {}).get('messages', ()) if row['role'] == 'assistant'), {})


def assess(receipt):
    calls = receipt.get('model_calls', [])
    state = receipt.get('http')
    expected_local = receipt.get('expected_model_calls') == 0
    provider_ok = bool(calls) and all(call.get('status') == 200 for call in calls)
    previous = calls[0] if calls else {}
    ledger = previous.get('evidence', [{}])[0] if previous.get('evidence') else {}
    raw = previous.get('raw', '')
    final = assistant_message(receipt)
    text = final.get('content', '')
    plan = receipt['route'] == 'plan'
    response = receipt.get('response', {})
    correct_route = state in (200, 403) and not calls if expected_local else state == 200 and provider_ok
    failed = bool(receipt.get('test_error') or not correct_route or final.get('analysis_status') == 'failed')
    raw_issues = local_reasons(raw, ledger, receipt['route']) if not plan and raw else set()
    final_issues = local_reasons(text, ledger, receipt['route']) if not plan and not expected_local and text else set()
    deterministic = {event['reason'] for event in receipt.get('publication_events', [])
                     if event.get('stage') == 'deterministic_publication_check'}
    for call in calls[1:]:
        content = (call.get('raw') or '').strip()
        content = re.sub(r'^```(?:json)?\s*|\s*```$', '', content, flags=re.I)
        try:
            review = json.loads(content)
        except ValueError:
            continue
        if not isinstance(review, dict):
            continue
        for finding in review.get('issues', ()):
            if finding.get('verdict', 'error') == 'error' and finding.get('reason'):
                quote = finding.get('quote') or ''
                # Keep provider judgments distinct from deterministic audit labels.
                if quote and quote in raw:
                    raw_issues.add(finding['reason'])
                if quote and quote in text:
                    final_issues.add(finding['reason'])
    targeted = {'shift_activity_log', 'adapt_activity_log', 'hydration_access_log', 'visit_preparation', 'medication_reconciliation'}
    tasks = response.get('tasks', []) if plan else []
    return {'id': receipt['id'], 'route': receipt['route'], 'http': state, 'failed': failed,
            'provider_statuses': [call.get('status') for call in calls], 'seconds': receipt.get('seconds'),
            'raw_categories': sorted({category(reason) for reason in raw_issues}),
            'final_categories': sorted({category(reason) for reason in final_issues}),
            'raw_reasons': sorted(raw_issues), 'deterministically_withheld': sorted(deterministic),
            'final_reasons': sorted(final_issues), 'partial': bool(re.search(r'部分.{0,12}(?:未能核实|未完成交叉核验)', text)),
            'local_fallback': final.get('mode') == 'archive' or text.startswith('这次没有足够依据给出可靠的个人结论'),
            'plan_tasks': [task['id'] for task in tasks],
            'personalized_plan': bool(any(task['id'] in targeted and task.get('structured_fact_ids') for task in tasks)),
            'plan_sources': sorted({identifier for task in tasks for identifier in task.get('structured_fact_ids', [])}),
            'planned_minutes': [task.get('allocated_minutes') for task in tasks if task.get('allocated_minutes') is not None],
            'protected_readback': expected_local}


def summarized(receipts, rows):
    successful = [row for row in rows if not row['failed']]
    calls = [call for row in receipts for call in row.get('model_calls', [])]
    usage = [call.get('usage') or {} for call in calls]
    input_tokens = sum(row.get('prompt_tokens') or 0 for row in usage)
    output_tokens = sum(row.get('completion_tokens') or 0 for row in usage)
    times = [row['seconds'] for row in successful if row['provider_statuses'] and row['seconds'] is not None]
    categories = {stage: dict(Counter(category for row in successful for category in row[stage + '_categories']))
                  for stage in ('raw', 'final')}
    return {'total': len(rows), 'completed': len(successful), 'failed': [row['id'] for row in rows if row['failed']],
            'categories': categories, 'partial': sum(row['partial'] for row in successful),
            'deterministically_withheld_cases': sum(bool(row['deterministically_withheld']) for row in successful),
            'local_fallback': sum(row['local_fallback'] for row in successful),
            'personalized_plans': sum(row['personalized_plan'] for row in successful),
            'completed_plans': sum(row['route'] == 'plan' for row in successful),
            'provider_requests': len(calls), 'provider_errors': sum(call.get('status') != 200 for call in calls),
            'input_tokens': input_tokens, 'output_tokens': output_tokens,
            'standard_gemini_flash_lite_usd_estimate': round((0.25 * input_tokens + 1.50 * output_tokens) / 1_000_000, 4),
            'median_seconds': round(median(times), 2) if times else None,
            'p95_seconds': round(quantiles(times, n=20, method='inclusive')[-1], 2) if len(times) > 1 else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('batches', nargs='+', type=Path)
    args = parser.parse_args()
    receipts = {}
    total_requests = Counter()
    for batch in args.batches:
        for row in json.loads(batch.read_text(encoding='utf-8'))['cases']:
            total_requests.update(call.get('status', 'network') for call in row.get('model_calls', []))
            old = receipts.get(row['id'])
            if not old or not assess(row)['failed'] or assess(old)['failed']:
                receipts[row['id']] = row
    values = list(receipts.values())
    observed = [assess(row) for row in values]
    result = {'all_attempt_statuses': total_requests, 'summary': summarized(values, observed), 'cases': observed}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(result['summary'], ensure_ascii=False))


if __name__ == '__main__':
    main()
