"""Structured member facts. Each recorded change has an immutable snapshot."""

from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, timezone
from itertools import combinations
from typing import Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, Column, DateTime, ForeignKey, Integer, String, UniqueConstraint, select, update

from backend.knowledge import Base


class HealthFact(Base):
    __tablename__ = 'health_fact'
    id = Column(Integer, primary_key=True)
    member_id = Column(Integer, ForeignKey('member.id'), nullable=False, index=True)
    kind = Column(String(24), nullable=False)
    revision = Column(Integer, nullable=False)


class HealthFactRevision(Base):
    __tablename__ = 'health_fact_revision'
    id = Column(Integer, primary_key=True)
    fact_id = Column(Integer, ForeignKey('health_fact.id'), nullable=False)
    revision = Column(Integer, nullable=False)
    record_type = Column(String(24), nullable=False)
    data = Column(JSON, nullable=False)
    source = Column(JSON, nullable=False)
    confirmation = Column(String(20), nullable=False)
    reason = Column(String(300), nullable=False)
    actor_id = Column(Integer, ForeignKey('account.id'), nullable=False)
    recorded_at = Column(DateTime, nullable=False)
    __table_args__ = (UniqueConstraint('fact_id', 'revision'),)


FactKind = Literal['medication', 'allergy', 'history', 'family_history', 'event', 'habit']
RecordType = Literal['actual_use', 'prescribed', 'confirmed', 'suspected', 'none_known', 'unknown',
                     'reported_history', 'suspected_history', 'denied_history', 'family_condition', 'visit', 'health_event',
                     'habit', 'preference', 'barrier']
EXTENDED_FIELDS = {
    'history': ({'reported_history', 'suspected_history', 'denied_history'}, {'occurred_on', 'detail', 'valid_until'}),
    'family_history': ({'family_condition'}, {'occurred_on', 'relationship', 'detail', 'valid_until'}),
    'event': ({'visit', 'health_event'}, {'occurred_on', 'detail', 'valid_until'}),
    'habit': ({'habit', 'preference', 'barrier'}, {'occurred_on', 'detail', 'valid_until'}),
}


class FactInputModel(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class FactData(FactInputModel):
    name: str | None = Field(None, min_length=1, max_length=120)
    dose: str | None = Field(None, min_length=1, max_length=32)
    unit: str | None = Field(None, min_length=1, max_length=24)
    frequency: str | None = Field(None, min_length=1, max_length=80)
    route: str | None = Field(None, min_length=1, max_length=48)
    status: Literal['active', 'paused', 'stopped'] | None = None
    start_date: str | None = Field(None, pattern=r'^\d{4}(?:-\d{2}(?:-\d{2})?)?$')
    end_date: str | None = Field(None, pattern=r'^\d{4}(?:-\d{2}(?:-\d{2})?)?$')
    reaction: str | None = Field(None, min_length=1, max_length=300)
    occurred_on: str | None = Field(None, pattern=r'^\d{4}(?:-\d{2}(?:-\d{2})?)?$')
    severity: Literal['mild', 'moderate', 'severe', 'unknown'] | None = None
    detail: str | None = Field(None, min_length=1, max_length=300)
    relationship: Literal['父亲', '母亲', '兄弟姐妹', '子女', '祖辈', '其他亲属', '关系未知'] | None = None
    valid_until: date | None = None


class FactSource(FactInputModel):
    kind: Literal['self_report', 'caregiver_report', 'reported_clinician_plan', 'report_reference', 'ai_candidate']
    report_id: int | None = Field(None, gt=0, strict=True)
    note: str | None = Field(None, max_length=240)


class FactContent(FactInputModel):
    record_type: RecordType
    data: FactData
    confirm: bool = Field(False, strict=True)


class FactCreate(FactContent):
    kind: FactKind
    source: FactSource


class FactChange(FactInputModel):
    revision: int = Field(ge=1, strict=True)
    reason: str = Field(min_length=1, max_length=300)


class FactEdit(FactContent, FactChange):
    source: FactSource | None = None
    apply_to_existing: bool = Field(False, strict=True)


class FactActivation(FactChange):
    active: bool = Field(strict=True)


def date_bounds(value):
    parts = list(map(int, value.split('-')))
    year = parts[0]
    if len(parts) == 1:
        return date(year, 1, 1), date(year, 12, 31)
    month = parts[1]
    if len(parts) == 2:
        return date(year, month, 1), date(year, month, monthrange(year, month)[1])
    day = date(*parts)
    return day, day


def checked_data(kind, record_type, fields, today):
    data = fields.model_dump(mode='json', exclude_none=True)
    if kind == 'medication':
        allowed = {'name', 'dose', 'unit', 'frequency', 'route', 'status', 'start_date', 'end_date'}
        if record_type not in {'actual_use', 'prescribed'} or data.keys() - allowed:
            raise ValueError('请选择实际用药或医嘱方案，并使用对应字段。')
        if not data.get('name'):
            raise ValueError('请填写药品名称。')
        status = data.setdefault('status', 'active')
        if status != 'stopped' and 'end_date' in data:
            raise ValueError('只有已停止的记录可以填写停止时间。')
    elif kind == 'allergy':
        if record_type in {'none_known', 'unknown'}:
            if data:
                raise ValueError('无已知过敏或信息未知的记录不应包含具体过敏原或反应。')
            return data
        if (record_type not in {'confirmed', 'suspected'} or not data.get('name')
                or data.keys() - {'name', 'reaction', 'occurred_on', 'severity'}):
            raise ValueError('请填写过敏原及相应的过敏记录类型。')
    else:
        types, allowed = EXTENDED_FIELDS[kind]
        if record_type not in types or not data.get('name') or data.keys() - (allowed | {'name'}):
            raise ValueError('请填写名称，并使用与档案类型对应的字段。')
    try:
        bounds = {key: date_bounds(data[key]) for key in ('start_date', 'end_date', 'occurred_on') if key in data}
    except ValueError as exc:
        raise ValueError('请输入有效日期，允许只填年份或年月。') from exc
    if any(first > today for key, (first, _) in bounds.items()
           if key != 'start_date' or record_type != 'prescribed'):
        raise ValueError('已发生的事实日期不能晚于今天。')
    if 'start_date' in bounds and 'end_date' in bounds and bounds['start_date'][0] > bounds['end_date'][1]:
        raise ValueError('停止时间不能早于开始时间。')
    return data


def is_expired(data, today):
    return bool(data.get('valid_until') and data['valid_until'] < today.isoformat())


def fact_query(member_id):
    return select(HealthFact, HealthFactRevision).join(
        HealthFactRevision, (HealthFact.id == HealthFactRevision.fact_id)
        & (HealthFact.revision == HealthFactRevision.revision)).where(HealthFact.member_id == member_id)


def append_revision(db, fact, *, expected, record_type, data, source, confirmation, reason, actor_id):
    revision = expected + 1
    if expected:
        changed = db.execute(update(HealthFact).where(HealthFact.id == fact.id,
            HealthFact.member_id == fact.member_id, HealthFact.revision == expected).values(revision=revision))
        if changed.rowcount != 1:
            return None
    snapshot = HealthFactRevision(fact_id=fact.id, revision=revision, record_type=record_type,
        data=data, source=source, confirmation=confirmation, reason=reason, actor_id=actor_id,
        recorded_at=datetime.now(timezone.utc).replace(tzinfo=None))
    db.add(snapshot)
    db.flush()
    return snapshot


def fact_json(fact, snapshot, *, source_available):
    timestamp = snapshot.recorded_at.replace(tzinfo=timezone.utc).isoformat()
    source = {key: value for key, value in snapshot.source.items() if key != '_family_link'}
    subject = snapshot.data.get('relationship', '亲属') if fact.kind == 'family_history' else '该档案成员'
    informant = ('原对话用户' if source.get('message_id') else {
        'self_report': '档案成员自述', 'caregiver_report': '家人或照护者',
        'reported_clinician_plan': '转述医嘱的填报人',
    }.get(source['kind']))
    return {
        'id': fact.id, 'kind': fact.kind, 'record_type': snapshot.record_type,
        'data': snapshot.data, 'source': source, 'source_available': source_available,
        'subject_label': subject, 'informant_label': informant, 'clinical_review': 'unverified',
        'confirmation': snapshot.confirmation, 'revision': snapshot.revision, 'reason': snapshot.reason,
        'recorded_at': timestamp, 'updated_at': timestamp, 'recorded_by': snapshot.actor_id,
        'conflicting_ids': [],
    }


def comparable_name(value):
    return ''.join(normalize('NFKC', value).casefold().split())


def overlapping_use(first, second):
    periods = (first, second)
    stopped = [item for item in periods if item['status'] == 'stopped']
    if not stopped:
        return True
    if not all(item.get('start_date') for item in periods) or not all(item.get('end_date') for item in stopped):
        return False
    # With partial dates, only flag historic overlap when the shared days are established.
    latest_start = max(date_bounds(item['start_date'])[1] for item in periods)
    earliest_stop = min(date_bounds(item['end_date'])[0] for item in stopped)
    return latest_start < earliest_stop


def mark_conflicts(rows):
    """Mark simultaneous statements for review without picking a winner."""
    medication_statements = defaultdict(list)
    allergy_statements, allergy_denials = [], []
    named_history, named_habits = defaultdict(list), defaultdict(list)
    for row in rows:
        if row['confirmation'] != 'confirmed' or not row['source_available']:
            continue
        payload = row['data']
        if row['record_type'] == 'actual_use':
            medication_statements[comparable_name(payload['name'])].append(row)
        elif row['kind'] == 'allergy':
            if row['record_type'] in {'confirmed', 'suspected'}:
                allergy_statements.append(row)
            elif row['record_type'] == 'none_known':
                allergy_denials.append(row)
        elif row['kind'] == 'history':
            named_history[comparable_name(payload['name'])].append(row)
        elif row['kind'] == 'habit':
            named_habits[(row['record_type'], comparable_name(payload['name']))].append(row)

    def conflict(left, right):
        left['conflicting_ids'].append(right['id'])
        right['conflicting_ids'].append(left['id'])

    for group in medication_statements.values():
        for left, right in combinations(group, 2):
            first, second = left['data'], right['data']
            fields = ('dose', 'unit', 'frequency', 'route')
            if 'stopped' not in (first['status'], second['status']):
                fields += ('status',)
            if overlapping_use(first, second) and any(
                    first.get(key) and second.get(key) and comparable_name(first[key]) != comparable_name(second[key])
                    for key in fields):
                conflict(left, right)
    for specific in allergy_statements:
        for denial in allergy_denials:
            conflict(specific, denial)
    for group in named_history.values():
        for left, right in combinations(group, 2):
            if left['record_type'] != right['record_type']:
                conflict(left, right)
    for group in named_habits.values():
        for left, right in combinations(group, 2):
            first, second = left['data'], right['data']
            if (first.get('detail') and second.get('detail')
                    and comparable_name(first['detail']) != comparable_name(second['detail'])
                    and (first.get('occurred_on') == second.get('occurred_on')
                         or not all(item.get('occurred_on') for item in (first, second)))):
                conflict(left, right)
    for row in rows:
        row['conflicting_ids'].sort()
    return rows
