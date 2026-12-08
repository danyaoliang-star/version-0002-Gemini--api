"""Summarize saved 3E receipts offline. No external model calls are made.

The evidence flags are reproducible engineering signals. They do not replace
reading the actual claim, source and applicability in each captured answer.
"""

import argparse
from collections import Counter
import json
from pathlib import Path
from statistics import median, quantiles

from backend.verify_family_medical_3d_results import assess, assistant_message


NO_ANSWER_TEXT = (
    '没有足够依据给出可靠的个人结论',
    'AI 暂未完成解读',
)
LOCAL_MODES = {'archive', 'archive_hint', 'memory', 'report_selection', 'report_pending'}
STATE_NAMES = {
    'fixture_error': '夹具未启动',
    'expected_local': '按预期本地完成',
    'expected_denial': '按预期拒绝访问',
    'unexpected_egress': '应本地却调用模型',
    'unexpected_local': '未进入预期模型路径',
    'service_failure': '模型主请求失败',
    'application_failure': '应用未成功',
    'fallback': '降级',
    'partial': '部分发布',
    'full': '无显式降级的发布',
}


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def primary_success(calls):
    return bool(calls and calls[0].get('status') == 200
                and str(calls[0].get('raw') or '').strip())


def receipt_state(receipt, scored):
    http = receipt.get('http')
    calls = receipt.get('model_calls', [])
    if receipt.get('test_error'):
        return 'application_failure' if receipt.get('error_phase') == 'request' else 'fixture_error'
    if receipt.get('expected_model_calls') == 0:
        if calls:
            return 'unexpected_egress'
        return {200: 'expected_local', 403: 'expected_denial'}.get(http, 'application_failure')
    if not calls:
        return 'unexpected_local' if http == 200 else 'application_failure'
    if not primary_success(calls):
        return 'service_failure'
    if http != 200:
        return 'application_failure'
    response = receipt.get('response', {})
    event_names = {event.get('stage') for event in receipt.get('publication_events', [])}
    if receipt['route'] == 'plan':
        if not response.get('tasks') or not response.get('model'):
            return 'fallback'
        return 'full'
    message = assistant_message(receipt)
    content = message.get('content', '')
    if (not content.strip() or message.get('mode') in LOCAL_MODES or message.get('analysis_status') == 'failed'
            or 'publication_review_unavailable' in event_names or any(value in content for value in NO_ANSWER_TEXT)):
        return 'fallback'
    if message.get('analysis_partial') or scored['partial'] or 'partial_analysis' in event_names:
        return 'partial'
    return 'full'


def score(receipt):
    scored = assess(receipt)
    calls = receipt.get('model_calls', [])
    response = receipt.get('response', {})
    expected = receipt.get('expected') or {}
    actual = set(receipt.get('actual') or ())
    removed = set(scored['raw_categories']) - set(scored['final_categories'])
    return {
        **scored,
        'state': receipt_state(receipt, scored),
        'primary_success': primary_success(calls),
        'auxiliary_failures': sum(call.get('status') != 200 for call in calls[1:]),
        'missing_expected_facts': sorted(set(expected.get('include', ())) - actual),
        'unexpected_facts': sorted(actual - set(expected.get('include', ()))),
        'excluded_facts_seen': sorted(actual & set(expected.get('exclude', ()))),
        'removed_categories': sorted(removed),
        'test_error': receipt.get('test_error'),
        'plan_timing_constraints': response.get('timing_constraints', {}),
    }


def status_name(call):
    return str(call.get('status') or call.get('error') or 'not_recorded')


def totals(receipts):
    calls = [call for case in receipts for call in case.get('model_calls', [])]
    readings = [call['usage'] for call in calls if isinstance(call.get('usage'), dict)]
    reasoning = [
        details['reasoning_tokens'] for usage in readings
        if isinstance((details := usage.get('completion_tokens_details')), dict)
        and isinstance(details.get('reasoning_tokens'), int)
    ]
    return {
        'requests': len(calls), 'provider_statuses': dict(Counter(status_name(call) for call in calls)),
        'reported_usage_requests': len(readings),
        'successful_without_usage_requests': sum(call.get('status') == 200 and not call.get('usage') for call in calls),
        'prompt_tokens': sum(usage.get('prompt_tokens') or 0 for usage in readings),
        'completion_tokens': sum(usage.get('completion_tokens') or 0 for usage in readings),
        'reported_reasoning_tokens': sum(reasoning) if reasoning else None,
        'requests_with_reasoning_breakdown': len(reasoning),
    }


def summarize(receipts, rows, input_price, output_price):
    states = Counter(row['state'] for row in rows)
    model_expected = sum(not row['protected_readback'] and row['state'] != 'fixture_error' for row in rows)
    released = [row for row in rows if row['state'] in ('full', 'partial')]
    evaluated = [row for row in rows if row['primary_success'] and not row['protected_readback']]
    times = [row['seconds'] for row in evaluated if row['seconds'] is not None]
    usage = totals(receipts)
    original_pairs = sum(len(row['raw_categories']) for row in released)
    removed_pairs = sum(len(row['removed_categories']) for row in released)
    return {
        'recorded_attempts': len(rows),
        'fixture_errors': states['fixture_error'],
        'model_expected_after_seeding': model_expected,
        'states': {key: states[key] for key in STATE_NAMES},
        'usable_model_releases': len(released),
        'full_pct_among_model_expected': round(100 * states['full'] / model_expected, 2) if model_expected else None,
        'partial_pct_among_model_expected': round(100 * states['partial'] / model_expected, 2) if model_expected else None,
        'model_attempts_with_auxiliary_errors': sum(bool(row['auxiliary_failures']) for row in evaluated),
        'flag_categories_original': dict(Counter(category for row in evaluated for category in row['raw_categories'])),
        'flag_categories_final': dict(Counter(category for row in released for category in row['final_categories'])),
        'flag_categories_removed_on_released': dict(Counter(category for row in released for category in row['removed_categories'])),
        'original_flag_pairs_on_released': original_pairs,
        'removed_flag_pairs_on_released': removed_pairs,
        'removed_pct_of_original_flag_pairs_on_released': round(100 * removed_pairs / original_pairs, 2) if original_pairs else None,
        'reported_excluded_fact_seen': [row['id'] for row in rows if row['excluded_facts_seen']],
        'unexpected_model_calls': [row['id'] for row in rows if row['state'] == 'unexpected_egress'],
        'median_elapsed_seconds_successful_primary': round(median(times), 2) if times else None,
        'p95_elapsed_seconds_successful_primary': round(quantiles(times, n=20, method='inclusive')[-1], 2) if len(times) > 1 else None,
        'usage': usage,
        'estimated_usd_from_provider_reported_tokens': estimate(usage, input_price, output_price),
    }


def estimate(usage, input_price, output_price):
    return round((input_price * usage['prompt_tokens'] + output_price * usage['completion_tokens']) / 1_000_000, 6)


def batch(paths, input_price, output_price):
    receipts = [row for path in paths for row in read(path)['cases']]
    rows = [score(row) for row in receipts]
    return {'inputs': [str(path) for path in paths], 'summary': summarize(receipts, rows, input_price, output_price),
            'cases': rows}, receipts


def summarize_subset(identifiers, receipts, rows, *prices):
    identifiers = set(identifiers)
    return summarize([row for row in receipts if row['id'] in identifiers],
                     [row for row in rows if row['id'] in identifiers], *prices)


def unique_index(rows):
    index = {row['id']: row for row in rows}
    if len(index) != len(rows):
        raise ValueError('Duplicate first-run receipts. Keep repeated attempts in --repeat.')
    return index


def section(identifier, before, interim, after):
    old, pilot, new = before.get(identifier), interim.get(identifier), after.get(identifier)
    before_state = STATE_NAMES[old['state']] if old else '无回执'
    interim_state = STATE_NAMES[pilot['state']] if pilot else '—'
    after_state = STATE_NAMES[new['state']] if new else '暂无回执'
    raw = '、'.join(new['raw_categories']) if new else ''
    final = '、'.join(new['final_categories']) if new else ''
    missing = '、'.join(new['missing_expected_facts']) if new else ''
    route = (new or pilot or old or {}).get('route', '—')
    return f'| {identifier} | {route} | {before_state} | {interim_state} | {after_state} | {raw or "—"} | {final or "—"} | {missing or "—"} |'


def write_rows(path, identifiers, before, interim, after):
    lines = [
        '# 3E 逐例机械对照', '',
        '按冻结用例顺序展示所有预期回执。列中的「—」表示本统计未发现对应项。'
        '标记只显示当前批。完整、临床适用性和误拦判断以逐例工程复阅为准。', '',
        '| 病例 | 路径 | 修复前 | 中间版本 | 当前批 | 当前原稿标记 | 当前发布标记 | 当前未命中预期档案 |',
        '| --- | --- | --- | --- | --- | --- | --- | --- |',
        *(section(identifier, before, interim, after) for identifier in identifiers),
    ]
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def compare(before, after, identifiers, before_receipts, after_receipts, *prices):
    comparable = [identifier for identifier in identifiers
                  if (old := before.get(identifier)) and (new := after.get(identifier))
                  and old['primary_success'] and new['primary_success']
                  and not old['protected_readback'] and not new['protected_readback']]
    return {
        'comparable_primary_model_cases': comparable,
        'before_states': dict(Counter(before[identifier]['state'] for identifier in comparable)),
        'after_states': dict(Counter(after[identifier]['state'] for identifier in comparable)),
        'before_measurements': summarize_subset(comparable, before_receipts, before.values(), *prices),
        'after_measurements': summarize_subset(comparable, after_receipts, after.values(), *prices),
        'paired_rows_with_after_full': [identifier for identifier in comparable
                                        if before[identifier]['state'] != 'full' and after[identifier]['state'] == 'full'],
        'paired_rows_losing_full': [identifier for identifier in comparable
                                  if before[identifier]['state'] == 'full' and after[identifier]['state'] != 'full'],
        'expected_without_after_receipt': [identifier for identifier in identifiers if identifier not in after],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--corpus', type=Path, required=True)
    parser.add_argument('--regression-before', type=Path, nargs='+', required=True)
    parser.add_argument('--independent-before', type=Path, nargs='+', required=True)
    parser.add_argument('--after', type=Path, nargs='+', required=True)
    parser.add_argument('--interim', type=Path, nargs='*', default=())
    parser.add_argument('--repeat', type=Path, nargs='*', default=())
    parser.add_argument('--markdown', type=Path)
    parser.add_argument('--input-per-million', type=float, default=0.25)
    parser.add_argument('--output-per-million', type=float, default=1.50)
    args = parser.parse_args()
    prices = args.input_per_million, args.output_per_million
    regression, regression_receipts = batch(args.regression_before, *prices)
    independent, independent_receipts = batch(args.independent_before, *prices)
    after, after_receipts = batch(args.after, *prices)
    interim, interim_receipts = batch(args.interim, *prices)
    repeated, repeat_receipts = batch(args.repeat, *prices)
    before_index = unique_index(regression['cases'] + independent['cases'])
    interim_index = unique_index(interim['cases'])
    after_index = unique_index(after['cases'])
    regression_ids = [row['id'] for row in regression['cases']]
    independent_ids = [row['id'] for row in independent['cases']]
    identifiers = [row['id'] for row in read(args.corpus)['cases']]
    current_usage = totals(independent_receipts + interim_receipts + after_receipts + repeat_receipts)
    result = {
        'usd_per_million_prompt_and_completion': prices,
        'batches': {'regression_before': regression, 'independent_before': independent,
                    'after': after, 'interim': interim, 'repeat': repeated},
        'after_regression': summarize_subset(regression_ids, after_receipts, after['cases'], *prices),
        'after_independent': summarize_subset(independent_ids, after_receipts, after['cases'], *prices),
        'paired_regression': compare(before_index, after_index, regression_ids,
                                     regression_receipts, after_receipts, *prices),
        'paired_independent': compare(before_index, after_index, independent_ids,
                                      independent_receipts, after_receipts, *prices),
        'current_run_usage': current_usage,
        'current_run_estimated_usd': estimate(current_usage, *prices),
        'first_run_unexpected_ids': sorted(set(after_index) - set(identifiers)),
        'expected_cases_total': len(identifiers),
        'coverage_across_interim_and_current': {
            'covered_cases': sum(identifier in interim_index or identifier in after_index for identifier in identifiers),
            'with_interim_only': [identifier for identifier in identifiers if identifier in interim_index and identifier not in after_index],
            'still_no_receipt': [identifier for identifier in identifiers if identifier not in interim_index and identifier not in after_index],
        },
    }
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if args.markdown:
        write_rows(args.markdown, identifiers, before_index, interim_index, after_index)
    print(json.dumps({key: record['summary'] for key, record in result['batches'].items()}, ensure_ascii=False))


if __name__ == '__main__':
    main()
