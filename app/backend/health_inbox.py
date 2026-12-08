"""Durable, member-scoped follow-up and weekly review cards."""
import logging
import re
from datetime import UTC, date, datetime, time, timedelta, timezone
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import Boolean, Column, ForeignKey, Integer, String, UniqueConstraint, or_, select, update
from sqlalchemy.exc import IntegrityError

from backend.agent_skill_registry import active_version
from backend.care_loop import ACTIONABLE_FOLLOWUPS
from backend.agent_features import enabled
from backend.knowledge import Base

BEIJING = timezone(timedelta(hours=8))
TIME_FORMAT = r'^(?:[01]\d|2[0-3]):[0-5]\d$'
REVIEW_SKILL = 'review-week'


class HealthSubscription(Base):
    __tablename__ = 'health_subscription'
    account_id = Column(Integer, ForeignKey('account.id'), primary_key=True)
    member_id = Column(Integer, ForeignKey('member.id'), primary_key=True)
    followups = Column(Boolean, nullable=False, default=False)
    reviews = Column(Boolean, nullable=False, default=False)
    report_changes = Column(Boolean, nullable=False, default=False)
    lead_days = Column(Integer, nullable=False, default=2)
    quiet_from = Column(String(5), nullable=True)
    quiet_until = Column(String(5), nullable=True)
    next_week = Column(String(10), nullable=True)
    revision = Column(Integer, nullable=False, default=1)


class HealthEvent(Base):
    __tablename__ = 'health_outbox'
    id = Column(Integer, primary_key=True)
    key = Column(String(100), unique=True, nullable=False)
    member_id = Column(Integer, ForeignKey('member.id'), nullable=False)
    account_id = Column(Integer, ForeignKey('account.id'), nullable=True)
    kind = Column(String(24), nullable=False)
    subject = Column(String(32), nullable=False)
    version = Column(String(64), nullable=True)
    state = Column(String(12), nullable=False, default='pending', index=True)
    available_at = Column(String(40), nullable=False)
    attempts = Column(Integer, nullable=False, default=0)


class HealthCard(Base):
    __tablename__ = 'health_inbox_card'
    __table_args__ = (UniqueConstraint('account_id', 'member_id', 'kind', 'subject'),)
    id = Column(Integer, primary_key=True)
    account_id = Column(Integer, ForeignKey('account.id'), nullable=False, index=True)
    member_id = Column(Integer, ForeignKey('member.id'), nullable=False)
    kind = Column(String(24), nullable=False)
    subject = Column(String(32), nullable=False)
    version = Column(String(64), nullable=False)
    skill_version = Column(String(20), nullable=True)
    event_id = Column(Integer, ForeignKey('health_outbox.id'), nullable=False)
    visible_after = Column(String(40), nullable=False)
    snoozed_until = Column(String(40), nullable=True)
    dismissed = Column(Boolean, nullable=False, default=False)


class PreferenceProposal(Base):
    __tablename__ = 'health_preference_proposal'
    card_id = Column(Integer, ForeignKey('health_inbox_card.id'), primary_key=True)
    kind = Column(String(12), nullable=False)
    reminder_time = Column(String(5), nullable=False)
    state = Column(String(12), nullable=False, default='pending')
    revision = Column(Integer, nullable=False, default=1)
    memory_id = Column(Integer, ForeignKey('health_memory.id'), nullable=True)
    resolved_at = Column(String(40), nullable=True)


class SubscriptionInput(BaseModel):
    followups: bool = False
    reviews: bool = False
    report_changes: bool = False
    lead_days: int = Field(default=2, ge=0, le=7)
    quiet_from: str | None = Field(default=None, pattern=TIME_FORMAT)
    quiet_until: str | None = Field(default=None, pattern=TIME_FORMAT)

    @model_validator(mode='after')
    def check_quiet_window(self):
        if bool(self.quiet_from) != bool(self.quiet_until) or self.quiet_from and self.quiet_from == self.quiet_until:
            raise ValueError('请填写不同的静默开始和结束时间，或同时留空。')
        return self


class CardAction(BaseModel):
    action: Literal['snooze', 'dismiss']
    version: str


class PreferenceInput(BaseModel):
    kind: Literal['运动', '作息', '饮食']
    reminder_time: str = Field(pattern=TIME_FORMAT)
    card_version: str
    revision: int = Field(default=0, ge=0)


class PreferenceDecision(BaseModel):
    action: Literal['accept', 'reject']
    revision: int = Field(ge=1)


def clock():
    return datetime.now(UTC)


def stamp(value):
    return value.astimezone(UTC).isoformat(timespec='microseconds')


def monday(day):
    return day - timedelta(days=day.weekday())


def can(db, account_id, member_id, scope):
    return db.scalar(select(health.Member.owner_id).where(health.Member.id == member_id)) == account_id or bool(
        db.scalar(select(health.Grant.id).where(health.Grant.account_id == account_id,
                                               health.Grant.member_id == member_id, health.Grant.scope == scope)))


def allowed(db, account, member_id):
    perms = {scope: can(db, account.id, member_id, scope) for scope in ('read', 'supervise', 'write')}
    if not (perms['read'] or perms['supervise']):
        raise HTTPException(403, '当前账号无权查看该成员的健康任务。')
    return perms


def emit(db, kind, member_id, subject, version=None, account_id=None, key=None, at=None):
    event = HealthEvent(key=key or uuid4().hex, kind=kind, member_id=member_id, account_id=account_id,
                        subject=str(subject), version=str(version) if version is not None else None,
                        available_at=stamp(at or clock()))
    db.add(event)


def delivery_time(subscription, at):
    local = at.astimezone(BEIJING)
    if not subscription.quiet_from:
        return at
    first, last = time.fromisoformat(subscription.quiet_from), time.fromisoformat(subscription.quiet_until)
    hour = local.time()
    if first < last and first <= hour < last:
        return datetime.combine(local.date(), last, BEIJING)
    if first > last and (hour >= first or hour < last):
        return datetime.combine(local.date() + timedelta(days=int(hour >= first)), last, BEIJING)
    return at


def schedule(db, at):
    today = at.astimezone(BEIJING).date()
    this_week = monday(today)
    subscriptions = db.scalars(select(HealthSubscription).where(
        or_(HealthSubscription.followups.is_(True), HealthSubscription.reviews.is_(True))).with_for_update()).all()
    for subscription in subscriptions:
        account_id, member_id = subscription.account_id, subscription.member_id
        if subscription.followups and can(db, account_id, member_id, 'read'):
            visits = db.scalars(select(health.Followup).where(
                health.Followup.member_id == member_id, health.Followup.state.in_(ACTIONABLE_FOLLOWUPS),
                health.Followup.due_date <= str(today + timedelta(days=subscription.lead_days))))
            for visit in visits:
                key = f'followup:{account_id}:{subscription.revision}:{visit.id}:{visit.revision}'
                if not db.scalar(select(HealthEvent.id).where(HealthEvent.key == key)):
                    emit(db, 'followup.due', member_id, visit.id, visit.revision, account_id, key, at)
        if subscription.reviews and can(db, account_id, member_id, 'supervise'):
            week = date.fromisoformat(subscription.next_week) if subscription.next_week else this_week - timedelta(days=7)
            for _ in range(8):
                if week >= this_week:
                    break
                key = f'week:{account_id}:{member_id}:{subscription.revision}:{week}'
                if not db.scalar(select(HealthEvent.id).where(HealthEvent.key == key)):
                    emit(db, 'week.closed', member_id, week, account_id=account_id, key=key, at=at)
                week += timedelta(days=7)
            subscription.next_week = str(week)


def card_for(db, subscription, kind, subject):
    return db.scalar(select(HealthCard).where(
        HealthCard.account_id == subscription.account_id, HealthCard.member_id == subscription.member_id,
        HealthCard.kind == kind, HealthCard.subject == subject).with_for_update())


def project(db, event, at):
    subscriptions = select(HealthSubscription).where(HealthSubscription.member_id == event.member_id)
    if event.account_id is not None:
        subscriptions = subscriptions.where(HealthSubscription.account_id == event.account_id)
    today = at.astimezone(BEIJING).date()
    for subscription in db.scalars(subscriptions):
        member_id, account_id = subscription.member_id, subscription.account_id
        if event.kind in ('followup.changed', 'followup.due') and subscription.followups and can(db, account_id, member_id, 'read'):
            visit = db.get(health.Followup, int(event.subject))
            if not visit or visit.member_id != member_id or visit.state not in ACTIONABLE_FOLLOWUPS or str(visit.revision) != event.version:
                continue
            if visit.due_date > str(today + timedelta(days=subscription.lead_days)):
                continue
            kind, version = 'followup', str(visit.revision)
        elif event.kind == 'report.corrected' and subscription.report_changes and can(db, account_id, member_id, 'read'):
            archive = db.get(health.ReportArchive, int(event.subject))
            if not archive or str(archive.revision) != event.version or not health.report_stream_snapshot(
                    db, member_id, [archive.report_id]):
                continue
            kind, version = 'report', event.version
        elif event.kind in ('week.closed', 'checkin.changed') and subscription.reviews and can(db, account_id, member_id, 'supervise'):
            week = date.fromisoformat(event.subject)
            if week >= monday(today) or (event.kind == 'checkin.changed' and week != monday(today) - timedelta(days=7)
                                         and not card_for(db, subscription, 'weekly', event.subject)):
                continue
            snapshot = health.plan_weekly_snapshot(db, member_id, week, today=today)
            if not snapshot['totals']['total']:
                continue
            kind, version = 'weekly', snapshot['source_hash']
        else:
            continue
        card = card_for(db, subscription, kind, event.subject)
        if card and card.version == version:
            continue
        if not card:
            card = HealthCard(account_id=account_id, member_id=member_id, kind=kind, subject=event.subject,
                              skill_version=active_version(db, REVIEW_SKILL) if kind == 'weekly' else None)
            db.add(card)
        card.version, card.event_id = version, event.id
        if kind != 'weekly' or card.id is None:
            card.visible_after = stamp(delivery_time(subscription, at))
            card.snoozed_until = None
            card.dismissed = False


def process_event(db, at):
    identifier = db.scalar(select(HealthEvent.id).where(HealthEvent.state == 'pending',
                          HealthEvent.available_at <= stamp(at)).order_by(HealthEvent.id).limit(1))
    if identifier is None:
        return False
    claimed = db.execute(update(HealthEvent).where(HealthEvent.id == identifier, HealthEvent.state == 'pending')
                         .values(state='done'))
    if not claimed.rowcount:
        db.rollback()
        return True
    try:
        project(db, db.get(HealthEvent, identifier), at)
        db.commit()
    except Exception as exc:
        db.rollback()
        event = db.get(HealthEvent, identifier, with_for_update=True)
        if event and event.state == 'pending':
            event.attempts += 1
            event.available_at = stamp(at + timedelta(seconds=15 * 2 ** min(event.attempts, 6)))
            if event.attempts >= 6:
                event.state = 'failed'
            db.commit()
        logging.getLogger(__name__).warning('Health outbox event failed (%s)', type(exc).__name__)
    return True


def tick(at=None):
    if not enabled('health-inbox'):
        return
    at = at or clock()
    with health.Session(health.engine) as db:
        schedule(db, at)
        db.commit()
        for _ in range(100):
            if not process_event(db, at):
                break


def worker(stop):
    while not stop.is_set():
        try:
            tick()
        except Exception as exc:
            logging.getLogger(__name__).warning('Health inbox scan failed (%s)', type(exc).__name__)
        stop.wait(20)


def preference_summary(proposal):
    return {key: getattr(proposal, key) for key in ('kind', 'reminder_time', 'state', 'revision', 'memory_id')}


def active_preferences(db, member_id):
    proposals = db.execute(select(PreferenceProposal, health.HealthMemory).join(
        HealthCard, HealthCard.id == PreferenceProposal.card_id).join(
        health.HealthMemory, health.HealthMemory.id == PreferenceProposal.memory_id).where(
        HealthCard.member_id == member_id, PreferenceProposal.state == 'accepted',
        health.HealthMemory.member_id == member_id, health.HealthMemory.state == 'active',
        or_(health.HealthMemory.valid_until.is_(None),
            health.HealthMemory.valid_until >= str(clock().astimezone(BEIJING).date())))
        .order_by(PreferenceProposal.resolved_at.desc(), PreferenceProposal.card_id.desc())).all()
    result = {}
    for proposal, memory in proposals:
        prefix = f'{proposal.kind}提醒时间 '
        if memory.category == 'preference' and memory.content.startswith(prefix):
            value = memory.content.removeprefix(prefix)
            if re.fullmatch(TIME_FORMAT, value):
                result.setdefault(proposal.kind, {'id': memory.id, 'revision': memory.revision, 'time': value})
    return result


def check_card(db, account, member_id, card_id):
    perms = allowed(db, account, member_id)
    card = db.get(HealthCard, card_id)
    if not card or card.account_id != account.id or card.member_id != member_id:
        raise HTTPException(404, '任务卡不存在。')
    scope = 'supervise' if card.kind == 'weekly' else 'read'
    if not perms[scope]:
        raise HTTPException(403, '当前账号无权查看此任务。')
    subscription = db.get(HealthSubscription, (account.id, member_id))
    if not subscription or not getattr(subscription, {'weekly': 'reviews', 'followup': 'followups',
                                                       'report': 'report_changes'}[card.kind]):
        raise HTTPException(404, '该类任务提醒已关闭。')
    return card, perms


def card_summary(db, card, perms, subscription, today):
    data = {'id': card.id, 'kind': card.kind, 'version': card.version, 'event_id': card.event_id}
    if card.kind == 'weekly' and subscription.reviews and perms['supervise']:
        week = date.fromisoformat(card.subject)
        snapshot = health.plan_weekly_snapshot(db, card.member_id, week, today=today)
        if not snapshot['totals']['total']:
            return None
        data.update(week=card.subject, end=snapshot['end'], totals=snapshot['totals'],
                    version=snapshot['source_hash'], skill_version=card.skill_version)
        if perms['read'] and perms['write']:
            proposal = db.get(PreferenceProposal, card.id)
            if proposal:
                data['preference'] = preference_summary(proposal)
        return data
    if card.kind == 'followup' and subscription.followups and perms['read']:
        row = db.get(health.Followup, int(card.subject))
        if row and row.member_id == card.member_id and row.state in ACTIONABLE_FOLLOWUPS and str(row.revision) == card.version:
            if row.due_date <= str(today + timedelta(days=subscription.lead_days)):
                details = health.followup_detail(db, row)
                return {**data, 'followup_id': row.id, 'title': row.title, 'date': row.due_date,
                        'source_note': details['source_note'], 'conditions': details.get('conditions')}
    if card.kind == 'report' and subscription.report_changes and perms['read']:
        versions = health.report_stream_snapshot(db, card.member_id, [int(card.subject)])
        if versions and str(next(iter(versions.values()))[0]) == card.version:
            return {**data, 'report_id': int(card.subject)}
    return None


def get_inbox(member_id, db, account):
    perms = allowed(db, account, member_id)
    sub = db.get(HealthSubscription, (account.id, member_id))
    if not sub:
        return {'subscription': SubscriptionInput().model_dump(), 'permissions': perms, 'cards': [],
                'enabled': enabled('health-inbox')}
    at = clock()
    rows = db.scalars(select(HealthCard).where(
        HealthCard.account_id == account.id, HealthCard.member_id == member_id,
        HealthCard.dismissed.is_(False), HealthCard.visible_after <= stamp(at),
        or_(HealthCard.snoozed_until.is_(None), HealthCard.snoozed_until <= stamp(at)))
        .order_by(HealthCard.event_id.desc())).all()
    cards = []
    for row in rows:
        card = card_summary(db, row, perms, sub, at.astimezone(BEIJING).date())
        if card:
            cards.append(card)
        if len(cards) == 24:
            break
    return {'subscription': {key: getattr(sub, key) for key in SubscriptionInput.model_fields},
            'permissions': perms, 'cards': cards, 'enabled': enabled('health-inbox')}


def save_subscription(member_id, body, db, account):
    perms = allowed(db, account, member_id)
    if not enabled('health-inbox'):
        raise HTTPException(409, '新提醒投递已暂停。')
    if (body.followups or body.report_changes) and not perms['read'] or body.reviews and not perms['supervise']:
        raise HTTPException(403, '当前账号无权订阅此类提醒。')
    sub = db.get(HealthSubscription, (account.id, member_id), with_for_update=True)
    if not sub:
        sub = HealthSubscription(account_id=account.id, member_id=member_id)
        db.add(sub)
    elif any(getattr(sub, key) != value for key, value in body.model_dump().items()):
        sub.revision += 1
    if body.reviews and not sub.reviews:
        sub.next_week = str(monday(clock().astimezone(BEIJING).date()) - timedelta(days=7))
    for key, value in body.model_dump().items():
        setattr(sub, key, value)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, '订阅已更新，请刷新重试。') from None
    return get_inbox(member_id, db, account)


def update_card(member_id, card_id, body, db, account):
    card, perms = check_card(db, account, member_id, card_id)
    sub = db.get(HealthSubscription, (account.id, member_id))
    at = clock()
    summary = card_summary(db, card, perms, sub, at.astimezone(BEIJING).date())
    if not summary or body.version != summary['version']:
        raise HTTPException(409, '任务来源已更新，请重新读取。')
    values = {'dismissed': True} if body.action == 'dismiss' else {
        'snoozed_until': stamp(delivery_time(sub, at + timedelta(days=1)))}
    changed = db.execute(update(HealthCard).where(HealthCard.id == card.id, HealthCard.version == card.version).values(**values))
    if not changed.rowcount:
        raise HTTPException(409, '任务来源已更新，请重新读取。')
    db.commit()
    return get_inbox(member_id, db, account)


def propose_preference(member_id, card_id, body, db, account):
    card, _ = check_card(db, account, member_id, card_id)
    health.access(db, account, member_id, 'read')
    health.access(db, account, member_id, 'write')
    if card.kind != 'weekly' or card.dismissed:
        raise HTTPException(409, '请从有效的周回顾创建偏好。')
    week = date.fromisoformat(card.subject)
    if health.plan_weekly_snapshot(db, member_id, week)['source_hash'] != body.card_version:
        raise HTTPException(409, '这周的记录已更新，请刷新周回顾。')
    row = db.get(PreferenceProposal, card_id)
    if row:
        result = db.execute(update(PreferenceProposal).where(PreferenceProposal.card_id == card_id,
            PreferenceProposal.state == 'pending', PreferenceProposal.revision == body.revision).values(
            kind=body.kind, reminder_time=body.reminder_time, revision=body.revision + 1))
        if not result.rowcount:
            raise HTTPException(409, '偏好候选已变更或处理，请刷新。')
    elif body.revision == 0:
        row = PreferenceProposal(card_id=card_id, kind=body.kind, reminder_time=body.reminder_time)
        db.add(row)
    else:
        raise HTTPException(409, '偏好候选已变更，请刷新。')
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, '偏好候选已保存，请刷新。') from None
    return preference_summary(row)


def decide_preference(member_id, card_id, body, db, account):
    card, _ = check_card(db, account, member_id, card_id)
    health.access(db, account, member_id, 'read')
    health.access(db, account, member_id, 'write')
    proposal = db.get(PreferenceProposal, card_id)
    if card.kind != 'weekly' or not proposal:
        raise HTTPException(404, '偏好候选不存在。')
    state = 'accepted' if body.action == 'accept' else 'rejected'
    if proposal.state == state:
        return preference_summary(proposal)
    changed = db.execute(update(PreferenceProposal).where(PreferenceProposal.card_id == card_id,
        PreferenceProposal.state == 'pending', PreferenceProposal.revision == body.revision).values(
        state=state, revision=body.revision + 1, resolved_at=stamp(clock())))
    if not changed.rowcount:
        raise HTTPException(409, '偏好候选已变更或处理，请刷新。')
    try:
        if state == 'accepted':
            content = f'{proposal.kind}提醒时间 {proposal.reminder_time}'
            values = health.memory_values(health.MemoryInput(content=content, category='preference', confirmed=True))
            memory, _ = health.stage_memory(db, member_id, account.id, values)
            if memory.state != 'active' or (memory.valid_until and memory.valid_until < str(clock().astimezone(BEIJING).date())):
                raise HTTPException(409, '相同的记忆已停用或过期，请在健康记忆中核对。')
            proposal.memory_id = memory.id
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, '偏好或记忆已更新，请刷新。') from None
    return preference_summary(proposal)


def install(app):
    global health
    from backend import main as health

    router = APIRouter(prefix='/api/v1/members/{member_id}/health-inbox')

    @router.get('')
    def list_cards(member_id: int, db=Depends(health.database), account=Depends(health.current_account)):
        return get_inbox(member_id, db, account)

    @router.put('/subscription')
    def subscribe(member_id: int, body: SubscriptionInput, db=Depends(health.database), account=Depends(health.current_account)):
        return save_subscription(member_id, body, db, account)

    @router.post('/cards/{card_id}')
    def card_action(member_id: int, card_id: int, body: CardAction, db=Depends(health.database),
                    account=Depends(health.current_account)):
        return update_card(member_id, card_id, body, db, account)

    @router.put('/cards/{card_id}/preference')
    def propose(member_id: int, card_id: int, body: PreferenceInput, db=Depends(health.database),
                account=Depends(health.current_account)):
        return propose_preference(member_id, card_id, body, db, account)

    @router.post('/cards/{card_id}/preference')
    def decide(member_id: int, card_id: int, body: PreferenceDecision, db=Depends(health.database),
               account=Depends(health.current_account)):
        return decide_preference(member_id, card_id, body, db, account)

    app.include_router(router)
