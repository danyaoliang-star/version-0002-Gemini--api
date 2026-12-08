"""Rehearse the Stage 3A migration and recover synthetic facts in a fresh MySQL instance."""

import argparse
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import runpy
from secrets import token_urlsafe
import subprocess
import sys
from tempfile import TemporaryDirectory

from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.engine import URL

from backend.database_config import configure_test_database


MYSQL = runpy.run_path(str(Path(__file__).with_name('verify-family-health-stage2-mysql.py')))
SCHEMA = 'family_health_stage3a_qa'
AFTER_SCHEMA = 'family_health_stage3a_restored_qa'


@contextmanager
def instance(binary, root):
    password = token_urlsafe(32)
    init = root / 'auth.sql'
    init.write_text(f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{password}';\n", encoding='ascii')
    process, datadir, port = MYSQL['mysql_instance'](binary, root, init_file=init)
    url = URL.create('mysql+pymysql', host='127.0.0.1', port=port, username='root', password=password,
                     query={'charset': 'utf8mb4'})
    engine = create_engine(url, hide_parameters=True)
    cli = ['--no-defaults', '--protocol=TCP', '--host=127.0.0.1', f'--port={port}', '--user=root',
           '--default-character-set=utf8mb4']
    env = {**os.environ, 'MYSQL_PWD': password}
    verified = False
    try:
        with MYSQL['connect'](engine, process) as db:
            actual, server_port, pidfile = db.execute(text('SELECT @@datadir, @@port, @@pid_file')).one()
            if (Path(actual).resolve(strict=True) != datadir.resolve(strict=True) or int(server_port) != port
                    or Path(pidfile).resolve(strict=True) != (root / 'server.pid').resolve(strict=True)):
                raise RuntimeError('The MySQL instance did not match the expected temporary target.')
            verified = True
        init.unlink()
        yield engine, url, datadir, cli, env
    finally:
        engine.dispose()
        try:
            if verified and process.poll() is None:
                subprocess.run([str(binary.with_name('mysqladmin.exe')), *cli, 'shutdown'], env=env,
                               capture_output=True, check=True, timeout=20)
                process.wait(timeout=15)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


def migration(action, url, datadir, receipt, *, reject=False, stage='3a'):
    env = {**os.environ, 'FAMILY_HEALTH_MIGRATION_URL': url.render_as_string(hide_password=False),
           'PYTHONIOENCODING': 'utf-8'}
    result = subprocess.run([sys.executable, '-m', 'backend.migrate_family_health', action, '--stage', stage,
                             '--expect-datadir', str(datadir), '--receipt', str(receipt)],
                            env=env, capture_output=True, encoding='utf-8', timeout=90)
    if reject:
        if result.returncode == 0:
            raise AssertionError(f'{action} unexpectedly succeeded')
        return result.stderr
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def dump_schema(binary, cli, env, schema, destination):
    with destination.open('xb') as output:
        subprocess.run([str(binary.with_name('mysqldump.exe')), *cli, '--single-transaction', '--skip-lock-tables',
                        '--set-gtid-purged=OFF', '--column-statistics=0', '--no-tablespaces', '--hex-blob', schema],
                       env=env, stdout=output, stderr=subprocess.PIPE, check=True, timeout=90)
    with destination.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def restore_schema(binary, cli, env, schema, backup):
    with backup.open('rb') as source:
        subprocess.run([str(binary.with_name('mysql.exe')), *cli, schema], env=env, stdin=source,
                       stderr=subprocess.PIPE, check=True, timeout=90)


def fact_history(connection, facts, revisions):
    return [dict(row) for row in connection.execute(
        select(facts.c.id, facts.c.member_id, facts.c.kind, facts.c.revision.label('latest_revision'),
               revisions.c.revision, revisions.c.record_type, revisions.c.data, revisions.c.source,
               revisions.c.confirmation, revisions.c.reason, revisions.c.actor_id, revisions.c.recorded_at)
        .join(revisions, revisions.c.fact_id == facts.c.id)
        .order_by(facts.c.id, revisions.c.revision)).mappings()]


def rehearse(binary, scratch):
    from backend.health_facts import HealthFact, HealthFactRevision
    from backend.main import Base
    from backend.migrate_family_health import FUTURE_TABLES, STAGE_THREE_A, STAGE_THREE_A_ADDITIONS, STAGE_TWO_ADDITIONS, baseline_rows

    baseline_dump = scratch / 'before.sql'
    migrated_dump = scratch / 'after.sql'
    receipt = scratch / 'baseline.json'
    results = {'scope': 'synthetic stage 2 baseline only'}
    facts, revisions = HealthFact.__table__, HealthFactRevision.__table__
    tables = [table for table in Base.metadata.sorted_tables
              if table.name not in STAGE_THREE_A_ADDITIONS | FUTURE_TABLES[STAGE_THREE_A]]
    with TemporaryDirectory(prefix='xiaokang-family-health-rehearsal-stage3a-') as path:
        source = Path(path)
        with instance(binary, source) as (admin, url, datadir, cli, env):
            with admin.begin() as db:
                results['mysql_version'] = db.scalar(text('SELECT VERSION()'))
                db.execute(text(f'CREATE DATABASE {SCHEMA} CHARACTER SET utf8mb4'))
            source_url = url.set(database=SCHEMA)
            engine = create_engine(source_url, hide_parameters=True)
            try:
                Base.metadata.create_all(engine, tables=tables)
                with engine.begin() as db:
                    db.execute(text("INSERT INTO account (id, username, name) VALUES (1, 'synthetic', '合成账户')"))
                    db.execute(text("INSERT INTO member (id, owner_id, name) VALUES (1, 1, '合成成员')"))
                    db.execute(text("INSERT INTO followup (id, member_id, title, due_date, state, revision) "
                                    "VALUES (1, 1, '合成复查', '2026-12-04', 'pending', 1)"))
                    assert STAGE_TWO_ADDITIONS <= set(inspect(db).get_table_names()), 'Incomplete stage 2 baseline'
                wrong = migration('snapshot', source_url, source, receipt, reject=True)
                assert 'verified isolated rehearsal directory' in wrong and not receipt.exists()
                results['wrong_datadir_rejected'] = True
                plan = migration('plan', source_url, datadir, receipt)
                assert set(plan['additive_tables']) == STAGE_THREE_A_ADDITIONS
                results['baseline'] = migration('snapshot', source_url, datadir, receipt)
                baseline = json.loads(receipt.read_text(encoding='utf-8'))['original_tables']
                results['before_dump_sha256'] = dump_schema(binary, cli, env, SCHEMA, baseline_dump)
                for key, action in [('apply', 'apply'), ('apply_again', 'apply'), ('verify', 'verify'),
                                    ('empty_rollback', 'rollback'), ('reapply', 'apply')]:
                    results[key] = migration(action, source_url, datadir, receipt)
                    assert not results[key]['column_differences'] and not results[key]['unplanned_missing']
                assert set(results['empty_rollback']['additive_tables']) == STAGE_THREE_A_ADDITIONS
                with engine.begin() as db:
                    db.execute(facts.insert(), [{'id': 1, 'member_id': 1, 'kind': 'medication', 'revision': 2},
                                                {'id': 2, 'member_id': 1, 'kind': 'allergy', 'revision': 1}])
                    base = {'confirmation': 'confirmed', 'source': {'kind': 'self_report'}, 'actor_id': 1,
                            'recorded_at': datetime(2026, 12, 4, 12)}
                    db.execute(revisions.insert(), [
                        {**base, 'fact_id': 1, 'revision': 1, 'record_type': 'actual_use', 'reason': '起始自述',
                         'data': {'name': '合成药品', 'dose': '1', 'unit': '片', 'status': 'active'}},
                        {**base, 'fact_id': 1, 'revision': 2, 'record_type': 'actual_use', 'reason': '用户更正',
                         'data': {'name': '合成药品', 'dose': '1', 'unit': '片', 'status': 'stopped', 'end_date': '2026-12-04'}},
                        {**base, 'fact_id': 2, 'revision': 1, 'record_type': 'suspected', 'reason': '症状记录',
                         'data': {'name': '合成过敏原', 'reaction': '自述皮疹', 'severity': 'unknown'}},
                    ])
                    expected_history = fact_history(db, facts, revisions)
                    expected_tables = baseline_rows(db, set(inspect(db).get_table_names()))
                refused = migration('rollback', source_url, datadir, receipt, reject=True)
                assert 'A new table has data' in refused
                results['populated_rollback_rejected'] = True
                with engine.connect() as db:
                    assert baseline_rows(db, set(inspect(db).get_table_names())) == expected_tables
                results['after_dump_sha256'] = dump_schema(binary, cli, env, SCHEMA, migrated_dump)
            finally:
                engine.dispose()

    # Restore only from the logical dumps into a different, empty server data directory.
    with TemporaryDirectory(prefix='xiaokang-family-health-rehearsal-stage3a-restore-') as path:
        with instance(binary, Path(path)) as (admin, url, datadir, cli, env):
            assert datadir.resolve() != (source / 'data').resolve()
            with admin.begin() as db:
                db.execute(text(f'CREATE DATABASE {SCHEMA} CHARACTER SET utf8mb4'))
                db.execute(text(f'CREATE DATABASE {AFTER_SCHEMA} CHARACTER SET utf8mb4'))
            restore_schema(binary, cli, env, SCHEMA, baseline_dump)
            results['baseline_restore'] = migration('verify-backup', url.set(database=SCHEMA), datadir, receipt)
            restore_schema(binary, cli, env, AFTER_SCHEMA, migrated_dump)
            restored = create_engine(url.set(database=AFTER_SCHEMA), hide_parameters=True)
            try:
                with restored.connect() as db:
                    assert baseline_rows(db, set(inspect(db).get_table_names())) == expected_tables
                    assert baseline_rows(db, baseline) == baseline
                    assert fact_history(db, facts, revisions) == expected_history
                results['migrated_restore'] = {
                    'tables_verified': len(expected_tables),
                    'original_tables_verified': len(baseline),
                    'fact_rows': expected_tables[facts.name]['rows'],
                    'revision_rows': len(expected_history),
                    'independent_server': True,
                }
            finally:
                restored.dispose()
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mysqld', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    with TemporaryDirectory(prefix='xiaokang-family-health-stage3a-artifacts-') as path:
        scratch = Path(path)
        test_guard = scratch / 'test_guard'
        test_guard.mkdir()
        configure_test_database(test_guard, 'unused.db')
        results = rehearse(args.mysqld.resolve(strict=True), scratch)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({'mysql_version': results['mysql_version'], 'migrated_restore': results['migrated_restore'],
                      'wrong_datadir_rejected': results['wrong_datadir_rejected'],
                      'populated_rollback_rejected': results['populated_rollback_rejected']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
