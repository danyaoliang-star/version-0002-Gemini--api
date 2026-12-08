"""Offline backup and attachment rehearsal. Output is aggregate and contains no patient data."""

import hashlib
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from PIL import Image
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import OperationalError


ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / '.runtime'
AUDIT = RUNTIME / 'family-health-audit'
LIVE_FILES = RUNTIME / 'data'
OLD = RUNTIME / 'before-mysql-20261127-155828'
OUTPUT = RUNTIME / 'family-health-release' / 'recovery.json'
TEMP = Path(os.environ['TEMP']).resolve(strict=True)
BASELINE_MYSQL = TEMP / 'xiaokang-family-health-rehearsal-20ml7co8' / 'data'
KEY = re.compile('[0-9a-f]{48}')
PURGED = '已彻底删除'


def sha(path):
    with path.open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


def sqlite_read(path):
    path = path.resolve(strict=True)
    if any(Path(str(path) + suffix).exists() for suffix in ('-wal', '-journal')):
        raise RuntimeError('Offline SQLite snapshot has an unaccounted journal.')
    return sqlite3.connect(path.as_uri() + '?mode=ro&immutable=1', uri=True)


def semantics(db):
    return {name: tuple(rows) for name, rows in sqlite_statements(db)}


def sqlite_statements(db):
    for (name,) in db.execute("SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"):
        quoted = '"' + name.replace('"', '""') + '"'
        yield name, db.execute(f'SELECT * FROM {quoted} ORDER BY rowid')


def sqlite_check(db):
    return db.execute('PRAGMA integrity_check').fetchall() == [('ok',)] and not db.execute('PRAGMA foreign_key_check').fetchone()


def decode(path, mime):
    try:
        if mime == 'application/pdf':
            import pypdfium2
            with pypdfium2.PdfDocument(path) as document:
                if not len(document):
                    return False
                for page in document:
                    try:
                        page.render(scale=0.15).close()
                    finally:
                        page.close()
            return True
        if mime in ('image/jpeg', 'image/png'):
            with Image.open(path) as image:
                if image.get_format_mimetype() != mime or image.width * image.height > 50_000_000:
                    return False
                image.load()
            return True
    except (ImportError, OSError, RuntimeError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False
    return False


def audit_attachments(rows, destination, verified_keys=None):
    counts = Counter()
    destination.mkdir()
    for key, mime, status, member, archive, digest, owner in rows:
        counts['report_rows'] += 1
        if status == PURGED:
            counts['purged'] += 1
            continue
        if not isinstance(key, str) or not KEY.fullmatch(key) or member is None or archive is None or (owner and owner != member):
            counts['invalid_reference'] += 1
            continue
        candidates = {label: directory / key for label, directory in [('existing_backup', OLD), ('live_files', LIVE_FILES)]}
        present = {label: path for label, path in candidates.items()
                   if path.is_file() and not path.is_symlink() and path.resolve().parent == path.parent.resolve()}
        if not present:
            counts['missing_file'] += 1
            continue
        fingerprints = {label: sha(path) for label, path in present.items()}
        if 'existing_backup' in present:
            counts['existing_backup_present'] += 1
        if not digest:
            counts['no_database_fingerprint'] += 1
        live = fingerprints.get('live_files')
        dated = fingerprints.get('existing_backup')
        if live and dated and live != dated:
            counts['disagreeing_copies'] += 1
        if digest and not any(value == digest for value in fingerprints.values()):
            counts['database_fingerprint_mismatch'] += 1
            continue
        trusted = ([label for label, value in fingerprints.items() if value == digest]
                   if digest else ['existing_backup'] if live and live == dated else [])
        if not trusted:
            counts['no_verified_corroboration'] += 1
            continue
        label = trusted[0]
        copy = destination / key
        shutil.copyfile(present[label], copy)
        if sha(copy) != fingerprints[label]:
            raise RuntimeError('The restored bytes do not match the validated source.')
        if not decode(copy, mime):
            counts['verified_bytes_but_not_decodable'] += 1
            continue
        counts['restored_and_decoded'] += 1
        counts[label + '_restored'] += 1
        if verified_keys is not None:
            verified_keys.add(key)
    return dict(counts)


def rows_query(fingerprints, identities):
    fingerprint = 'f.digest' if fingerprints else 'NULL'
    owner = 'i.member_id' if identities and fingerprints else 'NULL'
    with_digest = 'LEFT JOIN report_fingerprint f ON f.report_id=r.id' if fingerprints else ''
    with_identity = ('LEFT JOIN report_identity i ON i.report_id=r.id AND i.digest=f.digest'
                     if identities and fingerprints else '')
    return f"""SELECT r.file_key,r.mime,r.status,m.id,a.report_id,{fingerprint},{owner}
               FROM report r LEFT JOIN member m ON m.id=r.member_id LEFT JOIN report_archive a ON a.report_id=r.id
               {with_digest} {with_identity} ORDER BY r.id"""


def sqlite_audit(target):
    original = LIVE_FILES / 'health.db'
    isolated = AUDIT / 'local-sqlite-recovery-1aetmk5n' / 'health.db'
    baseline = OLD / 'health.db'
    paths = (original, isolated, baseline)
    before = [sha(path) for path in paths]
    previous = json.loads((AUDIT / 'sqlite-incident-inventory.json').read_text(encoding='utf-8'))
    result = {'prior_fingerprints_match': before == [previous[key] for key in (
        'source_sha256', 'consistent_copy_sha256', 'pre_migration_sqlite_sha256')]}
    if not result['prior_fingerprints_match']:
        raise RuntimeError('A preserved SQLite source has changed since the incident inventory.')
    with closing(sqlite_read(original)) as source, closing(sqlite_read(isolated)) as evidence, closing(sqlite_read(baseline)) as backup:
        source_rows, backup_rows = semantics(source), semantics(backup)
        result['incident_matches_evidence_copy'] = source_rows == semantics(evidence)
        result['integrity'] = [sqlite_check(db) for db in (source, evidence, backup)]
        result['baseline_counts'] = {name: len(rows) for name, rows in backup_rows.items()
                                     if name in ('member', 'report', 'observation', 'assistant_message', 'health_memory')}
        result['verified_same_rows'] = {key: value['unchanged_shared_columns']
                                       for key, value in previous['old_backup_matching'].items()}
        result['known_fixture_evidence'] = {key: previous['report_file_evidence'][key]
                                             for key in ('exact_fixture_bytes', 'fixture_and_backup_overlap')}
        with closing(sqlite3.connect(target / 'historical-offline.db')) as restored:
            backup.backup(restored)
            result['reopened_baseline_matches_all_tables'] = sqlite_check(restored) and semantics(restored) == backup_rows
            verified_keys = set()
            result['attachments'] = audit_attachments(restored.execute(rows_query(
                'report_fingerprint' in backup_rows, 'report_identity' in backup_rows)),
                target / 'historical-attachments', verified_keys)
        present, recovered, unresolved = 0, 0, 0
        for key, status in source.execute('SELECT file_key, status FROM report'):
            if status == PURGED:
                continue
            if isinstance(key, str) and KEY.fullmatch(key) and (LIVE_FILES / key).is_file():
                present += 1
            elif key in verified_keys:
                recovered += 1
            else:
                unresolved += 1
        result['incident_attachment_preservation'] = {'present_paths': present,
            'missing_with_verified_older_copy': recovered, 'missing_without_verified_older_copy': unresolved}
    result['unchanged'] = before == [sha(path) for path in paths]
    return result


def local_config():
    fields = dict((key, value.strip().strip('"').strip("'")) for key, value in
                  re.findall(r'^(\w+)\s*=\s*(.+)$', (ROOT / '.env').read_text(encoding='utf-8-sig'), re.M))
    url = make_url(fields['DATABASE_URL'])
    if url.get_backend_name() != 'mysql' or url.host not in ('127.0.0.1', 'localhost', '::1'):
        raise RuntimeError('Expected the local MySQL configuration.')
    mysqld = Path(fields['JIAHE_MYSQL_SERVER']).resolve(strict=True)
    return url, mysqld


def mysql_audit(target, inspect_copy=None, cold_datadir=None):
    url, mysqld = local_config()
    # The already preserved cold copy is the recovery input, never the business datadir.
    selected = cold_datadir or BASELINE_MYSQL
    source = selected.resolve(strict=True)
    if (source != selected.absolute() or not source.is_relative_to(TEMP)
            or not source.parent.name.startswith('xiaokang-family-health-rehearsal-') or source.name != 'data'):
        raise RuntimeError('Historical MySQL copy requires a verified offline directory.')
    check = subprocess.run(['powershell', '-NoProfile', '-Command',
        "$instances = Get-CimInstance Win32_Process -Filter \"Name = 'mysqld.exe'\"; "
        "if ($instances | Where-Object { $_.CommandLine -and $_.CommandLine.Replace('/', '\\').Contains($env:JIAHE_RECOVERY_SOURCE) }) { exit 2 }"],
        env={**os.environ, 'JIAHE_RECOVERY_SOURCE': str(source)}, capture_output=True)
    if check.returncode:
        raise RuntimeError('Could not confirm the historical copy is offline.')
    datadir = target / 'restored-mysql'
    shutil.copytree(source, datadir, ignore=shutil.ignore_patterns('*.pid'))
    with socket.socket() as channel:
        channel.bind(('127.0.0.1', 0))
        port = channel.getsockname()[1]
    pidfile = target / 'restore.pid'
    proc = subprocess.Popen([str(mysqld), '--no-defaults', '--bind-address=127.0.0.1', f'--port={port}',
                             f'--datadir={datadir}', f'--pid-file={pidfile}', '--mysqlx=OFF', '--skip-log-bin',
                             '--skip-replica-start', '--read-only=ON', '--super-read-only=ON',
                             f'--log-error={target / "mysql.log"}'], creationflags=subprocess.CREATE_NO_WINDOW)
    engine = create_engine(url.set(host='127.0.0.1', port=port), connect_args={'connect_timeout': 2}, hide_parameters=True)
    child = None
    try:
        deadline = monotonic() + 30
        while monotonic() < deadline:
            try:
                with engine.connect() as db:
                    actual, read_only, super_read, pid = db.execute(
                        text('SELECT @@datadir, @@read_only, @@super_read_only, @@pid_file')).one()
                    if Path(actual).resolve() != datadir or Path(pid).resolve() != pidfile or not (read_only and super_read):
                        raise RuntimeError('Refusing to query an unverified MySQL process.')
                    child = int(pidfile.read_text().strip())
                    return inspect_copy(db, url.set(host='127.0.0.1', port=port), mysqld) if inspect_copy else mysql_contents(db, target)
            except OperationalError:
                sleep(0.3)
        raise RuntimeError('Restored MySQL did not start within the deadline.')
    finally:
        engine.dispose()
        if child and child != proc.pid:
            os.kill(child, 15)
            subprocess.run(['powershell', '-NoProfile', '-Command',
                            f'Wait-Process -Id {child} -Timeout 10 -ErrorAction SilentlyContinue'],
                           capture_output=True, timeout=15)
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=10)


def mysql_contents(db, target):
    receipt_path = TEMP / 'xiaokang-family-health-rehearsal-p0q8i0_1' / 'receipt.json'
    original = json.loads(receipt_path.read_text(encoding='utf-8'))['original_tables']
    if set(inspect(db).get_table_names()) != set(original):
        raise RuntimeError('MySQL restored table names differ from the baseline.')
    for name, row in original.items():
        identifier = db.dialect.identifier_preparer.quote_identifier(name)
        observed = db.scalar(text(f'SELECT COUNT(*) FROM {identifier}'))
        _, checksum = db.execute(text(f'CHECKSUM TABLE {identifier} EXTENDED')).one()
        if observed != row['rows'] or str(checksum) != row['checksum']:
            raise RuntimeError('A restored MySQL table does not match the prior receipt.')
    attachments = audit_attachments(db.execute(text(rows_query('report_fingerprint' in original, 'report_identity' in original))),
                                    target / 'mysql-attachments')
    return {'restored_tables': len(original), 'restored_rows': sum(row['rows'] for row in original.values()),
            'read_only': True, 'attachments': attachments}


def main():
    OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix='xiaokang-release-recovery-', ignore_cleanup_errors=True) as path:
        target = Path(path).resolve(strict=True)
        report = {'sqlite': sqlite_audit(target)}
        try:
            report['mysql'] = mysql_audit(target)
        except (RuntimeError, OSError, OperationalError) as err:
            report['mysql'] = {'status': 'blocked', 'error': str(err) if isinstance(err, RuntimeError) else type(err).__name__}
        OUTPUT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    main()
