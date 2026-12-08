"""Explicit database selection for the service and isolated verification tools."""

import atexit
import hashlib
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import gettempdir

from sqlalchemy import create_engine, event
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError


ROOT = Path(__file__).resolve().parents[1]
LIVE_FILES = ROOT / '.runtime' / 'data'
INCIDENT_FILES = ROOT / '.runtime' / 'family-health-audit'
TEST_MARKER = '.jiahe-test-target'
LOOPBACK = {'127.0.0.1', 'localhost', '::1'}
# Exact incident snapshots also stay blocked if copied or renamed.
QUARANTINED_SHA256 = {
    'd13e2431824b29ee6704fa88858136ee3b1463039627675ade05dcc1df375744',
    '59a1e88fb26989556cfe366e79ab164cc3cdb20a7ddfcc3255ce9a721700fa1d',
}


class DatabaseConfigurationError(RuntimeError):
    pass


def parse_url(value):
    try:
        return make_url(value or '')
    except (ArgumentError, ValueError):
        raise DatabaseConfigurationError('请显式配置有效的 DATABASE_URL。') from None


def target_digest(url):
    return hashlib.sha256(url.render_as_string(hide_password=True).encode()).hexdigest()


def reject_quarantined_sqlite(path):
    path = path.resolve()
    legacy = (LIVE_FILES / 'health.db').resolve()
    if (path == legacy or path.is_relative_to(INCIDENT_FILES.resolve())
            or path.is_file() and legacy.is_file() and path.samefile(legacy)):
        raise DatabaseConfigurationError('该 SQLite 路径已隔离，请先人工确认数据来源与恢复方案。')
    if path.is_file():
        with path.open('rb') as content:
            if hashlib.file_digest(content, 'sha256').hexdigest() in QUARANTINED_SHA256:
                raise DatabaseConfigurationError('该 SQLite 是已隔离事故快照，请勿加载或导入。')


def test_root(path):
    root = path.resolve(strict=True)
    bases = (Path(gettempdir()).resolve(), (ROOT / '.runtime').resolve())
    forbidden = (LIVE_FILES.resolve(), INCIDENT_FILES.resolve())
    if (not root.is_dir() or not any(root != base and root.is_relative_to(base) for base in bases)
            or any(root.is_relative_to(base) for base in forbidden)):
        raise DatabaseConfigurationError('测试目录必须是专用临时子目录，且与正常档案和事故证据分离。')
    return root


def test_mysql(url):
    if (url.get_backend_name() != 'mysql' or url.host not in LOOPBACK
            or not (url.database or '').endswith('_qa') or url.database == '_qa'
            or any(key not in {'charset'} for key in url.query)):
        raise DatabaseConfigurationError('测试 MySQL 仅允许显式配置本机独立的 _qa 库。')


def test_environment(directory, filename, *, mysql_url=None, allow_model=False):
    """Create a sandbox before importing the app. Separate suites use separate processes."""
    if 'backend.main' in sys.modules:
        raise DatabaseConfigurationError('应用已导入。请在新进程中先配置测试库，再加载应用。')
    root = test_root(Path(directory))
    if any(root.iterdir()) or not filename or filename == '..' or Path(filename).name != filename:
        raise DatabaseConfigurationError('测试必须从空目录和新数据库文件开始。')
    target = parse_url(mysql_url) if mysql_url else URL.create('sqlite', database=str(root / filename))
    if mysql_url:
        test_mysql(target)
    (root / TEST_MARKER).write_text(target_digest(target), encoding='ascii')
    environment = {'JIAHE_DATABASE_MODE': 'test', 'JIAHE_TEST_ROOT': str(root), 'DATA_DIR': str(root / 'files'),
                   'DATABASE_URL': target.render_as_string(hide_password=False), 'OCR_WORKER': '0',
                   'HEALTH_INBOX_WORKER': '0'}
    if not allow_model:
        environment.update(ASSISTANT_API_KEY='', OPENAI_API_KEY='')
    return environment


def configure_test_database(directory, filename, *, mysql_url=None, allow_model=False):
    os.environ.update(test_environment(directory, filename, mysql_url=mysql_url, allow_model=allow_model))


@dataclass(frozen=True)
class DatabaseSettings:
    url: URL
    data_dir: Path
    mode: str

    @property
    def checkpoint_dir(self):
        if self.mode == 'test':
            return self.data_dir
        # Retired shared checkpoints are kept offline. The key excludes login credentials.
        key = hashlib.sha256(f'{self.url.host}:{self.url.port or 3306}/{self.url.database}'.encode()).hexdigest()[:24]
        directory = self.data_dir / 'report-task-state' / key
        if directory.resolve() != directory:
            raise DatabaseConfigurationError('业务任务目录指向了其他位置，请先核对。')
        return directory


def database_settings():
    mode = os.environ.get('JIAHE_DATABASE_MODE', 'production')
    url = parse_url(os.environ.get('DATABASE_URL'))
    data_dir = Path(os.environ.get('DATA_DIR') or LIVE_FILES).resolve()
    if mode == 'production':
        if (url.get_backend_name() != 'mysql' or not url.database or not url.host or url.database.lower().endswith('_qa')
                or os.environ.get('JIAHE_TEST_ROOT') or data_dir.is_relative_to(INCIDENT_FILES.resolve())):
            raise DatabaseConfigurationError('正常运行需要明确的业务 MySQL，测试库和事故目录不可用于正常运行。')
    elif mode == 'test':
        raw_root = os.environ.get('JIAHE_TEST_ROOT')
        if not raw_root:
            raise DatabaseConfigurationError('缺少已登记的专用测试目录。')
        try:
            root = test_root(Path(raw_root))
            marker = (root / TEST_MARKER).read_text(encoding='ascii')
        except (OSError, UnicodeError):
            raise DatabaseConfigurationError('无法验证测试目录或连接目标。') from None
        if data_dir != root / 'files' or marker != target_digest(url):
            raise DatabaseConfigurationError('测试数据库或档案路径与登记的目标不一致。')
        if url.get_backend_name() == 'sqlite':
            path = Path(url.database or '').resolve()
            if url.query or not url.database or path.parent != root:
                raise DatabaseConfigurationError('SQLite 测试库必须是专用临时目录内的文件。')
            reject_quarantined_sqlite(path)
            url = url.set(database=str(path))
        else:
            test_mysql(url)
    else:
        raise DatabaseConfigurationError('JIAHE_DATABASE_MODE 只能是 production 或 test。')
    return DatabaseSettings(url, data_dir, mode)


def configured_engine(settings):
    engine = create_engine(settings.url, pool_pre_ping=True, hide_parameters=True)
    if settings.mode == 'test':
        atexit.register(engine.dispose)

    @event.listens_for(engine, 'connect')
    def check_connection(connection, _):
        cursor = connection.cursor()
        try:
            if settings.url.get_backend_name() == 'sqlite':
                cursor.execute('PRAGMA database_list')
                target = next((row[2] for row in cursor.fetchall() if row[1] == 'main'), None)
                valid = bool(target and Path(target).resolve() == Path(settings.url.database))
            else:
                cursor.execute('SELECT DATABASE()')
                valid = cursor.fetchone()[0] == settings.url.database
        finally:
            cursor.close()
        if not valid:
            connection.close()
            raise DatabaseConfigurationError('实际数据库连接与配置的目标不符，已停止。')
    return engine
