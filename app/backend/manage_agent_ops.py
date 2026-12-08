"""Print a de-identified summary of Agent attempts and the outbox."""
import argparse
import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, func, select

from backend.agent_features import available_features
from backend.agent_metrics import summarize
from backend.health_inbox import HealthEvent, stamp
from backend.main import Session, engine
from backend.report_agent import ReportAgentTask, ReportAgentTaskSkill


def overview(db, now, hours):
    states = db.execute(select(HealthEvent.kind, HealthEvent.state, func.count(HealthEvent.id))
                        .where(HealthEvent.kind.in_(('followup.changed', 'followup.due', 'report.corrected', 'week.closed', 'checkin.changed')),
                               HealthEvent.state.in_(('pending', 'done', 'failed')))
                        .group_by(HealthEvent.kind, HealthEvent.state)).all()
    oldest = db.scalar(select(func.min(HealthEvent.available_at)).where(
        HealthEvent.state == 'pending', HealthEvent.available_at <= stamp(now)))
    kind = func.coalesce(ReportAgentTaskSkill.name, 'compare-reports')
    state = case((ReportAgentTask.lease_until <= stamp(now), 'interrupted'), else_='running')
    active = db.execute(select(kind, state, func.count(ReportAgentTask.message_id)).select_from(ReportAgentTask)
                        .outerjoin(ReportAgentTaskSkill, ReportAgentTaskSkill.message_id == ReportAgentTask.message_id)
                        .where(ReportAgentTask.state == 'running', kind.in_(('compare-reports', 'prepare-followup')))
                        .group_by(kind, state)).all()
    return {'hours': hours, 'features': available_features(), 'attempts': summarize(db, stamp(now - timedelta(hours=hours))),
            'in_flight': [{'kind': kind, 'state': state, 'count': count} for kind, state, count in active],
            'outbox': [{'kind': kind, 'state': state, 'count': count} for kind, state, count in states],
            'oldest_due_seconds': int((now - datetime.fromisoformat(oldest)).total_seconds()) if oldest else None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--hours', type=int, default=24)
    args = parser.parse_args()
    if not 1 <= args.hours <= 168:
        parser.error('--hours must be between 1 and 168')
    with Session(engine) as db:
        print(json.dumps(overview(db, datetime.now(UTC), args.hours), indent=2))


if __name__ == '__main__':
    main()
