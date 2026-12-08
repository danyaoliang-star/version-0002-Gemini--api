"""Apply, roll back, back up, and restore stage 3B in disposable MySQL instances."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory

from sqlalchemy import create_engine, inspect, select, text

from backend.database_config import configure_test_database


HELPERS = runpy.run_path(str(Path(__file__).with_name('verify-family-health-stage3a-mysql.py')))
SCHEMA = 'family_health_stage3b_qa'


def rehearse(binary, scratch, restore_root):
    from backend.health_facts import HealthFact, HealthFactRevision
    from backend.health_memory_foundation import MemoryExtractionConsent, GEMINI_DESTINATION
    from backend.main import Base
    from backend.migrate_family_health import STAGE_THREE_B_ADDITIONS, baseline_rows

    receipt = scratch / 'stage3a.json'
    dump = scratch / 'stage3b.sql'
    tables = [table for table in Base.metadata.sorted_tables if table.name not in STAGE_THREE_B_ADDITIONS]
    consent = MemoryExtractionConsent.__table__
    revision = HealthFactRevision.__table__

    def snapshot(db):
        return (baseline_rows(db, inspect(db).get_table_names()),
                [dict(row) for row in db.execute(select(consent)).mappings()],
                [dict(row) for row in db.execute(select(revision).order_by(revision.c.fact_id, revision.c.revision)).mappings()])

    with TemporaryDirectory(prefix='xiaokang-family-health-rehearsal-stage3b-') as source:
        with HELPERS['instance'](binary, Path(source)) as (admin, url, datadir, cli, env):
            with admin.begin() as db:
                mysql_version = db.scalar(text('SELECT VERSION()'))
                db.execute(text(f'CREATE DATABASE {SCHEMA} CHARACTER SET utf8mb4'))
            source_engine = create_engine(url.set(database=SCHEMA), hide_parameters=True)
            try:
                Base.metadata.create_all(source_engine, tables=tables)
                with source_engine.begin() as db:
                    db.execute(text("INSERT INTO account (id,username,name) VALUES (1,'synthetic','合成账户')"))
                    db.execute(text("INSERT INTO member (id,owner_id,name) VALUES (1,1,'合成成员')"))
                    db.execute(HealthFact.__table__.insert().values(id=1, member_id=1, kind='medication', revision=1))
                    db.execute(revision.insert().values(fact_id=1, revision=1, record_type='actual_use',
                        data={'name': '合成既有用药', 'status': 'active'}, source={'kind': 'self_report'}, actor_id=1,
                        recorded_at=datetime(2026, 12, 4), confirmation='confirmed', reason='隔离回归'))

                def migrate(action, **options):
                    return HELPERS['migration'](action, source_engine.url, datadir, receipt, stage='3b', **options)

                planned = migrate('snapshot')
                assert set(planned['additive_tables']) == STAGE_THREE_B_ADDITIONS
                for action in ('apply', 'apply', 'verify', 'rollback', 'apply'):
                    checked = migrate(action)
                    assert not checked['column_differences'] and checked['original_rows_verified'] == 4

                with source_engine.begin() as db:
                    db.execute(consent.insert().values(member_id=1, actor_id=1, enabled=False, revision=2,
                        updated_at='2026-12-04T00:00:00+00:00', model='gemini-test', destination=GEMINI_DESTINATION))
                assert 'A new table has data' in migrate('rollback', reject=True)
                with source_engine.begin() as db:
                    db.execute(HealthFact.__table__.insert().values(id=2, member_id=1, kind='history', revision=2))
                    for number, state in ((1, 'pending'), (2, 'confirmed')):
                        db.execute(revision.insert().values(fact_id=2, revision=number, record_type='reported_history',
                            data={'name': '合成病史', 'occurred_on': '2024'}, source={
                                'kind': 'ai_candidate' if number == 1 else 'self_report', 'message_id': 1},
                            actor_id=1, recorded_at=datetime(2026, 12, 4), confirmation=state, reason='核对原句'))
                    expected = snapshot(db)
                with source_engine.connect() as db:
                    assert snapshot(db) == expected
                digest = HELPERS['dump_schema'](binary, cli, env, SCHEMA, dump)
            finally:
                source_engine.dispose()

    with HELPERS['instance'](binary, restore_root) as (admin, url, datadir, cli, env):
        with admin.begin() as db:
            db.execute(text(f'CREATE DATABASE {SCHEMA} CHARACTER SET utf8mb4'))
        HELPERS['restore_schema'](binary, cli, env, SCHEMA, dump)
        recovered = create_engine(url.set(database=SCHEMA), hide_parameters=True)
        try:
            with recovered.connect() as db:
                assert snapshot(db) == expected
        finally:
            recovered.dispose()
    return {'mysql_version': mysql_version, 'baseline_tables': planned['existing_tables'], 'restored_tables': len(expected[0]),
            'applied_twice': True, 'empty_rollback': True, 'populated_rollback_refused': True,
            'restored_consent': len(expected[1]), 'restored_fact_revisions': len(expected[2]),
            'independent_restore': True, 'dump_sha256': digest}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mysql', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='xiaokang-family-health-stage3b-artifacts-') as scratch, \
            TemporaryDirectory(prefix='xiaokang-family-health-rehearsal-stage3b-restore-') as restore:
        test_root = Path(scratch) / 'guard'
        test_root.mkdir()
        configure_test_database(test_root, 'unused.db')
        report = rehearse(args.mysql.resolve(strict=True), Path(scratch), Path(restore))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report))


if __name__ == '__main__':
    main()
