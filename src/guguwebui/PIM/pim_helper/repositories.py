"""仓库来源来自 WebUI 旧配置（config.json），缓存与账户库、旧插件配置分离。"""

import hashlib
import http.client
import json
import os
import re
import sqlite3
import struct
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from mcdreforged.api.all import Version

from .catalogue import CatalogueCache, Releases, _unique_object
from .contract import PLUGIN_ID_PATTERN
from .github_releases import GitHubReleaseError, GitHubReleaseResolver, is_github_repository_url
from .inventory import is_link
from .state_db import (PimDatabase, PimStateError, bump_revision, ensure_domain_version,
                       is_read_only)
from .transport import fetch_artifact, fetch_index, index_url

DEFAULT_OFFICIAL_URL = 'https://api.mcdreforged.com/catalogue/everything_slim.json.xz'
DEFAULT_PF_URL = 'https://pfingan-code.github.io/PluginCatalogue/plugins.json'
_MAX_WEBUI_CONFIG_BYTES = 256 * 1024


@dataclass(frozen=True)
class Repository:
    repo_id: str
    name: str
    url: str
    allow_install: bool = True

    @property
    def key(self):
        identity = json.dumps([self.repo_id, self.url, self.allow_install]).encode()
        return hashlib.sha256(identity).digest()


def _directory(path):
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('unsafe_directory')
    if not path.parent.is_dir():
        if path.parent == path:
            raise ValueError('unsafe_directory')
        _directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    if is_link(path) or not path.is_dir():
        raise ValueError('unsafe_directory')


def _file(path):
    try:
        if is_link(path) or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError('unsafe_file')
    except FileNotFoundError:
        return False
    return True


def read_webui_config(path):
    if path is None:
        return {}
    path = Path(path)
    try:
        if not path.exists():
            return {}
        if is_link(path) or not path.is_file() or path.stat().st_size > _MAX_WEBUI_CONFIG_BYTES:
            raise ValueError('repository_config_invalid')
        raw = path.read_bytes()
        if len(raw) > _MAX_WEBUI_CONFIG_BYTES:
            raise ValueError('repository_config_invalid')
        data = json.loads(raw, object_pairs_hook=_unique_object)
    except ValueError as exc:
        if str(exc) == 'repository_config_invalid':
            raise
        raise ValueError('repository_config_invalid') from None
    except (OSError, TypeError, UnicodeDecodeError):
        raise ValueError('repository_config_invalid') from None
    if not isinstance(data, Mapping):
        raise ValueError('repository_config_invalid')
    return dict(data)


def webui_config_path(server):
    if server is None or not hasattr(server, 'get_data_folder'):
        return None
    try:
        folder = Path(server.get_data_folder()).absolute()
    except Exception:
        return None
    if folder.name == 'guguwebui':
        return folder / 'config.json'
    return folder.parent / 'guguwebui' / 'config.json'


def config_loader_for_server(server):
    path = webui_config_path(server)
    return lambda: read_webui_config(path) if path is not None else {}


def _default_config_loader(root):
    root = Path(root)
    if root.name == 'v2' and root.parent.name == 'pim_helper':
        path = root.parents[1] / 'guguwebui' / 'config.json'
        return lambda: read_webui_config(path)
    return lambda: {}


def _display_name(value, fallback):
    if not isinstance(value, str):
        return fallback
    cleaned = ''.join(char for char in value.strip() if char.isprintable())
    if not cleaned or '://' in cleaned:
        return fallback
    return cleaned[:64]


def repository_entries(config=None):
    """按旧版 collect_repository_entries 的顺序与去重规则组装来源（官方、PF、自定义）。"""
    config = config if isinstance(config, Mapping) else {}
    raw = []
    seen = set()

    def add(url, name, is_official, is_loose):
        url = url.strip() if isinstance(url, str) else ''
        if not url or url in seen:
            return
        seen.add(url)
        raw.append((url, name, is_official, is_loose))

    configured = config.get('mcdr_plugins_url')
    official_url = (configured.strip() if isinstance(configured, str) and configured.strip()
                    else DEFAULT_OFFICIAL_URL)
    add(official_url, 'MCDReforged', True, False)
    add(DEFAULT_PF_URL, 'PF', False, True)
    repositories = config.get('repositories')
    if isinstance(repositories, list):
        for repo in repositories:
            if isinstance(repo, Mapping) and isinstance(repo.get('url'), str):
                name = repo.get('name')
                if not isinstance(name, str) or not name.strip():
                    name = None
                add(repo['url'], name, False, False)
    entries = []
    for url, name, is_official, is_loose in raw:
        try:
            index_url(url)
        except ValueError:
            continue
        if is_official:
            repo_id = 'official'
        elif is_loose:
            repo_id = 'pf'
        else:
            repo_id = 'custom-' + hashlib.sha256(url.encode('utf8')).hexdigest()[:12]
        entries.append({
            'repo_id': repo_id,
            'name': name,
            'display_name': _display_name(
                name, 'MCDReforged' if is_official else ('PF' if is_loose else 'Custom')),
            'url': url,
            'is_official': is_official,
            'is_loose': is_loose,
            'allow_install': True,
        })
    return entries


def _remove_source_cache(root, repo):
    directory = Path(root) / 'cache'
    writable = False
    try:
        db = PimDatabase(root)

        def action(conn):
            nonlocal writable
            if is_read_only(conn, 'catalogue', CATALOGUE_CACHE_VERSION):
                return
            conn.execute('DELETE FROM pim_catalogue_cache WHERE cache_key=?',
                         (repo.key.hex(),))
            bump_revision(conn, 'catalogue')
            writable = True

        db.run_write(action)
    except (PimStateError, sqlite3.Error, OSError, ValueError):
        pass
    if not writable:
        return
    for suffix in ('.idx', '.lock'):
        path = directory / (repo.key.hex() + suffix)
        try:
            if _file(path):
                path.unlink()
        except (OSError, ValueError):
            pass


@contextmanager
def _refresh_lock(path):
    """同一实例的两个包名不能靠 Python 模块锁互斥。关文件也释放系统锁。"""
    _file(path)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    try:
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            deadline = time.monotonic() + 11
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('cache_busy')
                    time.sleep(0.05)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Snapshot:
    fetched_at: int
    plugins: dict[str, Releases]


class ArtifactError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


# 摘要覆盖来源、时间及原始负载，只检测损坏，不代表发布者签名。
_HEADER = struct.Struct('>4s32sQ')
CATALOGUE_CACHE_VERSION = 1


class _SourceCache:
    def __init__(self, root, repo, parser):
        self.root = Path(root)
        self.cache_dir = self.root / 'cache'
        self.repo = repo
        self.parser = parser
        self.lock_path = self.cache_dir / (repo.key.hex() + '.lock')
        self.db = None
        self.lock = threading.Lock()
        self.snapshot = None
        self.stamp = None
        self.retry_at = 0

    def _database(self):
        if self.db is None:
            self.db = PimDatabase(self.root)
        return self.db

    def _load(self, now):
        try:
            db = self._database()
            with db.read() as conn:
                meta = conn.execute(
                    'SELECT repo_id, repo_key, fetched_at, checksum, length(payload) AS size '
                    'FROM pim_catalogue_cache WHERE cache_key=?',
                    (self.repo.key.hex(),),
                ).fetchone()
                if meta is None:
                    return
                key_raw = meta['repo_key']
                timestamp = meta['fetched_at']
                checksum = meta['checksum']
                size = meta['size']
                if (not isinstance(key_raw, (bytes, bytearray, memoryview))
                        or not isinstance(timestamp, int) or not isinstance(checksum, str)
                        or type(size) is not int or size < 0 or size > self.parser.max_input
                        or meta['repo_id'] != self.repo.repo_id):
                    raise ValueError('cache_mismatch')
                key = bytes(key_raw)
                if key != self.repo.key:
                    raise ValueError('cache_mismatch')
                stamp = (checksum, timestamp, size)
                if stamp == self.stamp and self.snapshot is not None:
                    return
                row = conn.execute(
                    'SELECT payload FROM pim_catalogue_cache WHERE cache_key=?',
                    (self.repo.key.hex(),),
                ).fetchone()
                if row is None or not isinstance(row['payload'],
                                                 (bytes, bytearray, memoryview)):
                    raise ValueError('cache_corrupt')
                payload = bytes(row['payload'])
        except (PimStateError, sqlite3.Error, OSError) as exc:
            raise ValueError('cache_unavailable') from exc
        if len(payload) != size:
            raise ValueError('cache_corrupt')
        header = _HEADER.pack(b'PIM3', key, timestamp)
        if checksum != hashlib.sha256(header + payload).hexdigest():
            raise ValueError('cache_corrupt')
        if timestamp > now:
            raise ValueError('cache_mismatch')
        plugins = self.parser.parse(self.repo.repo_id, payload)
        self.snapshot = Snapshot(timestamp, plugins)
        self.stamp = stamp
        self.retry_at = 0

    def _save(self, payload, timestamp):
        header = _HEADER.pack(b'PIM3', self.repo.key, timestamp)
        checksum = hashlib.sha256(header + payload).hexdigest()
        db = self._database()

        def action(conn):
            if is_read_only(conn, 'catalogue', CATALOGUE_CACHE_VERSION):
                raise ValueError('state_version_unsupported')
            conn.execute(
                'INSERT INTO pim_catalogue_cache(cache_key, repo_id, repo_key, fetched_at, '
                'checksum, payload) VALUES(?, ?, ?, ?, ?, ?) '
                'ON CONFLICT(cache_key) DO UPDATE SET repo_id=excluded.repo_id, '
                'repo_key=excluded.repo_key, fetched_at=excluded.fetched_at, '
                'checksum=excluded.checksum, payload=excluded.payload',
                (self.repo.key.hex(), self.repo.repo_id, self.repo.key, timestamp,
                 checksum, payload),
            )
            ensure_domain_version(conn, 'catalogue', CATALOGUE_CACHE_VERSION)
            bump_revision(conn, 'catalogue')

        db.run_write(action)
        self.stamp = (checksum, timestamp, len(payload))

    def read(self, fetch, clock, ttl):
        with self.lock:
            try:
                _directory(self.cache_dir)
                with _refresh_lock(self.lock_path):
                    now = int(clock())
                    try:
                        self._load(now)
                    except ValueError:
                        # 磁盘快照损坏时仍可尝试从同一源重建，不抛弃内存中的最后可用版本。
                        self.stamp = None
                    if self.snapshot and 0 <= now - self.snapshot.fetched_at < ttl:
                        return self.snapshot, False
                    if now >= self.retry_at:
                        payload = fetch(self.repo.url, self.parser.max_input)
                        plugins = self.parser.parse(self.repo.repo_id, payload)
                        timestamp = int(clock())
                        self._save(payload, timestamp)
                        self.snapshot = Snapshot(timestamp, plugins)
                        self.retry_at = 0
                        return self.snapshot, False
            except (OSError, ValueError, sqlite3.Error, http.client.HTTPException):
                self.retry_at = int(clock()) + 15
            return self.snapshot, True


class RepositoryStore:
    def __init__(self, root: Path, environment, *, fetch=fetch_index, download=None,
                 clock=time.time, ttl=3600, resolver=None, github_fetch=None, config_loader=None):
        _directory(root)
        self._root = Path(root)
        self._parser = CatalogueCache(environment=environment)
        self._sources = {}
        self._sources_digest = None
        self._config_loader = config_loader or _default_config_loader(self._root)
        self._fetch, self._download, self._clock, self._ttl = fetch, download, clock, ttl
        self._resolver = resolver if resolver is not None else GitHubReleaseResolver(
            root / 'cache' / 'github', fetch=github_fetch, clock=clock)
        self._ensure_sources()

    def _configured_repositories(self):
        try:
            config = self._config_loader()
        except ValueError:
            raise
        except Exception:
            raise ValueError('repository_config_invalid') from None
        if not isinstance(config, Mapping):
            raise ValueError('repository_config_invalid')
        return [Repository(item['repo_id'], item['display_name'], item['url'],
                           item['allow_install'])
                for item in repository_entries(config)]

    def _ensure_sources(self):
        repositories = self._configured_repositories()
        digest = tuple((repo.repo_id, repo.name, repo.url, repo.allow_install)
                       for repo in repositories)
        if self._sources and digest == self._sources_digest:
            return
        mapping = {repo.repo_id: repo for repo in repositories}
        sources = {}
        for key, repo in mapping.items():
            existing = self._sources.get(key)
            if existing is not None and existing.repo == repo:
                sources[key] = existing
            else:
                sources[key] = _SourceCache(self._root, repo, self._parser)
        if self._sources_digest is not None:
            for key, source in self._sources.items():
                if key not in mapping or mapping[key] != source.repo:
                    _remove_source_cache(self._root, source.repo)
        self._sources = sources
        self._sources_digest = digest

    def resolve_release(self, repository_url, version):
        return self._resolver.resolve(repository_url, version)

    def list_repositories(self):
        self._ensure_sources()
        return {'items': [{'repo_id': key, 'name': source.repo.name, 'priority': priority,
                           'allow_install': source.repo.allow_install}
                          for priority, (key, source) in enumerate(self._sources.items())]}

    def _query(self, repo_id, offset, limit, select):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError('invalid_page')
        self._ensure_sources()
        if not isinstance(repo_id, str) or repo_id not in self._sources:
            return {'error': 'repo_not_found'}
        snapshot, stale = self._sources[repo_id].read(self._fetch, self._clock, self._ttl)
        if snapshot is None:
            return {'error': 'source_unavailable'}
        result = select(snapshot.plugins)
        if isinstance(result, str):
            return {'error': result}
        return {'repo_id': repo_id, 'fetched_at': snapshot.fetched_at, 'stale': stale,
                'items': result[offset:offset + limit], 'total': len(result), 'offset': offset, 'limit': limit}

    def search(self, repo_id, q='', offset=0, limit=50):
        if not isinstance(q, str) or len(q) > 64:
            raise ValueError('invalid_query')
        needle = q.strip().lower()

        def select(plugins):
            rows = []
            for pid, group in sorted(plugins.items()):
                if needle not in pid:
                    continue
                latest = group.latest.version if group.latest else None
                row = {'plugin_id': pid, 'latest_version': latest,
                       'version_count': len(group.versions)}
                meta = group.meta
                if meta is not None:
                    row.update({
                        'name': meta.name,
                        'version': meta.version,
                        'description': meta.description,
                        'authors': [{'name': name, 'link': link} for name, link in meta.authors],
                        'labels': list(meta.labels),
                        'repository_url': meta.repository_url,
                        'license': meta.license,
                        'license_url': meta.license_url,
                        'downloads': meta.downloads,
                        'readme_url': meta.readme_url,
                        'last_update_time': meta.last_update_time,
                        'dependencies': {dep: constraint for dep, constraint in meta.dependencies},
                    })
                rows.append(row)
            return rows

        return self._query(repo_id, offset, limit, select)

    def candidates(self, repo_id, plugin_id):
        """供计划求解读取同一缓存快照的完整候选（含依赖、摘要、大小），不直接暴露给浏览器。"""
        if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
            raise ValueError('invalid_plugin_id')
        self._ensure_sources()
        if not isinstance(repo_id, str) or repo_id not in self._sources:
            return {'error': 'repo_not_found'}
        snapshot, stale = self._sources[repo_id].read(self._fetch, self._clock, self._ttl)
        if snapshot is None:
            return {'error': 'source_unavailable'}
        group = snapshot.plugins.get(plugin_id)
        if group is None:
            return {'error': 'plugin_not_found'}
        items = sorted(group.versions.values(), key=lambda c: Version(c.version), reverse=True)
        return {'repo_id': repo_id, 'fetched_at': snapshot.fetched_at, 'stale': stale,
                'items': [{'repo_id': repo_id, 'plugin_id': c.plugin_id, 'version': c.version,
                           'prerelease': c.prerelease, 'compatible': c.compatible,
                           'dependencies': dict(c.dependencies), 'sha256': c.sha256,
                           'size': c.size, 'download_url': c.download_url,
                           'repository_url': c.repository_url} for c in items]}

    def candidate_info(self, repo_id, plugin_id, version):
        """读取缓存中已固定版本的元数据声明；不发起网络请求、不返回地址。"""
        if (not isinstance(repo_id, str)
                or not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id)
                or not isinstance(version, str) or not re.fullmatch(r'[0-9A-Za-z.+_-]{1,128}', version)):
            return None
        try:
            self._ensure_sources()
            if repo_id not in self._sources:
                return None
            snapshot, _ = self._sources[repo_id].read(self._fetch, self._clock, self._ttl)
        except (OSError, ValueError, http.client.HTTPException):
            return None
        if snapshot is None:
            return None
        group = snapshot.plugins.get(plugin_id)
        candidate = group.versions.get(version) if group is not None else None
        if candidate is None:
            return None
        return {'plugin_id': candidate.plugin_id, 'version': candidate.version,
                'dependencies': dict(candidate.dependencies), 'sha256': candidate.sha256,
                'size': candidate.size, 'prerelease': candidate.prerelease,
                'compatible': candidate.compatible}

    def artifact(self, repo_id, plugin_id, version, sha256, size=None, *, max_bytes=64 << 20):
        """按计划固定的来源、版本、摘要下载并复验资源；不返回 URL，不写插件目录。"""
        if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
            raise ArtifactError('artifact_not_found')
        if (not isinstance(version, str) or not re.fullmatch(r'[0-9A-Za-z.+_-]{1,128}', version)
                or not isinstance(sha256, str) or not re.fullmatch(r'[a-f0-9]{64}', sha256)):
            raise ArtifactError('artifact_mismatch')
        if not isinstance(repo_id, str):
            raise ArtifactError('artifact_not_found')
        try:
            self._ensure_sources()
            if repo_id not in self._sources:
                raise ArtifactError('artifact_not_found')
            snapshot, _ = self._sources[repo_id].read(self._fetch, self._clock, self._ttl)
        except ArtifactError:
            raise
        except (OSError, ValueError, http.client.HTTPException):
            raise ArtifactError('source_unavailable') from None
        if snapshot is None:
            raise ArtifactError('source_unavailable')
        group = snapshot.plugins.get(plugin_id)
        candidate = group.versions.get(version) if group is not None else None
        if candidate is None:
            raise ArtifactError('artifact_not_found')
        if candidate.sha256 is not None and candidate.sha256.lower() != sha256.lower():
            raise ArtifactError('artifact_mismatch')
        if size is not None and candidate.size is not None and candidate.size != size:
            raise ArtifactError('artifact_mismatch')
        url = candidate.download_url
        if candidate.sha256 is None or not url:
            if not candidate.repository_url:
                raise ArtifactError('digest_missing' if candidate.sha256 is None else 'artifact_not_found')
            try:
                resolved = self.resolve_release(candidate.repository_url, version)
            except GitHubReleaseError as exc:
                raise ArtifactError(exc.code) from None
            if resolved['sha256'].lower() != sha256.lower():
                raise ArtifactError('artifact_mismatch')
            if size is not None and resolved['size'] != size:
                raise ArtifactError('artifact_mismatch')
            if candidate.sha256 is None and candidate.size is not None and candidate.size != resolved['size']:
                raise ArtifactError('artifact_mismatch')
            url = resolved['download_url']
        download = self._download or fetch_artifact
        try:
            data = download(url, max_bytes)
        except Exception:
            raise ArtifactError('download_failed') from None
        if not isinstance(data, (bytes, bytearray)):
            raise ArtifactError('download_failed')
        data = bytes(data)
        if len(data) > max_bytes:
            raise ArtifactError('artifact_too_large')
        if size is not None and len(data) != size:
            raise ArtifactError('artifact_mismatch')
        if hashlib.sha256(data).hexdigest() != sha256.lower():
            raise ArtifactError('artifact_mismatch')
        return data

    def versions(self, repo_id, plugin_id, version=None, offset=0, limit=50):
        if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
            raise ValueError('invalid_plugin_id')
        if version is not None and (not isinstance(version, str) or not 1 <= len(version) <= 128):
            raise ValueError('invalid_version')

        def select(plugins):
            group = plugins.get(plugin_id)
            if group is None:
                return 'plugin_not_found'
            if version is not None:
                if version not in group.versions:
                    return 'version_not_found'
                candidates = [group.versions[version]]
            else:
                candidates = sorted(group.versions.values(), key=lambda c: Version(c.version), reverse=True)
            return [{'plugin_id': plugin_id, 'version': c.version, 'prerelease': c.prerelease,
                     'compatible': c.compatible, 'has_digest': c.sha256 is not None,
                     'digest_resolvable': c.sha256 is not None or is_github_repository_url(c.repository_url),
                     'size': c.size, 'tag_name': c.tag or c.version,
                     'released_at': c.released_at, 'download_url': c.download_url or '',
                     'download_count': c.download_count or 0, 'description': c.description}
                    for c in candidates]

        return self._query(repo_id, offset, limit, select)
