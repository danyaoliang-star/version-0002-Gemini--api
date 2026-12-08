"""Persist only operational measurements for a completed Agent attempt."""
from math import ceil

from sqlalchemy import Boolean, Column, Integer, String, select

from backend.knowledge import Base


KINDS = {'compare-reports', 'prepare-followup', 'report-investigation'}
STATES = {'done', 'waiting_reports', 'waiting_answer', 'failed'}
REASONS = {'provider_unavailable', 'provider_account_unavailable', 'model_protocol', 'budget', 'no_comparison', 'model_destination_changed',
           'selection_changed', 'execution_unavailable'}


class AgentAttemptMetric(Base):
    __tablename__ = 'agent_attempt_metric'
    attempt_id = Column(String(36), primary_key=True)
    kind = Column(String(40), nullable=False)
    state = Column(String(24), nullable=False)
    completed_at = Column(String(40), nullable=False, index=True)
    duration_ms = Column(Integer, nullable=False)
    model_calls = Column(Integer, nullable=False)
    tool_calls = Column(Integer, nullable=False)
    input_tokens = Column(Integer, nullable=False)
    output_tokens = Column(Integer, nullable=False)
    usage_samples = Column(Integer, nullable=False)
    fallback = Column(Boolean, nullable=False)
    reason = Column(String(32), nullable=True)


def bounded_count(value, limit=10_000_000):
    return min(limit, value) if type(value) is int and value >= 0 else 0


def observe(db, attempt_id, kind, state, completed_at, duration_ms, run, reason):
    db.add(AgentAttemptMetric(
        attempt_id=attempt_id, kind=kind if kind in KINDS else 'unknown',
        state=state if state in STATES else 'failed', completed_at=completed_at,
        duration_ms=bounded_count(duration_ms), model_calls=bounded_count(run.model_calls if run else 0),
        tool_calls=len(run.trace) if run else 0, input_tokens=bounded_count(run.input_tokens if run else 0),
        output_tokens=bounded_count(run.output_tokens if run else 0), usage_samples=run.usage_samples if run else 0,
        fallback=bool(run and run.fallback), reason=reason if reason in REASONS else None,
    ))


def percentile(values, ratio):
    values = sorted(values)
    return values[ceil(len(values) * ratio) - 1] if values else None


def summarize(db, since):
    metrics = db.execute(select(
        AgentAttemptMetric.kind, AgentAttemptMetric.state, AgentAttemptMetric.duration_ms, AgentAttemptMetric.model_calls,
        AgentAttemptMetric.tool_calls, AgentAttemptMetric.input_tokens, AgentAttemptMetric.output_tokens,
        AgentAttemptMetric.usage_samples, AgentAttemptMetric.fallback, AgentAttemptMetric.reason,
    ).where(AgentAttemptMetric.completed_at >= since)).all()
    result = {}
    for kind in sorted(KINDS):
        rows = [row for row in metrics if row.kind == kind]
        if not rows:
            continue
        reasons = {code: sum(row.reason == code for row in rows) for code in sorted(REASONS)}
        states = STATES if kind == 'report-investigation' else STATES - {'waiting_answer'}
        result[kind] = {
            'attempts': len(rows), 'outcomes': {state: sum(row.state == state for row in rows) for state in sorted(states)},
            'p50_ms': percentile([row.duration_ms for row in rows], 0.5),
            'p95_ms': percentile([row.duration_ms for row in rows], 0.95),
            'model_calls': sum(row.model_calls for row in rows), 'tool_calls': sum(row.tool_calls for row in rows),
            'reported_input_tokens': sum(row.input_tokens for row in rows),
            'reported_output_tokens': sum(row.output_tokens for row in rows),
            'calls_reporting_usage': sum(row.usage_samples for row in rows),
            'fallbacks': sum(row.fallback for row in rows),
            'reasons': {code: count for code, count in reasons.items() if count},
        }
    return result
