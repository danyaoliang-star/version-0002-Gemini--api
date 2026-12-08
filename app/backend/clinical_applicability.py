"""Measurement and evidence-use compatibility, without clinical cutoff values."""

from collections import defaultdict
from datetime import datetime
from itertools import pairwise
import re

from backend import health_trends
from backend.indicator_catalog import convert_measurement


VERSION = 'clinical-applicability-v1'
GLUCOSE_CODES = {'glucose', 'fbg'}
PROCEDURE_REFERENCE = 'ADA-2026-DC26-S002-table-2.1'

_CHALLENGE = re.compile(r'ogtt|口服葡萄糖耐量|葡萄糖负荷', re.I)
_TWO_HOURS = re.compile(r'(?<!\d)(?:2(?:小时|\s*h(?:ours?)?(?![a-z]))|120(?:分钟|\s*min(?:utes?)?(?![a-z])))', re.I)
_DOSE = re.compile(r'(?<!\d)75\s*(?:g(?![a-z])|克)', re.I)
_MEAL = re.compile(r'普通餐后|餐后|餐毕|post.?meal|postprandial', re.I)


def glucose_procedure(condition, method=None):
    condition, method = health_trends.label(condition), health_trends.label(method)
    labels = f'{condition} {method}'
    if _CHALLENGE.search(labels):
        if _MEAL.search(condition):
            return None
        return 'ogtt_75g_2h' if _DOSE.search(labels) and _TWO_HOURS.search(labels) else None
    if _MEAL.search(labels):
        return 'ordinary_postmeal'
    if health_trends.condition_key('glucose', condition) == '空腹':
        return 'fasting_glucose'
    return None


def protocol_label(reading):
    if reading.get('code') in GLUCOSE_CODES:
        return glucose_procedure(reading.get('condition'), reading.get('method'))
    return None


def relation(first, last):
    def pair(first_value, last_value):
        if not first_value or not last_value:
            return 'unknown'
        return 'same' if first_value == last_value else 'different'
    return {
        'condition': pair(first['condition_key'], last['condition_key']),
        'method': pair(health_trends.label(first.get('method')), health_trends.label(last.get('method'))),
        'laboratory': pair(health_trends.label(first.get('laboratory')), health_trends.label(last.get('laboratory'))),
    }


def comparison_dimensions(rows):
    by_code = defaultdict(list)
    for row in rows:
        point = health_trends.reading(row, through=datetime.now(health_trends.LOCAL_TIME))
        if point:
            # Glucose may be reported by analyte name or by the fasting panel name. This groups
            # condition metadata for comparison without creating a numeric trend across codes.
            code = 'glucose' if point['code'] in GLUCOSE_CODES else point['code']
            by_code[code].append(point)
    results = []
    for code, points in by_code.items():
        ordered = sorted(points, key=lambda row: row['measured_at'])
        intervals = list(pairwise(ordered))
        if len(ordered) > 2:
            intervals.append((ordered[0], ordered[-1]))
        for first, last in intervals:
            if first['measured_at'] == last['measured_at']:
                continue
            results.append({'code': code, 'observations': [first['id'], last['id']],
                            'dates': [first['date'], last['date']],
                            'report_ids': [point['report_id'] for point in (first, last) if point.get('report_id')],
                            **relation(first, last), 'comparability': health_trends.comparison_kind(first, last)})
    return results


def diagnostic_binding(source_rows, linked_ids, procedure, clinical_use, operator, value, unit):
    matching = [row for row in source_rows if row['source'] in linked_ids and row['purpose'] == 'clinical_threshold'
                and row['scope'] == 'applicable' and row.get('indicator') in GLUCOSE_CODES
                and row.get('procedure') == procedure and row.get('clinical_use') == clinical_use]
    return boundary_supported(matching, value, unit, operator=operator)


def publication_reviews(evidence, linked_ids, purpose, *, indicators=(), measurements=(), conditional=False):
    """Resolve a clinical use against the active, versioned evidence already in this request."""
    available = {row['id'] for row in evidence.get('医学依据', ())} & set(linked_ids)
    scopes = ('applicable', 'conditional') if conditional else ('applicable',)
    return [row for row in evidence.get('临床审核与对照', ())
            if row['source'] in available and row.get('purpose') == purpose and row.get('scope') in scopes
            and (not indicators or row.get('indicator') in indicators)
            and (not measurements or row.get('measurement') in measurements)]


def boundary_supported(reviews, value, unit, *, operator=None):
    for review in reviews:
        spec = review.get('boundary_spec')
        if not spec or operator not in (None, spec['operator']):
            continue
        converted = convert_measurement(review['indicator'], value, unit, spec['unit'])
        if converted is not None and abs(converted - spec['boundary']) <= (0.05 if unit != spec['unit'] else 1e-9):
            return True
    return False
