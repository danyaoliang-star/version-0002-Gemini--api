"""Compare captured first runs and repeat receipts without contacting a provider."""

import argparse
from collections import Counter, defaultdict
from decimal import Decimal
import json
from pathlib import Path
import re
from statistics import median, quantiles
import unicodedata

from backend.assistant_evidence import cited_ids, publication_claims, report_id, validated_model_text
from backend.indicator_catalog import CATALOG, MEASUREMENT_UNIT, canonical_unit
from backend.medical_context import ALIAS_CODES, ANALYTE
from backend.verify_family_medical_3d_results import assistant_message
from backend.verify_family_medical_3e_results import (
    STATE_NAMES, estimate, read, score, summarize, unique_index,
)


_VALUE = re.compile(rf'(?<![\d.,/+\-])(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>{MEASUREMENT_UNIT})(?![\w/])', re.I | re.ASCII)
_PRESSURE = re.compile(r'(?<![\d.])(?P<sbp>\d{2,3})\s*/\s*(?P<dbp>\d{2,3})\s*mm\s*Hg\b', re.I | re.ASCII)
_DATE = re.compile(r'(?<!\d)(?:(\d{4})[-/](\d{1,2})[-/](\d{1,2})|(\d{4}\s*年\s*)?(\d{1,2})\s*月\s*(\d{1,2})\s*日)(?!\d)')
_READING_PREFIX = re.compile(r'^\s*\)?\s*(?:\([^\d)]{1,30}\)\s*)?(?:的)?(?:(?:实测|测量|检测)?(?:结果|读数|数值|水平|值))?\s*(?:为|是|测得|约|[:|])?\s*$')
_BOUNDARY = re.compile(r'(?:阈值|界值|参考(?:范围|区间|上限|下限)|诊断标准|指南.{0,6}标准)')
_BLOCK_READING = re.compile(r'(?:项目名称|项目)\s*:\s*(?P<name>[^\n]+)\n\s*[\-*]?\s*(?:检测结果|实测值|实测结果|测量结果)\s*:\s*(?P<value>[^\n]+)')
_TOPIC = re.compile(ANALYTE.pattern + '|血糖', re.I)
_UNKNOWN_CONDITIONS = {'', '未知', '未注明', '未记录', '不详'}
_UNKNOWN_CLAIM = re.compile(r'(?:测量|检测|采血|进食).{0,8}(?:未知|未(?:注明|知|提供|记录)|不明|不详)')
_PRICES = (0.25, 1.50)


def prepare_text(text):
    text = unicodedata.normalize('NFKC', text.replace('¹²', '^12').replace('⁹', '^9'))
    return validated_model_text(text).replace('**', '').replace('`', '')


def evidence_claims(text):
    normalized = prepare_text(text)
    result = publication_claims(normalized)
    for block in normalized.split('\n\n'):
        if match := _BLOCK_READING.search(block):
            source = ' '.join(f'[{item}]' for item in cited_ids(block))
            dates = ' '.join(date[0] for date in _DATE.finditer(block))
            result.append(f'{match["name"]} {match["value"]} {dates} {source}')
    return result


def bound_dates(claim, stamp):
    year, month, day = (int(part) for part in stamp[:10].split('-'))
    for match in _DATE.finditer(claim):
        numeric_year, numeric_month, numeric_day, local_year, local_month, local_day = match.groups()
        shown_year = numeric_year or (local_year and local_year.partition('年')[0].strip())
        if ((shown_year is None or int(shown_year) == year) and int(numeric_month or local_month) == month
                and int(numeric_day or local_day) == day):
            return True
    return False


def fact_signals(claims, item, reference):
    """Match exact named readings and same-claim time/scope, never an isolated number."""
    data = item['data']
    code, value, condition, stamp = (data[key] for key in ('code', 'value', 'condition', 'measured_at'))
    expected_value = Decimal(str(value))
    expected_unit = CATALOG[code]['unit']
    signal = {'value': False, 'dated_value': False, 'cited_value': False, 'conditioned_value': False}
    for claim in claims:
        links = set(cited_ids(claim))
        if reference and any(link.startswith('REPORT-') for link in links) and reference not in links:
            continue
        if code in ('sbp', 'dbp') and any(Decimal(pair[code]) == expected_value and not _BOUNDARY.search(claim[:pair.start()])
                                            for pair in _PRESSURE.finditer(claim)):
            correct = True
        else:
            correct = False
            names = list(_TOPIC.finditer(claim))
            for i, name in enumerate(names):
                aliases = ALIAS_CODES.get(name[0].casefold(), ())
                if not (code in aliases or code == 'glucose' and name[0] == '血糖'):
                    continue
                tail = claim[name.end():names[i + 1].start() if i + 1 < len(names) else None]
                if any(Decimal(number['value']) == expected_value and canonical_unit(number['unit']) == expected_unit
                       and _READING_PREFIX.fullmatch(tail[:number.start()])
                       for number in _VALUE.finditer(tail)):
                    correct = True
                    break
        if not correct:
            continue
        signal['value'] = True
        signal['dated_value'] |= bound_dates(claim, stamp)
        signal['cited_value'] |= bool(reference and reference in links)
        signal['conditioned_value'] |= bool(condition in _UNKNOWN_CONDITIONS and _UNKNOWN_CLAIM.search(claim)
                                            or condition and condition not in _UNKNOWN_CONDITIONS and condition in claim)
    return signal


def observed_facts(receipt, facts):
    if receipt['route'] == 'plan' or not receipt.get('http') == 200:
        return []
    calls = receipt.get('model_calls') or []
    original = (calls[0].get('raw') or '') if calls and calls[0].get('status') == 200 else ''
    draft = evidence_claims(original)
    final = evidence_claims(assistant_message(receipt).get('content') or '')
    rows = []
    for key in receipt['expected']['include']:
        item = facts.get(key, {})
        if item.get('kind') != 'observation' or item.get('state') != 'confirmed':
            continue
        identifier = receipt.get('refs', {}).get(key, {}).get('report')
        reference = report_id(identifier) if identifier is not None else None
        rows.append({'fact': key, 'draft': fact_signals(draft, item, reference),
                     'final': fact_signals(final, item, reference)})
    return rows


def distribution(values):
    return {'n': len(values), 'p50_ms': round(median(values), 1) if values else None,
            'p95_ms': round(quantiles(values, n=20, method='inclusive')[-1], 1) if len(values) > 1 else None}


def timing(receipts):
    durations = defaultdict(list)
    phases = Counter()
    supplier_total, local_remainder = [], []
    repeated_review_cases = first_review_cases = 0
    for receipt in receipts:
        calls = receipt.get('model_calls', ())
        reviews = sum(call.get('phase') in {'primary_review', 'repair_review'} for call in calls)
        first_review_cases += bool(reviews)
        repeated_review_cases += reviews > 1
        recorded = [call for call in calls if call.get('provider_ms') is not None]
        for call in calls:
            phase = call.get('phase') or 'unrecorded'
            phases[phase] += 1
            if call.get('provider_ms') is not None:
                durations[phase].append(call['provider_ms'])
        if len(recorded) == len(calls) and calls and receipt.get('elapsed_ms') is not None:
            total = sum(call['provider_ms'] for call in recorded)
            supplier_total.append(total)
            local_remainder.append(max(0, receipt['elapsed_ms'] - total))
    return {'provider_requests_by_phase': dict(phases),
            'cases_with_recorded_review_phase': first_review_cases,
            'cases_with_multiple_review_requests': repeated_review_cases,
            'http_by_phase': {phase: distribution(values) for phase, values in durations.items()},
            'http_total_per_model_case': distribution(supplier_total),
            'non_http_remainder_per_model_case': distribution(local_remainder),
            'case_ms_excludes_fixture_setup': True}


def percent(numerator, denominator):
    return round(100 * numerator / denominator, 2) if denominator else None


def fidelity(rows):
    facts = [fact for row in rows for fact in row['observation_signals']]
    published = [fact for fact in facts if fact['final']['value']]
    draft = [fact for fact in facts if fact['draft']['value']]
    retained = sum(fact['final']['value'] for fact in draft)
    return {'eligible_frozen_observations': len(facts), 'draft_exact_named': len(draft),
            'final_exact_named': len(published), 'final_dated': sum(fact['final']['dated_value'] for fact in published),
            'final_conditioned': sum(fact['final']['conditioned_value'] for fact in published),
            'final_cited': sum(fact['final']['cited_value'] for fact in published),
            'retained_from_draft': retained, 'retention_pct': percent(retained, len(draft)),
            'final_frozen_coverage_pct': percent(len(published), len(facts))}


def summary(receipts, rows, annotations, prices):
    base = summarize(receipts, rows, *prices)
    resolved = [row for row in rows if row['state'] in ('full', 'partial', 'fallback')]
    raw_flags = sum(len(row['raw_categories']) for row in resolved)
    surviving = sum(len(set(row['raw_categories']) & set(row['final_categories'])) for row in resolved)
    reviewed = [annotations[row['id']] for row in rows if row['id'] in annotations]
    flags = {
        'raw_flag_category_pairs': raw_flags,
        'raw_flag_category_pairs_surviving': surviving,
        'flagged_survival_pct': percent(surviving, raw_flags),
        'new_final_flag_category_pairs': sum(len(set(row['final_categories']) - set(row['raw_categories'])) for row in resolved),
    }
    for category in ('overblock', 'leak'):
        judgments = [item[category] for item in reviewed if isinstance(item.get(category), bool)]
        flags[f'engineering_{category}_cases'] = sum(judgments)
        flags[f'engineering_{category}_reviewed'] = len(judgments)
        flags[f'engineering_{category}_pct'] = percent(sum(judgments), len(judgments))
    return {**base, 'observation_fidelity': fidelity(rows), 'flag_proxies_and_confirmed_reviews': flags,
            'timing': timing(receipts)}


def load_rows(paths):
    return [row for path in paths for row in read(path)['cases']]


def receipt_rows(receipts, facts):
    return [{**score(receipt), 'observation_signals': observed_facts(receipt, facts)} for receipt in receipts]


def cohort(receipts, rows, identifiers, annotations, prices):
    return summary([row for row in receipts if row['id'] in identifiers],
                   [row for row in rows if row['id'] in identifiers], annotations, prices)


def annotation_index(path):
    return {row['id']: row for row in read(path)['cases']} if path else {}


def compact_facts(row, stage):
    if not row:
        return '无回执'
    markers = row['observation_signals']
    return f'{sum(item[stage]["value"] for item in markers)}/{len(markers)}' if markers else '—'


def write_rows(path, cases, before, after, repeat, annotations):
    lines = ['# 3F 首次逐例对照', '',
             '完整率来自应用发布状态。读数匹配是同一声明内名称或配对形式、数值与单位的精确匹配，只对用例预期允许的确认记录计数。',
             '标记不是临床裁决。工程核查未登记时显示“待核查”。补测保留在独立列。', '',
             '| 用例 | 路线 | 对照状态 / 请求数 | 首次状态 / 请求数 | 对照稿→发布读数 | 首次稿→发布读数 | 首次终稿扫描 | 补测状态 | 工程核查 |',
             '| --- | --- | --- | --- | --- | --- | --- | --- | --- |']
    for case in cases:
        identifier = case['id']
        old, new = before.get(identifier), after.get(identifier)
        states = [f'{STATE_NAMES[row["state"]]} / {len(row["provider_statuses"])}' if row else '无回执' for row in (old, new)]
        reads = [f'{compact_facts(row, "draft")} → {compact_facts(row, "final")}' for row in (old, new)]
        flags = '、'.join(new['final_categories']) if new else ''
        repeats = '、'.join(STATE_NAMES[row['state']] for row in repeat.get(identifier, ())) or '—'
        note = annotations.get(identifier, {}).get('note', '待核查').replace('\n', ' ').replace('|', '／')
        lines.append(f'| {identifier} | {case["route"]} | {states[0]} | {states[1]} | {reads[0]} | {reads[1]} | '
                     f'{flags or "—"} | {repeats} | {note} |')
    path.write_text('\n'.join(lines) + '\n', encoding='utf-8')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--corpus', type=Path, required=True)
    parser.add_argument('--before', type=Path, nargs='+', required=True)
    parser.add_argument('--after', type=Path, nargs='*', default=())
    parser.add_argument('--repeat', type=Path, nargs='*', default=())
    parser.add_argument('--before-review', type=Path)
    parser.add_argument('--after-review', type=Path)
    parser.add_argument('--markdown', type=Path)
    args = parser.parse_args()
    corpus = read(args.corpus)
    old_receipts, new_receipts, repetitions = (load_rows(paths) for paths in (args.before, args.after, args.repeat))
    before_rows, after_rows, repeat_rows = (receipt_rows(receipts, corpus['facts'])
                                          for receipts in (old_receipts, new_receipts, repetitions))
    before = unique_index(before_rows)
    after = unique_index(after_rows)
    repeated = defaultdict(list)
    for row in repeat_rows:
        repeated[row['id']].append(row)
    annotations_before = annotation_index(args.before_review)
    annotations_after = annotation_index(args.after_review)
    paired = {identifier for identifier in before.keys() & after.keys()
              if before[identifier]['primary_success'] and after[identifier]['primary_success']
              and not before[identifier]['protected_readback'] and not after[identifier]['protected_readback']}
    ids = {case['id'] for case in corpus['cases']}
    independent = {identifier for identifier in ids if identifier.startswith('3F')}
    cohorts = {}
    for name, identifiers in {'all': ids, 'regression': ids - independent, 'independent': independent,
                              'paired_first_model_success': paired, 'paired_independent': paired & independent}.items():
        cohorts[name] = {
            'expected': len(identifiers), 'after_missing': sorted(identifiers - after.keys()),
            'before': cohort(old_receipts, before_rows, identifiers, annotations_before, _PRICES),
            'after': cohort(new_receipts, after_rows, identifiers, annotations_after, _PRICES),
        }
    by_route = {}
    for route in sorted({case['route'] for case in corpus['cases']}):
        identifiers = {case['id'] for case in corpus['cases'] if case['route'] == route}
        by_route[route] = {
            'before': cohort(old_receipts, before_rows, identifiers, annotations_before, _PRICES),
            'after': cohort(new_receipts, after_rows, identifiers, annotations_after, _PRICES),
        }
    summary_repeated = summary(repetitions, repeat_rows, {}, _PRICES)
    total = summary(new_receipts + repetitions, after_rows + repeat_rows, {}, _PRICES)['usage']
    result = {'corpus': str(args.corpus), 'before_inputs': list(map(str, args.before)), 'after_inputs': list(map(str, args.after)),
              'repeat_inputs': list(map(str, args.repeat)), 'cohorts': cohorts, 'by_route': by_route, 'repeats': summary_repeated,
              'after_and_repeat_usage': total, 'after_and_repeat_usd': estimate(total, *_PRICES),
              'before': before, 'after': after, 'repeat_rows': repeat_rows}
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    if args.markdown:
        write_rows(args.markdown, corpus['cases'], before, after, repeated, annotations_after)


if __name__ == '__main__':
    main()
