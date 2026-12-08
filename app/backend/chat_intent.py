"""Route direct conversation actions before loading health evidence."""
import re

from backend.report_chat import explicit_report_analysis_intent, report_followup_intent, report_upload_help_intent


_BOUNDARY = re.compile(r'[。！？!?；;，,\n]+')
_ASK = re.compile(r'怎么|怎样|如何|为什么|为何|怎么办|是否|能否|可以吗|是什么|有哪些|有什么|多少|请问|[？?]')
_NEGATED_ACTION = re.compile(r'(?:不用|无需|不要|别|不想|暂不|先不|不必|不需要)(?:帮我|给我|再|先)*')
_PLAN_CREATE = re.compile(
    r'(?:制定|制订|拟定|拟|规划|设计|做|生成|安排|订|定)(?:一个|一份|一项|个|份|下|一下)?'
    r'[^，。；！？]{0,20}(?:(?:运动|锻炼|活动|饮食|吃饭|作息|睡眠|生活|健康)[^，。；！？]{0,8}(?:计划|方案|安排|日程|表)|计划|锻炼日程|饮食安排)'
    r'|(?:给|帮)(?:我|本人)(?:先)?(?:来|出)(?:一个|一份|个|份)?(?:运动|锻炼|活动|饮食|作息|生活|健康)[^，。；！？]{0,8}(?:计划|方案|安排|日程|表)'
    r'|(?:想要|需要|给我)(?:一个|一份|个|份)[^，。；！？]{0,12}(?:运动|锻炼|活动|饮食|作息|生活|健康)[^，。；！？]{0,8}(?:计划|方案|安排|日程|表)'
)
_PLAN_EXISTING = re.compile(r'(?:已有|现有|已确认|当前|原来|生效).{0,10}(?:计划|安排)|(?:查看|查一下|列出).{0,10}(?:计划|打卡)')
_PLAN_READBACK = re.compile(
    r'(?:请|帮我|给我|麻烦)?(?:查看|查一下|看看|列出)(?:我|本人)?(?:已有|现有|已确认|当前|今天|的|生效)*'
    r'(?:运动|饮食|生活|健康|作息|用药)?(?:计划|安排|打卡记录)'
    r'|(?:我|本人)?(?:今天|现在|目前|已有|现有)(?:有|有哪些|有什么|还有哪些|的)'
    r'(?:生效的|已确认的)?(?:运动|饮食|生活|健康|作息|用药)?(?:计划|安排|打卡任务)(?:完成了吗|完成情况|吗|呢)?'
)
_HEALTH_PLAN = re.compile(r'运动|锻炼|活动|饮食|吃饭|作息|睡眠|生活|健康|走路|散步|跑步|健身')
_FIRST_PERSON = re.compile(r'^(?:我|本人|之前我|最近我|现在我|这周我|从前我)')
_LIFESTYLE_TOPICS = {
    '班次': re.compile(r'轮班|倒班|夜班|晚班|早班'),
    '睡眠作息': re.compile(r'作息|入睡|睡觉|睡眠|起床|晚睡|早睡|熬夜|(?:才|就|还没|准备)睡'),
    '饮食安排': re.compile(r'饮食|吃饭|用餐|早餐|晚餐'),
    '活动安排': re.compile(r'锻炼|运动|散步|走路'),
}
_OBSERVATION = re.compile(
    r'(?:通常|最近|平时|每天|每晚|每周|以前|现在|夜里|凌晨|上班|白天|长期|总是|经常|习惯|受限|不固定|没时间|抽不出|很少|困难|只能|开始|改成|不再|不.*了)'
    r'|(?:在|值|上|排)(?:轮班|倒班|夜班|晚班|早班)'
)
_CORRECTION = re.compile(
    r'更正|纠正|改成|改为|记错|说错|说反|弄错|换成|不再|之前.{0,10}(?:不对|有变)|(?:现在|如今).{0,18}不.{0,14}了'
    r'|(?<!没)(?:改了|变了|换了)|(?:发生|有了)(?:一些)?变化'
)
_ASSUMPTION = re.compile(r'如果|假如|假设|举例|比如说|据说')
_TECHNICAL = re.compile(r'\b(?:redis|sql|mysql|javascript|typescript|python|docker|kubernetes|git|vue|react|linux|http)\b|编译器|操作系统|数据库|排序算法|前端框架', re.I)
_OTHER_DOMAIN = re.compile(r'股票|汇率|航班|铁路|足球|世界杯|电影|诗词|小说|象棋|围棋|数学题')
_HEALTH_ANCHOR = re.compile(r'健康|医学|医疗|报告|病史|患病|用药|血压|血糖|血脂|过敏|癌症|心理|疾病|睡眠|饮食|运动|体检')


def lifestyle_topics(question):
    return [label for label, pattern in _LIFESTYLE_TOPICS.items() if pattern.search(question)]


def conversation_action(question, *, family_statement=False, family_reference=False):
    if explicit_report_analysis_intent(question) or report_followup_intent(question) or report_upload_help_intent(question):
        return None
    clauses = [clause.strip() for clause in _BOUNDARY.split(question) if clause.strip()]
    for clause in clauses:
        action = _PLAN_CREATE.search(clause)
        if (action and _HEALTH_PLAN.search(question) and not _NEGATED_ACTION.search(clause[:action.start()])
                and not clause[:action.start()].endswith(('不', '没', '未'))
                and not _ASSUMPTION.search(clause[:action.start()])
                and not _PLAN_EXISTING.search(clause[:action.end()]) and '用药' not in clause
                and not re.search(r'(?:已经|曾经|昨天|自己)(?:给自己|给我|帮我)?$', clause[:action.start()])
                and not re.search(r'^(?:了没有|了吗|了么|过吗|过没有)', clause[action.end():])):
            return 'plan_create'
    if len(clauses) == 1 and _PLAN_READBACK.fullmatch(clauses[0]):
        return 'plan_lookup'
    if (_TECHNICAL.search(question) or _OTHER_DOMAIN.search(question)) and not _HEALTH_ANCHOR.search(question):
        return 'out_of_scope'
    if family_statement:
        return 'health_correction' if _CORRECTION.search(question) else 'health_statement'
    if family_reference and _CORRECTION.search(question) and not _ASSUMPTION.search(question):
        return 'health_correction'
    if family_reference and re.search(r'(?:我|本人)?(?:不确定|不清楚|还不知道).{0,20}(?:确诊|诊断|患病)', question):
        return 'health_uncertainty'
    lifestyle = lifestyle_topics(question)
    if _FIRST_PERSON.search(question) and lifestyle and not _ASSUMPTION.search(question):
        if _CORRECTION.search(question) and not any(_ASK.search(clause) for clause in clauses):
            return 'health_correction'
        if _OBSERVATION.search(question) and not _ASK.search(question):
            return 'health_statement'
    return None


def family_statement_clauses(question):
    """Keep complete spans for candidate validation and leave their provenance intact."""
    return [part.strip() for part in _BOUNDARY.split(question) if part.strip()]

