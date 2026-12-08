"""Bind temporal conclusions to the observations and clinical evidence supplied for this report."""

import re
from typing import Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from backend.clinical_applicability import publication_reviews
from backend.health_trends import PRESSURE
from backend.medical_context import ALIAS_CODES, ANALYTE


VERSION = 'report-time-evidence-v1'
_CN_NUMBERS = dict(zip('零一二两三四五六七八九', (0, 1, 2, 2, 3, 4, 5, 6, 7, 8, 9)))
_NUMBER = r'\d+(?:\.\d+)?|[零一二两三四五六七八九十半]+'
_DATE = re.compile(r'\d{4}[-/]\d{1,2}[-/]\d{1,2}|(?:\d{4}\s*年\s*)?\d{1,2}\s*月\s*\d{1,2}\s*[日号]')
_INTERVAL = re.compile(
    rf'(?<![\d.])(?P<first>{_NUMBER})(?:\s*(?P<first_unit>小时|天|日|周|个月|月|年|hours?|days?|weeks?|months?|years?))?'
    rf'(?:\s*(?:~|～|－|-|–|—|至|到|\bto\b)\s*(?P<last>{_NUMBER}))?\s*'
    r'(?P<unit>小时|天|日|周|个月|月|年|hours?|days?|weeks?|months?|years?)(?![a-z])', re.I)
_SINGLE_INTERVAL = re.compile(rf'(?<![\d.])(?P<first>{_NUMBER})\s*'
                              r'(?P<unit>小时|天|日|周|个月|月|年|hours?|days?|weeks?|months?|years?)(?![a-z])', re.I)
_UNITS = {'小时': 'hour', '天': 'day', '日': 'day', '周': 'week', '个月': 'month', '月': 'month', '年': 'year'}
_REPETITIONS = re.compile(rf'(?<![\d.])(?P<count>{_NUMBER})(?:\s*(?:至|到|[-–—～])\s*(?P<last>{_NUMBER}))?\s*次')
_CADENCE = re.compile(r'每(?:隔)?(?P<period>天|日|周|月|年)')
_CALENDAR_RELATIVE = re.compile(r'下(?:一)?(?:周|月|星期)|明(?:早|晚|天)|本(?:周|月)内')
_CLOCK_WINDOW = re.compile(r'早晚|晨晚|早晨|上午|下午|晚上|晨起|睡前|起床后|餐前|餐后')
_CLOCK_HOUR = re.compile(r'(?<!\d)(?:[01]?\d|2[0-3])(?:\s*[-至–—～]\s*(?:[01]?\d|2[0-3]))?(?:\s*点|:[0-5]\d)(?!\d)')


def number(value):
    if value == '半':
        return 0.5
    if value in _CN_NUMBERS:
        return _CN_NUMBERS[value]
    if '十' in value:
        tens, _, units = value.partition('十')
        if tens in _CN_NUMBERS or not tens:
            if units in _CN_NUMBERS or not units:
                return 10 * _CN_NUMBERS.get(tens, 1) + _CN_NUMBERS.get(units, 0)
    try:
        return float(value)
    except ValueError:
        return None


def unit(value):
    return _UNITS.get(value, value.casefold().removesuffix('s'))


def intervals(text):
    dates = [match.span() for match in _DATE.finditer(text)]
    # Parse ranges before the single-value fallback so the components of
    # "four to six weeks" written with digits do not become separate claims.
    used = []
    for expression in (_INTERVAL, _SINGLE_INTERVAL):
        for match in expression.finditer(text):
            if any(match.start() < last and first < match.end() for first, last in [*dates, *used]):
                continue
            first, last, first_unit = match['first'], match.groupdict().get('last'), match.groupdict().get('first_unit')
            if first_unit and (not last or unit(first_unit) != unit(match['unit'])):
                continue
            amount = number(first)
            end = number(last) if last else amount
            if amount is None or end is None:
                continue
            used.append(match.span())
            yield match.start(), match.group(), (amount, end, unit(match['unit']))


def monitoring_terms(text):
    """Typed quantities of a proposed schedule, separate from the claim's purpose."""
    terms = {duration for _, _, duration in intervals(text)}
    terms.update((1, 1, unit(match['period'])) for match in _CADENCE.finditer(text))
    for match in _REPETITIONS.finditer(text):
        first = number(match['count'])
        last = number(match['last']) if match['last'] else first
        if first is not None and last is not None:
            terms.add((first, last, 'count'))
    terms.update(('calendar', match[0]) for expression in (_DATE, _CALENDAR_RELATIVE) for match in expression.finditer(text))
    terms.update(('clock', match[0]) for match in _CLOCK_HOUR.finditer(text))
    if terms:
        terms.update(('window', match[0]) for match in _CLOCK_WINDOW.finditer(text))
    return terms


def supported_monitoring(claim, evidence, source_ids, *, timing=None, conditional=False):
    terms = monitoring_terms(claim if timing is None else timing)
    if not terms:
        return True
    sources = {item['id']: item for item in evidence.get('医学依据', ())}
    return any(terms <= monitoring_terms(sources[row['source']].get('excerpt') or '')
               for row in publication_reviews(evidence, source_ids, 'followup', indicators=indicator_codes(claim),
                                              conditional=conditional))


class Use(BaseModel):
    model_config = ConfigDict(extra='ignore', strict=True)
    kind: Literal['observation', 'context', 'personal_followup', 'conditional_followup', 'unsupported']
    source: str | list[str] | None = None
    block: int | None = Field(default=None, validation_alias=AliasChoices('block', 'paragraph'))
    slot: int | None = None


class Scope(BaseModel):
    model_config = ConfigDict(extra='ignore', strict=True)
    kind: Literal['none', 'observed_only', 'unsupported']
    quote: str | None = None
    block: int | None = Field(default=None, validation_alias=AliasChoices('block', 'paragraph'))


def inventory(blocks, sentences):
    return [(index, claim, phrase, duration) for index, block in enumerate(blocks) for claim in sentences(block)
            for _, phrase, duration in sorted(intervals(claim))]


def indicator_codes(claim):
    codes = {'lpa' if code in ('lpa_mg_l', 'lpa_nmol') else code
             for name in ANALYTE.finditer(claim) for code in ALIAS_CODES.get(name[0].casefold(), ())}
    if '血压' in claim and not codes.intersection(PRESSURE):
        codes.update(PRESSURE)
    return codes


def duration_supported(use, duration, claim, evidence, cited_ids):
    source_ids = [use.source] if isinstance(use.source, str) else use.source or []
    if len(source_ids) != 1:
        return False
    source = next((item for item in evidence.get('医学依据', ())
                   if item['id'] == source_ids[0] and item['id'] in cited_ids(claim)), None)
    if not source or duration not in {value for _, _, value in intervals(source.get('excerpt', ''))}:
        return False
    return supported_monitoring(claim, evidence, source_ids, conditional=use.kind == 'conditional_followup')


def bind_reviews(checks, size, field):
    if len(checks) == size and all(getattr(check, field) is None for check in checks):
        return dict(enumerate(checks))
    keyed = {}
    duplicates = set()
    for check in checks:
        key = getattr(check, field)
        if key is None or not 0 <= key < size:
            continue
        if key in keyed:
            duplicates.add(key)
        keyed[key] = check
    return {key: check for key, check in keyed.items() if key not in duplicates}


def findings(review, blocks, evidence, entries, cited_ids):
    scopes = bind_reviews(review.observation_scope, len(blocks), 'block')
    uses = bind_reviews(review.time_checks, len(entries), 'slot')
    if len(review.observation_scope) == len(blocks) and len(scopes) != len(blocks):
        for index in set(range(len(blocks))) - set(scopes):
            yield (index, '观测范围核对的段落编号重复或无效。', None)
    for index, scope in scopes.items():
        if scope.kind == 'unsupported':
            yield (index, '该结论超出实际测量覆盖范围或把未知的测量方法当作已核实。'
                   '请改为有观察日期和测量条件的描述，保留可核实的比较。', scope.quote)
    for slot, (index, claim, phrase, duration) in enumerate(entries):
        use = uses.get(slot)
        if use is None or use.block not in (None, index):
            yield (index, '这处时间表达尚未与正确的段落和证据核对。', claim)
            continue
        if use.kind == 'unsupported' or (use.kind.endswith('followup')
                and not duration_supported(use, duration, claim, evidence, cited_ids)):
            yield (index, '该时间表述缺少匹配的原文、复查用途审核或个人适用条件。'
                   '保留复查目的、已有安排、测量条件和需要确认的信息。', phrase)
