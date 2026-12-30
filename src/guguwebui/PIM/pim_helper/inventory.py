"""从 MCDR 的公开清单读取各份副本；不导入扫描对象，不解包到文件系统。"""

import ast
import hashlib
import json
import os
import stat
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from zipfile import ZipFile

from .contract import METADATA, PLUGIN_ID, PLUGIN_ID_PATTERN, inventory_row

_MAX_METADATA = 256 * 1024


class DynamicMetadata(ValueError):
    pass


def is_link(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _read(stream) -> bytes:
    value = stream.read(_MAX_METADATA + 1)
    if len(value) > _MAX_METADATA:
        raise ValueError("Metadata too large")
    return value


def _solo_metadata(path: Path) -> dict:
    with path.open("rb") as stream:
        module = ast.parse(_read(stream))
    # 不从部分可读的字典推断 ID。只接受唯一的顶层声明，拒绝展开、重赋值及间接修改。
    refs = [n for n in ast.walk(module) if isinstance(n, ast.Name) and n.id == "PLUGIN_METADATA"]
    if len(refs) != 1:
        raise DynamicMetadata
    for node in module.body:
        if isinstance(node, ast.Assign) and node.targets == refs:
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.target is refs[0]:
            value = node.value
        else:
            continue
        if not isinstance(value, ast.Dict):
            raise DynamicMetadata
        result = {}
        for key, item in zip(value.keys, value.values):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or key.value in result:
                raise DynamicMetadata
            if key.value in ("id", "version") and not isinstance(item, ast.Constant):
                raise DynamicMetadata
            if key.value == 'dependencies' and isinstance(item, ast.Dict):
                pairs = [(k.value, v.value) for k, v in zip(item.keys, item.values)
                         if isinstance(k, ast.Constant) and isinstance(k.value, str)
                         and isinstance(v, ast.Constant) and isinstance(v.value, str)]
                result[key.value] = dict(pairs) if len(dict(pairs)) == len(item.keys) else None
            else:
                result[key.value] = item.value if isinstance(item, ast.Constant) else None
        return result
    raise DynamicMetadata


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Ambiguous metadata")
    return fields


def read_metadata(path: Path) -> dict:
    if is_link(path):
        raise ValueError("Linked plugin")
    if path.is_dir():
        meta = path / METADATA
        if is_link(meta) or not meta.is_file():
            raise ValueError("Invalid metadata file")
        with meta.open("rb") as stream:
            return json.loads(_read(stream), object_pairs_hook=_unique_fields)
    if not path.is_file():
        raise ValueError("Not a regular file")
    if path.name.removesuffix(".disabled").endswith(".py"):
        return _solo_metadata(path)
    with ZipFile(path) as archive:
        if archive.namelist().count(METADATA) != 1:
            raise ValueError("Missing or ambiguous metadata")
        with archive.open(METADATA) as stream:
            return json.loads(_read(stream), object_pairs_hook=_unique_fields)


@dataclass(frozen=True)
class InactivePlugin:
    path: Path
    state: str
    plugin_id: str | None
    version: str | None
    metadata_status: str
    dependencies: dict | None = None

    @property
    def reserved(self) -> bool:
        name = str(self.path).replace("\\", "/").split("/")[-1].casefold().removesuffix(".disabled")
        return name in {PLUGIN_ID, PLUGIN_ID + ".py", PLUGIN_ID + ".mcdr", PLUGIN_ID + ".pyz"}


def _directories(server):
    directories = {}
    if hasattr(server, 'get_mcdr_config'):
        for index, root in enumerate(server.get_mcdr_config().get('plugin_directories', ())):
            directories.setdefault(Path(os.path.abspath(root)), index)
    return directories


def _inactive_paths(server, directories, loaded):
    seen = set(loaded)
    for state, paths in (('disabled', server.get_disabled_plugin_list()),
                         ('unloaded', server.get_unloaded_plugin_list())):
        for raw in paths:
            path = Path(os.path.abspath(raw))
            if path not in seen:
                seen.add(path)
                yield path, state
    # 只核对插件目录的直接子项，不跟随链接、不递归遍历开发目录。
    for root in directories:
        if not root.is_dir() or is_link(root) or root.resolve() != root:
            raise ValueError('Unsafe plugin directory')
        for path in root.iterdir():
            if path in seen:
                continue
            name = path.name.removesuffix('.disabled')
            if (name.endswith(('.py', '.mcdr', '.pyz')) or
                    (not is_link(path) and path.is_dir() and (path / METADATA).is_file())):
                yield path, 'disabled' if name != path.name else 'unloaded'


def inactive_plugins(server, *, directories=None, loaded=None, external_loaded=False):
    """保留每份副本。不确定身份时标为未知，阻止自动安装第二份。"""
    if directories is None:
        directories = _directories(server)
    if loaded is None:
        loaded = set()
        if directories:
            ids = set(server.get_all_metadata())
            if external_loaded:
                ids.add(PLUGIN_ID)
            for pid in ids:
                raw = server.get_plugin_file_path(pid)
                if raw:
                    loaded.add(Path(os.path.abspath(raw)))
    for path, state in _inactive_paths(server, directories, loaded):
        try:
            metadata = read_metadata(path)
            plugin_id = metadata['id']
            if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
                raise ValueError('Invalid plugin ID')
            version = metadata.get('version')
            if version is not None and not isinstance(version, str):
                raise ValueError('Invalid version')
        except DynamicMetadata:
            yield InactivePlugin(path, state, None, None, 'dynamic')
        except Exception:
            yield InactivePlugin(path, state, None, None, 'invalid')
        else:
            yield InactivePlugin(path, state, plugin_id, version, 'ok', metadata.get('dependencies', {}))


def _fingerprint(path, directories):
    # 未知归属、目录、链接和超限文件不能用作可替换的单文件快照。
    if path is None or path.parent not in directories:
        return None
    try:
        if is_link(path) or path.resolve() != path or not path.is_file():
            return None
        before = path.stat()
        if before.st_size > 64 << 20 or before.st_nlink != 1:
            return None
        digest = hashlib.sha256()
        remaining = before.st_size
        with path.open('rb') as stream:
            while remaining:
                block = stream.read(min(remaining, 128 << 10))
                if not block:
                    return None
                digest.update(block)
                remaining -= len(block)
            after = path.stat()
            if (stream.read(1) or not os.path.samestat(before, after)
                    or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size):
                return None
        return digest.hexdigest()
    except (OSError, RuntimeError):
        return None


def _format(path: Path | None) -> str:
    if path is None:
        return "unknown"
    if path.is_dir():
        return "directory"
    name = path.name.removesuffix(".disabled")
    if name.endswith(".py"):
        return "solo"
    if name.endswith((".pyz", ".mcdr")):
        return "archive"
    return "unknown"


def inventory(server, provenance=None) -> list[dict]:
    # 目录只按宿主配置顺序编号，不向共享 API 暴露实际路径。
    directories = _directories(server)
    loaded = set()
    rows = []
    for plugin_id, meta in server.get_all_metadata().items():
        version = meta.get('version') if isinstance(meta, dict) else meta.version
        deps = meta.get('dependencies') if isinstance(meta, dict) else getattr(meta, 'dependencies', None)
        if isinstance(deps, dict):
            deps = {key: str(value) for key, value in deps.items()}
        raw = server.get_plugin_file_path(plugin_id)
        path = Path(os.path.abspath(raw)) if raw else None
        if path:
            loaded.add(path)
        rows.append(inventory_row(plugin_id, version, loaded=True, enabled=True,
                                  directory_index=directories.get(path.parent) if path else None,
                                  plugin_format=_format(path), dependencies=deps,
                                  fingerprint=_fingerprint(path, directories)))
    for item in inactive_plugins(server, directories=directories, loaded=loaded):
        rows.append(inventory_row(item.plugin_id, item.version, loaded=False, enabled=item.state != 'disabled',
                                  directory_index=directories.get(item.path.parent), plugin_format=_format(item.path),
                                  metadata_status=item.metadata_status, dependencies=item.dependencies,
                                  fingerprint=_fingerprint(item.path, directories)))
    counts = Counter(row["plugin_id"] for row in rows if row["plugin_id"] is not None)
    for row in rows:
        row["duplicate"] = counts[row["plugin_id"]] > 1
        if provenance is not None:
            row["repo_id"] = provenance.source_of(row["plugin_id"], row["version"], row["fingerprint"])
    rows.sort(key=lambda row: (row["plugin_id"] is None, row["plugin_id"], not row["loaded"],
                               row["directory_index"] is None, row["directory_index"], row["format"],
                               row["version"] or "", row["metadata_status"], not row["enabled"]))
    return rows
