"""管理员手动来源绑定。绑定按当前文件版本与指纹保存，文件变化或版本变化即不再匹配。"""

import re
import sqlite3
import threading
from pathlib import Path

from .contract import PLUGIN_ID_PATTERN, REPO_ID_PATTERN
from .inventory import is_link
from .state_db import (PimDatabase, PimStateError, bump_revision, ensure_domain_version,
                       is_read_only)

_MAX_BYTES = 2 << 20
_MAX_RECORDS = 4096
BINDING_VERSION = 1
_VERSION = re.compile(r'[0-9A-Za-z.+_-]{1,128}')
_SHA256 = re.compile('[a-f0-9]{64}')


def _valid_text(value, pattern, limit):
    return isinstance(value, str) and len(value) <= limit and pattern.fullmatch(value) is not None


def _valid_bound_by(value):
    return isinstance(value, str) and 1 <= len(value) <= 128 and value.isprintable()


class BindingStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._db = None

    def _database(self):
        if self._db is None:
            self._db = PimDatabase(self.root)
        return self._db

    def list(self, plugin_id=None):
        if plugin_id is not None and not _valid_text(plugin_id, PLUGIN_ID_PATTERN, 64):
            return []
        with self._lock:
            try:
                with self._database().read() as conn:
                    if is_read_only(conn, 'binding', BINDING_VERSION):
                        return []
                    if plugin_id is None:
                        rows = conn.execute(
                            'SELECT plugin_id, version, sha256, repo_id, bound_at, bound_by '
                            'FROM pim_bindings ORDER BY plugin_id, version, sha256').fetchall()
                    else:
                        rows = conn.execute(
                            'SELECT plugin_id, version, sha256, repo_id, bound_at, bound_by '
                            'FROM pim_bindings WHERE plugin_id=? ORDER BY version, sha256',
                            (plugin_id,)).fetchall()
            except (PimStateError, sqlite3.Error, OSError, ValueError):
                return []
        result = []
        for row in rows:
            if not (_valid_text(row[0], PLUGIN_ID_PATTERN, 64)
                    and _valid_text(row[1], _VERSION, 128)
                    and _valid_text(row[2], _SHA256, 64)
                    and _valid_text(row[3], REPO_ID_PATTERN, 48)
                    and type(row[4]) is int and row[4] >= 0
                    and _valid_bound_by(row[5])):
                continue
            result.append({
                'plugin_id': row[0], 'version': row[1], 'sha256': row[2],
                'repo_id': row[3], 'bound_at': row[4], 'bound_by': row[5],
            })
        return result

    def get(self, plugin_id, version, sha256):
        if not (isinstance(plugin_id, str) and isinstance(version, str) and isinstance(sha256, str)):
            return None
        with self._lock:
            try:
                with self._database().read() as conn:
                    if is_read_only(conn, 'binding', BINDING_VERSION):
                        return None
                    row = conn.execute(
                        'SELECT repo_id FROM pim_bindings '
                        'WHERE plugin_id=? AND version=? AND sha256=?',
                        (plugin_id, version, sha256)).fetchone()
            except (PimStateError, sqlite3.Error, OSError, ValueError):
                return None
        if row is None:
            return None
        repo_id = row[0]
        if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id):
            return None
        return repo_id

    def bind(self, plugin_id, version, sha256, repo_id, bound_by, *, bound_at=0):
        if not (_valid_text(plugin_id, PLUGIN_ID_PATTERN, 64)
                and _valid_text(version, _VERSION, 128)
                and _valid_text(sha256, _SHA256, 64)
                and _valid_text(repo_id, REPO_ID_PATTERN, 48)
                and _valid_bound_by(bound_by)
                and type(bound_at) is int and bound_at >= 0):
            raise ValueError('binding_invalid')
        if not self.root.is_dir():
            try:
                self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
            except OSError:
                raise OSError('missing_state_directory') from None
        try:
            if is_link(self.root) or not self.root.is_dir():
                raise OSError('missing_state_directory')
        except FileNotFoundError:
            raise OSError('missing_state_directory') from None
        with self._lock:
            try:
                db = self._database()
            except PimStateError:
                raise OSError('state_unavailable') from None

            def action(conn):
                if is_read_only(conn, 'binding', BINDING_VERSION):
                    raise ValueError('state_version_unsupported')
                conn.execute(
                    'INSERT INTO pim_bindings(plugin_id, version, sha256, repo_id, bound_at, bound_by) '
                    'VALUES(?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(plugin_id, version, sha256) DO UPDATE SET '
                    'repo_id=excluded.repo_id, bound_at=excluded.bound_at, '
                    'bound_by=excluded.bound_by',
                    (plugin_id, version, sha256, repo_id, bound_at, bound_by),
                )
                # 同一插件只保留当前文件对应的绑定，避免旧指纹在回滚后重新生效。
                conn.execute(
                    'DELETE FROM pim_bindings WHERE plugin_id=? AND NOT '
                    '(version=? AND sha256=?)',
                    (plugin_id, version, sha256),
                )
                count = conn.execute('SELECT COUNT(*) FROM pim_bindings').fetchone()[0]
                if count > _MAX_RECORDS:
                    conn.execute(
                        'DELETE FROM pim_bindings WHERE rowid IN ('
                        'SELECT rowid FROM pim_bindings '
                        'ORDER BY bound_at ASC, rowid ASC LIMIT ?)',
                        (count - _MAX_RECORDS,),
                    )
                size = conn.execute(
                    'SELECT COALESCE(SUM(length(plugin_id) + length(version) + length(sha256) '
                    '+ length(repo_id) + length(bound_by) '
                    '+ length(CAST(bound_at AS TEXT)) + 16), 0) FROM pim_bindings'
                ).fetchone()[0]
                if size > _MAX_BYTES:
                    raise ValueError('binding_limit')
                ensure_domain_version(conn, 'binding', BINDING_VERSION)
                bump_revision(conn, 'binding')

            try:
                db.run_write(action)
            except PimStateError:
                raise OSError('state_unavailable') from None
            except (ValueError, OSError):
                raise
            except sqlite3.Error:
                raise OSError('state_unavailable') from None

    def unbind(self, plugin_id):
        if not _valid_text(plugin_id, PLUGIN_ID_PATTERN, 64):
            raise ValueError('binding_invalid')
        if not self.root.is_dir():
            return 0
        with self._lock:
            try:
                db = self._database()
            except PimStateError:
                raise OSError('state_unavailable') from None

            def action(conn):
                if is_read_only(conn, 'binding', BINDING_VERSION):
                    raise ValueError('state_version_unsupported')
                cursor = conn.execute('DELETE FROM pim_bindings WHERE plugin_id=?', (plugin_id,))
                removed = cursor.rowcount if isinstance(cursor.rowcount, int) and cursor.rowcount >= 0 else 0
                if removed:
                    ensure_domain_version(conn, 'binding', BINDING_VERSION)
                    bump_revision(conn, 'binding')
                return removed

            try:
                return db.run_write(action)
            except PimStateError:
                raise OSError('state_unavailable') from None
            except (ValueError, OSError):
                raise
            except sqlite3.Error:
                raise OSError('state_unavailable') from None
