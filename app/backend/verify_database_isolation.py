"""Regression coverage for explicit runtime targets and isolated test startup."""

import hashlib
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from backend import database_config as config


class DatabaseIsolationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        cleaned = {key: value for key, value in os.environ.items() if key not in (
            'DATABASE_URL', 'DATA_DIR', 'JIAHE_DATABASE_MODE', 'JIAHE_TEST_ROOT', 'JIAHE_TEST_MYSQL_URL',
            'OPENAI_API_KEY', 'ASSISTANT_API_KEY')}
        cleaned['PYTHONIOENCODING'] = 'utf-8'
        self.env = cleaned

    def run_app(self, code, **overrides):
        return subprocess.run(
            [sys.executable, '-c', code], env={**self.env, **overrides},
            cwd=config.ROOT, capture_output=True, text=True, encoding='utf-8', timeout=25,
        )

    def test_app_without_database_does_not_create_local_data_or_enter_lifespan(self):
        result = self.run_app("""
from fastapi.testclient import TestClient
from backend import main
assert main.engine is None
try:
    with TestClient(main.app):
        raise AssertionError('unexpected successful startup')
except main.DatabaseConfigurationError:
    pass
""", DATA_DIR=str(self.root / 'would-have-been-fallback'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failed_mysql_connection_stops_before_schema_and_demo_seed(self):
        with socket.socket() as held:
            held.bind(('127.0.0.1', 0))
            port = held.getsockname()[1]
            result = self.run_app("""
from unittest.mock import patch
from fastapi.testclient import TestClient
from backend import main
assert main.engine.dialect.name == 'mysql'
with patch('backend.main.knowledge.ensure_schema', side_effect=AssertionError('unexpected DDL')):
    try:
        with TestClient(main.app):
            raise AssertionError('unexpected successful startup')
    except main.DatabaseConfigurationError as failure:
        assert '无法连接已配置的数据库' in str(failure)
""", DATABASE_URL=f'mysql+pymysql://fixture:dummy-password@127.0.0.1:{port}/health',
                DATA_DIR=str(self.root / 'files'))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn('dummy-password', result.stderr)
        self.assertFalse(any(self.root.rglob('*.db')))
        self.assertFalse(any(self.root.rglob('*.sqlite3')))

    def test_production_rejects_sqlite_and_mysql_qa(self):
        url = URL.create('sqlite', database=str(self.root / 'decoy.db'))
        for target in (url.render_as_string(), 'mysql+pymysql://test@127.0.0.1/health_QA'):
            with self.subTest(target=target), patch.dict(os.environ, {**self.env, 'DATABASE_URL': target}, clear=True):
                with self.assertRaises(config.DatabaseConfigurationError):
                    config.database_settings()
        self.assertFalse((self.root / 'decoy.db').exists())

    def test_fixture_fails_if_application_was_imported_first(self):
        result = self.run_app("""
import os
from pathlib import Path
from backend import main, database_config
root = Path(os.environ['VERIFY_ROOT'])
try:
    database_config.configure_test_database(root, 'test.db')
    raise AssertionError('fixture rebound an already imported application')
except database_config.DatabaseConfigurationError:
    assert main.engine is None and not list(root.iterdir())
""", VERIFY_ROOT=str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_sandbox_boot_and_restart_keep_data_and_checkpoint_files_isolated(self):
        fixture_env = config.test_environment(self.root, 'verified.db')
        result = self.run_app("""
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from backend import main
from backend.verification_login import sign_in
assert main.CHECKPOINT_DATA == main.DATA
for run in range(2):
    with TestClient(main.app) as client:
        assert client.get('/api/v1/health').json()['runtime_mode'] == 'test'
        sign_in(client, 'demo', 'Health2026!').raise_for_status()
        assert client.get('/api/v1/members').status_code == 200
with main.Session(main.engine) as db:
    assert db.scalar(select(func.count()).select_from(main.Account)) == 2
main.engine.dispose()
""", **fixture_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'verified.db').is_file())
        self.assertEqual(fixture_env['ASSISTANT_API_KEY'], '')

    def test_tampered_test_url_or_report_storage_is_rejected(self):
        fixture_env = config.test_environment(self.root, 'verified.db')
        decoy = URL.create('sqlite', database=str(self.root / 'decoy.db'))
        for update in ({'DATABASE_URL': decoy.render_as_string()}, {'DATA_DIR': str(config.LIVE_FILES)},
                       {'JIAHE_TEST_ROOT': str(config.INCIDENT_FILES)}):
            with self.subTest(update=update), patch.dict(os.environ, {**self.env, **fixture_env, **update}, clear=True):
                with self.assertRaises(config.DatabaseConfigurationError):
                    config.database_settings()
        self.assertFalse((self.root / 'decoy.db').exists())

    def test_changed_configuration_stops_before_opening_either_database(self):
        fixture_env = config.test_environment(self.root, 'verified.db')
        result = self.run_app("""
import os
from fastapi.testclient import TestClient
from backend import main
os.environ['DATA_DIR'] += '-different'
try:
    with TestClient(main.app):
        raise AssertionError('unexpected successful startup')
except main.DatabaseConfigurationError:
    pass
""", **fixture_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / 'verified.db').exists())

    def test_legacy_import_stops_before_copying_an_incident_snapshot(self):
        result = self.run_app("""
import hashlib, os
from pathlib import Path
from unittest.mock import patch
from backend import database_config, migrate_mysql
root = Path(os.environ['VERIFY_ROOT'])
source = root / 'health.db'
source.write_bytes(b'fixture incident fingerprint')
fingerprint = hashlib.sha256(source.read_bytes()).hexdigest()
with patch.object(database_config, 'QUARANTINED_SHA256', {fingerprint}):
    try:
        migrate_mysql.snapshot(root, root.parent / (root.name + '-backup'))
        raise AssertionError('incident snapshot copied into migration staging')
    except database_config.DatabaseConfigurationError:
        pass
assert hashlib.sha256(source.read_bytes()).hexdigest() == fingerprint
assert not (root.parent / (root.name + '-backup')).exists()
""", VERIFY_ROOT=str(self.root))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_prepopulated_directory_and_quarantined_copies_are_rejected(self):
        fixture_env = config.test_environment(self.root, 'verified.db')
        content = b'unmodified sentinel standing in for an incident copy'
        data = self.root / 'verified.db'
        data.write_bytes(content)
        with patch.dict(os.environ, {**self.env, **fixture_env}, clear=True), patch.object(
            config, 'QUARANTINED_SHA256', {hashlib.sha256(content).hexdigest()},
        ):
            with self.assertRaises(config.DatabaseConfigurationError):
                config.database_settings()
        self.assertEqual(data.read_bytes(), content)
        with self.assertRaises(config.DatabaseConfigurationError):
            config.test_environment(self.root, 'verified.db')
        with self.assertRaises(config.DatabaseConfigurationError):
            config.reject_quarantined_sqlite(config.LIVE_FILES / 'health.db')

    def test_actual_driver_target_is_checked_before_writes(self):
        fixture_env = config.test_environment(self.root, 'verified.db')
        with patch.dict(os.environ, {**self.env, **fixture_env}, clear=True):
            settings = config.database_settings()
        wrong = self.root / 'wrong.db'
        with closing(sqlite3.connect(wrong)) as db:
            db.execute('create table existing (id integer)')
            db.commit()
        before = wrong.read_bytes()
        actual = create_engine(settings.url, creator=lambda: sqlite3.connect(wrong))
        with patch.object(config, 'create_engine', return_value=actual):
            engine = config.configured_engine(settings)
        try:
            with self.assertRaises(config.DatabaseConfigurationError), engine.begin() as db:
                db.execute(text('create table leaked (id integer)'))
        finally:
            engine.dispose()
        self.assertEqual(wrong.read_bytes(), before)

    def test_optional_mysql_tests_require_a_dedicated_local_schema(self):
        for url in ('mysql+pymysql://test@example.invalid/health_qa', 'mysql+pymysql://test@127.0.0.1/health',
                    'mysql+pymysql://test@127.0.0.1/health_qa?unix_socket=other'):
            with self.subTest(url=url), self.assertRaises(config.DatabaseConfigurationError):
                config.test_environment(self.root, 'verified.db', mysql_url=url)
        allowed = config.test_environment(self.root, 'verified.db', mysql_url='mysql+pymysql://test@127.0.0.1/health_qa')
        self.assertEqual(allowed['JIAHE_DATABASE_MODE'], 'test')

    def test_business_checkpoint_directory_is_distinct_from_old_shared_store(self):
        targets = ['mysql+pymysql://test@127.0.0.1/health', 'mysql+pymysql://test@127.0.0.1/health_second']
        chosen = []
        for url in targets:
            with patch.dict(os.environ, {**self.env, 'DATABASE_URL': url, 'DATA_DIR': str(self.root)}, clear=True):
                settings = config.database_settings()
                self.assertEqual(settings.mode, 'production')
                self.assertEqual(settings.checkpoint_dir.parent, self.root / 'report-task-state')
                chosen.append(settings.checkpoint_dir)
        self.assertNotEqual(*chosen)
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == '__main__':
    unittest.main()
