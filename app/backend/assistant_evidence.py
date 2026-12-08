"""Citation checks and minimum disclosure for assistant model requests."""

import re

from backend import clinical_applicability, health_facts, report_time_support
from backend.fact_provenance import medication_plan_requested, medication_record_fields, provenance_issue, source_label
from backend.health_trends import comparison_kind, measurement_groups
from backend.indicator_catalog import MEASUREMENT_UNIT, canonical_unit
from backend.medical_context import (
    CHANGE, UNSAFE_MEDICATION_DIRECTIVE, UNSAFE_UNQUALIFIED_SELF_MEDICATION,
    matches_value, rounding_tolerance,
)
from backend.report_time_support import indicator_codes as _indicator_codes

CITATION = re.compile(r'\[\s*((?:KB|REPORT)-[0-9A-Za-z_-]+)\s*\]', re.I)
CITATION_TOKEN = re.compile(r'(?<![A-Z0-9_-])(?:KB|REPORT)-[0-9A-Z_-]+', re.I)
SOURCE_MARKER = re.compile(r'(?:\[|【)\s*((?:KB|REPORT|FACT)[-－][^\]】\n]{0,48})\s*(?:\]|】)', re.I)
MARKDOWN_LINK = re.compile(r'\[([^]\n]*)\]\(https?://[^)\s]+\)', re.I)
CITATION_PROMPT = (
    '把报告事实、医学依据、分析推测和缺失信息写清楚。用 [REPORT-数字] 标示用到的个人报告，'
    '用 [KB-数字] 标示真正支持当前说法的已审资料。请紧邻相应句子标注，使用资料里给出的完整编号。'
    '可以补充可靠、低风险的通用医学知识，用「一般来说」等自然措辞交代来源层次。通用提示不挂文献编号。'
    '只在会改变判断时说明具体不确定性，合并在一处。不要在正文里描述知识库检索状态。'
    '分开说明本次实验室参考区间、诊断界值、风险增强阈值、启动治疗条件与个体化治疗目标。'
    '已记录的个人目标可注明来源后转述。直接发布新的个人诊断、确定风险等级或治疗目标需要经过临床审核且适用的决策证据。'
    '资料不足时解释已发现的风险信号、可能的原因和能改变判断的条件，给出仍有依据的下一步。'
    '报出指南数值时紧跟支持它的确切原文引用，并交代条件；勿编造指南、链接或引用。'
    '未人工确认的 OCR 指标要注明来源，具体有疑点的候选不可用于个人定量结论。'
    '缺失的资料只说明本次未提供，不推断档案是否存在相应记录。'
    '以自己的话综合陈述，禁止粘贴原文段落或整张表作为回答。文献书名、章节、页码由客户端从真实来源展开。'
    '一次说明同一项数据和结论，简要问题直接回答，不描述内部审核过程。'
)
_CLAIM_BREAK = re.compile(r'[。！？；;\n]|(?<!\d)\.(?=\s)')
FACT_CITATION = re.compile(r'\[\s*(FACT-[0-9]{1,12})\s*\]', re.I)
_LEADING_CITATIONS = re.compile(rf'^\s*(?:(?:{CITATION.pattern}|{FACT_CITATION.pattern})\s*)+', re.I)
_CLAIM_FRAGMENT = re.compile(r'[^。！？；\n]+(?:[。！？；]+(?:[ \t]*\[(?:KB|REPORT|FACT)-\d+\])*|(?=\n|$))|\n')
FACT_CITATION_PROMPT = (
    '有结构化健康事实时，只引用与回答直接相关的条目，紧邻对应句写 [FACT-编号]。'
    '清楚说是谁的记录，并说明是档案填报、自述、家属转述或与原报告关联的条目。记录日期与发病或检测日期不同。'
    'profile_relation 标明当前档案属于哪位亲属。self_report 指该档案成员自述，不能说成当前提问人代填。'
    '用户确认填报不代表临床核验。用药方案、实际服用、暂停和停止各有含义。疑似、否认和未知不能改写为确诊、排除或不存在。'
    '家族病史可提示进一步了解个人情况，不能证明该成员患病、赋予个人风险等级或替代个人检测。'
    '在用登记和用户自述的使用只支持档案所载状态与时间。开始时间不能证明连续服药、依从性或药物作用。'
)
_LIMIT_LABEL = (
    r'诊断(?:标准|界值|阈值|切点)|(?:高血压|家庭血压|诊室血压|空腹血糖受损|糖尿病前期)(?:的)?(?:阈值|界值|切点|起点)|'
    r'风险增强(?:因素)?(?:阈值|界值|切点)|'
    r'(?:启动|开始|起始)(?:药物)?治疗(?:的)?(?:阈值|界值|切点)|治疗(?:的)?目标(?:值)?|降脂目标|'
    r'(?:您|你)(?:的)?(?:目标(?:值)?|应控制在|应降(?:到|至))'
)
_CLINICAL_LIMIT = re.compile(
    rf'(?P<kind>{_LIMIT_LABEL})[^。；\n\d]{{0,36}}(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>{MEASUREMENT_UNIT})', re.I)
_CLINICAL_LIMIT_AFTER_NUMBER = re.compile(
    rf'(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>{MEASUREMENT_UNIT})\s*(?:才|便|即|就)?(?:达到|属于|作为|是|为)'
    rf'[^，,。；;\n]{{0,12}}?(?P<kind>{_LIMIT_LABEL})', re.I)
_SOURCE_NUMBER = re.compile(rf'(?<![A-Za-z0-9.])(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>{MEASUREMENT_UNIT})', re.I)
_MATH_BOUNDARY = re.compile(
    rf'(?<!\$)\$(?!\$)\s*\\(?P<operator>geq?|leq?|gt|lt)\s*'
    rf'(?P<value>\d+(?:\.\d+)?(?:\s*/\s*\d+(?:\.\d+)?)?)'
    rf'(?:\s*\\(?:text|mathrm)\{{\s*(?P<unit>{MEASUREMENT_UNIT})\s*\}})?\s*\$(?!\$)')
_MATH_OPERATORS = {'ge': '≥', 'geq': '≥', 'le': '≤', 'leq': '≤', 'gt': '>', 'lt': '<'}
_BOUNDARY_OPERATOR = re.compile(r'(?P<op>>=|<=|≥|≤|>|<|不低于|不少于|至少|达到|不高于|不超过|至多|低于|小于|不到|高于|大于|超过)\s*$')
_OPERATORS = {'≥': '>=', '≤': '<=', '不低于': '>=', '不少于': '>=', '至少': '>=', '达到': '>=',
              '不高于': '<=', '不超过': '<=', '至多': '<=', '低于': '<', '小于': '<', '不到': '<',
              '高于': '>', '大于': '>', '超过': '>'}
_REFERENCE_WORDS = re.compile(r'参考(?:范围|区间|上限|下限|界限|界值|阈值|值)|正常(?:范围|区间|上限|下限)|常用界限')
_CLASSIFIED_READING = re.compile(r'(?:高于|低于)(?:(?:本次|该次)?报告(?:标注的?)?)?参考(?:范围|区间|上限|下限)|'
                                 r'(?:高于|低于|处于|位于|在|仍属|属于|提示|判定为|为|是)\s*(?:\*\*)?(?:(?:健康)?(?:成人|成年(?:人)?|常规|一般|常见|人群|实验室)(?:的)?){0,3}'
                                 r'(?:正常|异常|偏高|偏低|升高|降低|参考范围内|参考区间内|(?:较为|比较)?理想)')
_RANGE_UNCERTAIN = re.compile(r'(?:无法|未能|尚不能|不能|不足以|不宜|未给出|未注明|不代表|未提供|是否|先核对)'
                              r'[^，,。；;]{0,22}$')
_DATE_IN_CLAIM = re.compile(r'(?<!\d)((?:19|20)\d{2})[-年](\d{1,2})[-月](\d{1,2})(?:日)?(?!\d)')
_DIAGNOSTIC_USE = re.compile(r'诊断|确诊|筛查')
_SUGAR_CRITERIA_STATUS = re.compile(
    r'(?P<conclusion>尚未达到|未达到|没有达到|不符合|已经达到|已达到|满足了?)'
    r'[^。；，,]{0,14}(?:糖尿病|糖调节受损|空腹血糖受损)[^。；，,]{0,8}(?:诊断|判定)(?:标准|界值|条件)')
_GLUCOSE_MENTION = re.compile(r'血糖|血浆葡萄糖|葡萄糖|ogtt|糖耐量', re.I)
_GLUCOSE_PROTOCOL_CONTEXT = re.compile(r'空腹|餐后|进餐|随机|负荷|糖尿病')
_GLUCOSE_AMOUNT = re.compile(rf'(?P<op>≥|≤|>=|<=|>|<|达到|不低于|不超过)\s*'
                            rf'(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>{MEASUREMENT_UNIT})', re.I)
_DIAGNOSTIC_AMOUNT_AFTER = re.compile(
    rf'(?P<value>\d+(?:\.\d+)?)\s*(?P<unit>{MEASUREMENT_UNIT})'
    r'\s*(?:可|可以|一般|通常|即)?\s*(?:作为|是|为|用作)'
    r'[^。；，,]{0,20}(?:诊断|分型)[^。；，,]{0,18}(?:阈值|界值|界限|标准|切点)', re.I)
_DIMENSION_CLAIM = re.compile(
    r'(?:(?:测量|采样|采血|检测|检验)(?:的)?(?P<dimension>条件|方法|场景|场所|口径)|口径)'
    r'(?:[（(][^）)\n]{1,30}[）)])?(?:本身|确实|完全|存在|并非|明确|略有|有|显著|明显){0,3}'
    r'(?P<assertion>不匹配|不一致|不同|相同|一致|差异)')
_CONDITION_UNCERTAINTY = re.compile(r'(?:无法|不能|未能|尚难|尚不能|不等于|不代表|可能|是否|问清|核对|确认|若|如果)[^。；，,]{0,13}$')
_PERSONAL_RISK = re.compile(
    r'(?:您|你|该成员|这位(?:患者|成员)|本次报告).{0,16}(?:属于|已(?:达到|归为)|是|判定为|直接归为|处于)[：:\s]*(?:心血管)?'
    r'(?:极高危|超高危|很高危|高危|中危|低危)(?:人群|患者|组|风险)?|'
    r'^(?:个人|总体|心血管)?风险(?:分层|等级)[：:\s]+(?:极高危|超高危|高危|中危|低危)')
_PERSONAL_DIAGNOSIS = re.compile(
    r'(?:您|你|该成员|这位(?:患者|成员)|本次报告).{0,12}(?:已确诊|可确诊|可以确诊|明确诊断为|可诊断为|已经患有|确诊为)'
    r'|^(?:临床)?诊断[：:\s]+(?:糖尿病|高血压|肾病|甲亢|甲减|贫血)')
# Absence of a recorded diagnosis cannot assign a subject to a lower risk tier
# or rule out a disease. Keep this deterministic gate for explicit exclusions.
_RISK_EXCLUSION = re.compile(
    r'(?P<verb>已经排除|已排除|排除了|排除|去掉了?|剔除了?)'
    r'[^，,。；;]{0,14}(?:极高危|超高危|高危|中危|低危|心血管疾病|冠心病|高血压|糖尿病|脂肪肝|肝病病因|肝病|胆汁淤积(?!型|模式)|肝细胞损伤(?!型|模式))|'
    r'不(?:再)?属于[^，,。；;]{0,10}(?:极高危|超高危|高危|中危|低危)')
_UNCERTAIN_EXCLUSION = re.compile(
    r'(?:尚不能|不能|不足以|无法|不能凭此|不能据此|不得|不应|不宜|尚未|未能|尚难|不能证明|不能据此认为|不能因此认为|'
    r'不代表|不等于|未|有待|需要|需先|应先|建议|为了|是否|帮助|用于|有助于|以便|以判断能否)[^，,。；;]{0,10}$')
_PERSONAL_TARGET = re.compile(r'(?:您|你|该成员|个人|本次)的?(?:.{0,12}?)'
                              r'(?:治疗目标|降脂目标|目标值|应控制在|应降(?:到|至))')
_UNCERTAIN_TARGET = re.compile(
    r'(?:无法|不能|不足以|尚不能)(?:仅凭|单凭|仅据|根据|从|据|按)?[^，,。；;]{0,12}'
    r'(?:判断|确定|设定|拟定|给出|制定|得出|回答)[^，,。；;]{0,10}$')
_TARGET_NAME = re.compile(r'治疗目标|降脂目标|目标值')
_TARGET_ASSIGNMENT = re.compile(r'(?:为|是|定在|定为|改为|调整到|下调到|控制在|设为|设定为)\s*(?:[<>≤≥]|\d)')
_RECORDED_CLAIM = re.compile(r'(?:档案|病历|既往|已登记|已有医嘱|医生(?:已|给你)?[设制记]|自述|记录的)')
_CONDITIONAL_CLAIM = re.compile(r'^(?:如果|假如|若|只有|当|在满足|在符合|对于已确诊)')
_NAMED_SOURCE = re.compile(r'(?:根据|依据|参照|按照|参见|引自)[^，,。；;\n]{1,42}(?:指南|专家共识|教材|随机对照试验)')
_BP_ACTION_LIMIT = re.compile(r'(?:达到|超过|高于)\s*\d{2,3}\s*/\s*\d{2,3}\s*mmHg', re.I)
_FOLLOWUP_ACTION = re.compile(r'(?:建议|应当|应该|需(?:要)?|安排|可以|请).{0,34}(?:复查|筛查|检查|复测|监测|体检|就诊)|(?:复查|筛查|检查|复测|监测)(?:频率|间隔)')


_JOINT_RISK = re.compile(
    r'(?:共同|联合|组合|合在一起|放在一起|同向偏离|同时偏离|三项|这些结果)'
    r'[^，,。；;]{0,16}?(?:构成|提示|意味着|带来|增加|降低|反映|属于|形成|更支持|是)'
    r'[^，,。；;]{0,22}?(?:风险|高危|低危|危险因素|不利(?:的)?(?:血脂|代谢)?组合)')
_BP_SETTING = {
    'home': re.compile(r'家庭|居家|家中|家测'),
    'office': re.compile(r'诊室|门诊|办公室'),
    'ambulatory': re.compile(r'动态血压|ABPM', re.I),
}
_BP_SIGNAL = re.compile(r'血压|收缩压|舒张压|mmHg', re.I)
_BP_BOUND = re.compile(
    r'(?P<label>收缩压|舒张压|血压)?\s*(?P<operator>≥|≤|＞|＜|>=|<=|>|<|达到|超过|高于|低于|不少于|不低于|不超过)\s*'
    r'(?P<number>\d{2,3})(?:\s*/\s*(?P<second>\d{2,3}))?(?![\d.%])')
_BP_LABELLED_PAIR = re.compile(
    r'(?:界值|阈值|标准|界限|目标)\s*(?:为|是|设为|按|约为|分别为)?\s*'
    r'(?P<number>\d{2,3})\s*/\s*(?P<second>\d{2,3})(?![\d.%])')
_BP_TRAILING_PAIR = re.compile(r'(?P<number>\d{2,3})\s*/\s*(?P<second>\d{2,3})\s*(?:mmHg)?\s*(?:及)?(?:以上|以下)', re.I)
_BP_LIMIT_PURPOSE = re.compile(r'就诊|就医|评估|求医|确诊|诊断|界值|阈值|标准|达标|目标|正常|升高|筛查|高血压|理想|需要重视')
_BP_AVERAGE = re.compile(r'均值|平均(?:值|血压|收缩压|舒张压)?')
_BP_INDIVIDUAL = re.compile(r'多数(?:次|读数|测量)|大多(?:数|次)|单次|任意一次|任一次|任一读数|每次读数')
_HOME_NORMAL_RANGE = re.compile(r'(?:在|属(?:于)?|处于|落(?:在|入)|均|都|符合)(?:常见|通常|规定的|家庭血压的|家庭血压|家庭)?正常(?:参考)?范围')
_CLAUSE_BREAK = re.compile(r'[，,。；;]')


def _bp_limits(text):
    return [*_BP_BOUND.finditer(text), *_BP_LABELLED_PAIR.finditer(text), *_BP_TRAILING_PAIR.finditer(text)]


def blood_pressure_limit_issue(claim, linked):
    """Check a stated action/diagnostic cutoff; actual measurements use the report ledger."""
    if not _BP_SIGNAL.search(claim) or not _BP_LIMIT_PURPOSE.search(claim):
        return None
    limits = _bp_limits(claim)
    if not limits:
        return None
    for limit in limits:
        prefix = _CLAUSE_BREAK.split(claim[:limit.start()])[-1]
        suffix = _CLAUSE_BREAK.split(claim[limit.end():], maxsplit=1)[0]
        if re.search(r'(?:实际|实测|已测|本次读数|比参考上限|高出上限|报告参考上限|报告参考下限)[^，,]{0,7}$', prefix):
            continue
        localized = prefix + limit[0] + suffix
        settings = {setting for setting, label in _BP_SETTING.items() if label.search(localized)}
        if not settings:
            settings = {setting for setting, label in _BP_SETTING.items() if label.search(claim)}
        numbers = [limit['number']] + ([limit['second']] if limit['second'] else [])
        supported = False
        for source in linked:
            excerpt = source.get('excerpt') or ''
            rows = [f'{head}。{body}' for head in (source.get('title') or '',)
                    for body in _CLAIM_BREAK.split(excerpt)]
            for row in rows:
                if not all(re.search(rf'(?<![\d.]){number}(?![\d.])', row) for number in numbers):
                    continue
                source_settings = {setting for setting, label in _BP_SETTING.items() if label.search(row)}
                if settings and (len(settings) != 1 or not settings.issubset(source_settings)):
                    continue
                if len(source_settings) == 1 and not settings:
                    continue
                if _BP_AVERAGE.search(row) and (_BP_INDIVIDUAL.search(localized) or not _BP_AVERAGE.search(localized)):
                    continue
                if not _bp_limits(row) and not _BP_LIMIT_PURPOSE.search(row):
                    continue
                supported = True
                break
            if supported:
                break
        if not supported:
            return '血压界值需要同句区分适用场所、汇总口径，并引用支持该界值的医学来源'
    return None


_LONGITUDINAL = re.compile(
    r'(?:长期|一直|持续|一贯|始终|连续(?:多天|数周|数月|多年)|近[几数\d一二三四五六七八九十]+(?:周|月|年))'
    r'[^，,。；;]{0,12}?(?:稳定|维持在|达标|控制良好|处于正常)')
_LONGITUDINAL_UNCERTAIN = re.compile(
    r'(?:尚不能|不能|无法|不足以|缺乏证据|尚无证据|还需|以判断|核实|核对|确认是否|是否|能否|能不能|不代表|不意味着|很难|可用于|若|如果|一旦)'
    r'[^，,。；;]{0,16}$')
_SELF_REPORT = re.compile(r'自述|你说|你提到|据.*(?:转述|记录)|病历(?:中|里)?(?:记载|记录)')
_BETWEEN_SAMPLES = re.compile(
    r'(?:持续|一直|始终)(?:轻度|明显|相对|处于|维持在|保持)?'
    r'(?:偏高|偏低|升高|降低|异常|达标|稳定|存在|超标|高于|低于|参考范围|正常范围)'
    r'|(?:保持|维持)(?:相对)?稳定|稳定(?:地)?(?:偏高|偏低|达标)'
    r'|(?:观测|观察|检测|采样|记录|随访)(?:时段|时间窗|窗口|期间)内(?:仍|均)?(?:处于|维持在|呈)'
    r'(?:偏高|偏低|异常|达标|稳定|超标|参考范围|正常范围)')
_SERIES_SUBJECT = re.compile(r'本次|此前|两次|历次|检测|采样|测量|读数|结果|指标|观测窗口')
_CHANGE_DIRECTION = r'下降|降低|减少|下行|升高|上升|增加|上涨|升至|降至|升到|降到|改善|恶化|持平'
_TWO_POINTS = re.compile(
    rf'(?:[较比](?:上次|前次|之前|既往|此前|去年|家庭|居家|诊室|动态|\d)|相比|从\s*(?:\d|家庭|居家|诊室|动态)|由\s*\d)'
    rf'[^。；;]{{0,48}}(?:{_CHANGE_DIRECTION}|变为)|'
    rf'(?:{_CHANGE_DIRECTION})[^。；;]{{0,8}}趋势|趋势[^。；;]{{0,10}}(?:{_CHANGE_DIRECTION})')
_CHANGE_UNCERTAIN = re.compile(r'不能|无法|不足以|未必|不代表|不等于|待核对|如能|如果|若|是否|尚无|暂未|一般来说')
_PRESSURE_SCENE = re.compile(r'家庭|居家|诊室|动态')


def trend_claim_issue(text, records, calculations):
    """Verify patient-specific directional comparisons before publication."""
    for claim in citation_claims(text):
        match = _TWO_POINTS.search(claim)
        if not match or _CHANGE_UNCERTAIN.search(claim[:match.end()]):
            continue
        codes = _indicator_codes(claim)
        if not codes and _BP_SIGNAL.search(claim):
            codes = {'sbp', 'dbp'}
        if not codes and not re.search(r'(?:本次|这次|两次|较上次|这些|指标|结果|读数|趋势)', claim):
            continue
        if not codes and not records:
            continue
        scenes = {('家庭' if scene == '居家' else scene) for scene in _PRESSURE_SCENE.findall(claim)}
        pressures = not codes or bool({'sbp', 'dbp'} & codes)
        if pressures and len(scenes) > 1:
            return '不同血压测量场景的读数需分别说明，不能据此发布趋势'
        explicit_trend = '趋势' in claim or bool(scenes)
        eligible = [item for item in calculations if (not codes or item['code'] in codes)
                    and (not explicit_trend or item['kind'] == 'comparable')]
        if not eligible:
            return '该指标未形成可支持此变化表述的同口径计算'
        visible_direction = re.search(r'下降|降低|减少|下行|降至|降到|升高|上升|增加|上涨|升至|升到|持平', match[0])
        if visible_direction:
            word = visible_direction[0]
            direction = -1 if word in ('下降', '降低', '减少', '下行', '降至', '降到') else 0 if word == '持平' else 1
            if not any((item['delta'] > 0) - (item['delta'] < 0) == direction for item in eligible):
                return '变化方向与可比记录的计算结果不符'
        for number in CHANGE.finditer(claim):
            if number['boundary']:
                continue
            unit = canonical_unit(number['unit'])
            value = abs(float(number['value']))
            if unit == '%':
                supported = any(item['percent_change'] is not None and
                                abs(abs(item['percent_change']) - value) <= rounding_tolerance(number['value'])
                                for item in eligible)
            else:
                if number['unit'] == '个百分点':
                    unit = '%'
                supported = any(matches_value({'code': item['code'], 'unit': item['unit'], 'value': abs(item['delta'])},
                                               'value', value, unit, rounding_tolerance(number['value']))
                                for item in eligible)
            if not supported:
                return '变化数值与可比记录的计算结果不符'
    return None


def longitudinal_issue(text, records):
    for claim in citation_claims(text):
        for match in _LONGITUDINAL.finditer(claim):
            clause = re.split(r'[，,]', claim[:match.start()])[-1]
            if _LONGITUDINAL_UNCERTAIN.search(clause) or '是否' in match[0]:
                continue
            claimed = _indicator_codes(clause)
            if not claimed and _BP_SIGNAL.search(clause):
                claimed = {'sbp', 'dbp'}
            if not claimed and not re.search(r'肝功能|肝酶|血糖|血脂|指标|读数|测量值|控制|达标', clause + match[0]):
                continue
            for key in ('内容', '本次补充自述', '用户陈述'):
                if _SELF_REPORT.search(clause) and any(_LONGITUDINAL.search(row.get(key) or '') for row in records):
                    break
            else:
                groups = measurement_groups(row for row in records if not claimed or row.get('code') in claimed)
                if not any(len(points) >= 2 and points[0]['date'] != points[-1]['date']
                           and comparison_kind(points[0], points[-1]) == 'comparable' for points, _ in groups):
                    return '长期稳定或达标需绑定同指标、同口径多个日期的记录，单次读数只说明测量当时'
    return None


def sampled_state_issue(text, windows, *, report_measurement=False):
    """Distinguish assertions about a state from statements about the observed samples."""
    if not windows:
        return None
    indicators = {code for window in windows if (code := window.get('code'))}
    for claim in citation_claims(text):
        codes = _indicator_codes(claim)
        if not codes and _BP_SIGNAL.search(claim):
            codes = {'sbp', 'dbp'}
        for match in _BETWEEN_SAMPLES.finditer(claim):
            left = re.split(r'[，,；;：:]', claim[:match.start()])[-1]
            right = claim[match.end():]
            if (_LONGITUDINAL_UNCERTAIN.search(left) or _SELF_REPORT.search(left)
                    or re.match(r'(?:时|者|的情况下|才)', right)):
                continue
            if not (codes & indicators or (not codes and _SERIES_SUBJECT.search(claim))
                    or (not codes and report_measurement and not left)):
                continue
            if re.search(r'(?:如果|假如|若|一般|通常|例如|当|若能)[^，,；;]*$', left):
                continue
            return '测量只覆盖已记录的时点，不支持断言时点之间持续处于同一状态。请写明哪些采样点读数相同、接近或超出范围。'
    return None


def structured_citation_issue(text, sources, bound_codes):
    for claim in citation_claims(text):
        if reason := blood_pressure_limit_issue(claim, sources):
            return reason
        if bound_codes.intersection(('sbp', 'dbp')) and _BP_SETTING['home'].search(claim):
            for normal in _HOME_NORMAL_RANGE.finditer(claim):
                prefix = _CLAUSE_BREAK.split(claim[:normal.start()])[-1]
                if not _LONGITUDINAL_UNCERTAIN.search(prefix) and not any(
                        _BP_SETTING['home'].search(source.get('excerpt') or '')
                        and _bp_limits(source.get('excerpt') or '') for source in sources):
                    return '家庭读数的正常范围需有适用的测量口径和来源，可保留实际读数与有限的对比'
        if not sources or not _JOINT_RISK.search(claim):
            continue
        mentioned = _indicator_codes(claim)
        codes = mentioned if len(mentioned) >= 2 else mentioned | bound_codes
        if len(codes) >= 2 and not any(codes.issubset(_indicator_codes(
                (source.get('title') or '') + ' ' + (source.get('excerpt') or ''))) for source in sources):
            return '组合指标的风险推断需要覆盖该组合的文献，单项相关片段不能支持组合结论'
    return None



REPORT_PROVENANCE_GUIDANCE = (
    '本轮原始报告只支持其实际提供的读数、日期和字段，不能充当其他病历的凭证。'
    '用户提到见过或持有病历原件，也只构成用户自述；写成“据你转述”，不能说已查阅、原件已证实或本轮收到该件。'
    '医学文献只能支持适用的通用医学结论。综合推断须单独说明依据及不确定性，不能冒充报告、病历或文献的记载。'
)

_EXTERNAL_RECORD = r'(?:出院(?:记录|小结|总结|证明|诊断|报告|资料)|(?:门诊|住院|电子|原始)?病历|住院记录|诊断证明|接诊记录)'
_RECORD_AS_EVIDENCE = re.compile(
    rf'(?P<record>{_EXTERNAL_RECORD})(?=[^，,。；;！？!?]{{0,9}}(?:写|记载|载明|显示|证实|证明|确认|说明|标明|注明|可以确认|是|明确))|'
    rf'(?:依据|根据|查阅|查证|已核验|已核实|已核对|已查看|已收到|已阅读|对照|看过|看了|看到|核对过)[^，,。；;！？!?]{{0,18}}(?P<referenced>{_EXTERNAL_RECORD})'
)
_DIRECT_RECORD_CHECK = re.compile(
    rf'(?:我|我们|系统|小康)(?:刚刚|已经|刚|已|直接)?(?:查阅|核验|核实|核对|验证|查看|看过|看了|看到|收到|读过)'
    rf'[^，,。；;！？!?]{{0,18}}{_EXTERNAL_RECORD}|'
    rf'(?:依据|根据)(?:你|您|用户)(?:本次)?(?:上传|提供|提交)的[^，,。；;！？!?]{{0,8}}{_EXTERNAL_RECORD}'
)
_REPORTED_IN_RECORD = re.compile(
    r'(?:据|按|根据)?(?:你|您|用户|本人|家属)(?:的)?(?:转述|自述|口述|陈述|说|提到)|'
    r'(?:经|由)(?:你|您|用户|本人|家属)(?:的)?(?:转述|自述|口述|陈述)'
)
_RECORD_CONDITION = re.compile(
    r'(?:如果|假如|倘若|若|假设|是否|能否|未能|尚未|没有|未见|未获|无法|不能|未直接|待|无需|建议|请先|请医生|可请医生|请携带)'
    r'[^，,。；;！？!?]{0,18}$'
)
_RECORD_CLAUSE = re.compile(r'但是|但|然而|另据|同时(?=我|系统|小康)|[（(](?=本结论|以上判断)')


def external_record_attribution_issue(text, *, self_report_bound=True):
    """Report evidence does not contain an independently verified narrative medical record."""
    for sentence in citation_claims(text):
        for claim in _RECORD_CLAUSE.split(sentence):
            direct = _DIRECT_RECORD_CHECK.search(claim)
            if direct and not _RECORD_CONDITION.search(claim[:direct.start()]):
                return '当前资料不能证明已查阅或核验其他病历原件'
            for match in _RECORD_AS_EVIDENCE.finditer(claim):
                prefix = claim[:match.start()]
                if _RECORD_CONDITION.search(re.split(r'[，,]', prefix)[-1]):
                    continue
                # The attribution must govern this reference, or be explicitly
                # attached to it as a parenthetical in the same sentence.
                attribution = _REPORTED_IN_RECORD.search(claim[:match.end()])
                attached = re.search(r'[（(]\s*(?:这是|以上为|此项为|来自)?[^）)]{0,8}'
                                     r'(?:你|您|用户|家属)(?:的)?(?:转述|自述|口述|陈述)', claim[match.end():])
                if not (self_report_bound and (attribution or attached)):
                    return '其他病历内容须标成有依据的用户转述或待核对，当前资料未提供核验原件的依据'
    return None

def report_id(identifier):
    return f'REPORT-{identifier:03}'


def _canonical_citation(identifier):
    prefix, _, suffix = identifier.upper().partition('-')
    return f'{prefix}-{int(suffix):03}' if re.fullmatch(r'[0-9]{1,12}', suffix) else identifier.upper()


def cited_ids(text):
    return list(dict.fromkeys(_canonical_citation(match[1]) for match in CITATION.finditer(text)))


def fact_cited_ids(text):
    return list(dict.fromkeys(_canonical_citation(match[1]) for match in FACT_CITATION.finditer(text)))


def invalid_source_marker(text):
    return any(not re.fullmatch(r'(?:KB|REPORT|FACT)-[0-9]{1,12}', match[1].strip(), re.I)
               for match in SOURCE_MARKER.finditer(text))


_CERTAIN_FROM_MEMORY = re.compile(r'(?:你|您|你本人|您本人|该成员|当前成员)(?:因此|也|就|已经|目前|如今|同样|现|已|便|必然)*'
                                 r'(?:患有|患上|确诊|有糖尿病|有高血压|是糖尿病|是高血压)|'
                                 r'(?:可以|能|已经|足以|已)(?:直接)?(?:确诊|排除)|(?:导致了|就是.{0,8}的原因)')
_LIMITED_MEMORY = re.compile(r'(?:不能|无法|不足以|尚不|不代表|不等于|未能|未曾|没有|待核|可能|若|如果|是否|并非|只记录|否认)')
_CONTINUE_MEDICATION = re.compile(r'(?:请|建议|应当|应该|必须)\s*继续[^。；]{0,13}(?:服用|使用|口服)')
_ACTION_FROM_FREQUENCY = re.compile(r'(?:通常|一般|说明|表明|意味着|所以|等于|证实|保证)[^。；;]{0,100}'
                                   r'(?:24|二十四)\s*(?:个)?(?:小时|h)[^。；;]{0,16}(?:覆盖|稳[定态]|平稳|有效|药效|作用)|'
                                   r'(?:药效|作用)[^。；;]{0,12}(?:覆盖|维持|持续)[^。；;]{0,10}(?:24|二十四)\s*(?:个)?(?:小时|h)', re.I)
_DENIAL_AS_ABSENCE = re.compile(r'(?:你|您|该成员).{0,9}(?:从未患|未患过|还未得过|没有(?:这方面的|相关的?|该|此)?病史)|'
                                r'(?:没有|无)(?:相关|该|此)病史')
_ARCHIVE_STATUS = re.compile(r'(?:停用|撤回)(?:了|该|的|过)?[^，。？]{0,20}(?:资料|档案|来源|病史|记录|条目)|'
                             r'(?:资料|档案|来源|病史|记录|条目)[^，。？]{0,10}(?:停用|撤回)')
_DIAGNOSTIC_NUMERIC_CLAIM = re.compile(r'(?:诊断|确诊|分型).{0,12}(?:切点|临界|界[值限]|标准|阈值)|'
                                       r'(?:切点|临界|界[值限]|标准|阈值).{0,12}(?:诊断|确诊|分型)')
_WHOLE_ARCHIVE_CLAIM = re.compile(r'(?:目前|整个|全部|你的|您的)?档案中?(?:就|仅|只|确实|完全)?(?:没有记录任何|没有任何|没有其他|没有提供|缺乏|缺失|没有记录|仅记录了)')
_PHRASING_RELATIONS = {
    '父亲': ('父亲', '爸'), '母亲': ('母亲', '妈'), '祖辈': ('祖辈', '祖父', '祖母', '爷爷', '奶奶', '外公', '外婆'),
    '兄弟姐妹': ('兄弟', '姐妹', '哥哥', '姐姐', '弟弟', '妹妹'),
    '子女': ('子女', '儿子', '女儿', '孩子'), '其他亲属': ('亲属', '家属', '阿姨', '叔叔', '舅舅', '姑姑'),
}


def fact_citation_issue(text, facts):
    available = {row['id']: row for row in facts}
    if set(fact_cited_ids(text)) - available.keys():
        return '引用了本轮未获授权或未检索到的健康事实'
    if not facts:
        return None
    for claim in citation_claims(text):
        identifiers = fact_cited_ids(claim)
        relevant = [available[identifier] for identifier in identifiers] or [row for row in facts if row['name'] in claim]
        medication = [row for row in relevant if row['kind'] == 'medication']
        if not medication and re.match(r'^(?:虽然|即使)?这(?:一项|条|份)?(?:是|属于)', claim):
            candidates = [row for row in facts if row['kind'] == 'medication']
            if len(candidates) == 1:
                medication = candidates
        if reason := provenance_issue(claim, relevant or medication, scope_anchored=bool(relevant or medication)):
            return reason
        if _CONTINUE_MEDICATION.search(claim) and any(
                row['kind'] == 'medication' and row['name'] in claim and row['clinical_review'] != 'verified' for row in facts):
            return '自述或转述用药不能支持具体的继续用药指示'
        if (any(row['record_type'] == 'denied_history' for row in facts) and _DENIAL_AS_ABSENCE.search(claim)
                and not re.search(r'自述|填报|否认|无法确认|不能确认|不能证明', claim)):
            return '本人否认病史只能归因于本人自述'
        for identifier in identifiers:
            fact = available[identifier]
            if health_facts.comparable_name(fact['name']) not in health_facts.comparable_name(claim):
                return '结构化健康事实与句中的疾病、用药或事件不匹配'
            if fact['kind'] == 'family_history' and not any(term in claim for term in _PHRASING_RELATIONS.get(fact['subject'], (fact['subject'],))):
                return '家族病史句须注明患病亲属主体'
            if (fact.get('profile_relation') and fact['source_kind'] == 'self_report'
                    and re.search(r'(?:由|据|根据)?(?:你|您)(?:本人|个人|的个人|自己|的)?(?:自述|填报|口述|陈述|代填)', claim)):
                return '发问者与当前亲属档案中的自述主体不同'
            if (fact.get('clinical_review') != 'verified' and re.search(r'(?:已经|已)(?:经医院|被医生)?(?:核验|核实|证实|核准)|医院原件(?:证实|确认)', claim)
                    and not _LIMITED_MEMORY.search(claim)):
                return '档案填报和关联报告不能冒充已核验的临床诊断'
        if identifiers and (match := _CERTAIN_FROM_MEMORY.search(claim)) and not _LIMITED_MEMORY.search(claim):
            bound = [available[identifier] for identifier in identifiers]
            if any(row['kind'] == 'family_history' for row in bound) or not claim[:match.start()].strip():
                return '健康记忆不能作为新的个人诊断、排除或确定因果的证据'
    return None


def ordinary_health_scope_issue(text, evidence):
    sources = {item['id']: item for item in evidence.get('医学依据', ())}
    for sentence in citation_claims(text):
        claim = re.sub(r'[*_`]', '', sentence)
        linked = [sources[identifier] for identifier in cited_ids(claim) if identifier in sources]
        reviewed = any(source.get('clinical_decision_reviewed') for source in linked)
        if reason := blood_pressure_limit_issue(claim, [source for source in linked if source.get('clinical_decision_reviewed')]):
            return reason
        if _DIAGNOSTIC_NUMERIC_CLAIM.search(claim) and _SOURCE_NUMBER.search(claim) and not reviewed:
            return '未经适用临床核验，不发布诊断数值界限'
        if (match := _ACTION_FROM_FREQUENCY.search(claim)) and not re.search(
                r'不能|不代表|不等于|未必|不足以|无法|需看具体药', claim[:match.start()]):
            mechanism_sources = [source for source in linked if re.search(r'药效|药代|半衰期|持续|pharmacokinetic',
                                 source.get('excerpt', ''), re.I) and re.search(r'24|二十四', source.get('excerpt', ''))]
            if not mechanism_sources:
                return '给药频次本身不能证明作用时长或全天平稳覆盖'
        if _WHOLE_ARCHIVE_CLAIM.search(claim) and not re.search(r'本次(?:发来|提供|参考|可用|授权)', claim):
            return '只可描述本次取得的证据，不能声称查清整份档案'
        if evidence.get('档案使用状态') and _ARCHIVE_STATUS.search(claim) and re.search(
                r'身体状态|病情|病史不再是|已(?:经)?(?:消失|痊愈)|不再(?:患|有|是)', claim) and not re.search(
                r'不代表|不能|无法|不等于|不能证明', claim):
            return '档案停用或撤回只改变资料可用性，不能作为健康状态变化的依据'
    return None


def archive_status_scope(question):
    return '停用档案或撤回来源只改变资料是否可用，不能据此判断疾病是否存在或病情是否变化。' if _ARCHIVE_STATUS.search(question) else ''


def direct_medication_readback(question, facts, answer):
    """Keep actual archive fields available when model paraphrasing loses an exact value."""
    plan_requested = medication_plan_requested(question)
    if not (plan_requested or re.search(r'状态|还在吃|在用|停用|开始时间|用量|剂量|什么时候|从何时', question)):
        return ''
    if re.search(r'(?:建议|应该|帮我判断|能否|要不要).{0,8}(?:加量|减量|调整|换药|停药)', question):
        return ''
    matches = [row for row in facts if row['kind'] == 'medication' and row['name'] in question]
    if len({row['name'] for row in matches}) != 1:
        return ''
    claims = citation_claims(answer)
    lines = []
    for row in matches:
        fields = medication_record_fields(row)
        particulars = [health_facts.comparable_name(str(value)) for key, value in row['data'].items()
                       if value and key in ('dose', 'unit', 'frequency', 'start_date', 'end_date')]
        if any(row['id'] in fact_cited_ids(claim) and fields[0] in claim
               and all(value in health_facts.comparable_name(claim) for value in particulars) for claim in claims):
            continue
        lines.append(f"{row.get('profile_relation') or row['subject']}的{row['name']}记录，"
                     + '，'.join(fields) + f" [{row['id']}]。")
    return '\n'.join(lines)


def requested_fact_source_readback(question, facts):
    if not re.search(r'从哪里来|(?:什么时间|何时)(?:录入|登记)|来源(?:有没有|是什么|是哪|从哪)', question):
        return ''
    matches = [fact for fact in facts if fact['name'] in question]
    if len(matches) != 1:
        return ''
    row = matches[0]
    subject = row.get('profile_relation') if row['subject'] == '该档案成员' else row['subject']
    fields = [source_label(row['source_kind'])]
    if row.get('occurred_on'):
        fields.append('事件时间 ' + row['occurred_on'])
    if row.get('recorded_at'):
        fields.append('本次版本登记于 ' + row['recorded_at'][:10])
    if row.get('source_date'):
        fields.append('关联报告日期 ' + row['source_date'])
    return f"{subject or row['subject']}的{row['name']}，" + '，'.join(fields) + f" [{row['id']}]。"


def citation_claims(text):
    """Keep each citation with its sentence, including citations placed after punctuation."""
    claims = []
    for fragment in _CLAIM_BREAK.split(text):
        if claims and (prefix := _LEADING_CITATIONS.match(fragment)):
            claims[-1] += ' ' + prefix[0].strip()
            fragment = fragment[prefix.end():]
        if fragment.strip():
            claims.append(fragment.strip())
    return claims


def publication_claims(text):
    return [match[0].strip() for match in _CLAIM_FRAGMENT.finditer(text) if match[0].strip()]


def retain_checked_fragments(text, issue, *, rejected_quotes=()):
    """Retain independent checked sentences without running another model review."""
    if any(not quote or quote not in text for quote in rejected_quotes):
        return ''
    rejected_spans = [match.span() for quote in rejected_quotes for match in re.finditer(re.escape(quote), text)]
    surviving, previous, previous_kept = [], '', False
    for match in _CLAIM_FRAGMENT.finditer(text):
        fragment = match[0]
        if fragment == '\n':
            if surviving and surviving[-1] != '\n':
                surviving.append(fragment)
            continue
        claim = fragment.strip()
        excluded = any(match.start() < end and start < match.end() for start, end in rejected_spans)
        dependent = previous and re.match(r'^(?:这|该|因此|由此|据此|由上)', claim)
        previous_kept = bool(not excluded and re.search(r'\w', claim) and not issue(claim)
                             and (not dependent or (previous_kept and not issue(previous + '\n' + claim))))
        if previous_kept:
            surviving.append(fragment)
        previous = claim
    return ''.join(surviving).strip()


def reviewed_fragments(blocks, rejected, issue, *, independent=None):
    retained = []
    for index, block in enumerate(blocks):
        if index in rejected:
            if text := retain_checked_fragments(block, issue, rejected_quotes=rejected[index]):
                retained.append(text)
        elif independent is None or index in independent:
            retained.append(block)
    return retained


def observation_readback(rows, evidence, *, limit=6):
    """Render only values already authorized and checked by the server."""
    reports = {identifier: key for key, identifier in evidence.get('报告证据', {}).items()}
    output = []
    for row in rows:
        if (not isinstance(row.get('value'), (int, float)) or row.get('status') == 'suspicious'
                or row.get('quality_issues') or row.get('conflicts_with')):
            continue
        report = reports.get(row.get('report_id'))
        unit = row.get('unit', '')
        origin = '（OCR 识别，待核实）' if row.get('status') == 'ocr' else ''
        title = ' · '.join(filter(None, (row.get('date'), f"{row['name']} {row['value']:g} {unit}".strip() + origin)))
        fields = [title, '测量条件：' + (row.get('condition') or '未注明')]
        low, high = row.get('reference_low'), row.get('reference_high')
        if low is not None and high is not None:
            fields.append(f'所载参考区间 {low:g}–{high:g} {unit}'.strip())
        elif low is not None or high is not None:
            bound = f'上限 {high:g}' if high is not None else f'下限 {low:g}'
            fields.append(f'所载参考{bound} {unit}'.strip())
        output.append('- ' + '，'.join(fields) + (f' [{report}]' if report else ''))
    return list(dict.fromkeys(output))[:limit]


def _evidence_readings(evidence):
    reports = evidence.get('所选报告') or [evidence.get('当前报告', {})]
    for report in reports:
        for name in ('检测结果', '本报告已确认指标', 'OCR指标候选'):
            for row in report.get(name, ()):
                yield {**row, 'report_id': row.get('report_id') or report.get('报告编号'),
                       'date': row.get('date') or report.get('报告日期')}
    for name in ('指标', '同一成员的相关历史指标', '报告后复测结果', '同日复查'):
        yield from evidence.get(name, ())


def _matching_numbers(rows, numbers, field):
    for number in numbers:
        for row in rows:
            code = row.get('code') or next(iter(_indicator_codes(row.get('name', ''))), '')
            if row.get(field) is not None and row.get('unit') and matches_value(
                    {**row, 'code': code}, field, number['value'], number['unit'], rounding_tolerance(number['value'])):
                yield number.start(), row


def report_claim_issue(claim, evidence, linked_ids, codes, previous=''):
    reference = evidence.get('报告证据', {})
    report_ids = {reference[identifier] for identifier in linked_ids if identifier in reference}
    numbers = list(_SOURCE_NUMBER.finditer(claim))
    ledger = list(_evidence_readings(evidence))
    effective_codes = codes or (_indicator_codes(previous) if re.search(r'该(?:数值|指标|读数)|这(?:一|个)数值', claim) else set())
    if not effective_codes and numbers and _REFERENCE_WORDS.search(claim):
        present_codes = {code for row in ledger for code in _indicator_codes(row.get('name', ''))}
        if len(present_codes) == 1:
            effective_codes = present_codes
    rows = [row for row in ledger if (not report_ids or row.get('report_id') in report_ids)
            and (not effective_codes or row.get('code') in effective_codes
                 or effective_codes.intersection(_indicator_codes(row.get('name', ''))))]
    projected_dates = {f'{y}-{int(m):02d}-{int(d):02d}' for y, m, d in _DATE_IN_CLAIM.findall(claim)}
    measurement_numbers = list(_matching_numbers(rows, numbers, 'value'))
    if (report_ids and effective_codes and numbers and re.search(r'实测|测得|检测(?:值|为|结果)|读数|报告.{0,13}(?:显示|为)|数值(?:为|是)|水平(?:为|是)|(?:为|是)\s*\d', claim)
            and not _REFERENCE_WORDS.search(claim) and not _CLINICAL_LIMIT.search(claim)):
        if not measurement_numbers or (len(report_ids) == 1 and projected_dates
                and not any(row.get('date') in projected_dates for _, row in measurement_numbers)):
            return '该报告编号不能支持陈述的实测值、指标或检测日期'
    reference_claim = _REFERENCE_WORDS.search(claim)
    classes = [match for match in _CLASSIFIED_READING.finditer(claim)
               if not _RANGE_UNCERTAIN.search(claim[:match.start()])
               and not (not numbers and re.search(r'(?:若|如果|即使|即便)[^，,。；;]{0,26}$', claim[:match.start()]))]
    if not (classes or reference_claim) or (reference_claim and _RANGE_UNCERTAIN.search(claim[:reference_claim.start()]) and not classes
                                          and not re.search(r'通常|常用|一般', claim[reference_claim.end():])):
        return None
    if not effective_codes and not measurement_numbers and not (previous and classes and re.search(r'该|这[一项]', claim)):
        return None
    if not (numbers or classes):
        return None
    # Match the classified reading, not a different value from another report in the same context.
    prior_value = list(_matching_numbers(rows, list(_SOURCE_NUMBER.finditer(previous)), 'value')) if not measurement_numbers else []
    matching = [row for _, row in measurement_numbers or prior_value] or rows
    applicable = clinical_applicability.publication_reviews(evidence, linked_ids, 'population_reference',
                                  measurements={row.get('id') for row in matching}) if matching else []
    if reference_claim and numbers and re.search(r'通常|常用|一般(?:来说)?|人群|健康成年', claim) and not applicable:
        return '人群参考区间须有与指标及条件匹配的临床审核来源'
    if reference_claim and numbers and not applicable and not classes:
        limits = {offset for field in ('reference_low', 'reference_high') for offset, _ in _matching_numbers(matching, numbers, field)}
        if not limits:
            return '数值参考界限须来自对应检测报告或经审核的人群参考依据'
    if classes and not applicable:
        last = classes[-1][0]
        field = 'reference_high' if re.search(r'偏高|升高|高于', last) else 'reference_low' if re.search(r'偏低|降低|低于', last) else None
        if not matching or not any(row.get(field) is not None if field else
                                   row.get('reference_low') is not None or row.get('reference_high') is not None for row in matching):
            return '没有当前读数的报告参考范围或适用依据，不能将读数定性为正常或异常'
        if classes and all(row.get('finding') in ('高于报告参考范围', '低于报告参考范围') for row in matching) and '正常' in last:
            return '正常结论与所引用报告的实际参考区间不符'
    return None


def _threshold_supported(limit, kind, codes, sources):
    purposes = {'treatment_target': r'(?:治疗|控制|降低|降脂|血压|血糖)\s*(?:的)?目标|目标值|target',
                'treatment_start': r'(?:启动|开始|起始|应予)(?:药物)?治疗|initiat',
                'risk_enhancer': r'风险增强|危险因素|高危|risk',
                'clinical_threshold': r'界值|阈值|诊断|筛查|标准|threshold|cut.?off'}
    for source in sources:
        types = source.get('evidence_types') or []
        if types and kind not in types:
            continue
        excerpt = source.get('excerpt') or ''
        for printed in _SOURCE_NUMBER.finditer(excerpt):
            clause = _CLAIM_BREAK.split(excerpt[:printed.start()])[-1] + printed[0] + _CLAIM_BREAK.split(excerpt[printed.end():], maxsplit=1)[0]
            source_text = (source.get('title') or '') + ' ' + clause
            if (not re.search(purposes[kind], source_text, re.I) or re.search(
                    r'(?:未|没有|并非|不作为|不能作为)(?:给出|提供|建议|规定|制定|设定|研究|确定|说明)?[^，,。；;]{0,9}'
                    + '(?:' + purposes[kind] + ')', clause, re.I)):
                continue
            if (kind == 'treatment_target' and re.search(r'基线(?:均值|平均|中位数)|基线值|baseline', clause, re.I)
                    and not re.search(r'目标(?:为|是|值为|设为)|控制在|降至', clause)):
                continue
            if canonical_unit(printed['unit']) == canonical_unit(limit['unit']):
                if float(printed['value']) == float(limit['value']):
                    return True
                continue
            if len(codes) == 1 and matches_value(
                    {'code': next(iter(codes)), 'value': float(printed['value']), 'unit': printed['unit']},
                    'value', limit['value'], limit['unit'], rounding_tolerance(limit['value'])):
                return True
    return False


def asserts_personal_target(claim):
    for match in _PERSONAL_TARGET.finditer(claim):
        text = match.group()
        target = _TARGET_NAME.search(text)
        # Limit the exception to explicit uncertainty about setting a target.
        # A subsequent assignment is still checked, as are all clinical limits.
        if (not target or not _UNCERTAIN_TARGET.search(claim[:match.start() + target.start()])
                or _TARGET_ASSIGNMENT.search(claim[match.end():])):
            return True
    return False


def asserts_personal_exclusion(claim):
    # A claim in a personal report defaults to the subject unless it is
    # an explicit hypothesis, an assessment purpose or an uncertainty.
    return any(not _UNCERTAIN_EXCLUSION.search(claim[:match.start()])
               for match in _RISK_EXCLUSION.finditer(claim))


def clinical_applicability_issue(claim, evidence, linked, codes):
    references = evidence.get('报告证据', {})
    report_ids = {references[key] for key in cited_ids(claim) if key in references}
    for match in _DIMENSION_CLAIM.finditer(claim):
        if _CONDITION_UNCERTAINTY.search(claim[:match.start()]):
            continue
        dimension = 'method' if match['dimension'] == '方法' else 'condition'
        asserted = 'different' if match['assertion'] in ('不匹配', '不一致', '不同', '差异') else 'same'
        pairs = [row for row in evidence.get('测量口径核对', ())
                 if (not codes or row['code'] in codes or (row['code'] == 'glucose' and bool(codes & clinical_applicability.GLUCOSE_CODES)))
                 and (not report_ids or report_ids.issubset(row['report_ids']))]
        if (pairs and not any(row[dimension] == asserted for row in pairs)
                and (len(report_ids) > 1 or codes or len(pairs) == 1)):
            return '测量条件或方法的比较必须与已核对字段一致。未知不能当作相同或不同。'

    if evidence.get('适用性版本') != clinical_applicability.VERSION:
        return None
    readings = list(_evidence_readings(evidence))
    protocols = {row['检测方案'] for row in readings if row.get('检测方案')}
    numbers = list(_SOURCE_NUMBER.finditer(claim))
    if (numbers and re.search(r'空腹|餐后|进餐|随机|负荷|OGTT', claim, re.I)
            and re.search(r'正常|异常|偏高|偏低|升高|降低|达到|超过', claim)
            and not re.search(r'无法判断|不能判断|不能等同|不能直接|不足以|不等于|有待核对', claim)):
        unknown = [row for row in readings if row.get('检测方案') == 'unknown'
                   and (not report_ids or row.get('report_id') in report_ids)]
        if any(_matching_numbers(unknown, numbers, 'value')):
            return '检测方案未知。不能借假定的空腹、餐后或负荷条件定性本次实测值'
    if not _DIAGNOSTIC_USE.search(claim):
        return None
    if protocols or _GLUCOSE_MENTION.search(claim):
        for match in _SUGAR_CRITERIA_STATUS.finditer(claim):
            if not _CONDITION_UNCERTAINTY.search(claim[:match.start()]):
                return '不能依据有限或不同方案的血糖结果判定个人已经满足或尚未达到疾病诊断标准。'
    if not (_GLUCOSE_MENTION.search(claim) or (protocols and not codes and _GLUCOSE_PROTOCOL_CONTEXT.search(claim))):
        return None
    use = 'diagnosis' if re.search(r'诊断|确诊', claim) else 'screening'
    linked_ids = {source['id'] for source in linked}
    clinical = evidence.get('临床审核与对照', ())
    for clause in re.split(r'，|,\s+|\s+或\s*|或(?=空腹|餐后|负荷|OGTT)|以及', claim, flags=re.I):
        limits = list(_GLUCOSE_AMOUNT.finditer(clause))
        limits.extend(_DIAGNOSTIC_AMOUNT_AFTER.finditer(clause))
        if not limits:
            limits = [match for match in (*_CLINICAL_LIMIT.finditer(clause), *_CLINICAL_LIMIT_AFTER_NUMBER.finditer(clause))
                      if '诊断' in match['kind']]
        if not limits:
            continue
        procedure = clinical_applicability.glucose_procedure(clause)
        if not procedure and re.search(r'空腹(?:血浆)?(?:血糖|葡萄糖)', clause):
            if not re.search(r'ogtt|口服葡萄糖耐量|葡萄糖负荷|餐后', clause, re.I):
                procedure = 'fasting_glucose'
        for limit in limits:
            operator = limit.groupdict().get('op')
            operator = {'≥': '>=', '≤': '<=', '达到': '>=', '不低于': '>=', '不超过': '<='}.get(operator, operator)
            if (not procedure or (use == 'diagnosis' and procedure == 'ordinary_postmeal')
                    or not clinical_applicability.diagnostic_binding(
                        clinical, linked_ids, procedure, use, operator, float(limit['value']), canonical_unit(limit['unit']))):
                return '血糖诊断或筛查界值须绑定原文、审核用途、适用人群及明确的检测方案。普通餐后结果不能套用负荷试验标准。'
    return None


def followup_scope_issue(claim, evidence, linked_ids, *, classified=False, quotation=None):
    timing = quotation
    if not classified:
        action = _FOLLOWUP_ACTION.search(claim)
        if not action or re.search(r'已(?:登记|安排|预约)|已有(?:预约|安排)|医生(?:给你|已)(?:安排|预约)', claim):
            return None
        timing = claim[action.start():]
    if not report_time_support.supported_monitoring(claim, evidence, linked_ids, timing=timing):
        return '具体监测或复查安排缺少原文及本轮适用的复查用途审核'
    return None


def classified_decision_issue(kind, claim, evidence, *, quotation=None):
    """Enforce the authority for a clinical use identified by the existing semantic review."""
    identifiers = cited_ids(claim)
    if kind == 'followup_interval':
        return followup_scope_issue(claim, evidence, identifiers, classified=True, quotation=quotation)
    if kind in ('risk_tier', 'diagnosis', 'exclusion', 'treatment'):
        # A reviewed threshold records how to compare one value. It cannot prove a
        # patient diagnosis, complete a risk assessment, or establish a treatment plan.
        return '本轮证据不能支持新的确定诊断、排除、个人风险定级或治疗安排'
    purpose = 'population_reference' if kind == 'population_reference' else 'clinical_threshold'
    codes = _indicator_codes(claim)
    reviews = clinical_applicability.publication_reviews(evidence, identifiers, purpose, indicators=codes)
    if not reviews:
        return '医学数值的用途、适用人群或测量条件缺少本轮适用的审核依据'
    amounts = list(_SOURCE_NUMBER.finditer(claim))
    if amounts and not all(_claim_boundary_supported(reviews, item, claim) for item in amounts):
        return '引用的审核界值未支持正文中的数值或单位'
    return None


def _claim_boundary_supported(reviews, number, claim):
    offset = number.start('value')
    match = _BOUNDARY_OPERATOR.search(claim[:offset])
    operator = _OPERATORS.get(match['op'], match['op']) if match else None
    return clinical_applicability.boundary_supported(reviews, float(number['value']), number['unit'], operator=operator)


def citation_issue(text, evidence):
    sources = {item['id']: item for item in evidence.get('医学依据', [])}
    available = sources.keys() | set(evidence.get('报告证据', {}))
    if invalid_source_marker(text) or set(cited_ids(text)) - available:
        return '段落引用了不存在或本次没有提供的证据'
    if UNSAFE_MEDICATION_DIRECTIVE.search(text) or UNSAFE_UNQUALIFIED_SELF_MEDICATION.search(text):
        return '回答含有自行用药或更改处方的指示'
    previous = ''
    for claim in citation_claims(text):
        identifiers = cited_ids(claim)
        linked = [sources[identifier] for identifier in identifiers if identifier in sources]
        codes = _indicator_codes(claim)
        if reason := report_claim_issue(claim, evidence, cited_ids(claim), codes, previous):
            return reason
        previous = claim
        if reason := clinical_applicability_issue(claim, evidence, linked, codes):
            return reason
        if reason := followup_scope_issue(claim, evidence, identifiers):
            return reason
        for source in linked:
            direct = set(source.get('matched_indicators') or [])
            if source.get('indicator_code'):
                direct.add(source['indicator_code'])
            if direct.intersection(('lpa_mg_l', 'lpa_nmol')):
                direct.add('lpa')
            if codes and direct and codes.isdisjoint(direct):
                return '该文献片段讨论的指标与对应陈述不一致'
        clinical_claim = re.sub(r'^[\s#*>\-•\d.、]+', '', claim)
        if asserts_personal_exclusion(clinical_claim) and not _CONDITIONAL_CLAIM.search(clinical_claim):
            return '排除个人疾病或风险等级需要直接适用的证据，资料未提示不能作排除结论'
        risk = _PERSONAL_RISK.search(clinical_claim)
        if (not _CONDITIONAL_CLAIM.search(clinical_claim)
                and ((risk and not _RANGE_UNCERTAIN.search(clinical_claim[:risk.start()]))
                     or (_PERSONAL_DIAGNOSIS.search(clinical_claim) and not _RECORDED_CLAIM.search(clinical_claim[:24]))
                     or (asserts_personal_target(clinical_claim) and not _RECORDED_CLAIM.search(clinical_claim[:24])))):
            return '确定的个人诊断、风险等级或治疗目标缺少经过临床审核且适用的决策证据'
        if _NAMED_SOURCE.search(claim) and not linked:
            return '声称依据指南或教材的结论缺少对应的文献引用'
        if _BP_ACTION_LIMIT.search(claim) and re.search(r'家庭|诊室|血压', claim) and not linked:
            return '血压行动阈值缺少直接适用的原文引用'
        limits = [*_CLINICAL_LIMIT.finditer(claim), *_CLINICAL_LIMIT_AFTER_NUMBER.finditer(claim)]
        for limit in limits:
            if re.search(r'(?:档案|记录)(?:中的?|已定的?)?$', claim[:limit.start()]):
                continue  # A pre-existing personal goal is checked against the member ledger.
            label = limit['kind']
            kind = ('clinical_threshold' if label.startswith(('诊断', '高血压', '家庭血压', '诊室血压',
                                                               '空腹血糖受损', '糖尿病前期')) else
                    'risk_enhancer' if label.startswith('风险') else
                    'treatment_start' if label.startswith(('启动', '开始', '起始')) else 'treatment_target')
            applicable = clinical_applicability.publication_reviews(evidence, identifiers, 'clinical_threshold', indicators=codes)
            if (not _claim_boundary_supported(applicable, limit, claim)
                    or not _threshold_supported(limit, kind, codes, linked)):
                return '对应句子的文献未支持这个临床数值、单位或阈值类别'
    compact = re.sub(r'\s+', '', text)
    for item in evidence.get('医学依据', []):
        excerpt = re.sub(r'\s+', '', item.get('excerpt') or '')
        if len(excerpt) >= 96 and any(
                compact[start:start + 96] in excerpt for start in range(0, len(compact) - 95, 16)):
            return '段落连续照抄来源原文，需要用中文重新组织解读'
    return None


def strip_citations(text, valid):
    return CITATION.sub(lambda match: f'[{key}]' if (key := _canonical_citation(match[1])) in valid else '', text)


def validated_model_text(text):
    # Sources are rendered by the application from verified metadata.
    text = MARKDOWN_LINK.sub(r'\1', text)
    text = _MATH_BOUNDARY.sub(lambda match: ' '.join(filter(None, (
        _MATH_OPERATORS[match['operator']], match['value'], match['unit']))), text)
    text = re.sub(r'\[(本次无相关指标|本次未提供|指标变化计算|测量口径核对)\]', r'（\1）', text)
    pattern = r'\[\s*(' + CITATION_TOKEN.pattern + r')\s*\]|【\s*(' + CITATION_TOKEN.pattern + r')\s*】|(' + CITATION_TOKEN.pattern + r')'
    text = re.sub(pattern, lambda match: '[' + _canonical_citation(next(part for part in match.groups() if part)) + ']', text, flags=re.I)
    return FACT_CITATION.sub(lambda match: f'[{_canonical_citation(match[1])}]', text)


def redact_text(text, identity_values):
    for value in sorted({value for value in identity_values if value}, key=len, reverse=True):
        if len(value) < 2:
            continue
        if value.isascii() and value.isalnum():
            text = re.sub(r'(?<!\w)' + re.escape(value) + r'(?!\w)', '当前成员', text, flags=re.I)
        else:
            text = text.replace(value, '当前成员')
    text = re.sub(r'(?i)[\w.+-]+@[\w.-]+\.[a-z]{2,}', '[已隐去]', text)
    text = re.sub(r'(?<!\d)(?:\d{17}[\dXx]|1[3-9]\d{9})(?!\d)', '[已隐去]', text)
    return re.sub(r'(?:姓名|身份证号?|住院号|门诊号|手机号|联系方式|家庭住址|住址)\s*[:：]\s*[^，。；,;\n]+',
                  '[已隐去]', text)
