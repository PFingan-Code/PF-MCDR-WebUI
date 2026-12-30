"""安装来源记录。只有执行器在提交成功后写入；清单按文件指纹读取，绝不按同名同版本猜测。"""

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
PROVENANCE_VERSION = 1
_VERSION = re.compile(r'[0-9A-Za-z.+_-]{1,128}')
_SHA256 = re.compile('[a-f0-9]{64}')


def _text(value, pattern, limit):
    return isinstance(value, str) and len(value) <= limit and pattern.fullmatch(value) is not None


class ProvenanceStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._lock = threading.Lock()
        self._db = None

    def _database(self):
        if self._db is None:
            self._db = PimDatabase(self.root)
        return self._db

    def source_of(self, plugin_id, version, fingerprint):
        if fingerprint is None or not isinstance(plugin_id, str) or not isinstance(version, str):
            return None
        with self._lock:
            try:
                with self._database().read() as conn:
                    if is_read_only(conn, 'provenance', PROVENANCE_VERSION):
                        return None
                    row = conn.execute(
                        'SELECT repo_id FROM pim_provenance '
                        'WHERE plugin_id=? AND version=? AND sha256=?',
                        (plugin_id, version, fingerprint),
                    ).fetchone()
            except (PimStateError, sqlite3.Error, OSError, ValueError):
                return None
        if row is None:
            return None
        repo_id = row[0]
        if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id):
            return None
        return repo_id

    def record(self, plugin_id, version, sha256, repo_id, *, recorded_at=0):
        """执行器提交后调用。同一插件旧内容记录保留，不据此推断未记录副本。"""
        if not (_text(plugin_id, PLUGIN_ID_PATTERN, 64) and _text(version, _VERSION, 128)
                and _text(sha256, _SHA256, 64) and _text(repo_id, REPO_ID_PATTERN, 48)
                and type(recorded_at) is int and recorded_at >= 0):
            raise ValueError('invalid_provenance')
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
                if is_read_only(conn, 'provenance', PROVENANCE_VERSION):
                    raise ValueError('state_version_unsupported')
                conn.execute(
                    'INSERT INTO pim_provenance(plugin_id, version, sha256, repo_id, recorded_at) '
                    'VALUES(?, ?, ?, ?, ?) '
                    'ON CONFLICT(plugin_id, version, sha256) DO UPDATE SET '
                    'repo_id=excluded.repo_id, recorded_at=excluded.recorded_at',
                    (plugin_id, version, sha256, repo_id, recorded_at),
                )
                count = conn.execute('SELECT COUNT(*) FROM pim_provenance').fetchone()[0]
                if count > _MAX_RECORDS:
                    conn.execute(
                        'DELETE FROM pim_provenance WHERE rowid IN ('
                        'SELECT rowid FROM pim_provenance '
                        'ORDER BY recorded_at ASC, rowid ASC LIMIT ?)',
                        (count - _MAX_RECORDS,),
                    )
                size = conn.execute(
                    'SELECT COALESCE(SUM(length(plugin_id) + length(version) + length(sha256) '
                    '+ length(repo_id) + length(CAST(recorded_at AS TEXT)) + 16), 0) '
                    'FROM pim_provenance'
                ).fetchone()[0]
                if size > _MAX_BYTES:
                    raise ValueError('provenance_limit')
                ensure_domain_version(conn, 'provenance', PROVENANCE_VERSION)
                bump_revision(conn, 'provenance')

            try:
                db.run_write(action)
            except PimStateError:
                raise OSError('state_unavailable') from None
            except (ValueError, OSError):
                raise
            except sqlite3.Error:
                raise OSError('state_unavailable') from None
