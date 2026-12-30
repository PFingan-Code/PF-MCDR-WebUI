"""PIM 内部状态的 SQLite 存储层。

只用标准库 sqlite3 直接访问 WebUI 共享数据库，不依赖 guguwebui.*。
数据库位置由 MCDR 配置根定位：<config>/guguwebui/guguwebui.sqlite3。
表统一使用 pim_ 前缀；WAL + busy_timeout + 短事务（写事务 BEGIN IMMEDIATE）。
"""

import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .inventory import is_link

SCHEMA_VERSION = 1
BUSY_TIMEOUT_MS = 30000
RETRY_TIMEOUT = 30.0
RETRY_INTERVAL = 0.02

_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS pim_meta (
        meta_key TEXT PRIMARY KEY,
        meta_value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS pim_provenance (
        plugin_id TEXT NOT NULL,
        version TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        recorded_at INTEGER NOT NULL,
        PRIMARY KEY (plugin_id, version, sha256)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pim_provenance_recorded_at "
    "ON pim_provenance(recorded_at)",
    """CREATE TABLE IF NOT EXISTS pim_bindings (
        plugin_id TEXT NOT NULL,
        version TEXT NOT NULL,
        sha256 TEXT NOT NULL,
        repo_id TEXT NOT NULL,
        bound_at INTEGER NOT NULL,
        bound_by TEXT NOT NULL,
        PRIMARY KEY (plugin_id, version, sha256)
    )""",
    """CREATE TABLE IF NOT EXISTS pim_plans (
        plan_id TEXT PRIMARY KEY,
        plan_json TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pim_plans_created_at ON pim_plans(created_at)",
    """CREATE TABLE IF NOT EXISTS pim_idempotency (
        idempotency_key TEXT PRIMARY KEY,
        request_digest TEXT NOT NULL,
        acceptance_json TEXT NOT NULL,
        accepted_at INTEGER NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_pim_idempotency_accepted_at "
    "ON pim_idempotency(accepted_at)",
    """CREATE TABLE IF NOT EXISTS pim_tasks (
        task_id TEXT PRIMARY KEY,
        snapshot_json TEXT NOT NULL,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        started_at INTEGER NOT NULL,
        finished_at INTEGER,
        stage TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS pim_task_events (
        task_id TEXT NOT NULL,
        seq INTEGER NOT NULL,
        event_json TEXT NOT NULL,
        PRIMARY KEY (task_id, seq)
    )""",
    """CREATE TABLE IF NOT EXISTS pim_transactions (
        tx_id TEXT PRIMARY KEY,
        tx_json TEXT NOT NULL,
        state TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS pim_writer (
        writer_id INTEGER PRIMARY KEY CHECK (writer_id = 1),
        generation INTEGER NOT NULL,
        instance_id TEXT NOT NULL,
        provider TEXT,
        server_id TEXT NOT NULL,
        updated_at INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS pim_protection (
        plugin_id TEXT PRIMARY KEY
    )""",
    """CREATE TABLE IF NOT EXISTS pim_authorizations (
        plugin_id TEXT PRIMARY KEY,
        token_sha256 TEXT NOT NULL,
        permissions_json TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS pim_catalogue_cache (
        cache_key TEXT PRIMARY KEY,
        repo_id TEXT NOT NULL,
        repo_key BLOB NOT NULL,
        fetched_at INTEGER NOT NULL,
        checksum TEXT NOT NULL,
        payload BLOB NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS pim_github_cache (
        cache_key TEXT PRIMARY KEY,
        fetched_at INTEGER NOT NULL,
        saved_at INTEGER NOT NULL,
        ok INTEGER NOT NULL,
        result_json TEXT,
        error TEXT
    )""",
)


class PimStateError(ValueError):
    def __init__(self, code='state_unavailable'):
        self.code = code
        super().__init__(code)


def database_path(root):
    root = Path(root)
    if root.name == 'v2' and root.parent.name == 'pim_helper':
        return root.parents[1] / 'guguwebui' / 'guguwebui.sqlite3'
    return root / 'guguwebui.sqlite3'


def _is_busy(exc):
    text = str(exc).lower()
    return 'locked' in text or 'busy' in text


def _open(db_path):
    conn = sqlite3.connect(str(db_path), timeout=BUSY_TIMEOUT_MS / 1000.0,
                           isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA busy_timeout={}'.format(BUSY_TIMEOUT_MS))
    return conn


def get_meta(conn, key, default=None):
    row = conn.execute('SELECT meta_value FROM pim_meta WHERE meta_key=?', (key,)).fetchone()
    return row[0] if row is not None else default


def set_meta(conn, key, value):
    conn.execute(
        'INSERT INTO pim_meta(meta_key, meta_value) VALUES(?, ?) '
        'ON CONFLICT(meta_key) DO UPDATE SET meta_value=excluded.meta_value',
        (key, str(value)),
    )


def domain_version(conn, domain):
    value = get_meta(conn, 'version:{}'.format(domain), '1')
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def ensure_domain_version(conn, domain, version):
    conn.execute(
        'INSERT OR IGNORE INTO pim_meta(meta_key, meta_value) VALUES(?, ?)',
        ('version:{}'.format(domain), str(version)),
    )


def schema_version(conn):
    value = get_meta(conn, 'schema_version', str(SCHEMA_VERSION))
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_read_only(conn, domain, current_version):
    schema = schema_version(conn)
    if schema is None or schema > SCHEMA_VERSION:
        return True
    version = domain_version(conn, domain)
    return version is None or version > current_version


def get_revision(conn, domain):
    value = get_meta(conn, 'revision:{}'.format(domain), '0')
    try:
        return int(value)
    except (TypeError, ValueError):
        return -1


def bump_revision(conn, domain):
    current = get_revision(conn, domain)
    if current < 0:
        current = 0
    set_meta(conn, 'revision:{}'.format(domain), current + 1)


class PimDatabase:
    def __init__(self, root=None, *, db_path=None, timeout=RETRY_TIMEOUT):
        if db_path is None:
            if root is None:
                raise PimStateError('state_unavailable')
            db_path = database_path(root)
        self.db_path = Path(db_path)
        self.timeout = timeout
        self._lock = threading.Lock()
        self._ready = False
        self._ensure()

    def _ensure(self):
        if self._ready and self.db_path.exists():
            return
        with self._lock:
            if self._ready and self.db_path.exists():
                return
            parent = self.db_path.parent
            try:
                parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                if not parent.is_dir():
                    raise PimStateError('state_unavailable')
                try:
                    if is_link(self.db_path) or not self.db_path.is_file():
                        raise PimStateError('state_unavailable')
                except FileNotFoundError:
                    pass
            except PimStateError:
                raise
            except (OSError, ValueError):
                raise PimStateError('state_unavailable') from None
            try:
                self._initialize()
            except PimStateError:
                raise
            except sqlite3.Error:
                raise PimStateError('state_unavailable') from None
            self._ready = True

    def _retry(self, fn):
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                return fn()
            except sqlite3.OperationalError as exc:
                if not _is_busy(exc) or time.monotonic() >= deadline:
                    raise
                time.sleep(RETRY_INTERVAL)

    def _initialize(self):
        conn = _open(self.db_path)
        try:
            self._retry(lambda: conn.execute('PRAGMA journal_mode=WAL').fetchone())

            def setup():
                conn.execute('BEGIN IMMEDIATE')
                try:
                    for statement in _SCHEMA_STATEMENTS:
                        conn.execute(statement)
                    row = conn.execute(
                        "SELECT meta_value FROM pim_meta WHERE meta_key='schema_version'"
                    ).fetchone()
                    if row is None:
                        conn.execute(
                            "INSERT INTO pim_meta(meta_key, meta_value) "
                            "VALUES('schema_version', ?)",
                            (str(SCHEMA_VERSION),),
                        )
                    else:
                        try:
                            version = int(row[0])
                        except (TypeError, ValueError):
                            version = None
                        if version is not None and version < SCHEMA_VERSION:
                            self._upgrade(conn, version)
                            conn.execute(
                                "UPDATE pim_meta SET meta_value=? "
                                "WHERE meta_key='schema_version'",
                                (str(SCHEMA_VERSION),),
                            )
                    conn.execute('COMMIT')
                except BaseException:
                    try:
                        conn.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
                    raise

            self._retry(setup)
        finally:
            conn.close()

    def _upgrade(self, conn, from_version):
        # 目前只有 schema 1；后续升级在此按版本递增执行。
        if from_version < 1:
            return

    def connect(self):
        self._ensure()
        try:
            conn = _open(self.db_path)
            conn.execute('PRAGMA synchronous=FULL')
            return conn
        except sqlite3.Error:
            raise PimStateError('state_unavailable') from None

    @contextmanager
    def read(self):
        conn = self.connect()
        try:
            conn.execute('BEGIN')
            yield conn
            conn.execute('COMMIT')
        except BaseException:
            try:
                conn.execute('ROLLBACK')
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def run_write(self, fn, *, timeout=None):
        self._ensure()
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PimStateError('state_unavailable')
            try:
                conn = _open(self.db_path)
            except sqlite3.Error:
                raise PimStateError('state_unavailable') from None
            try:
                conn.execute('PRAGMA busy_timeout={}'.format(
                    max(1, int(min(BUSY_TIMEOUT_MS, remaining * 1000)))))
                try:
                    conn.execute('BEGIN IMMEDIATE')
                except sqlite3.OperationalError as exc:
                    if not _is_busy(exc) or time.monotonic() >= deadline:
                        raise PimStateError('state_unavailable') from exc
                    time.sleep(RETRY_INTERVAL)
                    continue
                try:
                    result = fn(conn)
                    conn.execute('COMMIT')
                    return result
                except BaseException:
                    try:
                        conn.execute('ROLLBACK')
                    except sqlite3.Error:
                        pass
                    raise
            except sqlite3.OperationalError as exc:
                if _is_busy(exc) and time.monotonic() < deadline:
                    time.sleep(RETRY_INTERVAL)
                    continue
                raise PimStateError('state_unavailable') from exc
            except sqlite3.Error as exc:
                raise PimStateError('state_unavailable') from exc
            finally:
                conn.close()
