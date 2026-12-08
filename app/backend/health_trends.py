"""Shared measurement comparability and arithmetic. No diagnostic thresholds."""

from collections import defaultdict
from datetime import datetime, timedelta, timezone
from math import isclose
from unicodedata import normalize

from backend.indicator_catalog import CATALOG, normalize_measurement


LOCAL_TIME = timezone(timedelta(hours=8))
POLICY_VERSION = 'measurement-comparability-v1'
UNKNOWN = {'', '未注明', '未知', '报告未注明', '未记录', '未填写', 'unknown', 'unspecified'}
PRESSURE = {'sbp', 'dbp'}
CONDITION_ALIASES = {
    '居家': '家庭', '家庭血压': '家庭', '居家血压': '家庭', '家庭测量': '家庭', '居家测量': '家庭',
    '居家静息': '家庭静息', '诊室血压': '诊室', '诊室测量': '诊室', '动态血压': '动态',
    '空腹采血': '空腹', 'fasting': '空腹',
}
PRESSURE_SCENES = ('家庭', '诊室', '动态', '运动')


def label(value):
    text = ' '.join(normalize('NFKC', str(value or '')).split()).casefold()
    return '' if text in UNKNOWN else text


def condition_key(code, value):
    text = label(value)
    text = CONDITION_ALIASES.get(text, text)
    if code in PRESSURE:
        scene_text = text.replace('居家', '家庭')
        settings = [scene for scene in PRESSURE_SCENES if scene in scene_text]
        if len(settings) != 1 or not scene_text.startswith(settings[0]):
            return ''
    return text


def measurement_time(value):
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp.astimezone(LOCAL_TIME) if stamp.tzinfo else stamp.replace(tzinfo=LOCAL_TIME)


def reading(row, *, through=None):
    """Normalize without changing the underlying archived reading."""
    code = row.get('code')
    state = row.get('data_state', row.get('status', 'confirmed'))
    raw_time = row.get('measured_at') or row.get('date')
    stamp = measurement_time(raw_time)
    if (code not in CATALOG or stamp is None or (through is not None and stamp > through)
            or row.get('analysis_eligible') is False or row.get('quality_issues') or row.get('conflicts_with')
            or state not in ('confirmed', 'corrected', 'ocr')):
        return None
    normalized_code = 'lpa' if code == 'lpa_mg_l' else code
    values = normalize_measurement(normalized_code, row.get('value'), row.get('unit', CATALOG[code]['unit']),
                                   row.get('ref_low', row.get('reference_low')),
                                   row.get('ref_high', row.get('reference_high')))
    if not values or values['value'] is None or values['value'] < 0:
        return None
    if (code in PRESSURE or code == 'weight') and values['value'] == 0:
        return None
    source = row.get('source_type') or ('report' if row.get('report_id') else 'manual')
    condition = condition_key(code, row.get('condition'))
    when = stamp.isoformat(timespec='seconds') if len(raw_time) > 10 else stamp.date().isoformat()
    return {**row, **values, 'code': normalized_code, 'original_code': row.get('original_code', code),
            'measured_at': when, 'date': stamp.date().isoformat(),
            'date_only': len(raw_time) == 10, 'data_state': state, 'source_type': source, 'condition_key': condition,
            'reference_low': values['ref_low'], 'reference_high': values['ref_high'],
            'policy_key': (normalized_code, values['unit'], source, label(row.get('condition')) if not condition else condition,
                           label(row.get('method')), label(row.get('laboratory')))}


def comparison_kind(first, last):
    if first['policy_key'] != last['policy_key']:
        return None
    if first['condition_key']:
        return 'comparable'
    if (first['code'] not in PRESSURE and first['code'] != 'weight' and first['source_type'] == 'report'
            and not label(first.get('condition')) and not label(last.get('condition'))):
        # The printed results can be contrasted. Unknown collection conditions
        # do not establish a longitudinal measurement series.
        return 'recorded_values'
    return None


def comparisons(first, last):
    kind = comparison_kind(first, last)
    if kind is None or first['measured_at'] == last['measured_at']:
        return None
    delta = round(last['value'] - first['value'], 10)
    return {'code': first['code'], 'name': CATALOG[first['code']]['name'], 'unit': first['unit'],
            'from': first, 'to': last, 'delta': delta, 'percent_change': delta / first['value'] * 100 if first['value'] else None,
            'kind': kind, 'condition_limitation': kind != 'comparable',
            'method_limitation': not (label(first.get('method')) and label(last.get('method'))),
            'policy_version': POLICY_VERSION}


def effective_slots(points):
    """Omit conflicting slots. A dated report with no time cannot resolve intraday order."""
    groups = defaultdict(list)
    for point in points:
        groups[point['date']].append(point)
    selected, conflicts = [], []
    for day, rows in sorted(groups.items()):
        slots = defaultdict(list)
        date_only = any(row['date_only'] for row in rows)
        for row in rows:
            slots[day if date_only else row['measured_at']].append(row)
        for _, entries in sorted(slots.items()):
            trusted = [row for row in entries if row['data_state'] != 'ocr']
            candidates = trusted or entries
            chosen = candidates[0]
            if any(not isclose(chosen['value'], row['value'], rel_tol=1e-9, abs_tol=1e-9) for row in candidates[1:]):
                conflicts.extend(row for row in candidates)
            else:
                selected.append(chosen)
    return selected, conflicts


def measurement_groups(rows, *, through=None):
    groups = defaultdict(list)
    for row in rows:
        point = reading(row, through=through)
        if point:
            groups[point['policy_key']].append(point)
    return [effective_slots(points) for points in groups.values()]


def blood_pressure_pairs(points):
    sessions = defaultdict(list)
    for point in points:
        if point['code'] not in PRESSURE:
            continue
        # Two manual rows sharing a timestamp do not prove that they came
        # from the same measurement. The dual-value entry issues a shared ID.
        source = point['source_type']
        session = point.get('measurement_session') if source == 'manual' else (
            point.get('report_id') if source == 'report' else None)
        if session is not None:
            sessions[(source, session, point['measured_at'], point['policy_key'][2:])].append(point)
    return [(upper, lower) for group in sessions.values() if len(group) == 2
            for upper, lower in [sorted(group, key=lambda point: point['code'], reverse=True)]
            if upper['code'] == 'sbp' and lower['code'] == 'dbp' and upper['value'] > lower['value']]


def chart_point(row):
    return {key: row.get(key) for key in ('id', 'code', 'original_code', 'value', 'unit', 'measured_at', 'condition',
            'condition_key', 'report_id', 'source_type', 'data_state', 'method', 'laboratory', 'source_kind')}


def chart_series(points, conflicts=()):
    def change(first, last):
        delta = comparisons(first, last)
        if delta and delta['kind'] == 'comparable':
            return {**delta, 'from': chart_point(first), 'to': chart_point(last)}

    return {'points': [chart_point(row) for row in points], 'conflicts': [chart_point(row) for row in conflicts],
            'change': change(points[0], points[-1]) if len(points) > 1 else None,
            'latest_change': change(points[-2], points[-1]) if len(points) > 1 else None}


def series_payload(rows, *, through=None):
    through = through or datetime.now(LOCAL_TIME)
    metrics = defaultdict(list)
    accepted = []
    for points, conflicts in measurement_groups(rows, through=through):
        metrics[(points or conflicts)[0]['code']].append(chart_series(points, conflicts))
        accepted.extend(points)
    pairs = blood_pressure_pairs(accepted)
    pairs_by_key = defaultdict(list)
    for upper, lower in pairs:
        pairs_by_key[upper['policy_key']].append((upper, lower))
    pressure = []
    for group in pairs_by_key.values():
        group.sort(key=lambda pair: pair[0]['measured_at'])
        change = None
        if len(group) > 1:
            upper = comparisons(group[-2][0], group[-1][0])
            lower = comparisons(group[-2][1], group[-1][1])
            if upper and lower and upper['kind'] == lower['kind'] == 'comparable':
                change = {'upper': upper['delta'], 'lower': lower['delta']}
        pressure.append({'pairs': [{'upper': chart_point(upper), 'lower': chart_point(lower)}
                                   for upper, lower in group], 'latest_change': change})
    if 'lpa' in metrics:
        # Both legacy display choices point to the same canonical mass series.
        metrics['lpa_mg_l'] = metrics['lpa']
    return {'policy_version': POLICY_VERSION, 'metrics': dict(metrics), 'blood_pressure': pressure}


def latest_for_condition(rows, code, condition, *, since, through):
    key = condition_key(code, condition)
    if not key:
        return None
    normalized_code = 'lpa' if code == 'lpa_mg_l' else code
    points = [row for row in rows if row.get('data_state') in ('confirmed', 'corrected')]
    relevant = []
    for usable, conflicts in measurement_groups(points, through=through):
        relevant.extend((point, conflicting) for group, conflicting in ((usable, False), (conflicts, True))
                        for point in group if point['code'] == normalized_code and point['condition_key'] == key
                        and point['date'] >= since)
    if not relevant:
        return None
    latest = max(row['measured_at'] for row, _ in relevant)
    matches = [(point, conflict) for point, conflict in relevant if point['measured_at'] == latest]
    return matches[0][0] if len(matches) == 1 and not matches[0][1] else None
