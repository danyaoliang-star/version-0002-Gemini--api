"""List or requeue failed health outbox events for the configured database."""
import argparse
import json

from sqlalchemy import select, update

from backend.main import Session, engine
from backend.health_inbox import HealthEvent, clock, stamp


def requeue_failed_event(db, identifier):
    result = db.execute(update(HealthEvent).where(HealthEvent.id == identifier, HealthEvent.state == 'failed')
                        .values(state='pending', attempts=0, available_at=stamp(clock())))
    db.commit()
    return bool(result.rowcount)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--replay', metavar='EVENT_ID', type=int)
    args = parser.parse_args()
    with Session(engine) as db:
        if args.replay is not None:
            if not requeue_failed_event(db, args.replay):
                parser.exit(2, '未找到此编号的失败事件。\n')
            print(json.dumps({'requeued': args.replay}))
        else:
            events = db.execute(select(HealthEvent.id, HealthEvent.kind, HealthEvent.attempts)
                                .where(HealthEvent.state == 'failed').order_by(HealthEvent.id).limit(100))
            print(json.dumps([dict(row._mapping) for row in events]))


if __name__ == '__main__':
    main()
