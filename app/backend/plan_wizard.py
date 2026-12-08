"""Constrain model choices to server-owned low-risk activities."""
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from typing import Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field

from backend.plan_execution import PlanSchedule


class WizardRequest(BaseModel):
    request_key: str = Field(min_length=16, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    goal: Literal["饮食习惯", "日常活动", "健康记录", "作息规律"]
    use_archive: bool = False
    use_existing: bool = False
    use_context: bool = False
    context_focus: str = Field(default='', max_length=200)
    source_message_id: int | None = Field(default=None, gt=0)
    report_ids: list[int] = Field(default_factory=list, max_length=3)
    ability: Literal["unsure", "comfortable", "limited"]
    restricted: bool
    preference: Literal["morning", "evening", "flexible"]
    cycle_days: Literal[7, 14, 28] | None = None
    weekly_days: int = Field(default=7, ge=1, le=7)
    daily_minutes: int | None = Field(default=None, ge=1, le=180)
    intensity: Literal["light", "usual"] = "light"
    destination: str = Field(default="", max_length=500)
    use_model: bool = True


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str
    days: int = Field(strict=True, ge=1, le=7)
    sessions: int | None = Field(default=None, strict=True, ge=1, le=7)
    focus: Literal['routine', 'goal', 'feedback', 'measurement'] = 'routine'
    fact_ids: list[str] = Field(default_factory=list, max_length=3)


class ModelDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[Candidate] = Field(min_length=1, max_length=4)


class TaskDates(PlanSchedule):
    id: str = Field(max_length=64)
    target_amount: float | None = Field(default=None, gt=0, le=1000000, allow_inf_nan=False)
    custom_kind: Literal["饮食", "运动", "健康记录", "作息"] | None = None
    title: str | None = Field(default=None, min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)
    start: date
    end: date


class WizardConfirm(BaseModel):
    items: list[TaskDates] = Field(min_length=1, max_length=8)


_COUNT = r'(?:\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百]+)'
_DURATION = re.compile(rf'(?<![\d.负-])(?:(?P<count>{_COUNT})\s*(?:分钟|min\b)|(?P<half>半小时))')
_WEEKLY = re.compile(rf'(?:每周|每(?:个)?星期|一周)\s*(?P<cap>最多|至多|不超过)?\s*只?(?:安排|能安排|记录|做|有)?\s*(?P<count>{_COUNT})\s*(?:天|次|回)')
_WEEKDAY = re.compile(r'(?P<repeat>每(?:个)?)?(?:周|星期)(?P<day>[一二三四五六日天])')
_WEEKDAY_INDEX = {name: index for index, name in enumerate('一二三四五六日')} | {'天': 6}
_AVAILABILITY = re.compile(r'(?:最多|至多|不超过|控制在|限制为|预留|留出|花|用|有|抽出?|划出|拿出|能投入|空出|记录|整理)\s*$')
_EVENT = re.compile(r'(?P<event>早餐|午餐|晚餐|早饭|午饭|晚饭|吃饭|饭|起床|下班|上班|午睡醒|醒来|交接|交班|睡觉|就寝|睡)\s*(?P<relation>之后|之前|以后|以前|后|前|时)')
_NOT_SELECTED = re.compile(r'(?:不想|不要|不需要|不选|避免在|不能在|不在)\s*$')
_SHIFT = re.compile(r'轮班|倒班|换班|[夜晚]班|班次不固定')
_NO_CLOCK = re.compile(r'(?:不能|不要|不想|不宜|避免)[^，。；]{0,10}固定[^，。；]{0,8}(?:时间|钟点|时刻|时段)')
_RECORD_ONLY = re.compile(r'(?:只|仅)(?:做|进行)?记录|(?:医生|医师)(?:要求|建议|提醒)?(?:暂)?(?:不要|不能|禁止|限制|不让)\w{0,10}(?:运动|训练|活动)|(?:不新增|不安排|不开始)(?:新的)?(?:运动|训练)')
_MEDICAL_TIMING = re.compile(r'服药|吃药|服用|注射|用药间隔|测(?:血压|血糖|量)|抽血|采血|化验|(?<!准备)复查')
_RECORD_ACTION = re.compile(r'核对|整理|准备|回顾|记录')
_AVOID_LOAD = re.compile(r'(?:不做|避免|别安排|不要安排)负重')
_ONE_OFF = re.compile(r'(?:一次|一回)(?:[^，。；次回]{0,16})?(?:记录|清单|准备)')
_CHINESE_DIGITS = {digit: index for index, digit in enumerate('零一二三四五六七八九')} | {'两': 2, '〇': 0}


def _whole_number(value):
    if value.isascii():
        return int(value) if value.isdecimal() and len(value) <= 3 else None
    if value in _CHINESE_DIGITS:
        return _CHINESE_DIGITS[value]
    match = re.fullmatch(r'(?:(?P<hundred>[一二两])百)?(?:(?P<ten>[一二两三四五六七八九]?)十)?(?P<unit>[零一二两三四五六七八九]?)', value)
    if match is None or not value:
        return None
    return (_CHINESE_DIGITS.get(match['hundred'], 0) * 100
            + _CHINESE_DIGITS.get(match['ten'], 1) * 10 * (match['ten'] is not None)
            + _CHINESE_DIGITS.get(match['unit'], 0))


@dataclass(frozen=True)
class PlanTiming:
    daily_minutes: int | None
    weekly_days: int
    relative_windows: tuple[str, ...] = ()
    shift_based: bool = False
    record_only: bool = False
    flexible_clock: bool = False
    minutes_from_text: bool = False
    weekly_from_text: bool = False
    exact_weekly_frequency: bool = False
    weekdays: int | None = None
    one_off: bool = False
    event_based: bool = False
    workdays_only: bool = False
    avoid_load: bool = False
    calendar_pending: bool = False
    needs_confirmation: tuple[str, ...] = ()

    def context(self):
        return asdict(self) if (self.relative_windows or self.shift_based or self.record_only
                               or self.flexible_clock or self.minutes_from_text or self.weekly_from_text
                               or self.weekdays or self.one_off or self.event_based or self.workdays_only
                               or self.calendar_pending or self.needs_confirmation) else {}

    def reminder(self, preference):
        if self.flexible_clock or self.workdays_only or self.event_based or self.calendar_pending:
            return None
        return {'morning': '08:00', 'evening': '19:00', 'flexible': None}[preference]

    def instruction(self, preference):
        if preference != 'flexible' and self.reminder(preference):
            return ''
        instructions = []
        if self.relative_windows:
            instructions.append('在' + '或'.join(self.relative_windows) + '执行记录，按实际发生的时间安排。')
        elif self.shift_based:
            instructions.append('随实际班次选择方便的时段记录。')
        if self.workdays_only:
            instructions.append('仅在实际当班时记录，休息日不做。')
        return ''.join(instructions)

    def schedule(self, today, cycle_days, candidate, *, single=False):
        # The calendar works by dates. Do not invent dates for a changing shift or event.
        once = (single or self.one_off or self.workdays_only or self.calendar_pending
                or (self.event_based and self.weekdays is None))
        weekly = cycle_days or self.weekly_from_text or self.weekdays is not None
        window = 1 if once else 7 if weekly else candidate.days
        weekdays = None if once else self.weekdays
        if not once and weekdays is None:
            preferred = self.weekly_days if self.exact_weekly_frequency else candidate.sessions or candidate.days
            sessions = min(preferred, self.weekly_days, window)
            if sessions < window:
                offsets = (index * window // sessions for index in range(sessions))
                weekdays = sum(1 << ((today.weekday() + offset) % 7) for offset in offsets)
        duration = 1 if once else cycle_days or window
        if self.one_off and self.weekdays and not (self.workdays_only or self.calendar_pending):
            today += timedelta(days=next(offset for offset in range(7)
                                         if self.weekdays & (1 << ((today.weekday() + offset) % 7))))
        return {'start': str(today), 'end': str(today + timedelta(days=duration - 1)),
                'weekdays': weekdays, 'once': once}


def plan_timing(body):
    """Extract explicit, non-clinical scheduling constraints from the user's own request."""
    focus = normalize('NFKC', body.context_focus)
    minutes, weekly, windows, named_days = [], [], [], set()
    once = event_based = workdays_only = recurring_weekday = False
    ambiguous_windows, flexible_clock = False, bool(_NO_CLOCK.search(focus))
    unrelated_timing = False
    for clause in re.split(r'[，,。；;：:！？!?\n]', focus):
        action, medical = _RECORD_ACTION.search(clause), _MEDICAL_TIMING.search(clause)
        if medical and (not action or action.start() > medical.start()):
            continue
        events = [item for item in _EVENT.finditer(clause) if not _NOT_SELECTED.search(clause[:item.start()])]
        event_based |= any(clause[:item.start()].rstrip().endswith('每次') for item in events)
        workdays_only |= bool(re.search(r'(?:每个|仅在|只在)(?:当班|[夜晚]班)|休息日不做', clause))
        weekdays = [item for item in _WEEKDAY.finditer(clause) if not _NOT_SELECTED.search(clause[:item.start()])]
        if any(re.search(r'至|到', clause[first.end():second.start()]) for first, second in zip(weekdays, weekdays[1:])):
            unrelated_timing = True
        else:
            named_days.update(_WEEKDAY_INDEX[item['day']] for item in weekdays)
            recurring_weekday |= any(item['repeat'] for item in weekdays)
        once |= not (weekly or recurring_weekday or _WEEKLY.search(clause)) and bool(_ONE_OFF.search(clause))
        offsets = set()
        options = []
        for item in events:
            relation = {'之后': '后', '之前': '前', '以后': '后', '以前': '前'}.get(item['relation'], item['relation'])
            label = item['event'] + relation
            tail = clause[item.end():]
            if (amount := _DURATION.match(tail.lstrip())) and re.match(r'\s*(?:再|开始|后再|时)', tail.lstrip()[amount.end():]):
                offset = 30 if amount['half'] else _whole_number(amount['count'])
                if offset is not None and 1 <= offset <= 180:
                    label += f'{offset} 分钟'
                    offsets.add(item.end() + len(tail) - len(tail.lstrip()))
            options.append(label)
        if len(options) == 1 or (len(options) == 2 and re.search(r'或|任选|任一', clause[events[0].end():events[1].start()])):
            windows.append(tuple(dict.fromkeys(options)))
        elif options:
            ambiguous_windows = True
        for amount in _DURATION.finditer(clause):
            before, after = clause[:amount.start()], clause[amount.end():]
            if amount.start() not in offsets and (_AVAILABILITY.search(before) or not before.strip()
                    or re.match(r'\s*(?:空[档挡]|时间|以内|上限|可用|就够)', after)):
                minutes.append(30 if amount['half'] else _whole_number(amount['count']))
        weekly.extend((_whole_number(item['count']), bool(item['cap'])) for item in _WEEKLY.finditer(clause)
                      if not _NOT_SELECTED.search(clause[:item.start()]))
        if re.match(r'^\s*(?:希望|计划|可以)?\s*(?:每天|每日)\s*(?:记录|整理|核对|散步|步行|打卡)', clause):
            weekly.append((7, False))
        if not _SHIFT.search(clause):
            unrelated_timing |= bool(re.search(r'隔天|隔日|每隔.{1,6}(?:天|周)|每天.{0,3}[两二三四五六七八九2-9]次', clause))
    notes = []
    minute_values = set(minutes)
    daily = body.daily_minutes
    text_minutes = minutes[0] if len(minute_values) == 1 and minutes[0] and 1 <= minutes[0] <= 180 else None
    minutes_from_text = text_minutes is not None and (daily is None or text_minutes <= daily)
    if text_minutes is not None:
        if daily is not None and daily != text_minutes:
            notes.append('文字与表单填写的分钟数不同，草稿采用较短的时长。')
        daily = min(daily, text_minutes) if daily is not None else text_minutes
    elif daily is None and minutes:
        notes.append('请核对每日可投入的分钟数，草稿暂不填写时长。')
    elif daily is not None and minute_values and minute_values != {daily}:
        notes.append('每日时长采用表单所填分钟数，请核对文字与表单。')
    weekly_days = body.weekly_days
    weekly_values = {value for value, cap in weekly}
    explicit_week = 'weekly_days' in body.model_fields_set
    weekly_from_text = (not explicit_week and len(weekly_values) == 1 and not unrelated_timing
                        and all(value is not None and 1 <= value <= 7 for value in weekly_values))
    calendar_pending = False
    if weekly_from_text:
        weekly_days = weekly[0][0]
    elif explicit_week and weekly_values and weekly_values != {weekly_days}:
        notes.append('执行频率采用表单所填天数，请核对文字与表单。')
    elif not explicit_week and (weekly or unrelated_timing):
        weekly_days = 1
        calendar_pending = True
        notes.append('请确认可安排的执行日，草稿暂列一天。')
    weekday_mask = sum(1 << day for day in named_days) if named_days else None
    if weekday_mask and (unrelated_timing or ((weekly_from_text or explicit_week) and len(named_days) > weekly_days)):
        weekday_mask = None
        calendar_pending = True
        notes.append('文字中的执行日与填写频率需要核对，请在确认前调整。')
    elif weekday_mask and not (weekly_from_text or explicit_week):
        weekly_days = len(named_days)
    relative_windows = windows[0] if windows and len(set(windows)) == 1 and not ambiguous_windows else ()
    if ambiguous_windows or len(set(windows)) > 1:
        notes.append('请在执行说明核对适合的相对时段。')
    if (workdays_only or (event_based and weekday_mask is None)) and not once:
        notes.append('这一任务随实际事件或班次执行，草稿暂列一个可调整的日期，请在确认前核对。')
    if body.preference != 'flexible' and (relative_windows or flexible_clock):
        notes.append('请核对表单时段与文字所述安排。')
    avoid_load = bool(_AVOID_LOAD.search(focus))
    return PlanTiming(daily_minutes=daily, weekly_days=weekly_days, relative_windows=relative_windows,
                      shift_based=bool(_SHIFT.search(focus)), record_only=avoid_load or bool(_RECORD_ONLY.search(focus)),
                      flexible_clock=flexible_clock, minutes_from_text=minutes_from_text,
                      weekly_from_text=weekly_from_text,
                      exact_weekly_frequency=weekly_from_text and not any(cap for _, cap in weekly),
                      weekdays=weekday_mask, one_off=once and not (weekly_from_text or recurring_weekday),
                      event_based=event_based, workdays_only=workdays_only, avoid_load=avoid_load,
                      calendar_pending=calendar_pending,
                      needs_confirmation=tuple(notes))


def contextual_task(body, facts, timing):
    if not body.context_focus:
        return None
    facts = facts if body.use_context else ()

    def task(identifier, title, kind, note, basis, sources, *, once=False):
        return {"id": identifier, "title": title, "kind": kind, "note": note, "basis": basis,
                "input_mode": "record", "target_unit": None, "evidence": [], "once": once,
                "fact_ids": [row['id'] for row in sources][:3]}

    visits = [row for row in facts if row['kind'] == 'event' and row['record_type'] == 'visit']
    medication = [row for row in facts if row['kind'] == 'medication' and row['record_type'] in ('actual_use', 'prescribed')]
    habits = [row for row in facts if row['kind'] == 'habit']
    barriers = [row for row in habits if row['record_type'] == 'barrier']
    preparing_visit = re.search(r'复诊|就诊|看诊|就医|出院|门诊|咨询医生', body.context_focus)

    medication_review = re.search(r'核对[^。；]{0,32}(?:用药|服药|药物)|(?:用药|服药|药物)[^。；]{0,16}清单', body.context_focus)
    if body.goal in ('健康记录', '日常活动') and (medication_review or medication and preparing_visit):
        return task('medication_reconciliation', '整理一份用药核对清单', '健康记录',
                    '找出原处方、药盒或本人记录。分栏写下已有方案、实际使用与仍待核对的差异，注明每栏来源。准备就诊时可把清单交给医生。',
                    '以已授权的用药档案作为核对线索。' if medication else '按本次要求整理用药核对清单。',
                    [*medication, *visits], once=not (timing.weekly_from_text or timing.weekdays))
    if body.goal in ('健康记录', '日常活动') and preparing_visit and (visits or timing.one_off):
        return task('visit_preparation', '整理一次就诊沟通清单', '健康记录',
                    '先找出上次就诊材料，记录现在的症状、已有活动限制和想问医生的问题。不清楚的结果留空，活动安排待核对。',
                    '已有就诊背景适合用来准备沟通。' if visits else '按本次要求准备就诊沟通。', visits, once=True)

    if body.goal == '饮食习惯':
        drinking_barriers = [row for row in barriers if re.search(r'饮水|喝水|取水|水源|限液', row['name'])]
        if drinking_barriers:
            return task('hydration_access_log', '记录取水与饮水障碍', '饮食',
                        '在一次方便的用餐或休息时段，记下是否有水可取、饮水是否受限以及原因。有既定饮水限制时按原安排执行。',
                        '先找出日常补水安排中的实际困难。', drinking_barriers)
    if body.goal == '日常活动':
        shifts = [row for row in habits if re.search(r'轮班|倒班|夜班|班次', row['name'])]
        walking = [row for row in habits if row['record_type'] == 'preference' and re.search(r'步行|走路|散步', row['name'])]
        if shifts:
            note = '按当班安排，选择休息间隙或下班后方便记录的时段。如果当天做了自己已能舒适完成的活动，写下时段和感受；没有做就记录原因。'
            if walking:
                note += '原本就有散步时，可记录那一次。'
            return task('shift_activity_log', '按班次记录已有活动', '运动', note,
                        '执行时段随班次调整。', [*shifts, *walking])
        if barriers:
            note = '记录一次自己已能舒适完成的日常活动，或写下当天遇到的障碍。无需靠不舒服的动作完成记录。'
            if walking:
                note += '已有舒适的散步时，可以记录那一次。'
            return task('adapt_activity_log', '记录舒适活动或执行障碍', '运动', note,
                        '按已记录的执行困难调整记录内容。', [*barriers, *walking])
    return None


def task_options(body, adult, indicators, *, facts=(), timing=None):
    def option(identifier, title, kind, note, basis, codes=(), mode="record", unit=None):
        return {"id": identifier, "title": title, "kind": kind, "note": note,
                "basis": basis, "input_mode": mode, "target_unit": unit, "evidence": [row["id"] for row in indicators if row["code"] in codes][:5]}

    rows = {
        "饮食习惯": [
            option("meal_log", "记录一餐的搭配", "饮食", "简单记录主食、蔬菜和蛋白质来源。",
                   "从可回顾的一餐记录开始。", ("ldl", "tg", "fbg")),
            option("vegetable_check", "记录今天是否吃了蔬菜", "饮食", "记录实际情况，按已有饮食要求选择。",
                   "关注日常饮食是否有蔬菜。", mode="yes_no"),
            option("nutrition_label", "记录一份食品的营养标签", "饮食", "记录包装标注的份量和感兴趣的营养成分。",
                   "用可核对的标签帮助回顾饮食选择。", ("ldl", "tg", "fbg")),
        ],
        "日常活动": [
            option("activity_log", "记录一次日常活动", "运动", "记录当天已有的活动及感受，按已有活动限制执行。",
                   "用现有活动记录建立执行基线。", mode="number", unit="分钟"),
        ],
        "健康记录": [
            option("record_review", "核对当天健康记录", "健康记录", "查看已经测量的数据和测量条件，补齐遗漏。",
                   "便于回顾实际记录。", tuple(row["code"] for row in indicators)),
        ],
        "作息规律": [
            option("sleep_log", "记录起床和就寝时间", "作息", "记录实际时间，观察自己的作息规律。",
                   "从连续几天的记录了解当前作息。"),
            option("evening_routine", "记录睡前做了什么", "作息", "简单记录你睡前做过的一项活动和大致时间。",
                   "识别哪些日常安排可能影响你的入睡时间。"),
        ],
    }[body.goal]
    timing = timing or plan_timing(body)
    if body.goal == "作息规律" and (not body.use_model or timing.event_based):
        rows = rows[:1]
    if body.goal == "日常活动" and adult and body.ability == "comfortable" and not body.restricted and not timing.record_only:
        rows.append(option("easy_walk", "按平时节奏轻松步行", "运动",
                           "在自己已熟悉且舒适的活动范围内安排，感到不适就停下。",
                           "你选择了可舒适进行日常活动，并确认没有活动限制。", mode="completion"))
    if tailored := contextual_task(body, facts, timing):
        rows = [tailored]
    for row in rows:
        row.update(reminder_time=timing.reminder(body.preference), weekdays=None)
    return rows


def model_tasks(answer, options, *, fact_ids=()):
    raw = answer.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
    result = ModelDraft.model_validate_json(raw)
    if any(task.sessions is not None and task.sessions > task.days for task in result.tasks):
        raise ValueError("Sessions exceed the schedule window")
    ids = {task.id for task in result.tasks}
    by_id = {item['id']: item for item in options}
    if len(ids) != len(result.tasks) or not ids.issubset(by_id):
        raise ValueError("Invalid task selection")
    if any(len(set(task.fact_ids)) != len(task.fact_ids) or not set(task.fact_ids).issubset(fact_ids)
           for task in result.tasks):
        raise ValueError("Invalid health fact reference")
    # The option carries the facts that actually shaped it. A model-selected
    # reference to unrelated authorized context cannot become a published source.
    return [task.model_copy(update={'fact_ids': by_id[task.id].get('fact_ids', [])}) for task in result.tasks]

