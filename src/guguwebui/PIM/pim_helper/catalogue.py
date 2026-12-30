"""离线目录候选。输入为已登记来源的索引字节；不下载、不导入插件，不决定安装权限。"""

import json
import lzma
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from threading import Lock

from mcdreforged.api.all import Version, VersionRequirement

from .contract import PLUGIN_ID_PATTERN


class CatalogueError(ValueError):
    pass


@dataclass(frozen=True)
class Candidate:
    repo_id: str
    plugin_id: str
    version: str
    tag: str | None
    prerelease: bool
    dependencies: tuple[tuple[str, str], ...]
    asset_name: str | None
    size: int | None
    sha256: str | None
    download_url: str | None
    compatible: bool
    repository_url: str | None = None
    released_at: int | None = None
    download_count: int | None = None
    description: str = ''


@dataclass(frozen=True)
class PluginMeta:
    name: str
    version: str
    description: object
    authors: tuple[tuple[str, str], ...]
    labels: tuple[str, ...]
    repository_url: str
    license: str
    license_url: str
    downloads: int
    readme_url: str
    last_update_time: int | None
    dependencies: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Releases:
    versions: dict[str, Candidate]
    latest: Candidate | None
    meta: PluginMeta | None = None


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise CatalogueError('invalid_field')
    return value


def _epoch(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number <= 0:
            return None
        return int(number / 1000) if number >= 1e12 else int(number)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        pass
    else:
        if number <= 0:
            return None
        return int(number / 1000) if number >= 1e12 else int(number)
    try:
        normalized = text[:-1] + '+00:00' if text.endswith('Z') else text
        parsed = datetime.fromisoformat(normalized)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp())
    except (ValueError, OverflowError):
        return None


def _candidate(repo_id, plugin_id, release, environment):
    meta = release.get('meta', release)
    if not PLUGIN_ID_PATTERN.fullmatch(_text(plugin_id)) or meta.get('id', plugin_id) != plugin_id:
        raise CatalogueError('invalid_plugin_id')
    tag = release.get('tag_name')
    if tag is not None:
        _text(tag)
    version = _text(meta.get('version', tag.removeprefix('v') if tag else None))
    if not re.fullmatch(r'[0-9A-Za-z.+_-]{1,128}', version):
        raise CatalogueError('invalid_version')
    parsed = Version(version, allow_wildcard=False)
    prerelease = release.get('prerelease', False)
    if type(prerelease) is not bool:
        raise CatalogueError('invalid_prerelease')
    asset = release.get('asset')
    if asset is None:
        asset = {}
    if not isinstance(asset, dict):
        raise CatalogueError('invalid_asset')
    digest = asset.get('hash_sha256', release.get('sha256'))
    if digest is not None and not re.fullmatch(r'[0-9a-fA-F]{64}', _text(digest)):
        raise CatalogueError('invalid_digest')
    size = asset.get('size', release.get('size'))
    if size is not None and (type(size) is not int or size < 0):
        raise CatalogueError('invalid_size')
    name = asset.get('name', release.get('asset_name'))
    url = asset.get('browser_download_url', release.get('download_url'))
    repository_url = meta.get('repository_url', release.get('repository_url'))
    if repository_url is not None:
        repository_url = _text(repository_url)
        if len(repository_url) > 512 or any(char <= ' ' or not char.isprintable() for char in repository_url):
            raise CatalogueError('invalid_field')
    dependencies = tuple(meta.get('dependencies', {}).items())
    compatible = True
    for dep, constraint in dependencies:
        # 空字符串在 MCDR 中表示任意版本。这里只检查宿主，传递依赖由计划阶段求解。
        if not PLUGIN_ID_PATTERN.fullmatch(dep) or not isinstance(constraint, str) or len(constraint) > 512:
            raise CatalogueError('invalid_dependency')
        if environment is not None and dep in ('python', 'mcdreforged'):
            try:
                if dep not in environment or not VersionRequirement(constraint).accept(environment[dep]):
                    compatible = False
            except ValueError:
                compatible = False
    download_count = asset.get('download_count', release.get('download_count'))
    if type(download_count) is not int or download_count < 0:
        download_count = 0
    description = release.get('description')
    if not isinstance(description, str):
        description = ''
    return Candidate(repo_id, plugin_id, version, tag, prerelease or parsed.pre is not None,
                     dependencies, _text(name) if name is not None else None, size,
                     digest.lower() if digest else None, _text(url) if url is not None else None, compatible,
                     repository_url, _epoch(release.get('created_at', release.get('released_at'))),
                     download_count, description[:4000])


def _clip_text(value, limit):
    if not isinstance(value, str):
        return ''
    return value[:limit]


def _normalize_authors(value, authors_map):
    result = []
    seen = set()
    if not isinstance(value, (list, tuple)):
        return ()
    for item in value[:64]:
        if isinstance(item, str):
            name = item.strip()[:128]
            link = ''
            if isinstance(authors_map, Mapping):
                info = authors_map.get(item)
                if isinstance(info, Mapping):
                    name = _clip_text(info.get('name'), 128) or name
                    link = _clip_text(info.get('link'), 512)
        elif isinstance(item, Mapping):
            name = _clip_text(item.get('name') or item.get('id'), 128).strip()
            link = _clip_text(item.get('link') or item.get('url'), 512)
        else:
            continue
        if not name or (name, link) in seen:
            continue
        seen.add((name, link))
        result.append((name, link))
    return tuple(result)


def _normalize_description(value):
    if isinstance(value, str):
        return value[:4000]
    if isinstance(value, Mapping):
        result = {}
        for key, item in list(value.items())[:16]:
            if isinstance(key, str) and isinstance(item, str):
                result[key[:32]] = item[:4000]
        return result
    return ''


def _normalize_labels(value):
    if not isinstance(value, (list, tuple)):
        return ()
    result = []
    for item in value[:32]:
        if isinstance(item, str) and item.strip():
            text = item.strip()[:64]
            if text not in result:
                result.append(text)
    return tuple(result)


def _normalize_dependencies(value):
    if not isinstance(value, Mapping):
        return ()
    result = []
    for dep, constraint in list(value.items())[:256]:
        if (isinstance(dep, str) and PLUGIN_ID_PATTERN.fullmatch(dep)
                and isinstance(constraint, str) and len(constraint) <= 512):
            result.append((dep, constraint))
    return tuple(result)


def _license_fields(value):
    if isinstance(value, Mapping):
        key = value.get('key')
        url = value.get('url')
        return (_clip_text(key, 128) or '未知', _clip_text(url, 512))
    if isinstance(value, str) and value.strip():
        return (value.strip()[:128], '')
    return ('未知', '')


def _build_meta(plugin_id, raw_entry, releases, authors_map, selected_version):
    try:
        entry = raw_entry if isinstance(raw_entry, Mapping) else {}
        if isinstance(raw_entry, (list, tuple)):
            row = None
            for item in raw_entry:
                if isinstance(item, Mapping) and (
                    selected_version is None
                    or item.get('version') == selected_version
                    or item.get('latest_version') == selected_version
                ):
                    row = item
                    break
            if row is None and raw_entry:
                row = raw_entry[0] if isinstance(raw_entry[0], Mapping) else {}
            entry = row or {}
            is_standard = False
        else:
            is_standard = any(key in entry for key in ('meta', 'plugin', 'release', 'repository'))
        if is_standard:
            meta = entry.get('meta') if isinstance(entry.get('meta'), Mapping) else {}
            plugin = entry.get('plugin') if isinstance(entry.get('plugin'), Mapping) else {}
            repository = entry.get('repository') if isinstance(entry.get('repository'), Mapping) else {}
            release = entry.get('release') if isinstance(entry.get('release'), Mapping) else {}
            name = _clip_text(meta.get('name') or plugin.get('name'), 128).strip() or plugin_id
            description = _normalize_description(meta.get('description', plugin.get('description')))
            authors_raw = plugin.get('authors') if 'authors' in plugin else meta.get('authors')
            labels = _normalize_labels(plugin.get('labels') if 'labels' in plugin else meta.get('labels'))
            repository_url = _clip_text(
                meta.get('link') or meta.get('repository_url') or plugin.get('link')
                or plugin.get('repository_url'), 2048).strip()
            license_value = repository.get('license')
            if license_value is None:
                license_value = meta.get('license', plugin.get('license'))
            license_key, license_url = _license_fields(license_value)
            if not license_url:
                license_url = _clip_text(meta.get('license_url') or plugin.get('license_url'), 512)
            readme_url = _clip_text(
                repository.get('readme_url') or plugin.get('readme_url') or meta.get('readme_url'), 2048).strip()
            downloads = 0
            rows = release.get('releases')
            if isinstance(rows, list):
                for row in rows[:10000]:
                    if not isinstance(row, Mapping):
                        continue
                    asset = row.get('asset')
                    if isinstance(asset, Mapping) and type(asset.get('download_count')) is int:
                        downloads += max(0, asset['download_count'])
            if downloads == 0:
                latest_rows = rows if isinstance(rows, list) else []
                for row in latest_rows:
                    if isinstance(row, Mapping) and type(row.get('download_count')) is int:
                        downloads = max(0, row['download_count'])
                        break
            last_update = _epoch(release.get('created_at', release.get('updated_at')))
            dependencies = _normalize_dependencies(meta.get('dependencies'))
        else:
            name = _clip_text(entry.get('name'), 128).strip() or plugin_id
            description = _normalize_description(entry.get('description'))
            authors_raw = entry.get('authors')
            labels = _normalize_labels(entry.get('labels'))
            repository_url = _clip_text(
                entry.get('repository_url') or entry.get('link') or entry.get('repository'), 2048).strip()
            license_key, license_url = _license_fields(entry.get('license'))
            if not license_url:
                license_url = _clip_text(entry.get('license_url'), 512)
            readme_url = _clip_text(entry.get('readme_url'), 2048).strip()
            downloads = entry.get('downloads') if type(entry.get('downloads')) is int else 0
            downloads = max(0, downloads)
            last_update = _epoch(entry.get('last_update_time'))
            dependencies = _normalize_dependencies(entry.get('dependencies'))
        selected = None
        if selected_version and selected_version in releases:
            selected = releases[selected_version]
        if selected is None:
            selected = next(iter(releases.values()), None)
        if not dependencies and selected is not None:
            dependencies = selected.dependencies
        if not repository_url and selected is not None and selected.repository_url:
            repository_url = selected.repository_url
        if last_update is None and selected is not None:
            last_update = selected.released_at
        if downloads == 0 and selected is not None and selected.download_count:
            downloads = selected.download_count
        version = selected_version or (selected.version if selected is not None else '')
        return PluginMeta(
            name=name, version=version, description=description,
            authors=_normalize_authors(authors_raw, authors_map), labels=labels,
            repository_url=repository_url, license=license_key, license_url=license_url,
            downloads=downloads, readme_url=readme_url, last_update_time=last_update,
            dependencies=dependencies,
        )
    except Exception:
        return PluginMeta(name=plugin_id, version=selected_version or '', description='',
                          authors=(), labels=(), repository_url='', license='未知',
                          license_url='', downloads=0, readme_url='', last_update_time=None)


def _releases(repo_id, plugin_id, group, environment, raw_entry=None, authors_map=None):
    if not PLUGIN_ID_PATTERN.fullmatch(_text(plugin_id)) or group.get('id', plugin_id) != plugin_id:
        raise CatalogueError('invalid_plugin_id')
    entries = [_candidate(repo_id, plugin_id, row, environment) for row in group['releases']]
    counts = {}
    for row in entries:
        counts[row.version] = counts.get(row.version, 0) + 1
    ambiguous = {version for version, count in counts.items() if count > 1}
    unique = [row for row in entries if row.version not in ambiguous]
    versions = {row.version: row for row in unique}
    index, latest = group.get('latest_version_index'), group.get('latest_version')
    selected = None
    if index is not None:
        if type(index) is not int or not 0 <= index < len(entries):
            raise CatalogueError('invalid_latest_index')
        candidate = entries[index]
        if candidate.version in versions:
            selected = versions[candidate.version]
    if latest is not None:
        if latest in ambiguous:
            selected = None
        elif latest not in versions or (selected and selected.version != latest):
            raise CatalogueError('latest_conflict')
        else:
            selected = versions[latest]
    if selected is None or selected.prerelease or not selected.compatible:
        selected = max((row for row in unique if not row.prerelease and row.compatible),
                       key=lambda row: Version(row.version), default=None)
    meta = _build_meta(plugin_id, raw_entry, versions, authors_map,
                       selected.version if selected is not None else None)
    return Releases(versions, selected, meta)


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise CatalogueError('ambiguous_fields')
    return obj


class CatalogueCache:
    """单进程内按来源整体替换；只发布完全解析成功的快照，不隐式回退到别的源。"""

    def __init__(self, *, environment=None, max_input=16 << 20, max_output=64 << 20, max_releases=100_000):
        self.environment = environment
        self.max_input = max_input
        self.max_output = max_output
        self.max_releases = max_releases
        self._sources: dict[str, dict[str, Releases]] = {}
        self._lock = Lock()

    def _decode(self, payload: bytes):
        if len(payload) > self.max_input:
            raise CatalogueError('input_limit')
        if payload.startswith(b'\xfd7zXZ\x00'):
            decoder = lzma.LZMADecompressor(format=lzma.FORMAT_XZ, memlimit=128 << 20)
            payload = decoder.decompress(payload, max_length=self.max_output + 1)
            if len(payload) > self.max_output:
                raise CatalogueError('output_limit')
            if not decoder.eof or decoder.unused_data:
                raise CatalogueError('invalid_xz')
        if len(payload) > self.max_output:
            raise CatalogueError('output_limit')
        return json.loads(payload, object_pairs_hook=_unique_object)

    def _parse(self, repo_id, payload):
        raw = self._decode(payload)
        authors_map = {}
        if isinstance(raw, Mapping) and isinstance(raw.get('authors'), Mapping):
            nested = raw['authors'].get('authors')
            if isinstance(nested, Mapping):
                authors_map = nested
        if isinstance(raw, list):
            if len(raw) > self.max_releases:
                raise CatalogueError('release_limit')
            groups = {}
            entries = {}
            for row in raw:
                plugin_id = row['id']
                groups.setdefault(plugin_id, {'releases': []})['releases'].append(row)
                entries.setdefault(plugin_id, []).append(row)
        else:
            plugins = raw['plugins']
            if len(plugins) > self.max_releases:
                raise CatalogueError('plugin_limit')
            groups = {}
            entries = {}
            for pid, entry in plugins.items():
                release = entry.get('release')
                if release is None:
                    if entry.get('meta', {}).get('id') != pid and entry.get('plugin', {}).get('id') != pid:
                        raise CatalogueError('missing_plugin_metadata')
                    release = {'releases': []}
                groups[pid] = release
                entries[pid] = entry
        result = {}
        count = 0
        for pid, group in groups.items():
            rows = group['releases']
            if not isinstance(rows, list):
                raise CatalogueError('invalid_releases')
            count += len(rows)
            if count > self.max_releases:
                raise CatalogueError('release_limit')
            result[pid] = _releases(repo_id, pid, group, self.environment,
                                    entries.get(pid), authors_map)
        return result

    def parse(self, repo_id: str, payload: bytes) -> dict[str, Releases]:
        try:
            return self._parse(_text(repo_id), payload)
        except CatalogueError:
            raise
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError, lzma.LZMAError) as exc:
            raise CatalogueError('invalid_catalogue') from exc

    def replace(self, repo_id: str, payload: bytes) -> None:
        snapshot = self.parse(repo_id, payload)
        with self._lock:
            self._sources[repo_id] = snapshot

    def select(self, repo_id: str, plugin_id: str, version: str | None = None) -> Candidate | None:
        with self._lock:
            if repo_id not in self._sources:
                raise CatalogueError('source_unavailable')
            group = self._sources[repo_id].get(plugin_id)
        if group is None:
            return None
        return group.latest if version is None else group.versions.get(version)
