"""A compact, source-linked contract for the report interpretation pilot."""

import os
import re
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.assistant_evidence import (REPORT_PROVENANCE_GUIDANCE, cited_ids, external_record_attribution_issue,
                                        longitudinal_issue, report_id, structured_citation_issue, trend_claim_issue)
from backend.health_trends import comparisons, measurement_groups
from backend.indicator_catalog import CATALOG
from backend.medical_context import (
    ALIAS_CODES, ANALYTE, FOLLOWUP_KEY, READING, matches_value, report_reference_label, rounding_tolerance,
    selected_report_values,
)


PILOT_GROUPS = {'血脂', '血压', '肝功能'}
VERSION = 'report-judgment-v1'
Label = Annotated[str, Field(min_length=1, max_length=80)]
Sentence = Annotated[str, Field(min_length=2, max_length=360)]
_PRESCRIBED_INTERVAL = re.compile(r'(?:[0-9一二两三四五六七八九十半]+(?:\s*[-至～—]\s*[0-9一二两三四五六七八九十半]+)?'
                                  r'\s*(?:个工作日|小时|日|天|周|个?月|年)(?:内|后|左右|间|再(?:做|测|查|检查|复查)|复查|随访)|每\s*[0-9一二两三四五六七八九十]+'
                                  r'\s*(?:天|周|个?月|年))')


def available(findings):
    if os.getenv('REPORT_STRUCTURED_ANALYSIS', '0') != '1' or not 1 <= len(findings) <= 2:
        return False
    groups = {CATALOG[row['code']]['group'] for report in findings for row in selected_report_values(report)}
    return bool(groups) and groups <= PILOT_GROUPS


_EXPOSURE_LOOKBACK = re.compile(
    r'(?:(?:采样|采血|抽血|检查|采集)(?:日|时|当日)?前)\s*'
    r'[0-9一二两三四五六七八九十半]+\s*(?:小时|日|天|周|个?月|年)(?:内|左右)?'
    r'(?=\s*(?:的|是否|饮酒|用药|运动|开始|服用|接触|有无|症状|有没有))'
)
_BOOKED_DATE = re.compile(r'(?<!\d)(\d{4})[-年](\d{1,2})[-月](\d{1,2})(?:日|号)?(?!\d)')


class LinkedText(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    text: Sentence
    facts: list[Label] = Field(default_factory=list, max_length=8)
    sources: list[Label] = Field(default_factory=list, max_length=3)

    @field_validator('text')
    @classmethod
    def plain_text(cls, value):
        if '\n' in value or cited_ids(value) or re.search(r'[<>]|\[[^]]*]\(', value):
            raise ValueError('请在字段中使用普通正文，来源编号应填入引用数组。')
        return value


class Action(LinkedText):
    kind: Literal['check', 'discuss', 'follow_existing', 'seek_care']


class Judgment(BaseModel):
    model_config = ConfigDict(extra='forbid')
    summary: LinkedText
    findings: list[LinkedText] = Field(min_length=1, max_length=3)
    explanations: list[LinkedText] = Field(default_factory=list, max_length=2)
    next_steps: list[Action] = Field(min_length=1, max_length=3)


@dataclass(frozen=True)
class Passage:
    section: str
    text: str
    facts: tuple[str, ...]
    sources: tuple[str, ...]
    slot: tuple[str, int] | None = None


@dataclass(frozen=True)
class PublishedJudgment:
    text: str
    details: dict
    partial: bool = False


PROMPT = (
    '返回一个 JSON 对象，按以下字段完成此次报告解读。以下示例只展示结构，字段中使用真实的事实 ID。'
    '{"summary":{"text":"概述要点","facts":["示例ID"],"sources":[]},'
    '"findings":[{"text":"解释关联","facts":["示例ID"],"sources":[]}],'
    '"explanations":[],"next_steps":[{"text":"接下来核对什么","facts":["示例ID"],'
    '"sources":[],"kind":"check"}]}。'
    'summary 是首屏核心判断，第一句先说最值得关注的发现，随后说明严重程度或尚待核实的紧迫性。'
    '尽量一至两句，不用报告日期或检索过程开头。'
    'findings 是 1–3 条新的实质发现，优先解释不同指标、条件和历史记录怎样共同改变结论。'
    'summary、findings 的每项均为 {"text":"自然中文","facts":["资料字段中的id"],"sources":["KB-编号"]}。'
    'explanations 同 findings 格式，可为空，最多两项。把有价值的反证或最关键的缺项自然融入正文。'
    '按本案证据支持力度排序。只有猜测而没有本案关联的原因无需列举。'
    'next_steps 是 1–3 项，使用相同字段并增加 kind。'
    'kind 可用 check（核对指标或条件）、discuss（与专业人员讨论）、follow_existing（沿用已登记的安排）或 seek_care（就医方向）。'
    '行动必须独立可读，把完整触发条件写在 text 中，勿另设字段或使用“上述症状”。'
    '当前问题若已明确陈述需紧急处理的症状，先说明该症状对应的行动，再谈历史报告。'
    '报告较旧时区分采样当时和当前情况；两份报告仅证明两次读数，除非档案明确记载其为复查。'
    '可提出下一步需要核实的问题，不只返回问题。泛化描述也应关联这次相关的测量或资料。'
    '精确复查间隔需有当前病例已适用的临床复核或已登记的复查安排。'
    '医学依据可以支持有适用条件的比较。确定诊断、个体风险等级、启动治疗和新治疗目标的个体化判断需额外审定。'
    '用普通段落写 text。facts 填检测结果、复查安排或健康记忆等条目的精确 id。'
    '事实来自当前问题的自述时，可用 question:current。任务补充陈述用其单独的事实 ID。'
    '自述不能证明诊断，也不要为自述或仅由自述触发的行动挂报告引用。'
    + REPORT_PROVENANCE_GUIDANCE +
    '如该条使用外部病历的转述，绑定实际提供该转述的自述条目。'
    '本次若已补充信息，说明它如何改变最值得核对的方向；当新增信息仍不足时给出可执行的条件性行动。'
    'sources 只填医学依据中的 KB-编号，没有适用文献用空数组。报告编号由系统按事实引用生成，不用填入正文。'
    '组合读数可解释哪条线索更值得核对，并交代能推断到哪一步。化验偏离幅度不等同于疾病严重程度。单项正常不能排除病因或当前急症。'
    '机制、典型模式及检查口径有切题文献时使用它。证据不足时，解释数值和组合、明确不确定性，并给用户一个会改变判断的核对方向。'
    '识别冲突只限制对应项目及依赖计算。若要说明冲突或查原件，facts 使用“报告证据”中的 REPORT 编号（例如 REPORT-001），'
    '不使用 status=suspicious 的候选读数 ID，也不要复述未确认的数值。其他可用的读数仍分别解读。'
    '区分本人自述、计划和完成记录。仅使用与问题相关且含具体信息的背景，勿复述不可解释的原样文本、资料检索过程或内部标记。'
    '已有随访安排用 follow_existing，选 followup ID，并说明日期来自档案计划。近期暴露史可作为优先核对线索，时间关联不能确认因果。'
    '仅在缺项会实际改变本次判断时提及。专门讨论机制的文献用于该机制所在条目，不要在仅列实测值的条目加同一文献。'
    '一次读数只写这一次。跨时点的改变按已绑定的测量时点与可比条件解释，不把两次检查写成长期控制。'
    '不同来源、场景或方法分开解释。历史变化计算中 recorded_values 仅支持报告原始数值对照，comparable 支持有限的同口径变化。'
    '多指标联合解释可基于报告数值及其方向，若引用文献说明组合风险，须引用真正支持该组合的片段。'
    '给出血压数值界值时写适用的测量场所和汇总方式，并引用包含该口径和数字的片段。缺少时仍给出规范复测和如何带记录就诊。'
    '上面出现过的数值和解释不必再抄一遍，行动写清做什么、目的以及何时才适用。完整读数由系统另外展示。'
)


def facts_in(evidence):
    reports = evidence.get('所选报告') or [evidence['当前报告']]
    readings = [row for report in reports for row in report['检测结果']]
    history = evidence.get('同一成员的相关历史指标', []) + evidence.get(FOLLOWUP_KEY, [])
    background = [row for value in evidence.get('同一成员的个体化背景', {}).values() if isinstance(value, list)
                  for row in value if isinstance(row, dict) and row.get('id')]
    available_facts = {row['id']: row for row in [*readings, *history, *background]
                       if row.get('status') != 'suspicious' and not row.get('quality_issues')
                       and not row.get('conflicts_with')}
    return readings, available_facts


def has_unlinked_reading(text, identifiers, facts):
    report_refs = {facts[key]['report_id'] for key in identifiers if key.startswith('REPORT-')}
    for name in ANALYTE.finditer(text):
        codes = ALIAS_CODES.get(name[0].casefold(), ())
        reading = READING.match(text[name.end():])
        if not codes or not reading or not (reading['value'] and reading['unit']):
            continue
        token, unit = reading['value'], reading['unit']
        tolerance = rounding_tolerance(token) if reading['approx'] else 1e-7
        matches = {key for key, row in facts.items() if row.get('code') in codes
                   and matches_value(row, 'value', token, unit, tolerance)}
        if matches and not (matches.intersection(identifiers) or
                any(facts[key].get('report_id') in report_refs for key in matches)):
            return True
    return False


def link_entries(evidence):
    _, facts = facts_in(evidence)
    for reference, identifier in evidence.get('报告证据', {}).items():
        facts[reference] = {'id': reference, 'report_id': identifier}
    if supplement := evidence.get('任务补充陈述'):
        facts[supplement['id']] = supplement
    if evidence.get('本轮用户陈述引用'):
        facts['question:current'] = {'id': 'question:current', '用户陈述': evidence.get('本轮用户问题', '')}
    sources = {source['id']: source for source in evidence.get('医学依据', [])}
    return facts, sources


def link_passage(section, entry, facts, sources, applicable_followup):
    all_refs = dict.fromkeys([*entry.facts, *entry.sources])
    fact_ids = tuple(ref for ref in all_refs if ref in facts)
    source_ids = tuple(ref for ref in all_refs if ref in sources)
    if not fact_ids or len(fact_ids) + len(source_ids) != len(all_refs):
        raise ValueError('一项判断使用了缺失、可疑或本轮未提供的证据。')
    text = entry.text.rstrip('。！？')
    if has_unlinked_reading(text, fact_ids, facts):
        raise ValueError('明确列出的读数必须关联到包含该指标、数值和单位的事实。')
    report_refs = {facts[key]['report_id'] for key in fact_ids if key.startswith('REPORT-')}
    records = [row for key, row in facts.items() if key in fact_ids or row.get('report_id') in report_refs]
    self_report_bound = any((facts[key].get('用户陈述') or facts[key].get('本次补充自述')
                             or key.startswith('memory:') and facts[key].get('内容')) for key in fact_ids)
    if reason := external_record_attribution_issue(text, self_report_bound=self_report_bound):
        raise ValueError(reason)
    if reason := longitudinal_issue(text, records):
        raise ValueError(reason)
    changes = [change for points, _ in measurement_groups(records)
               for first, last in zip(points, points[1:]) if (change := comparisons(first, last))]
    if reason := trend_claim_issue(text, [row for row in records if row.get('code')], changes):
        raise ValueError(reason)
    if reason := structured_citation_issue(text, [sources[key] for key in source_ids],
                                          {row['code'] for row in records if row.get('code')}):
        raise ValueError(reason)
    if isinstance(entry, Action):
        booked = [facts[identifier] for identifier in fact_ids if identifier.startswith('followup:')]
        if entry.kind == 'follow_existing' and not booked:
            raise ValueError('需先引用本次提供的既有复查安排。')
        dates = {f'{year}-{int(month):02d}-{int(day):02d}' for year, month, day in _BOOKED_DATE.findall(text)}
        if dates and entry.kind == 'follow_existing' and dates - {record['计划日期'] for record in booked}:
            raise ValueError('复查日期与已登记事项不符。')
        interval_text = _EXPOSURE_LOOKBACK.sub('', _BOOKED_DATE.sub('', text))
        if (_PRESCRIBED_INTERVAL.search(interval_text) or dates and entry.kind != 'follow_existing') and not (
                set(source_ids) & applicable_followup):
            raise ValueError('具体复查间隔缺少经审定且适用的依据。')
    references = [*source_ids, *(report_id(value['report_id']) for key in fact_ids
                                 if (value := facts[key]).get('report_id'))]
    anchor = ''.join(f' [{reference}]' for reference in dict.fromkeys(references))
    text += anchor + '。'
    return Passage(section, text, fact_ids, source_ids)


def linked_passages(judgment, evidence, *, rejected_slots=None):
    facts, sources = link_entries(evidence)
    applicable_followup = {row['source'] for row in evidence.get('临床审核与对照', [])
                           if row['scope'] == 'applicable' and row['purpose'] == 'followup'}
    sections = (('summary', 'summary', [judgment.summary]), ('finding', 'findings', judgment.findings),
                ('explanation', 'explanations', judgment.explanations), ('action', 'next_steps', judgment.next_steps))
    used = set()
    passages, rejected = [], []
    for section, field, entries in sections:
        for index, entry in enumerate(entries):
            slot = (field, index)
            key = re.sub(r'[\W_]+', '', entry.text)
            if key in used and section != 'action':
                continue
            try:
                passage = link_passage(section, entry, facts, sources, applicable_followup)
            except ValueError as exc:
                rejected.append(str(exc))
                if rejected_slots is not None:
                    rejected_slots.setdefault(slot, []).append(str(exc))
                continue
            used.add(key)
            passages.append(Passage(passage.section, passage.text, passage.facts, passage.sources, slot))
    return passages, rejected


def output_details(evidence):
    reports = evidence.get('所选报告') or [evidence['当前报告']]
    readings = [(row, report.get('指标来源')) for report in reports for row in report['检测结果']]
    reading_ids = {row['id'] for row, _ in readings}
    rows = []
    for row, origin in readings:
        if row.get('value') is None:
            continue
        status = '待核对' if row.get('status') == 'suspicious' else row.get('finding') or '本报告读数'
        rows.append({'id': row['id'], 'name': row['name'], 'value': row['value'], 'unit': row.get('unit', ''),
                     'condition': row.get('condition'), 'reference': report_reference_label(row), 'status': status,
                     'report_id': row.get('report_id'), 'date': row.get('date'),
                     'origin': row.get('evidence_type') or origin,
                     **({'original': row['原报告读数']} if '原报告读数' in row else {})})
    clinical = [row for row in evidence.get('临床审核与对照', []) if row['measurement'] in reading_ids]
    return {'version': VERSION, 'readings': rows, 'calculations': evidence.get('历史变化计算', []),
            'clinical_comparisons': clinical}


def visible_reading(passages, evidence):
    readings, facts = facts_in(evidence)
    current = {row['id']: row for row in readings if row['id'] in facts}
    preferred = [fact for passage in passages if passage.section in ('summary', 'finding')
                 for fact in passage.facts if fact in current]
    rows = [current[key] for key in dict.fromkeys(preferred)] or list(current.values())
    if not rows:
        return ''
    for row in rows:
        value = re.escape(f'{row["value"]:g}')
        if any(re.search(rf'(?<![\d.]){value}(?![\d.])', item.text)
               for item in passages if item.section in ('summary', 'finding')):
            return ''
    reading = next((row for row in rows if row.get('finding') in ('高于报告参考范围', '低于报告参考范围')), rows[0])
    unit = f" {reading['unit']}" if reading.get('unit') else ''
    label = f"，{reading['finding']}" if reading.get('finding') else ''
    reference = f" [{report_id(reading['report_id'])}]" if reading.get('report_id') else ''
    return f"本报告读数为{reading['name']} {reading['value']:.12g}{unit}{label}{reference}。"


def render(passages, evidence, *, partial=False):
    sections = {
        key: [passage.text for passage in passages if passage.section == key]
        for key in ('summary', 'finding', 'explanation', 'action')
    }
    if not sections['action'] or not (sections['summary'] or sections['finding']):
        return None
    overview = sections['summary'] or sections['finding'][:1]
    findings = [text for text in sections['finding'] if text not in overview]
    if reading := visible_reading(passages, evidence):
        overview = [*overview, reading]
    # Users see the conclusion and next steps together, with reasoning below.
    blocks = ['## 主要发现\n\n' + '\n\n'.join(overview),
              '## 下一步\n\n' + '\n'.join('- ' + item for item in sections['action'])]
    if findings or sections['explanation']:
        blocks.append('## 如何理解这些结果\n\n' + '\n\n'.join([*findings, *sections['explanation']]))
    if partial:
        blocks.append('以上保留了此次可核对的发现与行动。')
    return PublishedJudgment('\n\n'.join(blocks), output_details(evidence), partial)
