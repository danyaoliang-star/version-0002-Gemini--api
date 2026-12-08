"""Explicit user-provided memories, never inferred diagnoses."""
import re
import hashlib
import unicodedata

CATEGORIES = {'allergy': '过敏与不耐受', 'medication': '用药情况', 'history': '既往情况',
              'family_history': '家族病史', 'preference': '生活偏好', 'other': '其他健康信息'}


def memory_text(value):
    return value.strip()


def fingerprint(value):
    normalized = re.sub(r'\s+', '', unicodedata.normalize('NFKC', value)).casefold()
    return hashlib.sha256(normalized.encode()).hexdigest()


def proposed_memory(question):
    match = re.fullmatch(r'(?:小康[，,、：:\s]*)?(?:请)?(?:帮我记住|请记住|记住|帮我记一下)[：:，,\s]*(.+)', question.strip(), re.S)
    if not match:
        return None
    content = match[1].strip()
    return {'content': content[:500], 'too_long': len(content) > 500} if content else None


def is_memory_query(question):
    parts = lookup_segments(question)
    return bool(parts) and all(_MEMORY_LOOKUP.fullmatch(part) for part in parts)


_LOOKUP_LEAD = re.compile(r'^(?:请)?(?:帮我|给我)?(?:查一下|看看|看一下|列出|读出|我想知道|我想查看)\s*')
_REQUEST_BOUNDARY = r'[。！？!?；;，,\n]+'
_LOCAL_ONLY = re.compile(
    r'(?:小康[：:\s]*)?(?:(?:这|本)(?:次|轮|条|次请求|段对话|个会话)|当前(?:会话|对话)|以后|今后|始终)?'
    r'(?:也|请|务必|一律)*\s*(?:(?:仅|只)(?:在|用)?(?:本地|本机)(?:查询|查看|处理|读取|分析|(?:档案|资料)(?:处理|回答)?)'
    r'|(?:不要|别|不必|禁止|请勿|不允许)[^“”「」]{0,36}?'
    r'(?:外发|联网|(?:发送|发|传输|传|提交|上传|提供)(?:给|到|至)?\s*(?:(?:外部|云端|第三方)\s*(?:模型|AI|服务)|模型|AI)))',
    re.I)
_LOOKUP_CONTROL = re.compile(r'(?:只|仅)(?:做)?(?:资料|档案)(?:查询|回读)|(?:不要|无需|不用)(?:做)?(?:分析|推断)')
_MEMORY_LOOKUP = re.compile(
    r'(?:(?:你|小康)?(?:还)?记(?:住了|得)(?:什么|哪些(?:内容|信息)?)|'
    r'(?:我的?|当前(?:成员的)?)?(?:健康记忆|对话记忆)(?:有哪些|是什么)?|'
    r'(?:我的?|本人(?:的)?)(?:家族病史|家族史|用药(?:记录)?|过敏(?:记录|史)?)(?:有哪些|是什么)?|'
    r'我(?:对什么过敏|有哪些过敏(?:记录|史)?))(?:吗|呢)?')


def lookup_segments(question):
    """Remove conversational framing and retain every requested action."""
    question = re.sub(r'^\s*小康[，,、：:\s]+', '', question.strip())
    return [_LOOKUP_LEAD.sub('', part) for part in _request_segments(question)
            if not (_LOCAL_ONLY.fullmatch(part) or _LOOKUP_CONTROL.fullmatch(part))]


def _request_segments(question):
    return [part.strip() for part in re.split(_REQUEST_BOUNDARY, question) if part.strip()]


def requests_local_only(question):
    """Honor a direct local-only instruction even when the client sent an AI destination."""
    return any(_LOCAL_ONLY.fullmatch(part) for part in _request_segments(question))


def without_local_instructions(question):
    """Keep the business clauses for intent recognition, leaving the stored original intact."""
    clauses = re.split(f'({_REQUEST_BOUNDARY})', question)
    return ''.join(part + boundary for part, boundary in zip(clauses[::2], [*clauses[1::2], ''])
                   if part.strip() and part.strip() != '小康' and not _LOCAL_ONLY.fullmatch(part.strip())).strip()


def matching_memories(question, rows):
    category = 'allergy' if '过敏' in question else 'medication' if '用药' in question else 'family_history' if '家族病史' in question else None
    return [row for row in rows if category is None or row.category == category][:20]


def memory_answer(question, rows):
    selected = matching_memories(question, rows)
    if not selected:
        return '当前成员没有这类生效中的健康记忆。这不表示没有过敏、用药或疾病史。可以说“帮我记住：……”并确认保存，或前往「我的 → 健康档案 → 健康记忆」补充。'
    return '以下是当前成员已保存、仍生效的用户提供信息（最多列出最近 20 条）：\n\n' + '\n\n'.join(
        f'· {CATEGORIES[row.category]}：{row.content}（记忆 #{row.id}，更新于 {row.updated_at[:10]}）' for row in selected
    ) + '\n\n这些内容来自用户陈述，不等同于医生核实的诊断或处方。可在「我的 → 健康档案 → 健康记忆」查看全部条目、修改、停用或移入回收站。'
