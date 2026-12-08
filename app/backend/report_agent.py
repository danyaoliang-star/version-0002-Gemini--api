"""Tool-driven comparison of two explicitly authorized reports."""
import json
import logging
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Annotated, Literal, TypedDict
from uuid import UUID, uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from langsmith import tracing_context
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Column, ForeignKey, Integer, String, Text, UniqueConstraint, delete, select, update
from sqlalchemy.exc import IntegrityError

from backend.knowledge import Base, normalize
from backend.agent_context import context_window, tool_result, wire_size
from backend.agent_features import enabled
from backend.agent_metrics import bounded_count, observe
from backend.agent_skill_registry import get_skill, seed_bundled_skills
from backend.indicator_catalog import CATALOG
from backend.knowledge_relevance import indicator_terms
from backend.medical_context import (
    assemble_report_context, combine_report_contexts, comparison_calculations, report_comparison_summary,
)


COMPARE_SKILL = 'compare-reports'
FOLLOWUP_SKILL = 'prepare-followup'
GRAPH_VERSION = 'report-comparison-v1'
MAX_ROUNDS = 5
MAX_CALLS = 8
LEASE_SECONDS = 150


class ReportAgentTask(Base):
    __tablename__ = 'report_agent_task'
    __table_args__ = (UniqueConstraint('account_id', 'request_id'),)
    message_id = Column(Integer, ForeignKey('assistant_message.id'), primary_key=True)
    question_id = Column(Integer, ForeignKey('assistant_message.id'), nullable=False)
    account_id = Column(Integer, ForeignKey('account.id'), nullable=False)
    member_id = Column(Integer, ForeignKey('member.id'), nullable=False)
    request_id = Column(String(36), nullable=False)
    graph_id = Column(String(36), nullable=False, unique=True)
    graph_version = Column(String(32), nullable=False)
    skill_version = Column(String(20), nullable=False)
    destination = Column(String(500), nullable=False)
    selected_reports = Column(String(80), nullable=False)
    state = Column(String(24), nullable=False)
    lease = Column(String(36), nullable=True)
    lease_until = Column(String(40), nullable=True)
    trace = Column(Text, nullable=False, default='[]')


class ReportAgentTaskSkill(Base):
    __tablename__ = 'report_agent_task_skill'
    message_id = Column(Integer, ForeignKey('report_agent_task.message_id'), primary_key=True)
    name = Column(String(40), nullable=False)
    followup_id = Column(Integer, ForeignKey('followup.id'), nullable=True)
    followup_version = Column(Integer, nullable=True)


def task_summary(db, message_id):
    task = db.get(ReportAgentTask, message_id)
    if task:
        state = 'interrupted' if task.state == 'running' and task.lease_until <= health.message_time() else task.state
        if task.graph_version == health.report_investigation.GRAPH_VERSION:
            scope = db.get(health.report_investigation.InvestigationScope, message_id)
            return {'kind': 'investigation', 'state': state, 'destination': task.destination,
                    'report_ids': json.loads(task.selected_reports), 'trace': json.loads(task.trace),
                    'question': scope.clarification if scope and not scope.clarification_done else None}
        scope = db.get(ReportAgentTaskSkill, message_id)
        summary = {'state': state, 'destination': task.destination, 'report_ids': json.loads(task.selected_reports),
                   'skill_name': scope.name if scope else COMPARE_SKILL,
                   'skill_version': task.skill_version, 'trace': json.loads(task.trace)}
        if scope and scope.followup_id:
            followup = db.get(health.Followup, scope.followup_id)
            summary.update(followup_id=scope.followup_id,
                           followup_stale=state == 'done' and (not followup or followup.revision != scope.followup_version))
        return summary
    return None


class Selection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    destination: str = Field(min_length=1, max_length=500)
    report_ids: list[Annotated[int, Field(gt=0)]] = Field(default_factory=list, max_length=2)


class StartComparison(Selection):
    request_id: UUID
    question: str = Field(min_length=1, max_length=1000)
    conversation_id: int
    skill: Literal['compare-reports', 'prepare-followup'] = COMPARE_SKILL
    followup_id: int | None = Field(default=None, gt=0)


class ToolArguments(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Indicators(ToolArguments):
    codes: list[Annotated[str, Field(max_length=40)]] = Field(
        default_factory=list, max_length=8,
        description='指标编码，如 ldl。比较时优先使用报告工具返回的编码，也接受已知名称和缩写。')


class Compare(Indicators):
    report_refs: list[Annotated[str, Field(max_length=30)]] = Field(min_length=2, max_length=2)


class Search(Indicators):
    topic: str = Field(min_length=1, max_length=140)


class KnowledgeReference(ToolArguments):
    source_id: str = Field(pattern=r'^KB-[0-9]+$', max_length=24)


class LoadSkill(ToolArguments):
    name: str = Field(max_length=40)


TOOLS = {
    'load_skill': (LoadSkill, '读取已发布技能的正文。'),
    'read_selected_reports': (Indicators, '查看已获得本次授权的报告引用、版本、就绪状态及可用指标。'),
    'compare_measurements': (Compare, '比较已经由 read_selected_reports 返回的两个报告引用。'),
    'search_guidelines': (Search, '查找与当前问题相关的已审核公开医学依据。'),
    'read_knowledge_source': (KnowledgeReference, '读取本轮检索命中的文献原文或表格分片，包括单位、脚注、适用条件。'),
    'read_followup': (ToolArguments, '查看用户明确选定的待办复查安排及日期。'),
}


def tool_schemas(allowed=None, *, catalog=TOOLS):
    return [{'type': 'function', 'function': {'name': name, 'description': description,
                                             'parameters': schema.model_json_schema()}}
            for name, (schema, description) in catalog.items() if allowed is None or name in allowed]


def request_tool_calls(destination, messages, timeout, *, allowed=None, catalog=TOOLS):
    key, model, current = health.model_configuration()
    health.require_report_model_destination(destination, current)
    if not key or not model:
        raise HTTPException(409, '当前未配置 AI 解读服务。')
    payload = {'messages': messages, 'model': model, 'tools': tool_schemas(allowed, catalog=catalog),
               'tool_choice': 'auto', 'max_tokens': 800}
    if health.urlsplit(current).hostname == 'api.deepseek.com':
        payload['thinking'] = {'type': 'disabled'}
    with httpx.Client(timeout=httpx.Timeout(timeout, connect=min(5, timeout))) as client:
        response = client.post(current + '/chat/completions', json=payload, headers={'Authorization': 'Bearer ' + key})
        response.raise_for_status()
        payload = response.json()
        return {**payload['choices'][0]['message'], '_usage': payload.get('usage')}


def run_tools(run, base, catalog, require_current, request, *, rounds=MAX_ROUNDS,
              call_limit=MAX_CALLS, seconds=42, stop=None, interrupt_tool=None,
              round_limit=None, turn_scope=None, tool_identity=None):
    """Run bounded read-only tool turns. No model text from this loop is published."""
    turns = []
    deadline = monotonic() + seconds
    seen = set()
    call_ids = set()
    count = 0
    try:
        for turn_index in range(rounds):
            remaining = deadline - monotonic()
            if remaining <= 0:
                run.fallback, run.fallback_reason = True, 'budget'
                break
            require_current()
            allowed_this_turn, notice = turn_scope(turn_index, count) if turn_scope else (set(run.allowed), '')
            if not allowed_this_turn:
                break
            turn_base = [*base, {'role': 'system', 'content': notice}] if notice else base
            messages, omitted = context_window(turn_base, turns)
            run.context['peak_bytes'] = max(run.context['peak_bytes'], wire_size(messages))
            run.context['omitted_turns'] = max(run.context['omitted_turns'], omitted)
            run.model_calls += 1
            response = request(run.destination, messages, min(remaining, 12), allowed=allowed_this_turn)
            usage = response.get('_usage')
            if isinstance(usage, dict) and any(type(usage.get(key)) is int for key in ('prompt_tokens', 'completion_tokens')):
                run.usage_samples += 1
                run.input_tokens += bounded_count(usage.get('prompt_tokens'))
                run.output_tokens += bounded_count(usage.get('completion_tokens'))
            calls = response.get('tool_calls') or []
            if not calls:
                break
            requested_ids = {call['id'] for call in calls}
            if len(requested_ids) != len(calls) or call_ids & requested_ids:
                run.fallback, run.fallback_reason = True, 'model_protocol'
                break
            if round_limit is None and len(calls) + count > call_limit:
                run.fallback, run.fallback_reason = True, 'budget'
                break
            call_ids.update(requested_ids)
            turn = [{'role': 'assistant', 'content': None, 'tool_calls': calls}]
            room = min(round_limit or len(calls), call_limit - count)
            clarify_reserved = int(round_limit is not None and interrupt_tool in run.allowed)
            result_limit = 9000 // max(1, room)
            # Resolve authorized record lookups before publishing any clarification.
            # For the bounded investigation the model's order is its priority order.
            has_reads = any(call['function']['name'] in allowed_this_turn - {interrupt_tool} for call in calls)
            for call in calls:
                function = call['function']
                name = function['name']
                outcome = {'error': 'unregistered_tool'}
                allowed = name in allowed_this_turn and name in run.allowed
                arguments = None
                if round_limit is None:
                    count += 1
                if allowed and name == interrupt_tool and (has_reads or len(calls) > 1 and round_limit is None):
                    outcome = {'error': 'check_tool_results_before_asking'}
                elif allowed:
                    try:
                        arguments = catalog[name][0].model_validate_json(function['arguments'])
                        identity = tool_identity(name, arguments) if tool_identity else (name, arguments.model_dump_json())
                        if identity in seen:
                            outcome = {'error': 'repeated_call'}
                        elif round_limit is not None and (not room or
                                name != interrupt_tool and call_limit - count <= clarify_reserved):
                            run.context['deferred_calls'] = run.context.get('deferred_calls', 0) + 1
                            outcome = {'status': 'deferred_by_budget'}
                        else:
                            if round_limit is not None:
                                room -= 1
                                count += 1
                            outcome = run.execute(name, arguments)
                            seen.add(identity)
                    except ValidationError:
                        outcome = {'error': 'invalid_arguments'}
                outcome = tool_result(outcome, result_limit)
                status = outcome.get('status') or outcome.get('error')
                if round_limit is None or status != 'deferred_by_budget':
                    entry = {'tool': name if allowed else 'unknown', 'ok': 'error' not in outcome}
                    if round_limit is not None:
                        entry.update(status=status or 'ok', gap=getattr(arguments, 'gap', None))
                    if 'error' not in outcome and isinstance(outcome.get('count'), int):
                        entry['count'] = outcome['count']
                    run.trace.append(entry)
                turn.append({'role': 'tool', 'tool_call_id': call['id'],
                             'content': json.dumps(outcome, ensure_ascii=False)})
                if stop and stop():
                    # A clarification is a terminal action; remaining candidates
                    # cannot change the evidence after it has been published.
                    return
            turns.append(turn)
            if stop and stop():
                return
        else:
            run.fallback, run.fallback_reason = True, 'budget'
    except httpx.HTTPStatusError as exc:
        run.fallback = True
        run.fallback_reason = ('provider_account_unavailable' if exc.response.status_code in (401, 402, 403)
                               else 'provider_unavailable')
    except httpx.HTTPError:
        run.fallback, run.fallback_reason = True, 'provider_unavailable'
    except (ValueError, KeyError, TypeError):
        run.fallback, run.fallback_reason = True, 'model_protocol'


def check_selection(db, account, member_id, selection):
    if not account:
        raise HTTPException(403, '资料访问权限已变化。')
    member = health.access(db, account, member_id)
    key, model, base = health.model_configuration()
    health.require_report_model_destination(selection.destination, base)
    if not key or not model:
        raise HTTPException(409, '当前未配置 AI 解读服务。')
    identifiers = selection.report_ids
    if len(set(identifiers)) != len(identifiers):
        raise HTTPException(422, '请选择不同的报告。')
    for identifier in identifiers:
        health.member_report(db, account, member_id, identifier)
    if len(health.report_stream_snapshot(db, member_id, identifiers)) != len(identifiers):
        raise HTTPException(409, '所选报告尚未完成识别，请核对报告状态。')
    return member


def code_filter(findings, codes):
    if not codes:
        return findings
    return [({key: [row for row in value if row['code'] in codes]
              if key in ('confirmed', 'ocr_candidates', 'ocr_conflicts', 'usable_ocr_candidates', 'quality_issues')
              else value for key, value in current.items()}, source) for current, source in findings]


def tool_indicator_codes(values):
    codes = set()
    for value in values:
        term = normalize(value.strip())
        if term in CATALOG:
            codes.add(term)
            continue
        matches = {code for code in CATALOG if any(term == normalize(label) for label in indicator_terms(code))}
        if not matches:
            return None
        codes.update(matches)
    return codes


def authorized_followup(db, member_id, identifier):
    row = db.get(health.Followup, identifier) if identifier else None
    if identifier and (not row or row.member_id != member_id or row.state != 'pending'):
        raise HTTPException(409, '所选复查已变更，请核对当前成员的待办安排。')
    return row


class ComparisonRun:
    def __init__(self, task, question, identifiers):
        self.message_id = task.message_id
        self.account_id, self.member_id = task.account_id, task.member_id
        self.destination = task.destination
        self.identifiers = identifiers
        self.trace = []
        self.model_calls = self.input_tokens = self.output_tokens = self.usage_samples = 0
        self.fallback_reason = None
        self.refs = set()
        self.sources = []
        self.comparison = None
        self.fallback = False
        self.versions = {}
        self.context = {'peak_bytes': 0, 'omitted_turns': 0}
        self.ranking = 'rule'
        with health.Session(health.engine) as db:
            health.authorized_task_message(db, task)
            account = db.get(health.Account, self.account_id)
            member = check_selection(db, account, self.member_id,
                                     Selection(destination=self.destination, report_ids=identifiers))
            self.question = health.redact_text(question, (member.name, member.birthday, account.name, account.username))
            self.request_codes = health.assistant_codes(db, self.question)
            self.versions = health.report_stream_snapshot(db, self.member_id, identifiers)
            self.profile_digest = health.subject_profile_digest(member)
            reports = [(db.get(health.Report, identifier), db.get(health.ReportArchive, identifier))
                       for identifier in identifiers]
            self.subject_verified = health.reports_have_confirmed_subject(db, member, reports)
            self.local_only = bool(reports) and not self.subject_verified
            self.local_report_summary = health.local_report_findings(db, reports) if self.local_only else ''
            scope = db.get(ReportAgentTaskSkill, task.message_id)
            self.skill = get_skill(db, scope.name if scope else COMPARE_SKILL, task.skill_version)
            self.followup_id = scope.followup_id if scope else None
            followup = authorized_followup(db, self.member_id, self.followup_id)
            self.followup_version = followup.revision if followup else None
            self.followup_date = followup.due_date if followup else None
        self.allowed = set(TOOLS) - {'read_knowledge_source'}
        if self.skill.name == COMPARE_SKILL or self.followup_id is None:
            self.allowed.remove('read_followup')
        if not self.identifiers:
            self.allowed.remove('read_selected_reports')
        if len(self.identifiers) < 2:
            self.allowed.remove('compare_measurements')

    def require_current(self, db):
        health.authorized_task_message(db, db.get(ReportAgentTask, self.message_id))
        account = db.get(health.Account, self.account_id)
        if not account:
            raise HTTPException(403, '资料访问权限已变化。')
        member = health.access(db, account, self.member_id)
        if (health.subject_profile_digest(member) != self.profile_digest or
                health.report_stream_snapshot(db, self.member_id, self.identifiers) != self.versions):
            raise HTTPException(409, '报告依据已更新，请重新选择。')
        followup = authorized_followup(db, self.member_id, self.followup_id)
        if followup and followup.revision != self.followup_version:
            raise HTTPException(409, '复查安排已更新，请重新开始。')
        return member

    def evidence(self, db):
        member = self.require_current(db)
        reports = [(db.get(health.Report, identifier), db.get(health.ReportArchive, identifier))
                   for identifier in self.identifiers]
        questioned = health.questioned_report_times(db, self.account_id, self.member_id, self.identifiers)
        records = [row for row in health.member_analysis_records(db, self.member_id)
                   if row.get('report_id') in self.identifiers]
        findings = health.selected_report_evidence(db, reports, confirmed_only=questioned, records=records)
        return member, reports, findings

    def execute(self, name, arguments):
        if name == 'load_skill':
            if arguments.name != self.skill.name:
                return {'error': 'skill_unavailable'}
            return {'name': self.skill.name, 'version': self.skill.version, 'body': self.skill.body}
        with health.Session(health.engine) as db:
            if name == 'read_knowledge_source':
                self.require_current(db)
                source = next((item for item in self.sources if item['id'] == arguments.source_id), None)
                if not source or source['chunk_id'] not in health.active_knowledge_ids(db, [source]):
                    return {'error': 'source_unavailable'}
                return {key: source.get(key) for key in ('id', 'excerpt', 'applicability', 'section', 'version')}
            if name == 'read_followup':
                self.require_current(db)
                return {'ref': f'FOLLOWUP-{self.followup_id}', 'date': self.followup_date} if self.followup_id else {'missing': True}
            codes = tool_indicator_codes(arguments.codes)
            if codes is None:
                return {'error': 'unknown_indicator_code'}
            member, reports, findings = self.evidence(db)
            findings = code_filter(findings, codes or self.request_codes)
            if name == 'read_selected_reports':
                entries = []
                for current, _ in findings:
                    identifier = current['report_id']
                    ref = health.evidence_report_id(identifier)
                    self.refs.add(ref)
                    readings = [{field: row[field] for field in ('code', 'value', 'unit', 'status')}
                                for row in [*current['confirmed'], *current['usable_ocr_candidates']]][:16]
                    entries.append({'ref': ref, 'date': current['date'], 'version': self.versions[identifier][0],
                                    'readings': readings, 'needs_review': sorted({r['code'] for r in current['quality_issues']})})
                return {'reports': entries, 'missing': 2 - len(entries)}
            if name == 'compare_measurements':
                if len(set(arguments.report_refs)) != 2 or set(arguments.report_refs) != self.refs:
                    return {'error': 'read_two_selected_reports_first'}
                self.comparison = findings
                context = combine_report_contexts(
                    [assemble_report_context(current, [], [], [], [], []) for current, _ in findings])
                return {'comparisons': [{key: item.get(key) for key in ('code', 'unit', 'delta', 'condition_limitation',
                                                                   'method_limitation')}
                                        for item in comparison_calculations(context)][:16]}
            profile = health.report_patient_profile(member, reports, self.question)
            # Only the approved source excerpts can leave the knowledge store through this tool.
            self.sources, audit = health.retrieve_clinical_knowledge(
                db, self.question + '\n' + arguments.topic, [current for current, _ in findings], profile, None)
            self.ranking = audit.get('ranking_used', 'rule')
            if self.sources:
                self.allowed.add('read_knowledge_source')
            return {'sources': [{'id': item['id'], 'section': item.get('section'), 'title': item.get('title'),
                                 'preview': (item.get('excerpt') or item.get('summary') or '')[:110]}
                                for item in self.sources]}


    def investigate(self):
        if self.local_only:
            self.fallback, self.fallback_reason = True, 'subject_unverified'
            return 'waiting_reports' if self.skill.name == COMPARE_SKILL and len(self.identifiers) < 2 else 'done'
        purpose = ('选择工具比较授权的两份报告。' if self.skill.name == COMPARE_SKILL else
                   '核对已登记复查和所选报告，允许用现有资料完成准备清单并标明缺项。')
        selection = f'本次已选 {len(self.identifiers)} 份报告。'
        if self.skill.name == FOLLOWUP_SKILL:
            selection += '已选复查安排。' if self.followup_id is not None else '尚未选复查安排。'
        base = [
            {'role': 'system', 'content': f'{purpose}先确认证据和缺项。{selection}按需加载此技能：'
             + json.dumps(self.skill.descriptor(), ensure_ascii=False) +
             '。完成工具调用后用简短文字结束，界面根据已核验结果生成。'},
            {'role': 'user', 'content': self.question},
        ]
        def require_current():
            with health.Session(health.engine) as db:
                self.require_current(db)
                if len(health.active_knowledge_ids(db, self.sources)) != len(self.sources):
                    raise HTTPException(409, '参考资料已更新，请重新开始。')

        run_tools(self, base, TOOLS, require_current, request_tool_calls)
        if self.skill.name == FOLLOWUP_SKILL:
            self.fallback = self.fallback or not any(step['ok'] for step in self.trace)
            if self.fallback and not self.fallback_reason:
                self.fallback_reason = 'no_comparison'
            return 'done'
        if len(self.identifiers) < 2:
            return 'waiting_reports'
        if self.comparison is None or self.fallback:
            self.fallback = True
            self.fallback_reason = self.fallback_reason or 'no_comparison'
            with health.Session(health.engine) as db:
                _, _, findings = self.evidence(db)
                self.comparison = code_filter(findings, self.request_codes)
        return 'done'

    def result_text(self):
        if self.skill.name == FOLLOWUP_SKILL:
            lines = ['### 复查准备清单']
            lines.append(f'- 已登记复查日期为 {self.followup_date}。可打开复查记录核对地点和安排。' if self.followup_date
                         else '- 尚未选择已登记的复查安排。请核对日期、地点以及通知中要求携带的资料。')
            if self.local_only:
                lines.append(health.SUBJECT_NOTICE)
                lines.append(' '.join(f'[{health.evidence_report_id(identifier)}]' for identifier in self.identifiers))
            elif self.identifiers:
                refs = ' '.join(f'[{health.evidence_report_id(identifier)}]' for identifier in self.identifiers)
                lines.append(f'- 准备本次选择的报告原件，核对报告日期和待校对的指标。{refs}')
            else:
                lines.append('- 本次未选报告。需要结合化验结果时，可从档案选择报告原件。')
            if self.comparison:
                lines.append(report_comparison_summary(self.comparison))
            if self.sources:
                lines.append('- 可查阅已审核的相关资料。' + ' '.join(f'[{item["id"]}]' for item in self.sources))
            if self.fallback:
                lines.append('这份清单由已有档案整理。')
            return '\n\n'.join(lines)
        if self.local_only:
            return self.local_report_summary
        details = report_comparison_summary(self.comparison)
        if any(current['usable_ocr_candidates'] for current, _ in self.comparison):
            details += '\n\n部分数据来自 OCR 候选，可对照原件核对。'
        flagged = [health.evidence_report_id(current['report_id'])
                   for current, _ in self.comparison if current['quality_issues']]
        if flagged:
            details += '\n\n部分指标存在识别或记录疑点，请核对原件。' + ' '.join(f'[{ref}]' for ref in flagged)
        refs = ' '.join(f'[{health.evidence_report_id(identifier)}]' for identifier in self.identifiers)
        guidance = ' '.join(f'[{item["id"]}]' for item in self.sources)
        return (('已按本地档案比较。\n\n' if self.fallback else '') + details + '\n\n' + refs
                + ('\n\n可展开查看已审核的相关医学资料。' + guidance if guidance else ''))


class GraphState(TypedDict, total=False):
    report_ids: list[int]
    state: str


def run_graph(task, run, identifiers):
    if task.graph_version != GRAPH_VERSION:
        raise HTTPException(409, '执行流程已更新，请重新开始。')

    def investigate(state):
        if state['report_ids'] != identifiers:
            raise ValueError('Checkpoint selection differs from the authorized selection')
        return {'state': run.investigate()}

    def wait_for_reports(_state):
        return {'report_ids': interrupt({'reason': 'select_second_report'})}

    with tracing_context(enabled=False), SqliteSaver.from_conn_string(str(health.CHECKPOINT_DATA / 'report-agent-checkpoints.sqlite3')) as saver:
        builder = StateGraph(GraphState)
        builder.add_node('investigate', investigate)
        builder.add_node('select_reports', wait_for_reports)
        builder.add_edge(START, 'investigate')
        builder.add_conditional_edges('investigate', lambda state: state['state'],
                                      {'waiting_reports': 'select_reports', 'done': END})
        builder.add_edge('select_reports', 'investigate')
        graph = builder.compile(checkpointer=saver)
        config = {'configurable': {'thread_id': task.graph_id}}
        pending = graph.get_state(config)
        invocation = Command(resume=identifiers) if pending.next == ('select_reports',) and pending.interrupts else {
            'report_ids': identifiers}
        state = graph.invoke(invocation, config)
    return state['state']


def claim_values(identifiers):
    return {'state': 'running', 'lease': str(uuid4()),
            'lease_until': (datetime.now(UTC) + timedelta(seconds=LEASE_SECONDS)).isoformat(timespec='microseconds'),
            'selected_reports': json.dumps(identifiers)}


def execute_comparison(db, message_id, lease, identifiers):
    started = monotonic()
    task = db.get(ReportAgentTask, message_id)
    scope = db.get(ReportAgentTaskSkill, message_id)
    kind = scope.name if scope else COMPARE_SKILL
    question = db.get(health.AssistantMessage, task.question_id).content
    db.expunge(task)
    db.rollback()
    run, reason = None, None
    try:
        run = ComparisonRun(task, question, identifiers)
        state = run_graph(task, run, identifiers)
    except HTTPException as exc:
        state = 'failed'
        reason = ('model_destination_changed' if isinstance(exc.detail, dict)
                  and exc.detail.get('code') == health.MODEL_DESTINATION_CHANGED else 'selection_changed')
    except Exception as exc:
        logging.getLogger(__name__).warning('Report comparison failed (%s)', type(exc).__name__)
        state, reason = 'failed', 'execution_unavailable'
    update_attempt = db.execute(update(ReportAgentTask).where(
        ReportAgentTask.message_id == message_id, ReportAgentTask.lease == lease).values(
        state=state, lease=None, lease_until=None))
    if not update_attempt.rowcount:
        db.rollback()
        return health.message_json(db, health.authorized_task_message(db, db.get(ReportAgentTask, message_id)))
    task = db.get(ReportAgentTask, message_id)
    message = db.get(health.AssistantMessage, message_id)
    if state == 'done':
        try:
            run.require_current(db)
            if len(health.active_knowledge_ids(db, run.sources)) != len(run.sources):
                raise HTTPException(409, '参考资料已更新。')
        except HTTPException:
            state, reason = 'failed', 'selection_changed'
        else:
            message.content = run.result_text()
            message.mode = 'agent_comparison'
            scope = db.get(ReportAgentTaskSkill, message_id)
            if scope:
                scope.followup_version = run.followup_version
            db.merge(health.MessageKnowledge(message_id=message_id, sources=json.dumps(
                {'knowledge': run.sources, 'reports': identifiers, 'report_versions': run.versions,
                  'analysis_kind': 'followup_preparation' if run.skill.name == FOLLOWUP_SKILL else 'report_comparison'}, ensure_ascii=False)))
            db.execute(delete(health.MessageReport).where(health.MessageReport.message_id == message_id))
            db.add_all([health.MessageReport(message_id=message_id, report_id=identifier, position=position)
                        for position, identifier in enumerate(identifiers)])
    task.state = state
    if state == 'waiting_reports':
        message.content = '请选择两份已完成识别的报告，小康会继续这次比较。'
    elif state == 'failed':
        message.content = {
            'model_destination_changed': '解读服务已变更，请重新确认发送范围后开始比较。',
            'execution_unavailable': '比较任务未完成，可以重试。',
        }.get(reason, '报告或资料权限已变化，请重新选择报告。')
    steps = run.trace if run else []
    trace = json.loads(task.trace)
    trace.append({'at': health.message_time(), 'state': state, 'steps': steps,
                  'fallback': bool(run and run.fallback), 'reason': reason,
                  **({'context': run.context, 'ranking': run.ranking} if run else {})})
    task.trace = json.dumps(trace[-12:])
    observe(db, lease, kind, state, health.message_time(), round((monotonic() - started) * 1000),
            run, reason or (run.fallback_reason if run else None))
    db.get(health.MessageMetadata, message_id).created_at = health.message_time()
    health.touch_conversation(db, message_id)
    db.commit()
    return health.message_json(db, health.authorized_task_message(db, task))


def start_comparison(member_id, body, db, account):
    health.access(db, account, member_id)
    conversation = health.get_conversation(db, account.id, member_id, body.conversation_id)
    existing = db.scalar(select(ReportAgentTask).where(
        ReportAgentTask.account_id == account.id, ReportAgentTask.request_id == str(body.request_id)))
    if existing:
        linked = db.get(health.ConversationMessage, existing.message_id)
        if existing.graph_version != GRAPH_VERSION or existing.member_id != member_id or not linked or linked.conversation_id != conversation.id:
            raise HTTPException(409, '该请求标识已使用。')
        return health.message_json(db, health.authorized_task_message(db, existing))
    if not enabled(body.skill):
        raise HTTPException(409, {'code': 'agent_feature_paused', 'message': '此类新任务已暂停。可查看历史任务或使用档案整理。'})
    check_selection(db, account, member_id, body)
    if body.followup_id and body.skill != FOLLOWUP_SKILL:
        raise HTTPException(422, '请选择复查准备技能后关联复查。')
    followup = authorized_followup(db, member_id, body.followup_id)
    skill = get_skill(db, body.skill)
    question = body.question.strip()
    if not question:
        raise HTTPException(422, '请填写要比较的问题。')
    user = health.AssistantMessage(account_id=account.id, member_id=member_id, role='user', content=question)
    reply = health.AssistantMessage(account_id=account.id, member_id=member_id, role='assistant',
                                    content='正在整理资料…' if body.skill == FOLLOWUP_SKILL else '正在比较报告…',
                                    mode='agent_comparison')
    db.add_all([user, reply])
    db.flush()
    health.attach_messages(db, conversation, [user, reply], question)
    db.add_all(health.MessageMetadata(message_id=message.id, created_at=health.message_time())
               for message in (user, reply))
    claim = claim_values(body.report_ids)
    db.add(ReportAgentTask(message_id=reply.id, question_id=user.id, account_id=account.id, member_id=member_id,
                           request_id=str(body.request_id), graph_id=str(uuid4()), graph_version=GRAPH_VERSION,
                           skill_version=skill.version, destination=body.destination, **claim))
    message_id = reply.id
    try:
        db.flush()
        db.add(ReportAgentTaskSkill(message_id=message_id, name=skill.name,
                                   followup_id=followup.id if followup else None))
        db.commit()
    except IntegrityError:
        db.rollback()
        existing = db.scalar(select(ReportAgentTask).where(
            ReportAgentTask.account_id == account.id, ReportAgentTask.request_id == str(body.request_id)))
        if existing and existing.graph_version == GRAPH_VERSION and existing.member_id == member_id:
            linked = db.get(health.ConversationMessage, existing.message_id)
            if linked and linked.conversation_id == body.conversation_id:
                return health.message_json(db, health.authorized_task_message(db, existing))
        raise HTTPException(409, '该请求标识已使用。') from None
    return execute_comparison(db, message_id, claim['lease'], body.report_ids)


def resume_comparison(member_id, message_id, body, db, account):
    health.access(db, account, member_id)
    task = db.get(ReportAgentTask, message_id)
    if not task or task.graph_version != GRAPH_VERSION or task.member_id != member_id or task.account_id != account.id:
        raise HTTPException(404, '报告比较任务不存在。')
    message = health.authorized_task_message(db, task)
    if task.state == 'done':
        return health.message_json(db, message)
    health.require_report_model_destination(task.destination, body.destination)
    scope = db.get(ReportAgentTaskSkill, message_id)
    if (not scope or scope.name == COMPARE_SKILL) and len(body.report_ids) != 2:
        raise HTTPException(422, '请选中两份报告后继续。')
    check_selection(db, account, member_id, body)
    claim = claim_values(body.report_ids)
    acquired = db.execute(update(ReportAgentTask).where(
        ReportAgentTask.message_id == message_id,
        (ReportAgentTask.state.in_(('waiting_reports', 'failed')) |
         ((ReportAgentTask.state == 'running') & (ReportAgentTask.lease_until <= health.message_time())))
    ).values(**claim))
    if not acquired.rowcount:
        raise HTTPException(409, '这次比较仍在运行，请稍后刷新。')
    db.commit()
    return execute_comparison(db, message_id, claim['lease'], body.report_ids)


def install(app):
    global health
    from backend import main as health

    router = APIRouter(prefix='/api/v1/members/{member_id}/assistant/report-comparison')

    @router.post('')
    def start(member_id: int, body: StartComparison, db=Depends(health.database),
              account=Depends(health.current_account)):
        return start_comparison(member_id, body, db, account)

    @router.post('/{message_id}/resume')
    def resume(member_id: int, message_id: int, body: Selection, db=Depends(health.database),
               account=Depends(health.current_account)):
        return resume_comparison(member_id, message_id, body, db, account)

    app.include_router(router)
