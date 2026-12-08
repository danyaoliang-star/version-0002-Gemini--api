"""Create and verify an isolated MySQL and report-original backup for the recorded cold snapshot."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import runpy
from secrets import token_urlsafe
import shutil
import subprocess
from tempfile import TemporaryDirectory, mkdtemp

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError


HERE = Path(__file__).resolve().parent
VERSION = 'family-health-joint-backup-v1'
RECOVERY_SCHEMA = 'family_health_joint_restore_qa'
AUDIT = runpy.run_path(str(HERE / 'audit-family-health-recovery.py'))
SERVER = runpy.run_path(str(HERE / 'verify-family-health-stage2-mysql.py'))
PURGED, KEY = AUDIT['PURGED'], AUDIT['KEY']


def lock_directory(path):
    if os.name != 'nt':
        path.chmod(0o700)
        return
    sid = subprocess.run(['powershell', '-NoProfile', '-Command',
                          '[System.Security.Principal.WindowsIdentity]::GetCurrent().User.Value'],
                         capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(['icacls', str(path), '/inheritance:r', '/grant:r', f'*{sid}:(OI)(CI)F'],
                   capture_output=True, check=True)


def attachment_rows(db):
    tables = set(inspect(db).get_table_names())
    digest = 'f.digest' if 'report_fingerprint' in tables else 'NULL'
    fingerprints = 'LEFT JOIN report_fingerprint f ON f.report_id=r.id' if 'report_fingerprint' in tables else ''
    identity = ('LEFT JOIN report_identity i ON i.report_id=r.id AND i.digest=f.digest'
                if 'report_identity' in tables and fingerprints else '')
    owner = 'i.member_id' if identity else 'NULL'
    columns = ('report_id', 'member_id', 'file_key', 'mime', 'archived_status', 'member_exists',
               'archive_id', 'db_digest', 'identity_member')
    return [dict(zip(columns, row, strict=True)) for row in db.execute(text(
        f'''SELECT r.id,r.member_id,r.file_key,r.mime,r.status,m.id,a.report_id,{digest},{owner}
            FROM report r LEFT JOIN member m ON m.id=r.member_id
            LEFT JOIN report_archive a ON a.report_id=r.id {fingerprints} {identity} ORDER BY r.id'''))]


def table_receipt(db):
    result = {}
    for name in sorted(inspect(db).get_table_names()):
        identifier = db.dialect.identifier_preparer.quote_identifier(name)
        count = db.scalar(text(f'SELECT COUNT(*) FROM {identifier}'))
        _, checksum = db.execute(text(f'CHECKSUM TABLE {identifier} EXTENDED')).one()
        if checksum is None:
            raise ValueError('MySQL did not supply a table checksum.')
        result[name] = {'rows': count, 'checksum': str(checksum)}
    return result


def capture_original(row, destination, roots):
    key = row['file_key']
    if row['archived_status'] == PURGED:
        return {'result': 'purged'}
    if (not isinstance(key, str) or not KEY.fullmatch(key) or row['member_exists'] is None or row['archive_id'] is None
            or row['identity_member'] not in (None, row['member_id'])):
        return {'result': 'invalid_reference'}
    if not row['db_digest']:
        return {'result': 'missing_database_digest'}
    found = False
    for origin, directory in roots:
        path = directory / key
        if not path.is_file() or path.is_symlink() or path.resolve().parent != directory:
            continue
        found = True
        if AUDIT['sha'](path) != row['db_digest']:
            continue
        copy = destination / key
        if copy.exists():
            if AUDIT['sha'](copy) != row['db_digest']:
                raise ValueError('Conflicting attachment evidence for a shared file key.')
        else:
            shutil.copyfile(path, copy)
        if AUDIT['sha'](copy) != row['db_digest']:
            raise ValueError('Attachment changed during capture.')
        if not AUDIT['decode'](copy, row['mime']):
            return {'result': 'decode_failed'}
        return {'result': 'included', 'origin': origin, 'sha256': row['db_digest'], 'bytes': copy.stat().st_size}
    return {'result': 'digest_mismatch' if found else 'missing'}


def client_args(url):
    return ['--no-defaults', '--protocol=TCP', '--host=127.0.0.1', f'--port={url.port}',
            f'--user={url.username}', '--default-character-set=utf8mb4']


def capture(db, url, mysqld, bundle, receipt=None, originals_roots=()):
    known_receipt = receipt or AUDIT['TEMP'] / 'xiaokang-family-health-rehearsal-p0q8i0_1' / 'receipt.json'
    known_tables = json.loads(known_receipt.read_text(encoding='utf-8'))['original_tables']
    before = table_receipt(db)
    if before != known_tables or not db.scalar(text('SELECT @@super_read_only')):
        raise RuntimeError('Cold snapshot does not match the prior offline receipt.')
    nontransactional = db.scalar(text("""SELECT COUNT(*) FROM information_schema.TABLES
        WHERE TABLE_SCHEMA=DATABASE() AND (TABLE_TYPE <> 'BASE TABLE' OR ENGINE <> 'InnoDB')"""))
    if nontransactional:
        raise RuntimeError('Unexpected non-InnoDB tables or views in this backup scope.')
    destination = bundle / 'originals'
    destination.mkdir()
    roots = ([(f'provided_originals_{index}', root.resolve(strict=True)) for index, root in enumerate(originals_roots, 1)]
             if originals_roots else [('historical_backup', AUDIT['OLD'].resolve(strict=True)),
                                      ('verified_file_store', AUDIT['LIVE_FILES'].resolve(strict=True))])
    reports = attachment_rows(db)
    coverage = [capture_original(row, destination, roots) for row in reports]
    dump = bundle / 'database.sql'
    env = {**os.environ, 'MYSQL_PWD': url.password or ''}
    with dump.open('xb') as output:
        result = subprocess.run([str(mysqld.with_name('mysqldump.exe')), *client_args(url), '--single-transaction',
            '--skip-lock-tables', '--no-tablespaces', '--set-gtid-purged=OFF', '--column-statistics=0',
            '--hex-blob', url.database], env=env, stdout=output, stderr=subprocess.PIPE, timeout=90)
        if result.returncode:
            raise RuntimeError(f'Logical database export failed (exit {result.returncode}).')
    if table_receipt(db) != before or attachment_rows(db) != reports:
        raise RuntimeError('Snapshot changed during capture.')
    manifest = {'version': VERSION, 'source': 'verified-cold-mysql-copy' if receipt else 'stage1-verified-cold-mysql',
                'captured_at': datetime.now(timezone.utc).isoformat(), 'tables': before,
                'database_sha256': AUDIT['sha'](dump), 'reports': [
                    {'association': row, **proof} for row, proof in zip(reports, coverage, strict=True)]}
    checksum = bundle / 'manifest.json'
    checksum.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding='utf-8')
    (bundle / 'manifest.sha256').write_text(AUDIT['sha'](checksum) + '\n', encoding='ascii')
    return dict(Counter(row['result'] for row in coverage))


def bundle_check(bundle):
    manifest_path = bundle / 'manifest.json'
    if (bundle / 'manifest.sha256').read_text(encoding='ascii').strip() != AUDIT['sha'](manifest_path):
        raise ValueError('Backup manifest checksum mismatch.')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest['version'] != VERSION or AUDIT['sha'](bundle / 'database.sql') != manifest['database_sha256']:
        raise ValueError('Backup version or database checksum mismatch.')
    expected = set()
    for row in manifest['reports']:
        if row['result'] == 'purged':
            continue
        if row['result'] != 'included':
            raise ValueError('The bundle has unresolved report attachments.')
        key = row['association']['file_key']
        if not isinstance(key, str) or not KEY.fullmatch(key):
            raise ValueError('Invalid bundled report key.')
        path = bundle / 'originals' / key
        if (not path.is_file() or path.is_symlink() or path.stat().st_size != row['bytes']
                or AUDIT['sha'](path) != row['sha256'] or row['association']['db_digest'] != row['sha256']):
            raise ValueError('A bundled original is missing or does not match its verified fingerprint.')
        expected.add(key)
    if {item.name for item in (bundle / 'originals').iterdir()} != expected:
        raise ValueError('The originals directory contains unreferenced files.')
    return manifest


def restore(bundle, mysqld, target):
    manifest = bundle_check(bundle)
    password = token_urlsafe(32)
    startup_sql = target / 'private-server-init.sql'
    startup_sql.write_text(f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{password}';\n", encoding='ascii')
    process, datadir, port = SERVER['mysql_instance'](mysqld, target, init_file=startup_sql)
    url = URL.create('mysql+pymysql', username='root', password=password, host='127.0.0.1', port=port,
                     query={'charset': 'utf8mb4', 'connect_timeout': '2'})
    admin = create_engine(url, hide_parameters=True)
    engine = create_engine(url.set(database=RECOVERY_SCHEMA), hide_parameters=True)
    env = {**os.environ, 'MYSQL_PWD': password}
    verified = False
    try:
        with SERVER['connect'](admin, process) as db:
            if Path(db.scalar(text('SELECT @@datadir'))).resolve() != datadir.resolve():
                raise RuntimeError('Unsafe restore target.')
            verified = True
            anonymous = create_engine(url.set(password=''), hide_parameters=True)
            try:
                with anonymous.connect():
                    raise RuntimeError('Restore target allows passwordless access.')
            except OperationalError as exc:
                if not exc.orig.args or exc.orig.args[0] != 1045:
                    raise
            finally:
                anonymous.dispose()
            db.execute(text('CREATE DATABASE family_health_joint_restore_qa CHARACTER SET utf8mb4'))
        startup_sql.unlink()
        with (bundle / 'database.sql').open('rb') as sql:
            subprocess.run([str(mysqld.with_name('mysql.exe')), *client_args(url), RECOVERY_SCHEMA],
                           env=env, stdin=sql, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=90)
        with engine.connect() as db:
            restored = attachment_rows(db)
            if (table_receipt(db) != manifest['tables']
                    or restored != [row['association'] for row in manifest['reports']]):
                raise RuntimeError('Recovered database content or attachment links differ from the manifest.')
        restored_files = target / 'restored-report-originals'
        shutil.copytree(bundle / 'originals', restored_files)
        for record in manifest['reports']:
            if record['result'] != 'included':
                continue
            row = record['association']
            path = restored_files / row['file_key']
            if AUDIT['sha'](path) != row['db_digest'] or not AUDIT['decode'](path, row['mime']):
                raise RuntimeError('A restored original failed recheck.')
        return {'tables': len(manifest['tables']), 'rows': sum(item['rows'] for item in manifest['tables'].values()),
                'reports': len(restored), 'restored_originals': len(list(restored_files.iterdir())),
                'uses_only_bundle': True, 'passwordless_access_rejected': True}
    finally:
        engine.dispose()
        admin.dispose()
        if verified:
            admin_result = subprocess.run([str(mysqld.with_name('mysqladmin.exe')), *client_args(url), 'shutdown'],
                                          env=env, capture_output=True, timeout=20)
            if admin_result.returncode == 0:
                process.wait(timeout=15)
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=15)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('capture', 'restore'))
    parser.add_argument('--bundle', type=Path, required=True)
    parser.add_argument('--mysqld', type=Path)
    parser.add_argument('--cold-datadir', type=Path)
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--originals-root', type=Path, action='append')
    args = parser.parse_args()
    if args.action == 'capture':
        fresh_inputs = (args.cold_datadir, args.receipt, args.originals_root)
        if any(fresh_inputs) and not all(fresh_inputs):
            parser.error('Supply the isolated datadir, its validation receipt, and at least one original-file root together.')
        private_parent = args.bundle.parent.resolve(strict=True)
        if not private_parent.is_relative_to(Path(os.environ['LOCALAPPDATA']).resolve(strict=True)):
            parser.error('The private bundle location must be below LOCALAPPDATA.')
        bundle = private_parent / args.bundle.name
        if bundle.exists():
            parser.error('Refusing to overwrite an existing backup.')
        staging = Path(mkdtemp(prefix='staging-joint-', dir=private_parent)).resolve(strict=True)
        lock_directory(staging)
        with TemporaryDirectory(prefix='xiaokang-joint-capture-', ignore_cleanup_errors=True) as path:
            target = Path(path).resolve(strict=True)
            lock_directory(target)
            coverage = AUDIT['mysql_audit'](target, lambda db, url, binary: capture(
                db, url, binary, staging, args.receipt, args.originals_root), args.cold_datadir)
        if any(name not in ('included', 'purged') for name in coverage):
            print(json.dumps({'status': 'incomplete', 'coverage': coverage, 'staging': str(staging)}, ensure_ascii=False))
            return 2
        bundle_check(staging)
        staging.rename(bundle)
        print(json.dumps({'status': 'verified_bundle', 'coverage': coverage, 'bundle': str(bundle)}, ensure_ascii=False))
        return 0
    if not args.mysqld:
        parser.error('Restore uses an explicit MySQL binary and the bundle only.')
    if args.cold_datadir or args.receipt or args.originals_root:
        parser.error('Restore takes only the backup bundle and a MySQL engine.')
    bundle = args.bundle.resolve(strict=True)
    with TemporaryDirectory(prefix='xiaokang-joint-restore-', ignore_cleanup_errors=True) as path:
        target = Path(path).resolve(strict=True)
        lock_directory(target)
        print(json.dumps(restore(bundle, args.mysqld.resolve(strict=True), target), ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
