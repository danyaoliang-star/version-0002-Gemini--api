"""Rehearse stage-two DDL and backup recovery using a new MySQL instance."""

import argparse
import json
import socket
import subprocess
import tempfile
import time
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError

from backend.database_config import configure_test_database


def mysql_instance(binary, root, *, init_file=None):
    datadir = root / 'data'
    datadir.mkdir()
    options = ['--no-defaults', f'--datadir={datadir}', f'--log-error={root / "mysql-error.log"}']
    subprocess.run([str(binary), *options, '--initialize-insecure'], check=True, timeout=120)
    if init_file is not None:
        options.append(f'--init-file={init_file}')
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    process = subprocess.Popen([str(binary), *options, f'--port={port}', '--bind-address=127.0.0.1',
                                '--mysqlx=OFF', f'--pid-file={root / "server.pid"}'])
    return process, datadir, port


def connect(engine, process):
    for _ in range(100):
        if process.poll() is not None:
            raise RuntimeError('The isolated MySQL instance exited during startup.')
        try:
            return engine.connect()
        except OperationalError:
            time.sleep(0.2)
    raise RuntimeError('The isolated MySQL instance did not become ready.')


def rehearse(binary, output, root):
    from backend.main import Base
    from backend.migrate_family_health import FUTURE_TABLES, STAGE_TWO, STAGE_TWO_ADDITIONS, change_schema, verify_original_tables

    process, datadir, port = mysql_instance(binary, root)
    schema = 'family_health_stage2_qa'
    url = URL.create('mysql+pymysql', username='root', host='127.0.0.1', port=port,
                     query={'charset': 'utf8mb4', 'connect_timeout': '2'})
    admin = create_engine(url, hide_parameters=True)
    engine = create_engine(url.set(database=schema), hide_parameters=True)
    backup = root / 'stage1-synthetic.sql'
    results = {}
    instance_verified = False
    try:
        with connect(admin, process) as db:
            if Path(db.scalar(text('SELECT @@datadir'))).resolve() != datadir.resolve():
                raise RuntimeError('Actual MySQL data directory is not the synthetic rehearsal directory.')
            instance_verified = True
            results['server_version'] = db.scalar(text('SELECT VERSION()'))
            db.execute(text('CREATE DATABASE family_health_stage2_qa CHARACTER SET utf8mb4'))
        Base.metadata.create_all(engine, tables=[table for table in Base.metadata.sorted_tables
                                                 if table.name not in STAGE_TWO_ADDITIONS | FUTURE_TABLES[STAGE_TWO]])
        with engine.begin() as db:
            db.execute(text("INSERT INTO account (id, username, name) VALUES (1, 'synthetic', '合成账户')"))
            db.execute(text("INSERT INTO member (id, owner_id, name) VALUES (1, 1, '合成成员')"))
            db.execute(text("INSERT INTO followup (id, member_id, title, due_date, state, revision) "
                            "VALUES (1, 1, '合成复查', '2026-11-30', 'pending', 1)"))
        cli = ['--no-defaults', '--protocol=TCP', '--host=127.0.0.1', f'--port={port}', '--user=root']
        with backup.open('wb') as sink:
            subprocess.run([str(binary.with_name('mysqldump.exe')), *cli, '--single-transaction',
                            '--column-statistics=0', '--no-tablespaces', schema], stdout=sink,
                           check=True, timeout=45)
        with engine.connect() as db:
            receipt = change_schema(db, 'snapshot', {}, datadir, STAGE_TWO)
            assert set(receipt['additive_tables']) == STAGE_TWO_ADDITIONS
            results['baseline'] = {key: receipt[key] for key in ('existing_tables', 'model_tables', 'additive_tables')}
            for run, action in [('apply', 'apply'), ('apply_again', 'apply'), ('verify', 'verify'),
                                ('empty_rollback', 'rollback'), ('reapply', 'apply')]:
                results[run] = change_schema(db, action, receipt, datadir, STAGE_TWO)
            assert all(inspect(db).get_foreign_keys(name) for name in STAGE_TWO_ADDITIONS)
            db.execute(text("INSERT INTO followup_revision (followup_id, revision, snapshot) VALUES (1, 1, '{}')"))
            db.commit()
            try:
                change_schema(db, 'rollback', receipt, datadir, STAGE_TWO)
            except ValueError as exc:
                if 'A new table has data' not in str(exc):
                    raise
                results['populated_rollback_rejected'] = True
            else:
                raise AssertionError('Rollback must preserve new rows.')
        with admin.connect() as db:
            db.execute(text('CREATE DATABASE family_health_restore_qa CHARACTER SET utf8mb4'))
        with backup.open('rb') as source:
            subprocess.run([str(binary.with_name('mysql.exe')), *cli, '--default-character-set=utf8mb4',
                            'family_health_restore_qa'], stdin=source, check=True, timeout=45)
        restored = create_engine(url.set(database='family_health_restore_qa'), hide_parameters=True)
        try:
            with restored.connect() as db:
                assert set(inspect(db).get_table_names()) == set(receipt['original_tables'])
                verified = verify_original_tables(db, receipt)
                results['backup_restore'] = {'tables': len(verified), 'rows': sum(item['rows'] for item in verified.values())}
        finally:
            restored.dispose()
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding='utf-8')
        print(json.dumps({'schema': results['baseline'], 'backup_restore': results['backup_restore'],
                          'populated_rollback_rejected': results['populated_rollback_rejected']}, ensure_ascii=False))
    finally:
        engine.dispose()
        admin.dispose()
        if process.poll() is None:
            try:
                if instance_verified:
                    subprocess.run([str(binary.with_name('mysqladmin.exe')), '--no-defaults', '--protocol=TCP',
                                    '--host=127.0.0.1', f'--port={port}', '--user=root', 'shutdown'],
                                   check=True, timeout=20)
                    process.wait(timeout=15)
            finally:
                if process.poll() is None:
                    process.terminate()
                    process.wait(timeout=10)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mysqld', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    binary = args.mysqld.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix='xiaokang-family-health-rehearsal-stage2-') as work:
        root = Path(work)
        environment = root / 'test-guard'
        environment.mkdir()
        configure_test_database(environment, 'unused.db')
        rehearse(binary, args.output.resolve(), root)


if __name__ == '__main__':
    main()
