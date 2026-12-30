"""GitHub Release 摘要解析：受控仓库地址、明确匹配、正负缓存与限流错误。"""

import json
import os
import re
import sqlite3
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

from .contract import VERSION_PATTERN
from .inventory import is_link
from .state_db import (PimDatabase, PimStateError, bump_revision, ensure_domain_version,
                       is_read_only)
from .transport import ResponseStatusError, fetch_index

API_LIMIT = 2 << 20
MAX_ARTIFACT_SIZE = 64 << 20
CACHE_VERSION = 1
MAX_CACHE_BYTES = 65536
MAX_CACHE_ENTRIES = 256
POSITIVE_TTL = 6 * 3600
NEGATIVE_TTL = 600
RATE_LIMIT_TTL = 300
TRANSIENT_NEGATIVE_TTL = 60
_OWNER = re.compile(r'[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})')
_REPO = re.compile(r'[A-Za-z0-9_.-]{1,100}')
_GITHUB_REPO = re.compile(
    r'https://github\.com/([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/([A-Za-z0-9_.-]{1,100})')
_TRANSIENT_ERRORS = frozenset({'github_rate_limited', 'github_unavailable'})
_CACHEABLE_ERRORS = frozenset({
    'github_repo_invalid', 'github_version_invalid', 'github_repo_not_found',
    'github_release_not_found', 'github_release_ambiguous', 'github_asset_not_found',
    'github_asset_ambiguous', 'github_digest_missing', 'github_rate_limited',
    'github_unavailable',
})
_RESULT_FIELDS = frozenset({
    'owner', 'repo', 'version', 'tag', 'asset_name', 'sha256', 'size', 'download_url',
})


class GitHubReleaseError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def parse_repository_url(url):
    if not isinstance(url, str) or len(url) > 300:
        raise GitHubReleaseError('github_repo_invalid')
    match = _GITHUB_REPO.fullmatch(url)
    if not match:
        raise GitHubReleaseError('github_repo_invalid')
    owner, repo = match.group(1), match.group(2)
    if repo in ('.', '..') or not _OWNER.fullmatch(owner) or not _REPO.fullmatch(repo):
        raise GitHubReleaseError('github_repo_invalid')
    return owner, repo


def is_github_repository_url(url):
    try:
        parse_repository_url(url)
    except GitHubReleaseError:
        return False
    return True


def _download_url(owner, repo, tag, asset_name):
    return (f'https://github.com/{quote(owner, safe="")}/{quote(repo, safe="")}'
            f'/releases/download/{quote(tag, safe="")}/{quote(asset_name, safe="")}')


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('ambiguous_fields')
    return result


def _asset_candidate(asset):
    if not isinstance(asset, Mapping):
        return None
    name = asset.get('name')
    if (not isinstance(name, str) or not 1 <= len(name) <= 200 or not name.isprintable()
            or any(char in name for char in '/\\?#')):
        return None
    lower = name.lower()
    if not (lower.endswith('.mcdr') or lower.endswith('.zip')):
        return None
    return asset


def parse_releases(payload, owner, repo, version):
    if not isinstance(payload, (bytes, bytearray)) or len(payload) > API_LIMIT:
        raise GitHubReleaseError('github_unavailable')
    try:
        raw = json.loads(bytes(payload).decode('utf8'), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError):
        raise GitHubReleaseError('github_unavailable') from None
    if not isinstance(raw, list) or len(raw) > 200:
        raise GitHubReleaseError('github_unavailable')
    if any(not isinstance(release, Mapping) for release in raw):
        raise GitHubReleaseError('github_unavailable')
    matches = []
    for release in raw:
        if release.get('draft') is True:
            continue
        tag = release.get('tag_name')
        if isinstance(tag, str) and tag in (version, 'v' + version):
            matches.append((tag, release))
    if not matches:
        raise GitHubReleaseError('github_release_not_found')
    if len(matches) > 1:
        raise GitHubReleaseError('github_release_ambiguous')
    tag, release = matches[0]
    assets = release.get('assets')
    if not isinstance(assets, list):
        assets = []
    candidates = [item for item in (_asset_candidate(asset) for asset in assets) if item is not None]
    if not candidates:
        raise GitHubReleaseError('github_asset_not_found')
    if len(candidates) > 1:
        raise GitHubReleaseError('github_asset_ambiguous')
    asset = candidates[0]
    name = asset['name']
    size = asset.get('size')
    if type(size) is not int or size < 0 or size > MAX_ARTIFACT_SIZE:
        raise GitHubReleaseError('github_unavailable')
    digest = asset.get('digest')
    if not isinstance(digest, str) or not re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest):
        raise GitHubReleaseError('github_digest_missing')
    return {
        'owner': owner, 'repo': repo, 'version': version, 'tag': tag,
        'asset_name': name, 'sha256': digest[7:].lower(), 'size': size,
        'download_url': _download_url(owner, repo, tag, name),
    }


def _valid_result(value, key):
    if not isinstance(value, Mapping) or set(value) != _RESULT_FIELDS:
        return False
    owner, repo, version = value.get('owner'), value.get('repo'), value.get('version')
    tag, name = value.get('tag'), value.get('asset_name')
    if (not isinstance(owner, str) or not _OWNER.fullmatch(owner)
            or not isinstance(repo, str) or not _REPO.fullmatch(repo) or repo in ('.', '..')
            or not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version)
            or key != f'{owner.lower()}/{repo.lower()}@{version}'
            or not isinstance(tag, str) or tag not in (version, 'v' + version)
            or not isinstance(name, str) or not 1 <= len(name) <= 200 or not name.isprintable()
            or any(char in name for char in '/\\?#')
            or not name.lower().endswith(('.mcdr', '.zip'))):
        return False
    digest = value.get('sha256')
    size = value.get('size')
    if (not isinstance(digest, str) or not re.fullmatch(r'[a-f0-9]{64}', digest)
            or type(size) is not int or not 0 <= size <= MAX_ARTIFACT_SIZE):
        return False
    return value.get('download_url') == _download_url(owner, repo, tag, name)


def _ensure_cache_dir(path):
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('unsafe_directory')
    if not path.parent.is_dir():
        if path.parent == path:
            raise ValueError('unsafe_directory')
        _ensure_cache_dir(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    if is_link(path) or not path.is_dir():
        raise ValueError('unsafe_directory')


@contextmanager
def _file_lock(path):
    try:
        if is_link(path):
            raise ValueError('unsafe_file')
    except FileNotFoundError:
        pass
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            deadline = time.monotonic() + 5
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('cache_busy') from None
                    time.sleep(0.02)
        yield
    finally:
        os.close(fd)


def _default_fetch(url, limit):
    return fetch_index(url, limit, timeout=10.0, allow_query=True)


class GitHubReleaseResolver:
    def __init__(self, root, *, fetch=None, clock=time.time, positive_ttl=POSITIVE_TTL,
                 negative_ttl=NEGATIVE_TTL, rate_limit_ttl=RATE_LIMIT_TTL,
                 transient_negative_ttl=TRANSIENT_NEGATIVE_TTL,
                 max_entries=MAX_CACHE_ENTRIES):
        self.root = Path(root)
        self._fetch = fetch or _default_fetch
        self._clock = clock
        self.positive_ttl = positive_ttl
        self.negative_ttl = negative_ttl
        self.rate_limit_ttl = rate_limit_ttl
        self.transient_negative_ttl = transient_negative_ttl
        self.max_entries = max_entries
        self._lock = threading.Lock()
        self._db = None

    def _database(self):
        if self._db is None:
            state_root = self.root
            if state_root.name == 'github' and state_root.parent.name == 'cache':
                state_root = state_root.parents[1]
            elif state_root.name == 'cache':
                state_root = state_root.parent
            self._db = PimDatabase(state_root)
        return self._db

    def _load_entry(self, key):
        try:
            db = self._database()
            with db.read() as conn:
                if is_read_only(conn, 'github', CACHE_VERSION):
                    return None
                row = conn.execute(
                    'SELECT fetched_at, ok, result_json, error FROM pim_github_cache '
                    'WHERE cache_key=?', (key,)).fetchone()
        except (PimStateError, sqlite3.Error, OSError):
            return None
        if row is None:
            return None
        try:
            fetched_at = row['fetched_at']
            ok = row['ok']
            result_text = row['result_json']
            error = row['error']
            if (type(fetched_at) is not int or fetched_at < 0 or ok not in (0, 1)):
                return None
            if result_text is not None and not isinstance(result_text, str):
                return None
            if error is not None and not isinstance(error, str):
                return None
            raw = {'version': CACHE_VERSION, 'key': key, 'fetched_at': fetched_at,
                   'ok': bool(ok), 'result': None, 'error': error}
            if raw['ok']:
                if error is not None or result_text is None:
                    return None
                result = json.loads(result_text, object_pairs_hook=_unique_object)
                if not _valid_result(result, key):
                    return None
                raw['result'] = result
            elif result_text is not None or error not in _CACHEABLE_ERRORS:
                return None
            encoded = json.dumps(raw, ensure_ascii=True, separators=(',', ':'))
            if len(encoded) > MAX_CACHE_BYTES:
                return None
            return raw
        except (ValueError, TypeError, UnicodeDecodeError):
            return None

    def _negative_ttl(self, error):
        if error == 'github_rate_limited':
            return self.rate_limit_ttl
        if error in _TRANSIENT_ERRORS:
            return self.transient_negative_ttl
        return self.negative_ttl

    def _fresh(self, entry, now):
        age = now - entry['fetched_at']
        if age < 0:
            return False
        if entry['ok']:
            return age < self.positive_ttl
        return age < self._negative_ttl(entry['error'])

    def _save_entry(self, key, entry):
        data = json.dumps(entry, ensure_ascii=True, separators=(',', ':')).encode()
        if len(data) > MAX_CACHE_BYTES:
            return
        result_json = None
        if entry['ok']:
            result_json = json.dumps(entry['result'], ensure_ascii=True, separators=(',', ':'))
        saved_at = int(self._clock())
        try:
            db = self._database()

            def action(conn):
                if is_read_only(conn, 'github', CACHE_VERSION):
                    return
                conn.execute(
                    'INSERT INTO pim_github_cache(cache_key, fetched_at, saved_at, ok, '
                    'result_json, error) VALUES(?, ?, ?, ?, ?, ?) '
                    'ON CONFLICT(cache_key) DO UPDATE SET fetched_at=excluded.fetched_at, '
                    'saved_at=excluded.saved_at, ok=excluded.ok, '
                    'result_json=excluded.result_json, error=excluded.error',
                    (key, entry['fetched_at'], saved_at, 1 if entry['ok'] else 0,
                     result_json, entry['error']),
                )
                ensure_domain_version(conn, 'github', CACHE_VERSION)
                bump_revision(conn, 'github')
                count = conn.execute('SELECT COUNT(*) FROM pim_github_cache').fetchone()[0]
                if count > self.max_entries:
                    conn.execute(
                        'DELETE FROM pim_github_cache WHERE cache_key IN ('
                        'SELECT cache_key FROM pim_github_cache '
                        'ORDER BY saved_at ASC, rowid ASC LIMIT ?)',
                        (count - self.max_entries,),
                    )

            db.run_write(action)
        except (PimStateError, sqlite3.Error, OSError, ValueError):
            pass

    def _fetch_result(self, owner, repo, version):
        url = f'https://api.github.com/repos/{owner}/{repo}/releases?per_page=100'
        try:
            payload = self._fetch(url, API_LIMIT)
        except GitHubReleaseError:
            raise
        except ResponseStatusError as exc:
            if exc.status in (403, 429):
                raise GitHubReleaseError('github_rate_limited') from None
            if exc.status == 404:
                raise GitHubReleaseError('github_repo_not_found') from None
            raise GitHubReleaseError('github_unavailable') from None
        except (TimeoutError, OSError, ValueError):
            raise GitHubReleaseError('github_unavailable') from None
        return parse_releases(payload, owner, repo, version)

    def _resolve_locked(self, owner, repo, version, key):
        now = int(self._clock())
        entry = self._load_entry(key)
        if entry is not None and self._fresh(entry, now):
            if entry['ok']:
                return dict(entry['result'])
            raise GitHubReleaseError(entry['error'])
        try:
            result = self._fetch_result(owner, repo, version)
        except GitHubReleaseError as exc:
            if exc.code in _TRANSIENT_ERRORS and entry is not None and entry['ok']:
                return dict(entry['result'])
            self._save_entry(key, {'version': CACHE_VERSION, 'key': key,
                                   'fetched_at': int(self._clock()), 'ok': False,
                                   'result': None, 'error': exc.code})
            raise
        self._save_entry(key, {'version': CACHE_VERSION, 'key': key,
                               'fetched_at': int(self._clock()), 'ok': True,
                               'result': result, 'error': None})
        return dict(result)

    def resolve(self, repository_url, version):
        owner, repo = parse_repository_url(repository_url)
        if not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version):
            raise GitHubReleaseError('github_version_invalid')
        key = f'{owner.lower()}/{repo.lower()}@{version}'
        with self._lock:
            try:
                _ensure_cache_dir(self.root)
                with _file_lock(self.root / 'github.lock'):
                    return self._resolve_locked(owner, repo, version, key)
            except GitHubReleaseError:
                raise
            except (OSError, ValueError, sqlite3.Error):
                return self._fetch_result(owner, repo, version)
