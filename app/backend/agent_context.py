"""Bound the payload of the report Agent while keeping tool turns intact."""
import json


MAX_CONTEXT_BYTES = 18_000
MAX_TOOL_RESULT_BYTES = 6_000


def wire_size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


def tool_result(value, limit=MAX_TOOL_RESULT_BYTES):
    if wire_size(value) > min(limit, MAX_TOOL_RESULT_BYTES):
        return {'error': 'tool_result_too_large', 'next_step': '请缩小指标或检索范围。'}
    return value


def context_window(base, turns, limit=MAX_CONTEXT_BYTES):
    """Keep the latest complete turns, prioritizing the loaded skill when space allows."""
    messages = list(base)
    selected = set()
    if wire_size(messages) > limit:
        raise ValueError('The base prompt exceeds the context budget')
    candidates = list(reversed(range(len(turns))))
    skill = next((i for i in candidates if any(
        call['function']['name'] == 'load_skill' for call in turns[i][0]['tool_calls'])), None)
    if skill is not None and candidates and skill != candidates[0]:
        candidates.remove(skill)
        candidates.insert(1, skill)
    for index in candidates:
        proposed = selected | {index}
        window = [*base, *(row for i in sorted(proposed) for row in turns[i])]
        if wire_size(window) <= limit:
            selected, messages = proposed, window
    return messages, len(turns) - len(selected)
