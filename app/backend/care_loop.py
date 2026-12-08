"""Shared constraints for the existing plan and follow-up workflows."""

import hashlib
import json
from datetime import date, datetime, time

from backend import health_trends
from backend.indicator_catalog import CATALOG


ACTIONABLE_FOLLOWUPS = ('pending', 'postponed')
LIFESTYLE_KINDS = ('饮食', '运动', '作息')
FOLLOWUP_SOURCE_DEFAULT = '人工登记'
MONITORING_PLAN = {'血糖': '空腹血糖记录', '血脂': '血脂记录', '血压': '血压记录'}
REVIEW_WITH_CLINICIAN = '带本次结果和已有就诊或复查记录，与安排复查的医务人员核对这一结果对原复查目的的影响。'


def digest(snapshot):
    return hashlib.sha256(json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def trend_context(rows, first, last, *, now=None):
    """Return a bounded set of same-condition changes and standalone readings."""
    through = min(now or datetime.now(health_trends.LOCAL_TIME),
                  datetime.combine(last, time.max, health_trends.LOCAL_TIME))
    candidates = [row for row in rows if row.get('data_state') in ('confirmed', 'corrected')]
    groups = health_trends.measurement_groups(candidates, through=through)
    paired_ids = {point['id'] for pair in health_trends.blood_pressure_pairs(
        point for points, _ in groups for point in points) for point in pair}
    eligible = []
    for points, _ in groups:
        points = [point for point in points if point['code'] not in health_trends.PRESSURE or point['id'] in paired_ids]
        observed = [point for point in points if point['date'] >= str(first)]
        if not observed:
            continue
        last_point = observed[-1]
        previous = observed[0] if len(observed) > 1 else next(
            (point for point in reversed(points) if point['date'] < str(first)), None)
        change = health_trends.comparisons(previous, last_point) if previous else None
        change = change if change and change['kind'] == 'comparable' else None
        eligible.append({
            'latest': {**health_trends.chart_point(last_point), 'label': CATALOG[last_point['code']]['name']},
            'comparison': ({'from': health_trends.chart_point(previous), 'delta': change['delta'],
                            'kind': change['kind'], 'policy_version': change['policy_version']} if change else None),
            'in_period': len(observed),
        })
    return sorted(eligible, key=lambda row: (row['latest']['measured_at'], row['latest']['id']), reverse=True)[:8]


def followup_in_period(row, first, last):
    return str(first) <= row['due_date'] <= str(last) or (
        row.get('result_date') and first <= date.fromisoformat(row['result_date']) <= last)


def completed_result_reviews(readings, followups, goals, plans, first, last):
    results = []
    for followup in followups:
        if (followup['state'] != 'done' or followup.get('result_stale') or not followup.get('result_report_id')
                or not str(first) <= (followup.get('result_date') or '') <= str(last)):
            continue
        for raw in readings:
            if raw.get('report_id') != followup['result_report_id'] or raw.get('data_state') not in ('confirmed', 'corrected'):
                continue
            point = health_trends.reading(raw)
            if point is None:
                continue
            low, high, value = point['reference_low'], point['reference_high'], point['value']
            if low is not None and high is not None and low > high:
                continue
            direction = 'below' if low is not None and value < low else 'above' if high is not None and value > high else None
            if not direction:
                continue
            code = point['code']
            linked_goals = [goal['id'] for goal in goals if goal['code'] == code and point['condition_key']
                            and health_trends.condition_key(code, goal['condition']) == point['condition_key']]
            monitoring = MONITORING_PLAN.get(CATALOG[code]['group'])
            linked_plans = [plan['id'] for plan in plans if plan['kind'] == monitoring and plan['start'] <= point['date'] <= plan['end']
                            and (not plan.get('ended_on') or point['date'] <= plan['ended_on'])]
            results.append({'id': f'{followup["id"]}:{point["id"]}', 'followup_id': followup['id'],
                'purpose': followup['title'], 'source_note': followup['source_note'], 'report_id': point['report_id'],
                'measurement_id': point['id'], 'date': point['date'], 'label': CATALOG[code]['name'], 'code': code,
                'value': value, 'unit': point['unit'], 'direction': direction, 'reference_low': low, 'reference_high': high,
                'condition': point['condition'], 'goal_ids': linked_goals, 'monitoring_plan_ids': linked_plans,
                'next_step': REVIEW_WITH_CLINICIAN})
    return sorted(results, key=lambda row: (row['date'], row['measurement_id']), reverse=True)[:8]


def validated_result_focus(clinical, parsed):
    by_id = {row['id']: row for row in (clinical or {}).get('result_reviews', [])}
    focus = parsed.get('followup_focus')
    if not isinstance(focus, dict) or set(focus) != {'id', 'purpose'} or not isinstance(focus['id'], str):
        return None
    result = by_id.get(focus['id'])
    intent = focus.get('purpose')
    if not result or intent not in ('check_context', 'review_goal', 'review_with_clinician'):
        return None
    if intent == 'review_goal' and not result['goal_ids']:
        return None
    messages = {
        'check_context': '核对本次和既往报告的测量条件，并向医生说明采样前的相关变化。',
        'review_goal': '带上已登记的健康目标及本次结果，请照护人员核对目标是否仍适用。',
        'review_with_clinician': REVIEW_WITH_CLINICIAN,
    }
    return {'id': result['id'], 'purpose': intent, 'text': messages[intent]}


def review_basis(context, choice, week):
    if 'source' not in choice:
        return None
    source = choice['source']
    if not isinstance(source, dict) or set(source) != {'kind', 'id'} or type(source['id']) is not int:
        raise ValueError('Invalid review source')
    if not context or choice['action'] != 'review':
        raise ValueError('Review-only context required')
    kind, identifier = source['kind'], source['id']
    if kind == 'goal' and any(row['id'] == identifier and row['changed_date'] >= str(week) for row in context['goals']):
        return '本周登记或更新了健康目标，可核对现有计划是否仍符合该目标。'
    if kind == 'report' and any(row['latest']['report_id'] == identifier for row in context['trend']):
        return '本周有已确认的新报告，可核对现有安排；短期变化不能说明计划效果。'
    if kind == 'followup' and any(row['id'] == identifier and row['state'] in ACTIONABLE_FOLLOWUPS for row in context['followups']):
        return '复查安排仍需跟进，可核对计划时段是否与已登记日期冲突。'
    raise ValueError('Source is not available for this review')
