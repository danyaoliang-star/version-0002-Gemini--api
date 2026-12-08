"""Report generation, evidence review and bounded repair. Logs contain metadata only."""
import json
import asyncio
import logging
import os
import re
import secrets
from datetime import datetime, timezone, timedelta
from dataclasses import dataclass
from contextlib import contextmanager
from contextvars import ContextVar

import anyio
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from typing import Literal

from backend.indicator_catalog import canonical_unit
from backend.medical_context import (
    ALIAS_CODES, ANALYTE, FOLLOWUP_KEY, READING, SAME_DAY_RECHECK, comparison_calculations, matches_value, observation_windows, report_measurements,
    report_near_boundaries, report_non_hdl, rounding_tolerance, validate_report_answer,
)
from backend.report_analysis import report_interpretation_prompt
from backend import clinical_applicability, report_judgment, report_time_support
from backend.assistant_evidence import (CITATION_PROMPT, REPORT_PROVENANCE_GUIDANCE, citation_claims, citation_issue, classified_decision_issue,
                                        cited_ids, external_record_attribution_issue, fact_citation_issue, fact_cited_ids,
                                        FACT_CITATION_PROMPT, observation_readback, publication_claims, reviewed_fragments, sampled_state_issue, trend_claim_issue,
                                        validated_model_text)

_request = ContextVar('report_request', default=None)
DEFAULT_REPORT_QUESTION = '请综合解读这次体检报告的主要发现，并说明相关的健康管理和复查方向。'
MESSAGES = {
    'configuration': '当前未配置医学解读服务。',
    'api_request': '暂时无法连接解读服务，请稍后重试。',
    'api_timeout': '解读服务响应超时，请重新生成。',
    'empty_output': '模型没有返回解读内容，请重新生成。',
    'output_parse': '未收到完整可读的解读，请重新生成。',
    'source_check': '部分解读与报告依据不一致，请重新生成。',
    'medical_safety': '本次建议未通过医学安全核对，请重新生成。',
    'repair_failed': '本次解读未能完成核对，请重新生成。',
    'backend_error': '处理报告时遇到问题，请稍后重试。',
}


@dataclass
class Result:
    text: str
    mode: str
    private: bool = False
    failure: str | None = None
    trace_id: str | None = None
    report_sources: tuple[int, ...] = ()
    report_versions: dict | None = None
    report_details: dict | None = None
    partial: bool = False


def event(stage, **metadata):
    if _request.get() and os.getenv('REPORT_ANALYSIS_DEBUG') == '1':
        logging.getLogger('uvicorn.error').info('medical_report %s', json.dumps(
            dict(trace_id=_request.get(), stage=stage, **metadata), ensure_ascii=False))


class ReportFailure(HTTPException):
    def __init__(self, stage, **metadata):
        self.stage = stage
        event(stage, **metadata)
        super().__init__(502, MESSAGES[stage])


@contextmanager
def trace_request():
    token = _request.set(secrets.token_hex(8))
    try:
        yield _request.get()
    finally:
        _request.reset(token)


_CURRENT_CHEST_PAIN = re.compile(
    r'(?:^|[。！？；，]\s*)(?:我|本人)(?:现在|此刻|目前)(?:正在|还在|有)?'
    r'(?:(?:胸痛|胸口痛)(?=[。！？；，!,?\n]|$)|'
    r'(?:胸口|胸部|胸前)(?:正在|还在|一直|持续)?(?:发紧|胸闷|有?压迫感|被压住)(?=[。！？；，!,?\n]|$))')


def current_report_safety_note(question):
    # Acute Chest Pain Guideline (AHA/ACC, 2021), Patient-Centric Considerations.
    if _CURRENT_CHEST_PAIN.search(question):
        symptom = '胸痛' if re.search(r'胸痛|胸口痛', question) else '胸部不适'
        return f'你提到现在有{symptom}。如果症状仍在发生，或刚出现并伴有不适，请立即联系当地急救，不用先等血压复测或报告解读。\\n\\n'
    return ''


def model_evidence(context):
    """Project the ledger once. Keep source IDs on readings and operands on calculations."""
    result = dict(context)
    # The raw history ledger is local. The request below projects only useful measurement fields.
    result.pop('历史数据疑点', None)
    keys = ('id', 'report_id', 'name', 'value', 'unit', 'date', 'condition', 'reference_low',
            'reference_high', 'lower_open', 'upper_open', 'finding', 'evidence_type', 'status', 'quality_issues', 'conflicts_with', 'method')
    if context.get('解读契约') == report_judgment.VERSION:
        keys += ('code',)

    def compact(row):
        output = {k: row[k] for k in keys if k in row and row[k] is not False and row[k] not in (None, [], '')}
        if row.get('original_unit') and row['original_unit'] != row.get('unit') and row.get('original_value') is not None:
            output['原报告读数'] = {'value': row['original_value'], 'unit': row['original_unit']}
        if row.get('code') in clinical_applicability.GLUCOSE_CODES:
            output['检测方案'] = clinical_applicability.protocol_label(row) or 'unknown'
        return output

    def report(item):
        # Source quality belongs to each measurement. Send a common provenance
        # once for homogeneous reports instead of classifying every line as a warning.
        verified = item['本报告已确认指标']
        verified_codes = {row['code'] for row in verified}
        rows = verified + [row for row in item['OCR指标候选']
                           if row['code'] not in verified_codes or row['status'] == 'suspicious']
        readings = [compact(row) for row in rows]
        result = {k: v for k, v in item.items() if k not in
                  ('本报告已确认指标', 'OCR指标候选', 'OCR与已确认值冲突', '具体数据疑点')}
        sources = {r['evidence_type'] for r in readings}
        if len(sources) == 1:
            result['指标来源'] = sources.pop()
            for r in readings:
                r.pop('evidence_type')
                if r['status'] in ('confirmed', 'ocr'):
                    r.pop('status')
        result['检测结果'] = readings
        if non_hdl := report_non_hdl(item):
            result['计算指标'] = [non_hdl]
        return result

    if '所选报告' in context:
        result['所选报告'] = [report(r) for r in context['所选报告']]
    else:
        result['当前报告'] = report(context['当前报告'])
    result['同一成员的相关历史指标'] = [compact(r) for r in context['同一成员的相关历史指标']]
    if FOLLOWUP_KEY in context:
        result[FOLLOWUP_KEY] = [compact(r) for r in context[FOLLOWUP_KEY]]
    if SAME_DAY_RECHECK in context:
        result[SAME_DAY_RECHECK] = [compact(r) for r in context[SAME_DAY_RECHECK]]
    if '医学依据' in context:
        source_fields = ('id', 'document', 'title', 'section', 'excerpt', 'published_year', 'audience',
                         'applicability', 'indicator_code', 'matched_indicators', 'evidence_types', 'source_review', 'evidence_class',
                         'clinical_decision_reviewed')
        result['医学依据'] = [
            {key: source[key] for key in source_fields if source.get(key)}
            for source in context['医学依据']
        ]
    result['历史变化计算'] = [
        {**{k: v for k, v in c.items() if k not in ('from', 'to')},
         'from': c['from']['id'], 'to': c['to']['id']}
        for c in comparison_calculations(context)]
    result['适用性版本'] = clinical_applicability.VERSION
    result['测量口径核对'] = clinical_applicability.comparison_dimensions(report_measurements(context))
    if context.get('解读契约') != report_judgment.VERSION:
        result['时间证据版本'] = report_time_support.VERSION
        result['实际观测窗口'] = observation_windows(context)
    result['解读日期'] = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
    for selected in result.get('所选报告') or [result['当前报告']]:
        try:
            elapsed = (datetime.fromisoformat(result['解读日期']) -
                       datetime.fromisoformat(selected['报告日期'])).days
        except (ValueError, TypeError, KeyError):
            elapsed = None
        if elapsed is not None and elapsed >= 0:
            selected['报告距解读天数'] = elapsed
            selected['状态解释'] = '历史报告，仅描述当时检测结果' if elapsed >= 365 else '结果对应采集或报告时间'
        else:
            selected['状态解释'] = '报告日期不确定，不能用来判断当前状态或时间趋势'
        for row in selected['检测结果']:
            if row.get('status') == 'suspicious':
                continue
            field = {'低于报告参考范围': 'reference_low', '高于报告参考范围': 'reference_high'}.get(row['finding'])
            if field and row.get(field) is not None:
                bound = row[field]
                row['偏离边界差值'] = round(row['value'] - bound, 6)
                if bound:
                    row['相对边界倍数'] = round(row['value'] / bound, 6)
            if row.get('unit') == 'mg/dL' and row.get('name') == '脂蛋白(a)':
                row['等价质量浓度'] = {'值': round(row['value'] * 10, 6), '单位': 'mg/L', '换算': '1 mg/dL = 10 mg/L'}
            if boundaries := report_near_boundaries(row):
                row['实验室范围内边界提示'] = boundaries
    return result


def review_index(value):
    """A numbered JSON key is the same identifier when copied as a string."""
    return int(value) if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 6 else value


class Finding(BaseModel):
    model_config = ConfigDict(strict=True)
    block: int = Field(ge=0)
    kind: Literal['source_check', 'medical_safety']
    reason: str = Field(min_length=1)
    quote: str | None = None
    claim: int | None = Field(default=None, ge=0)
    verdict: Literal['error', 'supported'] = 'error'

    _review_index = field_validator('block', 'claim', mode='before')(review_index)


class ClinicalUse(BaseModel):
    model_config = ConfigDict(strict=True)
    block: int = Field(ge=0)
    quote: str | None = Field(default=None, min_length=2)
    claim: int | None = Field(default=None, ge=0)
    kind: Literal['population_reference', 'diagnostic_boundary', 'risk_tier', 'followup_interval',
                  'treatment', 'diagnosis', 'exclusion', 'unclassified']

    _review_index = field_validator('block', 'claim', mode='before')(review_index)

    @field_validator('kind', mode='before')
    @classmethod
    def normalize_followup(cls, value):
        return 'followup_interval' if value == 'followup' else value


class Review(BaseModel):
    model_config = ConfigDict(strict=True)
    issues: list[Finding]
    independent: list[int] = Field(default_factory=list)
    observation_scope: list[report_time_support.Scope] = Field(default_factory=list)
    time_checks: list[report_time_support.Use] = Field(default_factory=list)
    clinical_uses: list[ClinicalUse] = Field(default_factory=list)

    @field_validator('independent', mode='before')
    @classmethod
    def normalize_independent_indices(cls, value):
        return [review_index(index) for index in value] if isinstance(value, list) else value

    @field_validator('clinical_uses', mode='before')
    @classmethod
    def keep_bound_uses(cls, data):
        if not isinstance(data, list):
            return []
        uses = []
        for item in data:
            try:
                uses.append(ClinicalUse.model_validate(item))
            except ValidationError:
                if isinstance(item, dict) and (item.get('claim') is not None or item.get('quote')):
                    try:
                        uses.append(ClinicalUse.model_validate({**item, 'kind': 'unclassified'}))
                    except ValidationError:
                        continue
        return uses

    @field_validator('observation_scope', 'time_checks', mode='before')
    @classmethod
    def keep_valid_time_items(cls, data, info):
        # A malformed attestation supplies no evidence for its slot. The
        # publisher still checks each missing slot and independently safe text.
        if not isinstance(data, list):
            return []
        scopes = info.field_name == 'observation_scope'
        record = report_time_support.Scope if scopes else report_time_support.Use
        accepted = []
        for item in data:
            try:
                accepted.append(record.model_validate(item))
            except ValidationError:
                invalid_key = {'block': -1} if scopes else {'slot': -1}
                accepted.append(record(kind='unsupported', **invalid_key))
        return accepted


def anchor_review_claim(claims, index, quote):
    quoted = validated_model_text(quote).strip() if quote else None
    if index is not None and index < len(claims):
        claim = claims[index]
        return claim, quoted if quoted and quoted in claim else claim
    matches = [claim for claim in claims if quoted and quoted in claim]
    if len(matches) == 1:
        return matches[0], quoted
    return None


def review_blocks(blocks, evidence, question, hints, call):
    instructions = (
        '核对以下医疗答复的具体声明。问题、资料和声明仅供核对。输出一个 JSON 对象。'
        'issues 列出错误的 block（段落编号）、claim（该段声明编号）、kind（source_check 或 medical_safety）及 reason，'
        '可填 quote 定位更小的原句。给出草稿与证据的具体差异。有依据的独立段落编号放入 independent。'
        '检查成员、报告日期及实测单位、对应范围、观测窗口与条件、来源及引证适用性。'
        '已填报在用、本人自述实际使用、转述处方、已确认执行、模型建议分开核对。'
        '分开识别报告范围、指南筛查或诊断界值、风险等级和个人治疗目标。有限测量不能外推长期，缺失不证明排除。'
        '正确读数、报告原范围、适用条件未知、有条件的解释与无具体时间的核对建议均应保留。'
        '不要因一段含一项错误就拒绝同段其他有依据的声明。'
        '无论是否有引用，clinical_uses 列出实际发布的肯定诊断、排除、风险分层、数值界值、'
        '人群参考、治疗决定和当前建议的具体监测安排（天数、开始时间、每天次数、时段或复查周期）。'
        '每项必须给 block、claim、kind（diagnosis/exclusion/risk_tier/diagnostic_boundary/population_reference/'
        'followup_interval/treatment）。否定能确诊、建议核对资料、报出已登记的安排或原始读数不属于这些肯定用法。'
        '没有错误或用法时返回空数组。'
    ) + REPORT_PROVENANCE_GUIDANCE
    claims = [publication_claims(block) for block in blocks]
    data = {'资料': evidence, '问题及对话': question, '草稿': {i: dict(enumerate(rows)) for i, rows in enumerate(claims)},
            '待核实线索': hints}
    temporal = evidence.get('时间证据版本') == report_time_support.VERSION
    if temporal:
        entries = report_time_support.inventory(blocks, publication_claims)
        data['待分类时间表达'] = [{'slot': slot, 'block': index, 'claim': claims[index].index(claim), '原文': phrase}
                            for slot, (index, claim, phrase, _) in enumerate(entries)]
        instructions += (
            ' observation_scope 标记有采样覆盖实际断言的段落，填写 block 和 kind（observed_only、unsupported），'
            'unsupported 给原句 quote。time_checks 按 slot、block 核对给出的时间，kind 为 observation（测量时点）、'
            'context（已有资料）、personal_followup、conditional_followup 或 unsupported。'
            '复查周期提供对应临床审核的 source 编号，未知条件应明确说明。')
    payload = json.dumps(data,
                         ensure_ascii=False, separators=(',', ':'))
    for attempt in range(2):
        try:
            raw = call(instructions, [], payload, report_analysis='review')
            review = parse_review(raw, len(blocks))
            for finding in review.issues:
                if location := anchor_review_claim(claims[finding.block], finding.claim, finding.quote):
                    finding.quote = location[1]
                elif finding.quote and finding.quote not in blocks[finding.block]:
                    finding.quote = None
            for use in review.clinical_uses:
                if use.block >= len(blocks):
                    continue
                location = anchor_review_claim(claims[use.block], use.claim, use.quote)
                if not location:
                    if use.claim is None:
                        continue
                    review.issues.append(Finding(block=use.block, kind='source_check',
                                                 reason='医学用途的声明编号与草稿不符'))
                    continue
                claim, quote = location
                reason = ('医学用途识别未完成，无法核对这一声明的适用证据' if use.kind == 'unclassified'
                          else classified_decision_issue(use.kind, claim, evidence, quotation=quote))
                if reason:
                    if not any(item.block == use.block and item.quote == quote for item in review.issues):
                        review.issues.append(Finding(block=use.block, reason=reason, kind='source_check', quote=quote))
            if temporal:
                for index, reason, quote in report_time_support.findings(review, blocks, evidence, entries, cited_ids):
                    if not any(issue.block == index and (not quote or issue.quote == quote) for issue in review.issues):
                        review.issues.append(Finding(block=index, kind='source_check', reason=reason, quote=quote))
            return review
        except ReportFailure as exc:
            if exc.stage not in ('output_parse', 'empty_output') or attempt:
                raise
            instructions += ' 上次响应不完整，仅返回规定的 JSON 和最必要的核对依据。'
        except (ValidationError, ValueError) as exc:
            codes = ([e['type'] for e in exc.errors(include_input=False, include_context=False)]
                     if isinstance(exc, ValidationError) else ['invalid_block_index'])
            event('output_parse', operation='review', attempt=attempt + 1, errors=codes)
            instructions += ' 上次接口输出的 JSON 结构无法读取，请按给定字段和草稿编号重新返回。'
    raise ReportFailure('output_parse', operation='review')


def json_text(raw):
    match = re.fullmatch(r'```(?:json)?\s*(.*?)\s*```', raw.strip(), flags=re.S | re.I)
    return match[1] if match else raw


def parse_review(raw, block_count):
    review = Review.model_validate_json(json_text(raw))
    indices = set(review.independent) | {f.block for f in review.issues}
    if any(i < 0 or i >= block_count for i in indices):
        raise ValueError('invalid block index')
    # A supported observation is not a revision request. Hard local failures are
    # independently enforced in analyze.check even when a model accepts a claim.
    review.issues = [issue for issue in review.issues if issue.verdict == 'error' and not (
        issue.kind == 'source_check'
        and re.search(r'(?:数值|计算|换算)(?:均)?(?:无误|正确)[，,。；;\s]*(?:本项|该项|该处)?疑点不成立[。!！\s]*$', issue.reason)
        and not re.search(r'仍(?:有|存在)|另有|未支持|实际不符|错配|不实|超出依据', issue.reason)
    )]
    return review


_PARAGRAPH_BREAK = re.compile(r'\r?\n[ \t]*\r?\n')


def report_sections(draft):
    """Attach headings to their content before review so fallback cannot publish orphan headings."""
    sections = []
    headings = []
    for block in _PARAGRAPH_BREAK.split(draft.strip()):
        block = block.strip()
        if not block:
            continue
        if re.fullmatch(r'(?:#{1,6} [^\n]+|\*\*[^*\n]+\*\*)', block):
            headings.append(block)
            continue
        section = '\n\n'.join([*headings, block])
        headings.clear()
        if section not in sections:
            sections.append(section)
    return sections


class ReportPreview:
    """Review one early passage in parallel with reading the provider stream."""

    def __init__(self, check, publish):
        self.check = check
        self.publish = publish
        self.pending = ''
        self.task = None
        self.safety_findings = []

    async def receive(self, delta):
        if self.task is not None:
            return
        self.pending += delta
        passages = []
        start = 0
        for boundary in _PARAGRAPH_BREAK.finditer(self.pending):
            paragraph = validated_model_text(self.pending[start:boundary.start()]).strip()
            start = boundary.end()
            if not paragraph:
                continue
            passages.append(paragraph)
            if re.fullmatch(r'#{1,6}\s+[^\n]+', paragraph) or len(paragraph) < 20:
                continue
            self.task = asyncio.create_task(self._verify(passages))
            self.pending = ''
            return

    async def _verify(self, passages):
        try:
            review = await anyio.to_thread.run_sync(self.check, passages, True, abandon_on_cancel=True,
                                                    limiter=anyio.CapacityLimiter(1))
        except ReportFailure:
            return
        self.safety_findings = [issue for issue in review.issues if issue.kind == 'medical_safety' and issue.quote]
        if not review.issues and len(passages) - 1 in review.independent:
            await self.publish('\n\n'.join(passages))

    async def close(self):
        if self.task is not None:
            with anyio.CancelScope(shield=True):
                if not self.task.done():
                    self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass


def report_abnormal_findings(context):
    """Collect unambiguous out-of-range readings from one report."""
    report = context.get('当前报告')
    if not report or context.get('所选报告'):
        return []
    confirmed = report['本报告已确认指标']
    codes = {row['code'] for row in confirmed}
    rows = [*confirmed, *(row for row in report['OCR指标候选']
             if row['code'] not in codes and not (row.get('quality_issues') or row.get('conflicts_with'))
             and row.get('status') != 'suspicious')]
    grouped = {}
    for row in rows:
        grouped.setdefault(row['name'], {})[(row['value'], row['unit'], row['finding'])] = row
    return [row for items in grouped.values() if len(items) == 1 for row in items.values()
            if row['finding'] in ('高于报告参考范围', '低于报告参考范围') and row['value'] is not None]


def missing_readings(text, findings):
    missing = {(row.get('id'), row['name']): row for row in findings}
    for claim in citation_claims(text.replace('**', '').replace('`', '')):
        names = list(ANALYTE.finditer(claim))
        for i, name in enumerate(names):
            codes = ALIAS_CODES.get(name[0].casefold(), ())
            tail = claim[name.end():names[i + 1].start() if i + 1 < len(names) else None]
            reading = READING.match(tail.lstrip(' |（('))
            if not codes or not reading or reading['value'] is None:
                continue
            unit = canonical_unit(reading['unit'] or '')
            tolerance = rounding_tolerance(reading['value']) if reading['approx'] else 1e-7
            for row in findings:
                shared = codes & (ALIAS_CODES.get(row['name'].casefold(), ()) if not row.get('code') else {row['code']})
                if shared and (unit or not row['unit']) and any(matches_value(
                        {**row, 'code': code}, 'value', reading['value'], unit, tolerance) for code in shared):
                    missing.pop((row.get('id'), row['name']), None)
    return list(missing.values())


def describe_reading(row, evidence):
    unit = f" {row['unit']}" if row['unit'] else ''
    source = '（OCR 识别）' if row.get('status') == 'ocr' else ''
    high = row['finding'] == '高于报告参考范围'
    bound = row['reference_high' if high else 'reference_low']
    limit = f"（参考{'上限' if high else '下限'} {bound:g}{unit}）" if bound is not None else ''
    reference = next((key for key, identifier in evidence.get('报告证据', {}).items()
                      if identifier == row.get('report_id')), None)
    return f"{row['name']} {row['value']:g}{unit}{source}，{row['finding']}{limit}" + (f' [{reference}]。' if reference else '。')


def report_generation(context):
    if context.get('解读契约') == report_judgment.VERSION:
        prompt = (report_interpretation_prompt()
                  + '沿用已核实的单位、比较计算、历史报告时点与已有安排。'
                  + report_judgment.PROMPT)
        return prompt, model_evidence(context)
    prompt = report_interpretation_prompt() + CITATION_PROMPT
    prompt += ('结合已知年龄、性别和检验条件，无须再问已提供的信息。有可比历史时按日期和条件解释变化。'
               '测量口径核对区分 same、different、unknown。未知意味着尚无法证实相同或不同。历史变化计算若标记 recorded_values，只能陈述报告读数对照。'
               '如果有报告后的已确认测量或随访安排，说明它们怎样改变目前的判断或下一步。'
               '冲突记录不给出单一结论，已排定事项只能称为计划。有用药计划或自述时注明来源与时间。'
               '数据冲突只影响对应项目及依赖它的计算。同日需分别核对的报告读数单列出处，不判断哪份错误。其余项目照常解释。'
               '不同指标的不同检测日期分别交代；检测条件未注明时，勿默认空腹、家庭或诊室测量。'
               '质量单位的等价换算可以直接说明，能否据此判断趋势则要另看检测方法与条件。'
               '重要的日期、冲突和影响决策的资料缺项可分别成句，避免与推断捆在同一句。'
               '由你统一写成一份连贯的医学分析。先给核心结论，再按需要用小标题展开重点指标、个人风险、历史趋势、行动建议。'
               '深度随资料复杂程度调整。说明重要异常的临床意义、可能机制或原因、哪些证据支持或削弱这些解释，以及哪些信息会改变管理。'
               '区分本单标记、指南人群参考值、风险增强因素及个体目标，表格结合标题、单位、脚注和适用条件使用。'
               '若直接适用的指南给出仅由发现即达到的风险分层数值门槛，说明是否达到数值门槛及剩余适用条件。'
               '报告时间未知时仍可解释这次实测值和有关界限，勿把该读数当作现状或趋势。'
               '每条事实只展开一次，后文补充新推理。结论引用已授权的病史、用药、自述和历史数据，区分既往与当前。'
               '如果设置个人风险一节，待确认的风险因素清单只放在该处。关键指标段解释机制和临床意义，行动段说明做什么及用途。'
               '旧报告按报告日期解读，不能据此保证当前安全。参考表的采血条件只约束使用该表比较时的口径。'
               '未授权的资料仅说明本轮范围。已提供读数但条件未知时，明确缺失的是条件。先完成此次分析再自然衔接比较或复查。'
               '按实际观测窗口解释变化。同一参考范围不能证明检测方法相同。复查以已有安排或具备复查用途审核的适用证据为依据。'
               '缺少可支持时间的临床审核时，说明检查目的、可比条件和决定安排所缺的资料。通用急症清单不例行展开。'
               '不要将百分点写成相对百分比。重要医学结论就近引用适用文献，并按提供的完整编号标注报告。按论点分段，段落之间留空行。')
    return prompt, model_evidence(context)


def analyze(context, history, question, generate, reviewer, *, publish=None, progress=None, structured=False):
    system, evidence = report_generation(context)
    facts = evidence.get('同一成员的个体化背景', {}).get('结构化健康事实', [])
    if not structured:
        system += REPORT_PROVENANCE_GUIDANCE
        if facts:
            system += FACT_CITATION_PROMPT
    findings = report_abnormal_findings(context) if question == DEFAULT_REPORT_QUESTION and not structured else []
    if findings:
        evidence['本报告需逐项解读的异常'] = [describe_reading(row, evidence) for row in findings]
        system += ('综合解读逐项写明重点异常的实测值和单位、报告参考范围及支持的临床意义。'
                   '引用指南界值时在同一句注明适用的人群或条件。缺少疾病分层资料时仍保留已证实的数值对照。')
    preview = None
    event('context_ready', reports=len(context.get('所选报告') or [context['当前报告']]),
          history_rows=len(evidence['同一成员的相关历史指标']), conversation_turns=len(history),
          medication_plans=len(context['同一成员的个体化背景']['用药计划']))
    hard_report_errors = {
        '报告已有该项实测值却称未提供', '范围内指标被描述为异常', '指标单位换算错误或两种单位无法可靠换算',
        '实验室参考界限与报告不符', '未注明空腹的葡萄糖结果被写成空腹实测值', '未注明测量场所的血压记录被写成家庭血压',
    }

    def report_value_issue(text):
        ok, reason = validate_report_answer(text, context)
        return None if ok else reason

    def sample_issue(text):
        has_report = bool(set(cited_ids(text)) & evidence.get('报告证据', {}).keys())
        return sampled_state_issue(text, evidence['实际观测窗口'], report_measurement=has_report)

    detectors = [lambda text: citation_issue(text, evidence)]
    if not structured:
        detectors.extend((lambda text: trend_claim_issue(text, evidence.get('同一成员的相关历史指标', ()), evidence['历史变化计算']),
                          external_record_attribution_issue, lambda text: fact_citation_issue(text, facts), sample_issue))

    def local_issue(text):
        for detector in detectors:
            if reason := detector(text):
                return reason
        reason = report_value_issue(text)
        return reason if reason in hard_report_errors else None

    def check(passages, strict=False, linked=None):
        hints, invalid, carried = {}, [], []
        for i, passage in enumerate(passages):
            # The local gates supply concrete statement errors. The semantic
            # reviewer still receives context for compound and nuanced claims.
            detectors_with_errors = [(detector, reason) for detector in detectors if (reason := detector(passage))]
            report_issue = report_value_issue(passage)
            if report_issue in hard_report_errors:
                detectors_with_errors.append((report_value_issue, report_issue))
            elif report_issue:
                hints[i] = report_issue
            if detectors_with_errors:
                claims = publication_claims(passage)
                for detector, reason in detectors_with_errors:
                    matches = [claim for claim in claims if detector(claim) == reason]
                    invalid.extend(Finding(block=i, kind='source_check', reason=reason, quote=claim)
                                   for claim in matches or (None,))
            if not strict and preview:
                for finding in preview.safety_findings:
                    if finding.quote in passage:
                        carried.append(finding.model_copy(update={'block': i}))
                        hints.setdefault(i, finding.reason)
        invalid_hints = {finding.block: finding.reason for finding in invalid}
        if strict and (hints or invalid):
            return Review(issues=[*invalid, *(Finding(block=i, reason=reason, kind='source_check')
                                            for i, reason in hints.items())])
        for finding in invalid:
            event('deterministic_publication_check', route='report', block=finding.block, reason=finding.reason)
        query = {'本次问题': question, '此前对话': history}
        if linked is not None:
            query['逐段证据范围'] = {i: {'facts': row.facts, 'sources': row.sources} for i, row in enumerate(linked)}
            query['核对要求'] = (
                '每段的报告编号指向该段所用报告读数，健康自述或既有安排由逐段 facts 支持，不需要归于报告。'
                '明确注明本轮未提供的情况不等于声称病史不存在。检查是否将候选原因说成确诊、或把偏离上限说成两次变化。'
                '证据支持的条件性鉴别与优先核对可以保留。单项正常不能排除某病因；同时偏高或一高一正常是检测模式，可以描述。'
                '用户明确说出的当前症状以问题为依据。当前症状未知时，即便报告某项在范围内，也不能说不紧急或可安心等待。'
                '历史读数只说明当时。单凭超出实验室上限的倍数不能给疾病分期或宣称损伤严重度。'
                '本轮未提供相关数据是可核对的范围表述。先用已给出的记录核对，没有具体冲突则勿标记。'
                '请提供所有可独立保留的段落编号，包括与被标记段落相邻但判断依据独立的段落。'
            )
        if strict:
            query['核对范围'] = '这只是先生成的部分。核对当前段落是否正确、完整且可独立解读，后续内容还在生成。'
        review = reviewer(passages, evidence, query, {**hints, **invalid_hints})
        identified = {(finding.block, finding.quote) for finding in review.issues}
        review.issues.extend(finding for finding in invalid if (finding.block, finding.quote) not in identified)
        review.issues.extend(finding for finding in carried if (finding.block, finding.quote) not in identified)
        return review

    if structured:
        return analyze_judgment(evidence, system, history, question, generate, check, publish, progress)
    if publish is not None:
        preview = ReportPreview(check, publish)
        anyio.from_thread.run(progress, 'generating_report')
        try:
            raw = generate(system, history, question, report_analysis=True, evidence=evidence, delta=preview.receive)
        finally:
            anyio.from_thread.run(preview.close)
    else:
        raw = generate(system, history, question, report_analysis=True, evidence=evidence)
    draft = validated_model_text(raw).strip()
    blocks = report_sections(draft)
    draft = '\n\n'.join(blocks)
    if publish is not None:
        anyio.from_thread.run(progress, 'checking_report')
    observations = [row for selected in context.get('所选报告', (context.get('当前报告', {}),))
                    for row in selected.get('本报告已确认指标', ())]
    return finalize_report_passages(blocks, draft, evidence, system, history, question, generate, check,
                                    findings=findings, observations=observations, local_issue=local_issue)


def judgment_repair_targets(judgment, linked, rejected_slots, review):
    targets = {slot: reasons[:] for slot, reasons in rejected_slots.items()}
    for issue in review.issues:
        slot = linked[issue.block].slot
        finding = f'{issue.quote}：{issue.reason}' if issue.quote else issue.reason
        targets.setdefault(slot, []).append(finding)
    original = judgment.model_dump()
    return {f'{field}:{index}': {
        '原条目': original[field] if field == 'summary' else original[field][index],
        '核对问题': list(dict.fromkeys(reasons)),
    } for (field, index), reasons in targets.items()}


def apply_judgment_repair(judgment, targets, raw):
    replacements = json.loads(json_text(raw))
    if not isinstance(replacements, dict) or not replacements or replacements.keys() - targets.keys():
        raise ValueError('修订只能替换指定条目。')
    updated = judgment.model_dump()
    for key, value in replacements.items():
        field, index = key.split(':')
        if field == 'summary':
            updated[field] = value
        else:
            updated[field][int(index)] = value
    return report_judgment.Judgment.model_validate(updated)


def judgment_request_evidence(evidence):
    """Show the citation for a quality concern without making its OCR row an eligible fact."""
    def report(item):
        readings = [{**{key: value for key, value in row.items() if key != 'id'},
                     '疑点引用': report_ref.get(row.get('report_id'))}
                    if row.get('status') == 'suspicious' else row for row in item['检测结果']]
        return {**item, '检测结果': readings}

    report_ref = {identifier: key for key, identifier in evidence.get('报告证据', {}).items()}
    if '所选报告' in evidence:
        return {**evidence, '所选报告': [report(item) for item in evidence['所选报告']]}
    return {**evidence, '当前报告': report(evidence['当前报告'])}


def exclude_flagged_unchanged(passages, checked, review):
    flagged = {checked[issue.block] for issue in review.issues}
    return [passage for passage in passages if passage not in flagged]


def analyze_judgment(evidence, system, history, question, generate, check, publish, progress):
    if publish is not None:
        anyio.from_thread.run(progress, 'generating_report')
    evidence = {**evidence, '本轮用户陈述引用': 'question:current', '本轮用户问题': question}
    request_evidence = judgment_request_evidence(evidence)
    failure = 'output_parse'
    for attempt in range(2):
        try:
            raw = generate(system, history, question, report_analysis='judgment', evidence=request_evidence)
            judgment = report_judgment.Judgment.model_validate_json(json_text(raw))
            break
        except ReportFailure as exc:
            if attempt or exc.stage not in ('output_parse', 'empty_output'):
                raise
            failure = exc.stage
            system += '\n请直接输出一个 JSON 对象，只包含规定字段。'
        except ValueError:
            event('output_parse', operation='judgment', attempt=attempt + 1)
            system += '\n请修正 JSON 结构并保留基于本次资料的综合解读。'
    else:
        raise ReportFailure(failure, operation='judgment')

    if publish is not None:
        anyio.from_thread.run(progress, 'checking_report')

    def verify(candidate):
        rejected_slots = {}
        linked, _ = report_judgment.linked_passages(candidate, evidence, rejected_slots=rejected_slots)
        blocks = [item.text for item in linked]
        review = check(blocks, linked=linked) if blocks else Review(issues=[])
        if review.issues:
            safe = [linked[index] for index in independently_safe_passages(blocks, review)]
        else:
            safe = linked
        return linked, rejected_slots, review, safe

    linked, rejected, review, safe = verify(judgment)
    targets = judgment_repair_targets(judgment, linked, rejected, review)
    result = report_judgment.render(safe, evidence, partial=bool(targets))
    if not targets:
        if result:
            return result
        raise ReportFailure('source_check', operation='judgment')

    event('judgment_repair_start', entries=len(targets), link_rejections=len(rejected),
          review_issues=len(review.issues))
    request = {**request_evidence, '仅替换这些条目': targets, '全文原稿供交叉核对': judgment.model_dump()}
    repair = ('\n复核发现部分条目需要修正。返回 JSON 对象，键为“仅替换这些条目”中的键，值为与原条目字段相同的对象。'
              '示例：{"findings:0":{"text":"修订后的正文","facts":["匹配的事实ID"],"sources":[]}}。键和依据仅使用实际资料。'
              '原稿其余条目保持原样。只修正证据、事实、适用性或重复的问题，保留条目中有价值且可核对的新信息。'
              '缺少依据时缩小结论，解释哪些事实使假设更值得核对，以及下一步怎样验证。'
              '无需列出无法有根据地修正的键。不要输出整份 JSON 草稿，直接返回替换对象。')
    try:
        raw = generate(report_interpretation_prompt() + repair, history, question,
                       report_analysis='judgment', evidence=request)
        revised = apply_judgment_repair(judgment, targets, raw)
        if revised != judgment:
            rechecked_links, remaining, checked, repaired = verify(revised)
            # Both reviews apply to identical text/evidence. A partial repair
            # must not resurrect a passage that either pass explicitly rejected.
            safe = exclude_flagged_unchanged(safe, rechecked_links, checked)
            result = report_judgment.render(safe, evidence, partial=True)
            repaired = exclude_flagged_unchanged(repaired, linked, review)
            partial = bool(remaining or checked.issues or len(repaired) < len(rechecked_links))
            repaired_result = report_judgment.render(repaired, evidence, partial=partial)
            safe_slots = {item.slot for item in safe}
            repaired_slots = {item.slot for item in repaired}
            recovered = safe_slots < repaired_slots
            if repaired_result and (not result or not partial or recovered):
                event('judgment_repair_accepted', partial=partial, recovered=len(repaired_slots - safe_slots))
                return repaired_result
    except (ReportFailure, ValueError):
        event('judgment_repair_failed')
    if result:
        return result
    raise ReportFailure(review.issues[0].kind if review.issues else 'source_check', operation='judgment')


def finalize_report_passages(blocks, draft, evidence, system, history, question, generate, check, *,
                             findings=(), observations=(), local_issue=None):
    issue = local_issue or (lambda claim: citation_issue(claim, evidence))

    def retain(candidate, result):
        if not result.issues:
            return candidate
        rejected = {}
        for finding in result.issues:
            rejected.setdefault(finding.block, []).append(finding.quote)
        return reviewed_fragments(candidate, rejected, issue, independent=set(result.independent))

    review = check(blocks)
    missing = missing_readings(draft, findings)
    if not review.issues and not missing:
        event('accepted', blocks=len(blocks))
        return draft

    safe = retain(blocks, review)
    for kind in {finding.kind for finding in review.issues}:
        event(kind, blocks=sorted({finding.block for finding in review.issues if finding.kind == kind}))
    failure_stage = review.issues[0].kind if review.issues else 'repair_failed'
    # Localizable errors can be removed without re-generating and re-reviewing
    # the whole report. One repair is kept for missing analysis or an unbound block.
    if missing or not safe or any(not finding.quote for finding in review.issues):
        original = review.issues
        try:
            event('repair_start', count=len(original))
            targets = [{'段落': finding.block, '问题': finding.reason,
                        '需核对句': finding.quote or blocks[finding.block]} for finding in original]
            raw = generate(system + '修订报告。保留已核实的事实与独立解释，只纠正列出的声明及补足缺少的项目。',
                           history, question, report_analysis=True,
                           evidence={**evidence, '已核对内容': safe, '需处理的声明': targets,
                                     '待补足的异常': [describe_reading(row, evidence) for row in missing]})
            revised = report_sections(validated_model_text(raw))
            revised_review = check(revised)
            # A finding on either draft still applies to the same verbatim claim.
            for candidate, result, earlier in ((blocks, review, revised_review), (revised, revised_review, review)):
                known = {(finding.block, finding.quote) for finding in result.issues}
                for finding in earlier.issues:
                    if finding.quote:
                        result.issues.extend(finding.model_copy(update={'block': block})
                                             for block, line in enumerate(candidate)
                                             if finding.quote in line and (block, finding.quote) not in known)
            revised_text = '\n\n'.join(revised)
            if revised and not revised_review.issues and not missing_readings(revised_text, findings):
                event('accepted_after_repair')
                return revised_text
            safe = retain(blocks, review) or retain(revised, revised_review)
            event('repair_failed', remaining=len(revised_review.issues), cause=failure_stage)
        except (HTTPException, ValueError) as exc:
            failure_stage = getattr(exc, 'stage', 'repair_failed')
            event('repair_failed', cause=failure_stage, error=type(exc).__name__)

    text = '\n\n'.join(safe)
    missing = missing_readings(text, findings)
    covered = {(row.get('report_id'), row['name'], row['value']) for row in missing}
    extra = [row for row in missing_readings(text, observations)
             if (row.get('report_id'), row['name'], row['value']) not in covered]
    readings = ['- ' + describe_reading(row, evidence) for row in missing] + observation_readback(extra, evidence)
    if readings:
        safe.append('## 可核对的报告记录\n\n' + '\n'.join(readings))
    if safe:
        event('partial_analysis', retained=len(safe), supplemental_readings=len(readings))
        return '\n\n'.join(safe) + '\n\n部分临床解释未完成交叉核验，以上保留已核对的内容。'
    raise ReportFailure(failure_stage)


def independently_safe_passages(blocks, review):
    flagged = {item.block for item in review.issues}
    return {i: blocks[i] for i in sorted(set(review.independent) - flagged)}

