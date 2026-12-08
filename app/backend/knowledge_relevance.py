"""Clinical query planning, hybrid retrieval and evidence screening for report questions."""

import logging
import os
import re
from dataclasses import dataclass

from sqlalchemy import desc, select
from sqlalchemy.dialects.mysql import match
from sqlalchemy.exc import SQLAlchemyError

from backend import knowledge as kb
from backend import clinical_applicability, knowledge_rerank
from backend.assistant_evidence import citation_claims
from backend.indicator_catalog import CATALOG, MEASUREMENT_UNIT, convert_measurement
from backend.medical_context import ALIAS_CODES, ANALYTE, INDICATOR_TERMS, report_near_boundaries, selected_report_values

logger = logging.getLogger(__name__)
RERANK_VERSION = 'clinical-evidence-v2'
RERANK_MIN_SCORE = 0.70
RECALL_LIMIT = 36

# Topic synonyms are shared by all indicators in a clinical area. Individual
# measurements still require their own evidence before being marked covered.
TOPIC_TERMS = {
    '血脂': ('血脂异常', '血脂管理', '胆固醇', '动脉粥样硬化性心血管疾病',
             'dyslipidemia', 'lipid management', 'cholesterol', 'ascvd'),
    '血压': ('高血压', '家庭血压', '血压测量', 'hypertension', 'blood pressure'),
    '血糖': ('血糖', '糖尿病', '空腹血糖', 'glycemic', 'diabetes', 'blood glucose'),
    '肝功能': ('肝功能', '肝酶', '转氨酶', 'liver biochemistries', 'liver function', 'liver enzymes', 'liver blood tests', 'suspected liver disease'),
    '肾功能': ('肾功能', '慢性肾病', '尿酸', 'kidney function', 'chronic kidney disease', 'uric acid'),
    '血常规': ('血常规', '全血细胞计数', 'complete blood count', 'haematology', 'hematology'),
    '甲状腺功能': ('甲状腺功能', 'thyroid function', 'thyroid function tests'),
    '体格测量': ('体重管理', '体质指数', 'weight management', 'body mass index'),
    '心肌标志物': ('心肌损伤', '心肌酶', 'myocardial injury', 'cardiac biomarkers'),
}

EXTRA_TERMS = {
    'ldl': ('LDL-C', 'low-density lipoprotein cholesterol', '坏胆固醇'),
    'sdldl': ('sdLDL-C', 'small dense LDL cholesterol', '小而密低密度脂蛋白'),
    'hdl': ('HDL-C', 'high-density lipoprotein cholesterol', '好胆固醇'),
    'lpa': ('lipoprotein(a)', 'lipoprotein (a)', 'lipoprotein little a'),
    'apoe': ('Apo-E', 'Apo E', 'apolipoprotein E'),
    'apob': ('apolipoprotein B',),
    'apoa1': ('ApoA-I', 'apolipoprotein A-I'),
    'sbp': ('systolic blood pressure', 'systolic pressure'),
    'dbp': ('diastolic blood pressure', 'diastolic pressure'),
    'fbg': ('FPG', 'fasting plasma glucose', 'fasting blood glucose'),
    'glucose': ('blood glucose',),
    'tg': ('triglycerides', 'triglyceride'),
    'tc': ('total cholesterol',),
    'alt': ('alanine aminotransferase',),
    'ast': ('aspartate aminotransferase',),
    'alp': ('alkaline phosphatase',),
    'ggt': ('gamma-glutamyl transferase',),
    'creatinine': ('creatinine',),
    'hba1c': ('glycated hemoglobin', 'glycated haemoglobin'),
    'egfr': ('estimated glomerular filtration rate',),
    'hgb': ('hemoglobin', 'haemoglobin'),
    'wbc': ('white blood cell count', 'leukocyte count'),
    'rbc': ('red blood cell count', 'erythrocyte count'),
    'plt': ('platelet count',),
    'tsh': ('thyroid stimulating hormone', 'thyroid-stimulating hormone'),
    'ft4': ('free thyroxine', 'free T4'),
    'ft3': ('free triiodothyronine', 'free T3'),
    'ua': ('uric acid', 'urate'),
    'tbil': ('total bilirubin',),
    'ckmb': ('creatine kinase mb', 'CKMB'),
}

_CLINICAL = re.compile(
    r'建议|指南|检测|评估|鉴别|病因|危险因素|风险|异常|参考范围|诊断|治疗|管理|复查|'
    r'\b(?:recommend\w*|guideline\w*|assess\w*|risk|diagnos\w*|treat\w*|management|screen\w*|'
    r'aetiolog\w*|etiolog\w*|differential diagnos\w*|follow.up|reference interval|measurement|monitor\w*|clinical|cut.?off|threshold)\b')
_QUESTION_INTENTS = {
    'comparison': (r'变化|趋势|对比|上次|历次|历史|compar|trend', '复查 指标变化 检测条件', 'follow-up monitoring change'),
    'cause': (r'为什么|原因|影响因素|caus|why', '异常 原因 影响因素', 'causes determinants abnormal'),
    'measurement': (r'单位|换算|参考范围|检测方法|unit|assay', '检测 单位 参考范围', 'measurement units reference interval'),
    'management': (r'怎么办|改善|处理|下一步|复查|目标|用药|预防|治疗|manage|treat|target', '风险评估 管理 复查', 'risk assessment management follow-up'),
    'definition': (r'是什么|什么意思|何谓|定义|what is', '定义 含义 检测', 'definition interpretation measurement'),
}
_DEFAULT_FOCUS = ('异常 风险评估 临床意义', 'abnormal clinical significance risk assessment')
_BIBLIOGRAPHY = re.compile(r'^(?:references|bibliography|参考文献|参考资料)(?:\s*/|$)')
_PEDIATRIC = re.compile(r'儿童|青少年|儿科|小儿|新生儿|婴儿|\b(?:pediatric|paediatric|newborns?|infants?|children|adolescents?)\b')
_ADULT = re.compile(r'成人|成年人|\badults?\b')
_MATERNAL = re.compile(r'妊娠|孕妇|孕期|产妇|产后|母乳|哺乳期|围产期|胎儿|'
                       r'\b(?:pregnan\w*|preeclampsia|eclampsia|gestational|breast ?milk|breastfeed\w*|lactation|postpartum|maternal|perinatal)\b')
_WOMEN = re.compile(r'^(?:妇女|女性(?:人群|患者|专章)?|绝经后(?:女性)?|women|female patients|postmenopausal women)(?:\s*$|\s*[:：])')
_MEN = re.compile(r'^(?:男性(?:人群|患者|专章)?|men|male patients)(?:\s*$|\s*[:：])')
_LEARNING = re.compile(r'learning objectives|review questions|critical thinking questions|chapter review|复习题|学习目标')
_SPECIAL_SETTING = re.compile(r'灾难|难民|人道主义|covid.?19|humanitarian|disaster|refugees')
_RESEARCH_OR_DRUG = re.compile(r'新药|新型.{0,15}药|药物治疗|\b(?:drug therapy|new .*drugs?|phase [1-4iv]+|lipid-lowering drugs)\b')
_SPECIAL_LIPID_FRACTION = re.compile(r'\bsdldl\b|\bsdldl-c\b|small[, -]+dense ldl|小而密低密度脂蛋白')
_APOE_CONCENTRATION = re.compile(
    r'(?:serum|plasma|血清|血浆)\s*(?:concentration of\s+)?(?:apoe|apo-e|apolipoprotein e|载脂蛋白e)'
    r'|(?:apoe|apo-e|apolipoprotein e|载脂蛋白e)\s*(?:concentrations?|levels in (?:serum|plasma)|浓度|血清浓度|血浆浓度)')
_ASSESSMENT_SECTION = re.compile(r'风险评估|检测|测量|参考|阈值|诊断|随访|'
                                 r'risk assessment|testing|measurement|reference|threshold|diagnos|follow.up')
_LOW_RISK = re.compile(r'low[- ](?:overall )?risk|低危|低风险')
_DOSING_SECTION = re.compile(r'剂量方案|药物剂量|受体阻滞剂|通道阻滞剂|药名|'
                             r'dose regimens?|dosing|dosage|channel blockers?|receptor blockers?')
_DELIVERY_SECTION = re.compile(r'人员提供治疗|工作人员开展治疗|任务转移|task (?:shifting|sharing)|nonphysician')
_FIBROSIS_STAGING = re.compile(r'纤维化分期|fibrosis staging|stage of liver fibrosis')
_FIBROSIS_QUESTION = re.compile(r'纤维化|肝硬化|脂肪肝|弹性成像|cirrhosis|fibrosis|steatosis|steatotic|masld|fib-4')
_MEDICATION_REQUEST = re.compile(r'服药|药物|用药|药品|副作用|药名|用过|服用|medicine|drug|medication')
_EVIDENCE_TYPES = {
    'risk_enhancer': r'风险增强|危险增强|风险修饰|risk enhanc|risk modifi',
    'risk_stratification': r'风险分层|危险分层|总体风险|overall risk|risk stratification|risk assessment',
    'clinical_threshold': r'诊断(?:标准|阈值|界值|切点)|diagnostic (?:criteria|threshold|cut.?off)|threshold for diagnosis',
    'treatment_target': r'治疗目标|干预目标|目标值|达标|treatment (?:goal|target)|target levels?|therapeutic goal',
    'treatment_start': r'药物治疗(?:的)?(?:血压)?阈值|(?:initiat\w*|start\w*)[^.。]{0,55}(?:treatment|therapy)',
    'population_reference': r'参考标准|参考范围|reference (?:standard|range|interval)|desirable level',
}
_DIRECT_RISK = re.compile(r'directly classified as (?:very )?high[- ]risk|直接(?:列为|归为|划为|评为|判定为)(?:极)?高危', re.I)
_RISK_FLOOR = re.compile(rf'\s*(?:≥|>=|＞=)\s*(\d+(?:\.\d+)?)\s*({MEASUREMENT_UNIT})', re.I)


def meets_direct_risk_floor(passage, readings):
    """Prioritize evidence when a verified numerical comparison is possible."""
    for claim in citation_claims(passage):
        if not _DIRECT_RISK.search(claim):
            continue
        for name in ANALYTE.finditer(claim):
            limit = _RISK_FLOOR.match(claim[name.end():])
            if not limit:
                continue
            for row in readings:
                if row['code'] not in ALIAS_CODES.get(name[0].casefold(), ()):
                    continue
                value = convert_measurement(row['code'], row['value'], row['unit'], limit[2])
                if value is not None and value >= float(limit[1]):
                    return True
    return False


@dataclass(frozen=True)
class SearchPlan:
    indicators: tuple[str, ...]
    borderline: tuple[str, ...]
    groups: tuple[str, ...]
    phrases: tuple[str, ...]
    keywords: tuple[str, ...]
    intent: str
    lanes: tuple[tuple[str, str], ...]


def _canonical(code):
    return 'lpa' if code in ('lpa_nmol', 'lpa_mg_l') else code


def indicator_terms(code):
    return tuple(dict.fromkeys((CATALOG[code]['name'], *INDICATOR_TERMS.get(code, ()), *EXTRA_TERMS.get(code, ()))))


def _normalize(value):
    return re.sub(r'\s*\)', ')', re.sub(r'\s*\(\s*', '(', kb.normalize(value)))


def _mentions(value, terms):
    return any(kb.contains(_normalize(term), value) for term in terms)


def plan_search(question, findings, profile, *, joint_focus=False):
    normalized = _normalize(question)
    explicit = [_canonical(code) for code in CATALOG if _mentions(normalized, indicator_terms(code))]
    abnormal = [code for report in findings for code in report.get('abnormal_codes', ()) if code in CATALOG]
    borderline = tuple(dict.fromkeys(_canonical(row['code']) for report in findings
                                    for row in selected_report_values(report) if report_near_boundaries(row)))
    measured = [code for report in findings for code in report.get('current_codes', ()) if code in CATALOG]
    indicators = tuple(dict.fromkeys([*explicit, *map(_canonical, abnormal), *borderline,
                                      *map(_canonical, measured[:8] if not abnormal and not borderline else [])]))
    groups = tuple(dict.fromkeys([*(CATALOG[code]['group'] for code in indicators),
                                  *(group for group, terms in TOPIC_TERMS.items() if group in normalized or _mentions(normalized, terms))]))
    intent, focus = next(((key, (zh, en)) for key, (pattern, zh, en) in _QUESTION_INTENTS.items()
                          if re.search(pattern, normalized)), ('review', _DEFAULT_FOCUS))
    age = profile.get('年龄')
    sex = profile.get('性别')
    population = ('儿童' if age is not None and age < 18 else '老年人' if age is not None and age >= 65 else '成人' if age is not None else '')
    population_en = {'儿童': 'children', '老年人': 'older adults', '成人': 'adults', '': ''}[population]
    keywords, lanes = [], []
    for code in indicators:
        terms = indicator_terms(code)
        english = next((term for term in reversed(terms) if term.isascii() and len(term) > 4), '')
        group = CATALOG[code]['group']
        topics = TOPIC_TERMS.get(group, (group,))
        variants = ' '.join(term for term in terms if term.isascii())
        lanes.append((code, ' '.join(filter(None, [terms[0], variants, topics[0], focus[0], population, sex]))))
        if english:
            lanes.append((code, ' '.join(filter(None, [english, focus[1], population_en, {'男': 'male', '女': 'female'}.get(sex)]))))
        if code in borderline:
            lanes.append((code, f'{terms[0]} 接近参考界限 检测意义 复查 {population}'.strip()))
        keywords.extend(terms)
    procedures = {clinical_applicability.protocol_label(row) for report in findings
                  for row in selected_report_values(report) if row['code'] in clinical_applicability.GLUCOSE_CODES}
    if procedures and clinical_applicability.GLUCOSE_CODES.intersection(indicators):
        labels = {
            'ogtt_75g_2h': ('75克口服葡萄糖耐量试验 两小时 静脉血浆', '75 g OGTT 2-hour plasma glucose'),
            'ordinary_postmeal': ('普通餐后血糖 检测条件 口服糖耐量试验 区别', 'postprandial blood glucose measurement versus OGTT'),
            'fasting_glucose': ('空腹血糖 测量条件 诊断适用', 'fasting plasma glucose diagnostic conditions'),
            None: ('血糖 检测条件不明 核对采样与试验方法', 'glucose sample conditions fasting meal glucose load'),
        }
        for procedure in sorted(procedures, key=lambda value: value or ''):
            lanes.extend(('glucose_method', query) for query in labels[procedure])
    for group in groups:
        terms = TOPIC_TERMS.get(group, (group,))
        keywords.extend(terms)
        if not any(CATALOG[code]['group'] == group for code in indicators):
            lanes.append((group, f'{terms[0]} {focus[0]} {population}'.strip()))
    if len(indicators) > 1:
        names = [indicator_terms(code)[0] for code in indicators]
        english = [next((term for term in reversed(indicator_terms(code)) if term.isascii()), code) for code in indicators]
        lanes.extend((('joint', ' '.join([*names, '联合解读 危险因素 风险分层', population]).strip()),
                      ('joint', ' '.join([*english, 'combined findings risk assessment', population_en]).strip())))
        for group in groups:
            related = [indicator_terms(code)[0] for code in indicators if CATALOG[code]['group'] == group]
            if 1 < len(related) < len(indicators):
                lanes.append(('joint', f"{' '.join(related)} {group} 指标关联 临床评估 {population}".strip()))
    if joint_focus and intent in ('review', 'management', 'comparison'):
        for group in groups:
            primary = [code for code in indicators if CATALOG[code]['group'] == group]
            peers = [code for code in dict.fromkeys(map(_canonical, measured))
                     if code not in primary and CATALOG[code]['group'] == group]
            codes = list(dict.fromkeys([*primary, *peers]))[:5]
            if len(codes) < 2:
                continue
            names = [indicator_terms(code)[0] for code in codes]
            english = [next((term for term in reversed(indicator_terms(code)) if term.isascii()), code) for code in codes]
            lanes.extend((('differential', ' '.join([*names, '联合表现 鉴别 复查', population]).strip()),
                          ('differential', ' '.join([*english, 'combined pattern differential follow-up', population_en]).strip())))
    return SearchPlan(indicators, borderline, groups, tuple(dict.fromkeys(query for _, query in lanes)),
                      tuple(dict.fromkeys(keywords)), intent, tuple(lanes))


def population_exclusion(chunk, document, profile):
    """Only use section scope or an explicit audience to infer exclusivity."""
    age, sex = profile.get('年龄'), profile.get('性别')
    path = kb.normalize(' / '.join(filter(None, (chunk.chapter_path or chunk.section, chunk.audience))))
    parts = [part.strip() for part in path.split(' / ')]
    if any(_BIBLIOGRAPHY.match(part) for part in parts) or _LEARNING.search(path):
        return 'references'
    if age is not None and age >= 18 and _PEDIATRIC.search(path) and not _ADULT.search(path):
        return 'pediatric'
    if age is not None and age < 18:
        if (_ADULT.search(path) or _ADULT.search(kb.normalize(document.title))) and not _PEDIATRIC.search(path):
            return 'adult_only'
    if sex == '男' and (_MATERNAL.search(path) or any(_WOMEN.match(part) for part in parts)):
        return 'maternal_or_female'
    if sex == '女' and any(_MEN.match(part) for part in parts):
        return 'male_only'
    return None


def _special_scope(chunk, document, plan, question, profile):
    path = _normalize(chunk.chapter_path or chunk.section)
    body = _normalize(chunk.original_text or chunk.summary)
    article = _normalize(document.title)
    question = _normalize(question)
    if _LEARNING.search(body[:120]) or re.match(r'^\s*(?:figure|图)\s*[0-9一二三四五六七八九十]', body):
        return 'learning_or_figure_caption'
    if body.startswith('表格:') and _LOW_RISK.search(body.splitlines()[0]) and not _LOW_RISK.search(question):
        return 'risk_group_unspecified'
    if _SPECIAL_SETTING.search(path) and not _SPECIAL_SETTING.search(question):
        return 'special_setting'
    if _DELIVERY_SECTION.search(path) and not _DELIVERY_SECTION.search(question):
        return 'service_delivery'
    if _FIBROSIS_STAGING.search(path) and not _FIBROSIS_QUESTION.search(question):
        return 'fibrosis_scope_unspecified'
    if re.match(r'^\d+(?:[.,]\d+)?\s*(?:mmhg|mmol|mg/dl|\d{3}\s)', path.split(' / ')[-1]):
        return 'layout_artifact'
    if _MATERNAL.search(path) and not _MATERNAL.search(question):
        return 'maternal_scope_unspecified'
    if (age := profile.get('年龄')) is not None and age < 18:
        if re.search(r'(?:\badults?\b|成人).{0,50}\d|\d.{0,35}(?:\badults?\b|成人)|over \d+ years of age', body):
            return 'adult_reference_values'
    document_topics = {group for group, terms in TOPIC_TERMS.items() if _mentions(article, terms)}
    if document_topics and not document_topics.intersection(plan.groups):
        return 'different_document_topic'
    if _DOSING_SECTION.search(path) and not _MEDICATION_REQUEST.search(question):
        return 'dosing_scope_unspecified'
    if (_RESEARCH_OR_DRUG.search(path) and not _MEDICATION_REQUEST.search(question)
            and not _ASSESSMENT_SECTION.search(path.split(' / ')[-1])):
        return 'treatment_scope_unspecified'
    return None


def _fulltext_ranks(db, terms):
    if db.get_bind().dialect.name != 'mysql':
        return {}
    # MySQL boolean operators in abbreviations such as Lp(a) must not become query syntax.
    safe_terms = ' '.join(re.sub(r'[^\w\s]', ' ', token) for token in terms)
    if not safe_terms.strip():
        return {}
    score = match(kb.KnowledgeChunk.title, kb.KnowledgeChunk.summary, against=safe_terms, in_boolean_mode=True)
    try:
        with db.begin_nested():
            result = db.execute(kb.active_chunks().with_only_columns(kb.KnowledgeChunk.id, score.label('score'))
                .where(kb.KnowledgeChunk.retrievable.is_(True), score)
                .order_by(desc('score'), kb.KnowledgeChunk.id).limit(RECALL_LIMIT)).all()
        return {identifier: rank for rank, (identifier, _) in enumerate(result, 1)}
    except SQLAlchemyError as exc:
        logger.warning('Clinical MySQL full-text unavailable: %s', type(exc).__name__)
        return {}


def _vector_scores(rows, phrases):
    if not rows or not phrases:
        return {}, {}
    queries = kb._vector_queries(phrases)
    if not queries:
        return {}, {}
    import numpy as np
    vectors, identifiers = [], []
    model = os.getenv('KNOWLEDGE_EMBEDDING_MODEL', kb.DEFAULT_EMBEDDING_MODEL)
    for chunk, _ in rows:
        if chunk.embedding_model == model and chunk.embedding and len(chunk.embedding) == queries[0].size * 4:
            vectors.append(np.frombuffer(chunk.embedding, dtype=np.float32))
            identifiers.append(chunk.id)
    if not vectors:
        return {}, {}
    vectors = np.stack(vectors)
    vectors /= np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-8)
    queries = np.stack(queries)
    queries /= np.maximum(np.linalg.norm(queries, axis=1, keepdims=True), 1e-8)
    similarities = vectors @ queries.T
    best = similarities.max(axis=1)
    hits = np.argsort(-similarities, axis=0, kind='stable')[:RECALL_LIMIT]
    ranks = {}
    for rank, indexes in enumerate(hits, 1):
        for index in indexes:
            ranks.setdefault(identifiers[index], rank)
    return {identifier: float(value) for identifier, value in zip(identifiers, best)}, ranks


def _evidence_features(chunk, plan, terms, topics):
    path = (chunk.chapter_path or chunk.section).split(' / ')[-2:]
    heading = _normalize(' '.join([chunk.title or '', *path]))
    passage = _normalize(chunk.original_text or chunk.summary)
    if passage.startswith('表格:'):
        # Footnotes provide units and applicability for a matching row. An
        # abbreviation expanded only in a footnote does not answer the question.
        passage = '\n'.join(line for line in passage.splitlines() if re.match(r'^行:', line))
    body_matches = {code for code in plan.indicators
                    if chunk.indicator_code == code or _mentions(passage, terms[code])}
    heading_matches = {code for code in plan.indicators if _mentions(heading, terms[code])}
    # A bilirubin-pattern section can support differentiating an abnormal total
    # result even if it describes fractions instead of repeating the lab name.
    if ('tbil' in plan.indicators and plan.intent in ('review', 'cause', 'management')
            and re.search(r'胆红素分型|高胆红素血症|isolated raised bilirubin|hyperbilirubin(?:a)?emia', heading)
            and re.search(r'非结合胆红素|结合胆红素|间接胆红素|unconjugated bilirubin|conjugated bilirubin', passage)):
        body_matches.add('tbil')
        heading_matches.add('tbil')
    # A section heading can identify a subject, but the passage must mention
    # the actual measurement to count as coverage for that indicator.
    topic_body = any(_mentions(passage, topics[group]) for group in topics)
    topic_heading = any(_mentions(heading, topics[group]) for group in topics)
    clinical = bool(_CLINICAL.search(passage))
    # Serum ApoE concentration and APOE genotype are different tests. Genetic
    # papers alone cannot interpret a measured ApoE concentration.
    if 'apoe' in body_matches and not _APOE_CONCENTRATION.search(passage):
        body_matches.discard('apoe')
        heading_matches.discard('apoe')
    if 'ldl' in body_matches and _SPECIAL_LIPID_FRACTION.search(heading):
        body_matches.discard('ldl')
        heading_matches.discard('ldl')
    return body_matches, heading_matches, topic_body, topic_heading, clinical


_TABLE_NUMBER = re.compile(r'(?:\btable\s*|表\s*)([0-9]+[a-z]?)(?![a-z0-9])', re.I)


def table_evidence_type(caption):
    normalized = _normalize(caption)
    if re.search(r'risk.enhanc|风险增强|危险增强', normalized):
        return 'risk_enhancer'
    if re.search(r'reference standard|reference value|参考标准|参考值', normalized):
        return 'population_reference'
    return None


def expand_referenced_tables(db, found, rows, plan, question, profile, facts, abnormal):
    """Expose each complete, approved table as one citation within its document version."""
    references = {(item['document_id'], ref.casefold()) for item in found
                  for ref in _TABLE_NUMBER.findall(item['excerpt'])}
    # A relevant guideline passage can discuss risk without naming its table.
    # Search its reviewed tables for the actual clinical question as well.
    documents = {item['document_id'] for item in found}
    targets = {code: indicator_terms(code) for code in abnormal if code in CATALOG}
    best = {}
    groups = {}
    for chunk, document in rows:
        location = chunk.location or {}
        if location.get('kind') != 'table':
            continue
        caption = (chunk.original_text or chunk.summary).splitlines()[0]
        match = _TABLE_NUMBER.search(caption)
        if not match or document.id not in documents:
            continue
        number = match[1].casefold()
        purpose = table_evidence_type(caption)
        if purpose and targets:
            body = _normalize(chunk.original_text or chunk.summary)
            hits = sum(_mentions(body, synonyms) for synonyms in targets.values())
            if hits and (purpose not in best or hits > best[purpose][0]):
                best[purpose] = (hits, document.id, number)
        groups.setdefault((document.id, caption, location.get('block_start')), []).append((chunk, document))
    references.update((doc_id, number) for _, doc_id, number in best.values())
    for (doc_id, caption, block), parts in groups.items():
        if block is None or (doc_id, _TABLE_NUMBER.search(caption)[1].casefold()) not in references:
            continue
        # Existing imports also have block_start and part. Inspect all sibling IDs so a
        # withdrawn or unreviewed row cannot silently turn into a complete table.
        ids = set(db.scalars(select(kb.KnowledgeChunk.id).where(
            kb.KnowledgeChunk.document_id == doc_id,
            kb.KnowledgeChunk.location['block_start'].as_integer() == block,
            kb.KnowledgeChunk.location['kind'].as_string() == 'table')))
        part_numbers = [chunk.location.get('part') for chunk, _ in parts]
        complete = (ids == {chunk.id for chunk, _ in parts}
                    and set(part_numbers) == set(range(len(parts)))
                    and all(chunk.location.get('part_count', len(parts)) == len(parts) for chunk, _ in parts))
        for chunk, document in parts:
            scope = _special_scope(chunk, document, plan, question, profile)
            if (population_exclusion(chunk, document, profile) or scope not in (None, 'risk_group_unspecified')
                    or not set(chunk.required_facts or []).issubset(facts)):
                complete = False
        if not complete:
            continue
        ordered = sorted(parts, key=lambda pair: pair[0].location['part'])
        first, document = ordered[0]
        table = kb.source(first, document)
        # One citation represents one table. Keep every row in order, and show
        # repeated column headers and notes just once in both the model and UI.
        headers, body, notes = [], [], []
        for chunk, _ in ordered:
            for line in (chunk.original_text or chunk.summary).splitlines():
                if line.startswith(('表格：', '列标题：')):
                    if line not in headers:
                        headers.append(line)
                elif line.startswith(('脚注：', '注：')):
                    if line not in notes:
                        notes.append(line)
                else:
                    body.append(line)
        table.update(excerpt='\n'.join([*headers, *body, *notes]), table_chunk_ids=sorted(ids),
                     applicability='结合表题、单位及脚注，仅在符合表中人群和条件时用于个人判断。' + (first.applicability or ''))
        if purpose := table_evidence_type(caption):
            table['evidence_types'] = [purpose]
        found[:] = [item for item in found if item['chunk_id'] not in ids]
        found.append(table)


def retrieve_report(db, question, findings, profile, *, facts=(), limit=None, ranking=None, joint_focus=False):
    """Recall by medical phrases and cosine, then rerank with passage-level support."""
    kb._retrieval_mode.set('lexical')
    add_risk_slot = limit is None and 'KNOWLEDGE_TOP_K' not in os.environ
    limit = max(1, min(5, limit if limit is not None else int(os.getenv('KNOWLEDGE_TOP_K', '4'))))
    plan = plan_search(question, findings, profile, joint_focus=joint_focus)
    ranking = ranking or os.getenv('KNOWLEDGE_REPORT_RANKING', 'rule')
    threshold = RERANK_MIN_SCORE
    audit = {'rerank_version': RERANK_VERSION, 'threshold': threshold, 'intent': plan.intent,
             'indicators': list(plan.indicators), 'borderline_indicators': list(plan.borderline),
             'topics': list(plan.groups), 'queries': list(plan.phrases),
             'query_lanes': [{'scope': scope, 'query': query} for scope, query in plan.lanes],
             'keywords': list(plan.keywords), 'recall': [], 'selected': [], 'uncovered': list(plan.indicators),
             'excluded_by_population': {}, 'filtered_examples': [], 'retrieval_mode': 'lexical',
             'ranking_requested': ranking, 'ranking_used': 'rule'}
    if not plan.phrases:
        return [], audit
    rows = list(db.execute(kb.active_chunks().where(kb.KnowledgeChunk.retrievable.is_(True))
                           .order_by(kb.KnowledgeChunk.id)))
    terms = {code: indicator_terms(code) for code in plan.indicators}
    topics = {group: TOPIC_TERMS.get(group, (group,)) for group in plan.groups}
    facts = set(facts)
    eligible, excluded = [], {}
    for chunk, document in rows:
        reason = population_exclusion(chunk, document, profile) or _special_scope(chunk, document, plan, question, profile)
        if reason or not set(chunk.required_facts or []).issubset(facts):
            reason = reason or 'required_facts'
            excluded[reason] = excluded.get(reason, 0) + 1
            if len(audit['filtered_examples']) < 16:
                matches, _, topic_body, topic_heading, _ = _evidence_features(chunk, plan, terms, topics)
                if matches or (topic_body and topic_heading):
                    audit['filtered_examples'].append({
                        'id': f'KB-{chunk.id:03}', 'document': document.title, 'chapter': chunk.chapter_path or chunk.section,
                        'excerpt': (chunk.original_text or chunk.summary)[:260], 'reason': reason})
        else:
            eligible.append((chunk, document))
    audit['excluded_by_population'] = excluded
    lexical_native = _fulltext_ranks(db, plan.keywords)
    for code in plan.indicators:
        for identifier, rank in _fulltext_ranks(db, terms[code]).items():
            lexical_native[identifier] = min(rank, lexical_native.get(identifier, rank))
    cosine, vector_ranks = ({}, {}) if ranking == 'lexical' else _vector_scores(eligible, plan.phrases)
    mode = 'hybrid' if cosine else 'lexical'
    kb._retrieval_mode.set(mode)

    features = {chunk.id: _evidence_features(chunk, plan, terms, topics) for chunk, _ in eligible}
    lexical = sorted((chunk.id for chunk, _ in eligible if features[chunk.id][0] or
                      features[chunk.id][1] or (features[chunk.id][2] and features[chunk.id][3])),
                     key=lambda identifier: (-len(features[identifier][0]), -len(features[identifier][1]),
                                             -int(features[identifier][4]), lexical_native.get(identifier, 999), identifier))
    lexical_ranks = {identifier: rank for rank, identifier in enumerate(lexical, 1)}
    candidates = set(lexical) | set(lexical_native) | set(vector_ranks)
    ranked = []
    for chunk, document in eligible:
        identifier = chunk.id
        if identifier not in candidates:
            continue
        markers, heading, topic_body, topic_heading, clinical = features[identifier]
        similarity = cosine.get(identifier)
        passage = kb.normalize(chunk.original_text or chunk.summary)
        section = kb.normalize((chunk.chapter_path or chunk.section).split(' / ')[-1])
        is_references = bool(re.match(r'^(?:\[?\d+\]?\s+)?[A-Z][\w-]+\s+[A-Z]\.', (chunk.original_text or '').strip()))
        score = (0.51 if markers else 0.28 if topic_body and topic_heading else 0.0)
        score += 0.11 if markers & heading else 0.0
        score += 0.10 if topic_body else 0.0
        score += 0.08 if topic_heading else 0.0
        score += 0.13 if clinical else 0.0
        score += 0.05 if len(markers) > 1 else 0.0
        score += min(0.08, max(0.0, (similarity or 0) - 0.25) * 0.20)
        if plan.intent in ('review', 'measurement', 'management', 'comparison') and _ASSESSMENT_SECTION.search(section):
            score += 0.09
        if plan.intent == 'definition' and markers:
            score += 0.07
        if plan.intent == 'management' and re.search(r'风[险險]|干预|治疗|随访|管理|risk|target|treat|follow.up|management',
                                                     passage):
            score += 0.04
        if markers and not clinical and plan.intent != 'definition':
            score -= 0.15
        # Passage relevance is an absolute gate; reciprocal ranks only break
        # ties and cannot rescue a weakly related vector or keyword match.
        passed = bool((markers or (topic_body and topic_heading and clinical)) and score >= threshold and not is_references)
        reason = ('bibliography' if is_references else
                  'no_direct_support' if not (markers or (topic_body and topic_heading and clinical)) else
                  'below_threshold' if not passed else 'eligible')
        purposes = [kind for kind, pattern in _EVIDENCE_TYPES.items() if re.search(pattern, section + '\n' + passage)]
        fused = sum(1 / (60 + ranks[identifier]) for ranks in (lexical_ranks, lexical_native, vector_ranks)
                    if identifier in ranks)
        entry = {'id': f'KB-{identifier:03}', 'document': document.title, 'version': document.version,
                 'chapter': chunk.chapter_path or chunk.section, 'keyword_rank': lexical_ranks.get(identifier),
                 'vector_rank': vector_ranks.get(identifier), 'similarity': round(similarity, 4) if similarity is not None else None,
                 'rerank_score': round(score, 4), 'matches': sorted(markers), 'heading_matches': sorted(heading),
                 'passes': passed, 'reason': reason, 'evidence_types': purposes,
                 'excerpt': (chunk.original_text or chunk.summary)[:320]}
        ranked.append((entry, score, fused, chunk, document))
    ranked.sort(key=lambda item: (-item[1], -item[2], item[3].id))
    audit['recall'] = [row[0] for row in ranked[:40]]
    audit['retrieval_mode'] = mode
    audit['candidate_count'] = len(ranked)
    approved = [row for row in ranked if row[0]['passes']]
    if ranking == 'cross_encoder' and len(approved) > 1:
        head = approved[:knowledge_rerank.TOP_CANDIDATES]
        passages = [f'{row[0]["chapter"]}\n{(row[3].original_text or row[3].summary)[:700]}' for row in head]
        scores = knowledge_rerank.score_passages(question[:800], passages)
        if scores is not None:
            for row, score in zip(head, scores):
                row[0]['cross_encoder_score'] = round(score, 5)
            reranked = [row for _, row in sorted(zip(scores, head), key=lambda pair: -pair[0])]
            approved = reranked + approved[len(head):]
            audit['ranking_used'] = knowledge_rerank.MODEL
        else:
            audit['ranking_fallback'] = 'model_unavailable'
    ordered = [max((row for row in approved if code in row[0]['matches']),
                   key=(lambda row: (row[0].get('cross_encoder_score', float('-inf')), row[1] +
                                     (0.06 if code in row[0]['heading_matches'] else 0))), default=None)
               for code in plan.indicators]
    joint = next((row for row in approved if len(row[0]['matches']) >= 2
                  and set(row[0]['evidence_types']).intersection(('risk_enhancer', 'risk_stratification', 'treatment_target'))), None)
    audit['joint_candidate'] = joint[0]['id'] if joint else None
    direct_risk = None
    if len(findings) == 1 and plan.intent in ('review', 'management'):
        current = [row for row in selected_report_values(findings[0]) if row['finding'] == '高于报告参考范围']
        if current:
            direct_risk = next((row for row in approved if 'risk_stratification' in row[0]['evidence_types']
                                and meets_direct_risk_floor(row[3].original_text or row[3].summary, current)), None)
    audit['direct_risk_candidate'] = direct_risk[0]['id'] if direct_risk else None
    found, seen, covered = [], set(), set()
    leading = [direct_risk, joint, *ordered] if joint_focus else [direct_risk, *ordered, joint]
    for row in [*filter(None, leading), *approved]:
        entry, _, _, chunk, document = row
        key = (document.id, chunk.chapter_path or chunk.section, tuple(entry['matches']))
        if key in seen:
            continue
        seen.add(key)
        item = kb.source(chunk, document)
        entry['reason'] = 'selected'
        item.update(retrieval_mode=mode, matched_indicators=entry['matches'], evidence_types=entry['evidence_types'])
        found.append(item)
        if entry not in audit['recall']:
            audit['recall'].append(entry)
        covered.update(entry['matches'])
        if len(found) >= limit:
            break
    assessment = re.compile(r'overall risk assessment|overall risk stratification|总体风险评估|总体危险分层')
    if add_risk_slot and findings and len(plan.indicators) > 1 and plan.intent in ('review', 'management') and len(found) < 5:
        risk = next((row for row in approved if row[0]['matches'] and 'risk_stratification' in row[0]['evidence_types']
                     and assessment.search(kb.normalize(row[3].section))), None)
        if risk and not any(assessment.search(kb.normalize(item['section'])) for item in found):
            entry, _, _, chunk, document = risk
            item = kb.source(chunk, document)
            item.update(retrieval_mode=mode, matched_indicators=entry['matches'], evidence_types=entry['evidence_types'])
            entry['reason'] = 'selected'
            found.append(item)
            covered.update(entry['matches'])
            if entry not in audit['recall']:
                audit['recall'].append(entry)
            audit['risk_candidate'] = item['id']
    abnormal = {code for finding in findings for code in finding.get('abnormal_codes', ())}
    expand_referenced_tables(db, found, rows, plan, question, profile, facts, abnormal)
    audit['selected'] = [item['id'] for item in found]
    for entry in audit['recall']:
        if entry['reason'] == 'eligible':
            entry['reason'] = 'eligible_not_selected'
    audit['uncovered'] = [code for code in plan.indicators if code not in covered]
    return found, audit
