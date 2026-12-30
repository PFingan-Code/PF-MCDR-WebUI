"""M5 可靠执行：准备、锁定、备份记录、应用、验证、提交、补偿与启动恢复。"""

import ast
import copy
import hashlib
import io
import json
import os
import re
import time
import zipfile
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

from .contract import (
    METADATA,
    PLUGIN_ID_PATTERN,
    RELATIVE_LOCATION_PATTERN,
    TASK_ACTIVE_STATUSES,
    TASK_ERROR_CODES,
    TASK_TERMINAL_STATUSES,
)
from .inventory import _fingerprint, _format, inactive_plugins, inventory, is_link
from .plans import PlanError, compute_stale_diff
from .repositories import ArtifactError
from .tasks import TaskStoreError, _ensure_directory, _is_link

MAX_ARTIFACT = 64 << 20
MAX_UNPACKED = 256 << 20
MAX_ARCHIVE_ENTRIES = 4096
_MAX_META = 256 << 10
_VERSION = re.compile(r'[0-9A-Za-z.+_-]{1,128}')
_SHA = re.compile(r'[a-f0-9]{64}')


class ExecError(Exception):
    def __init__(self, code, *, plugin_id=None, item_index=None, stage=None):
        self.code = code
        self.plugin_id = plugin_id
        self.item_index = item_index
        self.stage = stage
        super().__init__(code)


class CancelledTask(Exception):
    pass


class _Uncertain(Exception):
    def __init__(self, code='rollback_failed'):
        self.code = code
        super().__init__(code)


def _task_error(exc, *, stage=None, plugin_id=None, item_index=None):
    result = {'code': exc.code if isinstance(exc, ExecError) else 'internal_error'}
    if stage is not None:
        result['stage'] = stage
    pid = plugin_id if plugin_id is not None else (exc.plugin_id if isinstance(exc, ExecError) else None)
    idx = item_index if item_index is not None else (exc.item_index if isinstance(exc, ExecError) else None)
    if pid is not None:
        result['plugin_id'] = pid
    if idx is not None:
        result['item_index'] = idx
    return result


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path, limit=MAX_ARTIFACT):
    path = Path(path)
    if _is_link(path) or not path.is_file():
        raise ValueError('unsafe_file')
    before = path.stat()
    if before.st_size > limit or before.st_nlink != 1:
        raise ValueError('unsafe_file')
    digest = hashlib.sha256()
    remaining = before.st_size
    with path.open('rb') as stream:
        while remaining:
            block = stream.read(min(remaining, 128 << 10))
            if not block:
                raise ValueError('short_read')
            digest.update(block)
            remaining -= len(block)
        after = path.stat()
        if (stream.read(1) or not os.path.samestat(before, after)
                or before.st_mtime_ns != after.st_mtime_ns or before.st_size != after.st_size):
            raise ValueError('file_changed')
    return digest.hexdigest()


def _hash_or_none(path):
    if path is None:
        return None
    try:
        return _sha256_file(path)
    except (OSError, ValueError, RuntimeError):
        return None


def _exists(path):
    if path is None:
        return False
    path = Path(path)
    try:
        return path.exists() or _is_link(path)
    except OSError:
        return False


def _fsync_dir(path):
    if os.name == 'nt':
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_replace_bytes(target, data, tx_id):
    target = Path(target)
    if _is_link(target):
        raise ExecError('replace_failed')
    if target.exists() and not target.is_file():
        raise ExecError('replace_failed')
    temp = target.parent / f'.{target.name}.pim-{tx_id}.tmp'
    try:
        if _exists(temp):
            temp.unlink()
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        try:
            with os.fdopen(fd, 'wb') as out:
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
        except BaseException:
            raise
        if _is_link(target):
            raise ExecError('replace_failed')
        os.replace(temp, target)
        _fsync_dir(target.parent)
    except ExecError:
        raise
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExecError('replace_failed') from None
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        try:
            if temp.exists():
                temp.unlink(missing_ok=True)
        except OSError:
            pass


def _atomic_replace_from_file(source, target, tx_id, expected_sha):
    source = Path(source)
    target = Path(target)
    if _is_link(source) or not source.is_file():
        raise ExecError('replace_failed')
    if _is_link(target):
        raise ExecError('replace_failed')
    if target.exists() and not target.is_file():
        raise ExecError('replace_failed')
    temp = target.parent / f'.{target.name}.pim-{tx_id}.tmp'
    try:
        if _exists(temp):
            temp.unlink()
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
        digest = hashlib.sha256()
        total = 0
        try:
            with os.fdopen(fd, 'wb') as out, source.open('rb') as stream:
                while True:
                    block = stream.read(128 << 10)
                    if not block:
                        break
                    total += len(block)
                    if total > MAX_ARTIFACT:
                        raise ExecError('artifact_too_large')
                    digest.update(block)
                    out.write(block)
                out.flush()
                os.fsync(out.fileno())
        except ExecError:
            raise
        if digest.hexdigest() != expected_sha:
            raise ExecError('artifact_mismatch')
        if _is_link(target):
            raise ExecError('replace_failed')
        os.replace(temp, target)
        _fsync_dir(target.parent)
    except ExecError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except OSError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExecError('replace_failed') from None
    except BaseException:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _copy_verified(source, dest, expected_sha, *, code='backup_failed'):
    source = Path(source)
    dest = Path(dest)
    if _is_link(source) or not source.is_file():
        raise ExecError(code)
    try:
        _ensure_directory(dest.parent)
    except (OSError, ValueError):
        raise ExecError(code) from None
    temp = dest.parent / (dest.name + '.tmp-' + uuid4().hex)
    try:
        digest = hashlib.sha256()
        with source.open('rb') as stream, temp.open('wb') as out:
            total = 0
            while True:
                block = stream.read(128 << 10)
                if not block:
                    break
                total += len(block)
                if total > MAX_ARTIFACT:
                    raise ExecError(code)
                digest.update(block)
                out.write(block)
            out.flush()
            os.fsync(out.fileno())
        if digest.hexdigest() != expected_sha:
            raise ExecError(code)
        os.replace(temp, dest)
        _fsync_dir(dest.parent)
        if _hash_or_none(dest) != expected_sha:
            raise ExecError(code)
        return expected_sha
    except ExecError:
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except (OSError, ValueError):
        try:
            temp.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExecError(code) from None


def _move_to_quarantine(source, dest, expected_sha):
    source = Path(source)
    dest = Path(dest)
    _copy_verified(source, dest, expected_sha, code='quarantine_failed')
    try:
        if _is_link(source) or _hash_or_none(source) != expected_sha:
            raise ExecError('state_changed')
        os.unlink(source)
        _fsync_dir(source.parent)
    except ExecError:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    except OSError:
        try:
            dest.unlink(missing_ok=True)
        except OSError:
            pass
        raise ExecError('quarantine_failed') from None
    if _exists(source) or _hash_or_none(dest) != expected_sha:
        raise ExecError('quarantine_failed')


def _solo_metadata(data):
    try:
        module = ast.parse(data.decode('utf8'))
    except (UnicodeDecodeError, SyntaxError, ValueError):
        raise ExecError('invalid_artifact') from None
    refs = [node for node in ast.walk(module) if isinstance(node, ast.Name) and node.id == 'PLUGIN_METADATA']
    if len(refs) != 1:
        raise ExecError('invalid_artifact')
    for node in module.body:
        if isinstance(node, ast.Assign) and node.targets == refs:
            value = node.value
        elif isinstance(node, ast.AnnAssign) and node.target is refs[0]:
            value = node.value
        else:
            continue
        if not isinstance(value, ast.Dict):
            raise ExecError('invalid_artifact')
        result = {}
        for key, item in zip(value.keys, value.values):
            if not isinstance(key, ast.Constant) or not isinstance(key.value, str) or key.value in result:
                raise ExecError('invalid_artifact')
            if key.value in ('id', 'version') and not isinstance(item, ast.Constant):
                raise ExecError('invalid_artifact')
            if key.value == 'dependencies' and isinstance(item, ast.Dict):
                pairs = [(k.value, v.value) for k, v in zip(item.keys, item.values)
                         if isinstance(k, ast.Constant) and isinstance(k.value, str)
                         and isinstance(v, ast.Constant) and isinstance(v.value, str)]
                if len(dict(pairs)) != len(item.keys):
                    raise ExecError('invalid_artifact')
                result['dependencies'] = dict(pairs)
            else:
                result[key.value] = item.value if isinstance(item, ast.Constant) else None
        return result
    raise ExecError('invalid_artifact')


def _validate_archive_entries(infos):
    if len(infos) > MAX_ARCHIVE_ENTRIES:
        raise ExecError('invalid_artifact')
    files = set()
    directories = set()
    total = 0
    for info in infos:
        name = info.filename
        is_dir = name.endswith('/')
        logical = name[:-1] if is_dir else name
        if not logical or logical.startswith('/') or '\\' in name or ':' in logical:
            raise ExecError('invalid_artifact')
        if any(part in ('', '..') for part in logical.split('/')):
            raise ExecError('invalid_artifact')
        if is_dir:
            if logical in directories or logical in files:
                raise ExecError('invalid_artifact')
            if any(logical.startswith(existing + '/') for existing in files):
                raise ExecError('invalid_artifact')
            directories.add(logical)
        else:
            if logical in files or logical in directories:
                raise ExecError('invalid_artifact')
            if any(directory.startswith(logical + '/') for directory in directories):
                raise ExecError('invalid_artifact')
            files.add(logical)
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise ExecError('invalid_artifact')
        total += info.file_size
        if total > MAX_UNPACKED:
            raise ExecError('invalid_artifact')
    return files


def validate_artifact(data, plugin_id, version, expected_dependencies=None):
    if not isinstance(data, (bytes, bytearray)) or not data or len(data) > MAX_ARTIFACT:
        raise ExecError('invalid_artifact')
    data = bytes(data)
    if zipfile.is_zipfile(io.BytesIO(data)):
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                files = _validate_archive_entries(archive.infolist())
                if sum(1 for name in files if name == METADATA) != 1:
                    raise ExecError('invalid_artifact')
                raw = archive.read(METADATA)
                if len(raw) > _MAX_META:
                    raise ExecError('invalid_artifact')
                meta = json.loads(raw)
        except ExecError:
            raise
        except Exception:
            raise ExecError('invalid_artifact') from None
        fmt, ext = 'archive', '.mcdr'
    else:
        meta = _solo_metadata(data)
        fmt, ext = 'solo', '.py'
    if not isinstance(meta, dict) or meta.get('id') != plugin_id:
        raise ExecError('artifact_mismatch')
    if str(meta.get('version')) != version:
        raise ExecError('artifact_mismatch')
    deps = meta.get('dependencies', {})
    if deps is None:
        deps = {}
    if not isinstance(deps, Mapping) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in deps.items()):
        raise ExecError('invalid_artifact')
    deps = {str(k): str(v) for k, v in deps.items()}
    if expected_dependencies is not None and deps != {str(k): str(v) for k, v in expected_dependencies.items()}:
        raise ExecError('artifact_mismatch')
    return {'format': fmt, 'extension': ext, 'metadata': meta, 'dependencies': deps}


def _plugin_directories(server):
    try:
        raw = server.get_mcdr_config().get('plugin_directories', ())
    except Exception:
        raise ExecError('state_changed') from None
    if not isinstance(raw, (list, tuple)) or not raw:
        raise ExecError('state_changed')
    result = []
    seen = set()
    for index, item in enumerate(raw):
        if not isinstance(item, str) or not item:
            raise ExecError('state_changed')
        raw_path = Path(item)
        abs_path = Path(os.path.abspath(item))
        try:
            if is_link(abs_path) or not abs_path.is_dir() or abs_path.resolve() != abs_path:
                raise ExecError('state_changed')
        except OSError:
            raise ExecError('state_changed') from None
        if abs_path in seen:
            raise ExecError('state_changed')
        seen.add(abs_path)
        result.append({'index': index, 'raw': raw_path, 'abs': abs_path})
    return result


def _dir_map(dirs):
    return {item['abs']: item['index'] for item in dirs}


def _raw_for(dirs, abs_path):
    abs_path = Path(abs_path)
    for item in dirs:
        if item['abs'] == abs_path.parent:
            return str(item['raw'] / abs_path.name)
    raise ExecError('state_changed')


def _copies(server, provenance=None, *, dirs=None):
    if dirs is None:
        dirs = _plugin_directories(server)
    mapping = _dir_map(dirs)
    rows = []
    loaded_paths = set()
    try:
        metadata_map = server.get_all_metadata()
    except Exception:
        raise ExecError('inventory_unavailable') from None
    for plugin_id, meta in metadata_map.items():
        version = meta.get('version') if isinstance(meta, dict) else getattr(meta, 'version', None)
        deps = meta.get('dependencies') if isinstance(meta, dict) else getattr(meta, 'dependencies', None)
        if isinstance(deps, Mapping):
            deps = {str(key): str(value) for key, value in deps.items()}
        else:
            deps = None
        try:
            raw = server.get_plugin_file_path(plugin_id)
        except Exception:
            raw = None
        if not raw:
            continue
        path = Path(os.path.abspath(raw))
        loaded_paths.add(path)
        dir_index = mapping.get(path.parent)
        fmt = _format(path)
        fingerprint = _fingerprint(path, mapping) if dir_index is not None else None
        raw_path = str(dirs[dir_index]['raw'] / path.name) if dir_index is not None else str(path)
        rows.append({
            'plugin_id': plugin_id, 'version': str(version) if version is not None else None,
            'loaded': True, 'enabled': True, 'source': 'mcdr', 'directory_index': dir_index,
            'format': fmt, 'metadata_status': 'ok', 'duplicate': False,
            'fingerprint': fingerprint, 'dependencies': deps,
            'repo_id': provenance.source_of(plugin_id, version, fingerprint) if provenance else None,
            'path': path, 'raw_path': raw_path,
        })
    try:
        inactive = list(inactive_plugins(server, directories=mapping, loaded=loaded_paths))
    except Exception:
        raise ExecError('inventory_unavailable') from None
    for item in inactive:
        path = Path(os.path.abspath(item.path))
        dir_index = mapping.get(path.parent)
        fmt = _format(path)
        fingerprint = _fingerprint(path, mapping) if dir_index is not None else None
        raw_path = str(dirs[dir_index]['raw'] / path.name) if dir_index is not None else str(path)
        rows.append({
            'plugin_id': item.plugin_id, 'version': item.version, 'loaded': False,
            'enabled': item.state != 'disabled', 'source': 'mcdr', 'directory_index': dir_index,
            'format': fmt, 'metadata_status': item.metadata_status, 'duplicate': False,
            'fingerprint': fingerprint, 'dependencies': item.dependencies,
            'repo_id': provenance.source_of(item.plugin_id, item.version, fingerprint) if provenance else None,
            'path': path, 'raw_path': raw_path,
        })
    counts = Counter(row['plugin_id'] for row in rows if row['plugin_id'] is not None)
    for row in rows:
        row['duplicate'] = counts[row['plugin_id']] > 1
    return rows


def _safe_copy(row):
    return (isinstance(row, Mapping) and row.get('plugin_id') is not None
            and row.get('metadata_status', 'ok') == 'ok'
            and row.get('format') in ('solo', 'archive')
            and isinstance(row.get('directory_index'), int)
            and isinstance(row.get('fingerprint'), str) and _SHA.fullmatch(row['fingerprint'])
            and isinstance(row.get('path'), Path))


class ExecutionEngine:
    def __init__(self, server, root, *, task_store, plan_store, repositories, provenance,
                 clock=time.time, instance_id, writer, writer_generation,
                 protected_loader, authorize_check):
        self.server = server
        self.root = Path(root)
        self.task_store = task_store
        self.plan_store = plan_store
        self._repositories_provider = repositories
        self.provenance = provenance
        self.clock = clock
        self.instance_id = instance_id
        self.writer = writer
        self.writer_generation = writer_generation
        self.protected_loader = protected_loader
        self.authorize_check = authorize_check
        self.staging_root = self.root / 'staging'
        self.backup_root = self.root / 'backups'
        self.quarantine_root = self.root / 'quarantine'

    def _log_exception(self, task_id, stage, plugin_id, item_index, exc):
        logger = getattr(self.server, 'logger', None)
        if logger is None:
            return
        try:
            logger.error('PIM task %s failed at %s for %s[%s]: %s (errno=%s, winerror=%s)',
                         task_id, stage, plugin_id, item_index, type(exc).__name__,
                         getattr(exc, 'errno', None), getattr(exc, 'winerror', None))
        except Exception:
            pass

    def now(self):
        return int(self.clock())

    def _repositories(self):
        try:
            store = self._repositories_provider() if callable(self._repositories_provider) else self._repositories_provider
        except PlanError as exc:
            raise ExecError(exc.code) from None
        except Exception:
            raise ExecError('repository_config_invalid') from None
        if store is None:
            raise ExecError('repository_config_invalid')
        return store

    def _ensure_state_dir(self, path):
        try:
            _ensure_directory(path)
        except (OSError, ValueError):
            raise ExecError('state_unavailable') from None

    def _cleanup_dir(self, path):
        path = Path(path)
        if not _exists(path):
            return
        if _is_link(path) or not path.is_dir():
            raise OSError('unsafe_cleanup')
        try:
            for child in sorted(path.rglob('*'), key=lambda item: len(item.parts), reverse=True):
                if _is_link(child) or child.is_file():
                    child.unlink()
                elif child.is_dir():
                    child.rmdir()
            path.rmdir()
        except OSError:
            raise

    def _safe_cleanup_dir(self, path):
        try:
            self._cleanup_dir(path)
            return True
        except OSError:
            return False

    def _cleanup_tx_dirs(self, tx):
        if not isinstance(tx, Mapping):
            return
        tx_id = tx.get('tx_id')
        if not isinstance(tx_id, str):
            return
        self._safe_cleanup_dir(self.backup_root / tx_id)
        self._safe_cleanup_dir(self.quarantine_root / tx_id)

    def _tx_dir(self, base, tx_id):
        path = base / tx_id
        self._ensure_state_dir(path)
        return path

    def _set_item(self, task_id, index, status, *, error=None, event_code=None, plugin_id=None,
                  progress=None, now=None):
        now = self.now() if now is None else now

        def mutate(task):
            items = copy.deepcopy(task.get('items') or [])
            if 0 <= index < len(items):
                items[index]['status'] = status
                items[index]['error'] = ({'code': error} if error else None)
            return {'items': items, 'progress': progress if progress is not None else task.get('progress')}

        event = None
        if event_code:
            event = {'code': event_code, 'at': now}
            if plugin_id is not None:
                event['plugin_id'] = plugin_id
            event['item_index'] = index
            if progress is not None:
                event['progress'] = progress
        return self.task_store.update_task(task_id, mutate, now=now, event=event)

    @staticmethod
    def _apply_progress(task, extra_done=0):
        items = task.get('items') or []
        if not items:
            return 10
        done = sum(1 for item in items if item['status'] in ('succeeded', 'failed', 'skipped', 'rolled_back'))
        done += extra_done
        return min(70, 10 + int(60 * min(done, len(items)) / len(items)))

    def _raise_if_cancelled(self, task_id):
        snapshot = self.task_store.checkpoint_cancel(task_id, self.now())
        if snapshot is None or snapshot['stage'] == 'cancelled':
            raise CancelledTask()

    def execute_task(self, task_id):
        task = self.task_store.begin_preparing(task_id, self.instance_id, self.now())
        if task is None:
            return
        staging_dir = self.staging_root / task_id
        tx = None
        try:
            self._cleanup_dir(staging_dir)
            staged = self._prepare(task, staging_dir)
            self._raise_if_cancelled(task_id)
            with self.writer.file_lock(timeout=10.0):
                if not self.writer.verify(self.instance_id, self.writer_generation):
                    raise ExecError('stale_executor')
                if self.task_store.has_recovery_required():
                    raise ExecError('recovery_required')
                self._raise_if_cancelled(task_id)
                plan, acceptance, protected = self._load_and_recheck(task, staged)
                entries, runtime, original_loaded = self._build_entries(
                    task, plan, staged, acceptance, protected)
                tx = self._record(task, plan, entries, runtime, original_loaded)
                self._raise_if_cancelled(task_id)
                started = self.task_store.begin_applying_tx(task_id, tx, self.now())
                if started is None:
                    self._cleanup_tx_dirs(tx)
                    self._safe_cleanup_dir(staging_dir)
                    return
                tx['state'] = 'applying'
                tx['updated_at'] = self.now()
                try:
                    self._apply_and_commit(task_id, tx, staging_dir)
                except ExecError as exc:
                    self._handle_apply_failure(task_id, tx, exc)
                return
        except CancelledTask:
            self._finish_cancelled(task_id, tx)
            self._safe_cleanup_dir(staging_dir)
            return
        except ExecError as exc:
            self._finish_failed_before_apply(task_id, tx, exc)
            self._safe_cleanup_dir(staging_dir)
            return
        except Exception as exc:
            try:
                current = self.task_store.get_task(task_id)
                stage = current['stage'] if current is not None else None
            except Exception:
                stage = None
            self._log_exception(task_id, stage, None, None, exc)
            self._emergency_recovery_required(task_id, tx)
            self._safe_cleanup_dir(staging_dir)
            return

    def _prepare(self, task, staging_dir):
        plan = self.plan_store.get_plan(task['plan_id'])
        if plan is None:
            raise ExecError('plan_not_found')
        staged = {}
        for index, action in enumerate(plan.get('file_actions') or []):
            kind = action.get('action')
            if kind not in ('install', 'replace', 'downgrade'):
                continue
            plugin_id = action.get('plugin_id')
            version = action.get('to_version')
            sha = action.get('sha256')
            repo_id = action.get('repo_id')
            size = action.get('size')
            if not isinstance(sha, str) or not _SHA.fullmatch(sha) or not repo_id or not version:
                raise ExecError('digest_missing', plugin_id=plugin_id, item_index=index)
            if kind in ('replace', 'downgrade') and action.get('format') not in ('solo', 'archive'):
                raise ExecError('invalid_artifact', plugin_id=plugin_id, item_index=index)
            try:
                data = self._repositories().artifact(repo_id, plugin_id, version, sha, size)
            except ArtifactError as exc:
                raise ExecError(exc.code, plugin_id=plugin_id, item_index=index) from None
            except ExecError:
                raise
            except Exception:
                raise ExecError('download_failed', plugin_id=plugin_id, item_index=index) from None
            self._raise_if_cancelled(task['task_id'])
            try:
                candidate = self._repositories().candidate_info(repo_id, plugin_id, version)
            except Exception:
                candidate = None
            expected_deps = candidate['dependencies'] if isinstance(candidate, Mapping) else None
            try:
                info = validate_artifact(data, plugin_id, version, expected_deps)
            except ExecError as exc:
                exc.plugin_id = plugin_id
                exc.item_index = index
                raise
            if kind in ('replace', 'downgrade') and info['format'] != action.get('format'):
                raise ExecError('artifact_mismatch', plugin_id=plugin_id, item_index=index)
            self._ensure_state_dir(staging_dir)
            path = staging_dir / f"{index}-{plugin_id}.{info['extension'].lstrip('.')}"
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0), 0o600)
                with os.fdopen(fd, 'wb') as out:
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
            except OSError:
                raise ExecError('download_failed', plugin_id=plugin_id, item_index=index) from None
            if _hash_or_none(path) != sha:
                raise ExecError('artifact_mismatch', plugin_id=plugin_id, item_index=index)
            staged[index] = {'path': path, 'sha256': sha, 'size': len(data),
                             'format': info['format'], 'extension': info['extension']}
        return staged

    def _load_and_recheck(self, task, staged):
        plan = self.plan_store.get_plan(task['plan_id'])
        if plan is None:
            raise ExecError('plan_not_found')
        acceptance = self.plan_store.acceptance_for_task(task['task_id'])
        if (acceptance is None or acceptance.get('plan_id') != plan['plan_id']
                or acceptance.get('confirmation') != plan['confirmation']
                or acceptance.get('approver') != plan['approver']
                or plan.get('approval', {}).get('status') != 'approved'
                or plan.get('acceptance_id') is None):
            raise ExecError('invalid_task')
        if plan.get('action') != task['action'] or plan.get('plugin_id') != task['plugin_id']:
            raise ExecError('invalid_task')
        plan_instance = plan['instance']
        executor = task['executor']
        if plan_instance.get('instance_id') != executor['instance_id']:
            raise ExecError('plan_stale')
        if plan['initiator']['kind'] == 'web_admin':
            for field in ('generation', 'provider', 'server_id'):
                if plan_instance.get(field) != executor.get(field):
                    raise ExecError('plan_stale')
        if plan['initiator']['kind'] == 'plugin':
            if not self.authorize_check(plan):
                raise ExecError('permission_denied')
        try:
            protected = set(self.protected_loader())
        except PlanError as exc:
            raise ExecError(exc.code) from None
        try:
            policy_items = self._repositories().list_repositories()['items']
        except ExecError:
            raise
        except Exception:
            raise ExecError('repository_config_invalid') from None
        try:
            rows = inventory(self.server, self.provenance)
        except Exception:
            raise ExecError('inventory_unavailable') from None
        diffs = compute_stale_diff(plan, inventory_rows=rows, protected=protected,
                                   repositories=policy_items)
        if diffs:
            raise ExecError('plan_stale')
        if plan.get('blocked'):
            raise ExecError('plan_blocked')
        if not plan.get('file_actions'):
            raise ExecError('no_changes')
        for action in plan['file_actions']:
            if action.get('plugin_id') in protected:
                raise ExecError('plan_stale')
        return plan, acceptance, protected

    def _build_entries(self, task, plan, staged, acceptance, protected):
        dirs = _plugin_directories(self.server)
        copies = _copies(self.server, self.provenance, dirs=dirs)
        entries = []
        entries_by_pid = {}
        for index, action in enumerate(plan['file_actions']):
            kind = action.get('action')
            pid = action.get('plugin_id')
            if pid in protected:
                raise ExecError('plan_stale', plugin_id=pid, item_index=index)
            from_version = action.get('from_version')
            to_version = action.get('to_version')
            fingerprint = action.get('fingerprint')
            dir_index = action.get('directory_index')
            entry = {
                'index': index, 'item_index': index, 'plugin_id': pid, 'action': kind,
                'status': 'pending', 'target_path': '', 'raw_target': '',
                'before_path': None, 'after_path': None, 'raw_before': None, 'raw_after': None,
                'quarantine_path': None, 'backup_path': None, 'staged_path': None,
                'before_fingerprint': fingerprint, 'after_fingerprint': None,
                'before_version': from_version, 'after_version': to_version,
                'from_version': from_version, 'to_version': to_version,
                'repo_id': action.get('repo_id'), 'sha256': action.get('sha256'), 'size': action.get('size'),
                'format': action.get('format'), 'enabled_before': action.get('enabled') is True,
                'enabled_after': action.get('enabled') is True,
                'loaded_before': action.get('loaded') is True,
                'loaded_after': action.get('loaded') is True,
                'directory_index': dir_index, 'filename': None, 'error': None, 'done_at': None,
            }
            if kind == 'install':
                info = staged.get(index)
                if info is None:
                    raise ExecError('invalid_artifact', plugin_id=pid, item_index=index)
                target = dirs[0]['abs'] / (pid + info['extension'])
                raw_target = dirs[0]['raw'] / (pid + info['extension'])
                if _exists(target) or any(row['plugin_id'] == pid for row in copies):
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                entry.update({
                    'target_path': str(target), 'raw_target': str(raw_target),
                    'after_path': str(target), 'raw_after': str(raw_target),
                    'after_fingerprint': info['sha256'], 'after_version': to_version,
                    'from_version': None, 'before_version': None, 'before_fingerprint': None,
                    'staged_path': str(info['path']), 'format': info['format'],
                    'enabled_before': False, 'enabled_after': True,
                    'loaded_before': False, 'loaded_after': True,
                    'directory_index': 0, 'filename': target.name,
                })
            elif kind in ('replace', 'downgrade'):
                info = staged.get(index)
                if info is None:
                    raise ExecError('invalid_artifact', plugin_id=pid, item_index=index)
                matches = [row for row in copies if row['plugin_id'] == pid
                           and row['directory_index'] == dir_index and row['fingerprint'] == fingerprint
                           and row['version'] == from_version and _safe_copy(row)]
                if len(matches) != 1:
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                row = matches[0]
                path = row['path']
                if _hash_or_none(path) != fingerprint:
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                if (row['enabled'] != entry['enabled_before'] or row['loaded'] != entry['loaded_before']
                        or info['format'] != action.get('format')):
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                entry.update({
                    'target_path': str(path), 'raw_target': row['raw_path'],
                    'before_path': str(path), 'after_path': str(path),
                    'raw_before': row['raw_path'], 'raw_after': row['raw_path'],
                    'after_fingerprint': info['sha256'], 'after_version': to_version,
                    'staged_path': str(info['path']), 'format': info['format'],
                    'directory_index': row['directory_index'], 'filename': path.name,
                })
            elif kind == 'disable':
                matches = [row for row in copies if row['plugin_id'] == pid
                           and row['directory_index'] == dir_index and row['fingerprint'] == fingerprint
                           and row['version'] == from_version and _safe_copy(row)]
                if len(matches) != 1 or matches[0]['enabled'] is not True:
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                row = matches[0]
                path = row['path']
                after = path.parent / (path.name + '.disabled')
                if _hash_or_none(path) != fingerprint or _exists(after):
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                entry.update({
                    'target_path': str(after), 'raw_target': row['raw_path'] + '.disabled',
                    'before_path': str(path), 'after_path': str(after),
                    'raw_before': row['raw_path'], 'raw_after': row['raw_path'] + '.disabled',
                    'after_fingerprint': fingerprint, 'after_version': from_version,
                    'enabled_before': True, 'enabled_after': False,
                    'loaded_before': row['loaded'], 'loaded_after': False,
                    'directory_index': row['directory_index'], 'filename': path.name,
                })
            elif kind == 'enable':
                matches = [row for row in copies if row['plugin_id'] == pid
                           and row['directory_index'] == dir_index and row['fingerprint'] == fingerprint
                           and row['version'] == from_version and _safe_copy(row)]
                if len(matches) != 1 or matches[0]['enabled'] is not False:
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                row = matches[0]
                path = row['path']
                if not path.name.endswith('.disabled'):
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                after = path.parent / path.name[:-len('.disabled')]
                if _hash_or_none(path) != fingerprint or _exists(after):
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                raw_after = row['raw_path'][:-len('.disabled')] if row['raw_path'].endswith('.disabled') else str(after)
                entry.update({
                    'target_path': str(after), 'raw_target': raw_after,
                    'before_path': str(path), 'after_path': str(after),
                    'raw_before': row['raw_path'], 'raw_after': raw_after,
                    'after_fingerprint': fingerprint, 'after_version': from_version,
                    'enabled_before': False, 'enabled_after': True,
                    'loaded_before': False, 'loaded_after': True,
                    'directory_index': row['directory_index'], 'filename': after.name,
                })
            elif kind == 'quarantine':
                matches = [row for row in copies if row['plugin_id'] == pid
                           and row['directory_index'] == dir_index and row['fingerprint'] == fingerprint
                           and row['version'] == from_version and _safe_copy(row)]
                if len(matches) != 1:
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                row = matches[0]
                path = row['path']
                if _hash_or_none(path) != fingerprint:
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                entry.update({
                    'target_path': str(path), 'raw_target': row['raw_path'],
                    'before_path': str(path), 'after_path': None,
                    'raw_before': row['raw_path'], 'raw_after': None,
                    'after_fingerprint': None, 'after_version': None,
                    'enabled_before': row['enabled'], 'enabled_after': False,
                    'loaded_before': row['loaded'], 'loaded_after': False,
                    'directory_index': row['directory_index'], 'filename': path.name,
                })
            elif kind == 'reload':
                matches = [row for row in copies if row['plugin_id'] == pid
                           and row['directory_index'] == dir_index and row['fingerprint'] == fingerprint
                           and row['version'] == from_version and _safe_copy(row)]
                if len(matches) != 1 or matches[0]['loaded'] is not True or matches[0]['enabled'] is not True:
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                row = matches[0]
                path = row['path']
                if _hash_or_none(path) != fingerprint:
                    raise ExecError('state_changed', plugin_id=pid, item_index=index)
                entry.update({
                    'target_path': str(path), 'raw_target': row['raw_path'],
                    'before_path': str(path), 'after_path': str(path),
                    'raw_before': row['raw_path'], 'raw_after': row['raw_path'],
                    'after_fingerprint': fingerprint, 'after_version': from_version,
                    'enabled_before': True, 'enabled_after': True,
                    'loaded_before': True, 'loaded_after': True,
                    'directory_index': row['directory_index'], 'filename': path.name,
                })
            else:
                raise ExecError('invalid_plan', plugin_id=pid, item_index=index)
            entries.append(entry)
            entries_by_pid[pid] = entry

        downtime = plan.get('downtime_scope') or {}
        stop_list = downtime.get('stop') or []
        start_list = downtime.get('start') or []
        runtime = []
        original_loaded = {}
        for item in stop_list:
            pid = item.get('plugin_id')
            if pid in protected:
                raise ExecError('plan_stale', plugin_id=pid)
            rows = [row for row in copies if row['plugin_id'] == pid and row['loaded'] and _safe_copy(row)]
            if len(rows) != 1 or rows[0]['version'] != item.get('version'):
                raise ExecError('state_changed', plugin_id=pid)
            row = rows[0]
            entry = entries_by_pid.get(pid)
            if entry is not None and entry['before_path'] is not None:
                path = Path(entry['before_path'])
                raw = entry['raw_before']
                dir_index = entry['directory_index']
            else:
                path = row['path']
                raw = row['raw_path']
                dir_index = row['directory_index']
            runtime.append({
                'plugin_id': pid, 'phase': 'stop', 'status': 'pending',
                'version': item.get('version'), 'enabled': item.get('enabled') is True,
                'restart': item.get('restart') is True, 'path': str(path), 'raw_path': raw,
                'directory_index': dir_index, 'filename': path.name, 'error': None,
            })
            original_loaded[pid] = {
                'version': item.get('version'), 'enabled': item.get('enabled') is True,
                'path': str(path), 'raw_path': raw, 'directory_index': dir_index,
                'filename': path.name,
            }
        for item in start_list:
            pid = item.get('plugin_id')
            if pid in protected:
                raise ExecError('plan_stale', plugin_id=pid)
            entry = entries_by_pid.get(pid)
            if entry is not None and entry['after_path'] is not None and entry['action'] in (
                    'install', 'replace', 'downgrade', 'enable', 'reload'):
                path = Path(entry['after_path'])
                raw = entry['raw_after']
                dir_index = entry['directory_index']
            else:
                rows = [row for row in copies if row['plugin_id'] == pid
                        and row['version'] == item.get('version') and _safe_copy(row)]
                if len(rows) != 1:
                    raise ExecError('state_changed', plugin_id=pid)
                row = rows[0]
                path = row['path']
                raw = row['raw_path']
                dir_index = row['directory_index']
            runtime.append({
                'plugin_id': pid, 'phase': 'start', 'status': 'pending',
                'version': item.get('version'), 'enabled': item.get('enabled') is True,
                'restart': False, 'path': str(path), 'raw_path': raw,
                'directory_index': dir_index, 'filename': path.name, 'error': None,
            })
        return entries, runtime, original_loaded

    def _record(self, task, plan, entries, runtime, original_loaded):
        now = self.now()
        tx_id = 'tx-' + uuid4().hex
        tx = {
            'tx_id': tx_id, 'task_id': task['task_id'], 'plan_id': plan['plan_id'],
            'confirmation': plan['confirmation'], 'action': plan['action'],
            'plugin_id': plan['plugin_id'], 'state': 'recorded', 'created_at': now,
            'updated_at': now, 'committed_at': None, 'entries': entries,
            'runtime': runtime, 'stop_order': [item['plugin_id'] for item in runtime if item['phase'] == 'stop'],
            'start_order': [item['plugin_id'] for item in runtime if item['phase'] == 'start'],
            'original_loaded': original_loaded,
        }
        try:
            for entry in entries:
                kind = entry['action']
                pid = entry['plugin_id']
                if kind in ('replace', 'downgrade', 'quarantine'):
                    dest = self._tx_dir(self.quarantine_root, tx_id) / (
                        f"{entry['index']}-{pid}-{entry['before_version']}-{entry['before_fingerprint'][:16]}.bin")
                    if _hash_or_none(entry['before_path']) != entry['before_fingerprint']:
                        raise ExecError('state_changed', plugin_id=pid, item_index=entry['item_index'])
                    _copy_verified(entry['before_path'], dest, entry['before_fingerprint'], code='backup_failed')
                    entry['quarantine_path'] = str(dest)
                    entry['backup_path'] = str(dest)
                elif kind in ('disable', 'enable'):
                    dest = self._tx_dir(self.backup_root, tx_id) / (
                        f"{entry['index']}-{pid}-{entry['before_fingerprint'][:16]}.bak")
                    if _hash_or_none(entry['before_path']) != entry['before_fingerprint']:
                        raise ExecError('state_changed', plugin_id=pid, item_index=entry['item_index'])
                    _copy_verified(entry['before_path'], dest, entry['before_fingerprint'], code='backup_failed')
                    entry['backup_path'] = str(dest)
            try:
                self.task_store.save_transaction(tx)
            except TaskStoreError as exc:
                raise ExecError(exc.code) from None
        except Exception:
            self._cleanup_tx_dirs(tx)
            raise
        snapshot = self.task_store.get_task(task['task_id'])
        if snapshot is not None and snapshot['stage'] == 'preparing':
            self.task_store.update_task(
                task['task_id'], lambda current: {'progress': max(current.get('progress') or 0, 5)},
                now=now, event={'code': 'backup_done', 'at': now, 'stage': 'preparing'})
        return tx

    def _runtime(self, tx, pid, phase):
        for item in tx['runtime']:
            if item['plugin_id'] == pid and item['phase'] == phase:
                return item
        return None

    def _restart_item_indices(self, task):
        return {item['plugin_id']: index for index, item in enumerate(task.get('items') or [])
                if item['action'] == 'restart'}

    def _apply_and_commit(self, task_id, tx, staging_dir):
        now = self.now()
        task = self.task_store.get_task(task_id)
        if task is None:
            raise ExecError('invalid_task')
        restart_items = self._restart_item_indices(task)

        for rt in [item for item in tx['runtime'] if item['phase'] == 'stop']:
            pid = rt['plugin_id']
            rt['status'] = 'stopping'
            tx['updated_at'] = now
            self.task_store.save_transaction(tx)
            copies = _copies(self.server, self.provenance)
            if not any(row['plugin_id'] == pid and row['loaded'] for row in copies):
                rt['status'] = 'failed'
                rt['error'] = 'state_changed'
                self.task_store.save_transaction(tx)
                raise ExecError('state_changed', plugin_id=pid)
            if pid in restart_items:
                task = self.task_store.get_task(task_id)
                self._set_item(task_id, restart_items[pid], 'running', event_code='item_started',
                               plugin_id=pid, now=now, progress=self._apply_progress(task))
            try:
                result = self.server.unload_plugin(pid)
            except Exception:
                result = None
            if result is not True:
                rt['status'] = 'failed'
                rt['error'] = 'unload_failed'
                tx['updated_at'] = now
                self.task_store.save_transaction(tx)
                if pid in restart_items:
                    self._set_item(task_id, restart_items[pid], 'failed', error='unload_failed',
                                   event_code='item_failed', plugin_id=pid, now=now)
                raise ExecError('unload_failed', plugin_id=pid)
            after = _copies(self.server, self.provenance)
            if any(row['plugin_id'] == pid and row['loaded'] for row in after):
                rt['status'] = 'failed'
                rt['error'] = 'unload_failed'
                tx['updated_at'] = now
                self.task_store.save_transaction(tx)
                raise ExecError('unload_failed', plugin_id=pid)
            rt['status'] = 'stopped'
            tx['updated_at'] = now
            self.task_store.save_transaction(tx)

        for entry in tx['entries']:
            index = entry['item_index']
            pid = entry['plugin_id']
            kind = entry['action']
            entry['status'] = 'applying'
            tx['updated_at'] = now
            self.task_store.save_transaction(tx)
            task = self.task_store.get_task(task_id)
            self._set_item(task_id, index, 'running', event_code='item_started', plugin_id=pid,
                           now=now, progress=self._apply_progress(task))
            try:
                if kind == 'install':
                    target = Path(entry['after_path'])
                    if _exists(target):
                        raise ExecError('state_changed', plugin_id=pid, item_index=index)
                    _atomic_replace_from_file(entry['staged_path'], target, tx['tx_id'],
                                              entry['after_fingerprint'])
                    if _hash_or_none(target) != entry['after_fingerprint']:
                        raise ExecError('replace_failed', plugin_id=pid, item_index=index)
                elif kind in ('replace', 'downgrade'):
                    target = Path(entry['before_path'])
                    if _hash_or_none(target) != entry['before_fingerprint']:
                        raise ExecError('state_changed', plugin_id=pid, item_index=index)
                    _atomic_replace_from_file(entry['staged_path'], target, tx['tx_id'],
                                              entry['after_fingerprint'])
                    if _hash_or_none(target) != entry['after_fingerprint']:
                        raise ExecError('replace_failed', plugin_id=pid, item_index=index)
                elif kind == 'disable':
                    before = Path(entry['before_path'])
                    after = Path(entry['after_path'])
                    if _hash_or_none(before) != entry['before_fingerprint'] or _exists(after):
                        raise ExecError('state_changed', plugin_id=pid, item_index=index)
                    loaded = _copies(self.server, self.provenance)
                    if any(row['plugin_id'] == pid and row['loaded'] for row in loaded):
                        raise ExecError('state_changed', plugin_id=pid, item_index=index)
                    try:
                        os.replace(before, after)
                    except OSError:
                        raise ExecError('disable_failed', plugin_id=pid, item_index=index) from None
                    if _exists(before) or _hash_or_none(after) != entry['before_fingerprint']:
                        raise ExecError('disable_failed', plugin_id=pid, item_index=index)
                elif kind == 'enable':
                    before = Path(entry['before_path'])
                    after = Path(entry['after_path'])
                    if _hash_or_none(before) != entry['before_fingerprint'] or _exists(after):
                        raise ExecError('state_changed', plugin_id=pid, item_index=index)
                    try:
                        os.replace(before, after)
                    except OSError:
                        raise ExecError('enable_failed', plugin_id=pid, item_index=index) from None
                    if _exists(before) or _hash_or_none(after) != entry['before_fingerprint']:
                        raise ExecError('enable_failed', plugin_id=pid, item_index=index)
                elif kind == 'quarantine':
                    before = Path(entry['before_path'])
                    quarantine = Path(entry['quarantine_path'])
                    if _hash_or_none(before) != entry['before_fingerprint']:
                        raise ExecError('state_changed', plugin_id=pid, item_index=index)
                    if _hash_or_none(quarantine) != entry['before_fingerprint']:
                        raise ExecError('quarantine_failed', plugin_id=pid, item_index=index)
                    loaded = _copies(self.server, self.provenance)
                    if any(row['plugin_id'] == pid and row['loaded'] for row in loaded):
                        raise ExecError('state_changed', plugin_id=pid, item_index=index)
                    try:
                        os.unlink(before)
                        _fsync_dir(before.parent)
                    except OSError:
                        raise ExecError('quarantine_failed', plugin_id=pid, item_index=index) from None
                    if _exists(before):
                        raise ExecError('quarantine_failed', plugin_id=pid, item_index=index)
                elif kind == 'reload':
                    if _hash_or_none(entry['before_path']) != entry['before_fingerprint']:
                        raise ExecError('state_changed', plugin_id=pid, item_index=index)
                else:
                    raise ExecError('invalid_plan', plugin_id=pid, item_index=index)
            except ExecError as exc:
                entry['status'] = 'failed'
                entry['error'] = exc.code
                tx['updated_at'] = now
                self.task_store.save_transaction(tx)
                if exc.item_index is None:
                    exc.item_index = index
                if exc.plugin_id is None:
                    exc.plugin_id = pid
                task = self.task_store.get_task(task_id)
                self._set_item(task_id, index, 'failed', error=exc.code, event_code='item_failed',
                               plugin_id=pid, now=now, progress=self._apply_progress(task))
                raise
            except Exception as exc:
                self._log_exception(task_id, 'applying', pid, index, exc)
                entry['status'] = 'failed'
                entry['error'] = 'internal_error'
                tx['updated_at'] = now
                self.task_store.save_transaction(tx)
                task = self.task_store.get_task(task_id)
                self._set_item(task_id, index, 'failed', error='internal_error',
                               event_code='item_failed', plugin_id=pid, now=now,
                               progress=self._apply_progress(task))
                raise ExecError('internal_error', plugin_id=pid, item_index=index) from None
            entry['status'] = 'done'
            entry['done_at'] = now
            tx['updated_at'] = now
            self.task_store.save_transaction(tx)
            task = self.task_store.get_task(task_id)
            self._set_item(task_id, index, 'succeeded', event_code='item_done', plugin_id=pid,
                           now=now, progress=self._apply_progress(task))

        for rt in [item for item in tx['runtime'] if item['phase'] == 'start']:
            pid = rt['plugin_id']
            rt['status'] = 'starting'
            tx['updated_at'] = now
            self.task_store.save_transaction(tx)
            path = Path(rt['path'])
            expected = rt['version']
            copies = _copies(self.server, self.provenance)
            loaded = [row for row in copies if row['plugin_id'] == pid and row['loaded']]
            if loaded:
                row = loaded[0]
                if row['version'] != expected or row['path'] != path:
                    rt['status'] = 'failed'
                    rt['error'] = 'load_failed'
                    self.task_store.save_transaction(tx)
                    raise ExecError('load_failed', plugin_id=pid)
            else:
                try:
                    result = self.server.load_plugin(rt['raw_path'])
                except Exception:
                    result = None
                if result is not True:
                    rt['status'] = 'failed'
                    rt['error'] = 'load_failed'
                    tx['updated_at'] = now
                    self.task_store.save_transaction(tx)
                    if pid in restart_items:
                        self._set_item(task_id, restart_items[pid], 'failed', error='load_failed',
                                       event_code='item_failed', plugin_id=pid, now=now)
                    raise ExecError('load_failed', plugin_id=pid)
            meta = None
            loaded_path = None
            try:
                meta = self.server.get_plugin_metadata(pid)
                loaded_path = self.server.get_plugin_file_path(pid)
            except Exception:
                pass
            version = meta.get('version') if isinstance(meta, Mapping) else getattr(meta, 'version', None)
            if (meta is None or str(version) != expected or not loaded_path
                    or Path(os.path.abspath(loaded_path)) != path):
                rt['status'] = 'failed'
                rt['error'] = 'verify_failed'
                tx['updated_at'] = now
                self.task_store.save_transaction(tx)
                if pid in restart_items:
                    self._set_item(task_id, restart_items[pid], 'failed', error='verify_failed',
                                   event_code='item_failed', plugin_id=pid, now=now)
                raise ExecError('verify_failed', plugin_id=pid)
            rt['status'] = 'started'
            tx['updated_at'] = now
            self.task_store.save_transaction(tx)
            if pid in restart_items:
                task = self.task_store.get_task(task_id)
                self._set_item(task_id, restart_items[pid], 'succeeded', event_code='item_done',
                               plugin_id=pid, now=now, progress=self._apply_progress(task))

        tx['state'] = 'verifying'
        tx['updated_at'] = now
        task = self.task_store.get_task(task_id)
        self.task_store.update_with_transaction(
            task_id, tx,
            lambda current: {'stage': 'verifying', 'progress': max(current.get('progress') or 0, 85)},
            now=now, event={'code': 'verifying', 'at': now, 'stage': 'verifying'})
        try:
            self._verify(tx)
        except ExecError as exc:
            raise exc
        for entry in tx['entries']:
            if entry['action'] in ('install', 'replace', 'downgrade'):
                try:
                    self.provenance.record(entry['plugin_id'], entry['after_version'],
                                           entry['after_fingerprint'], entry['repo_id'],
                                           recorded_at=now)
                except Exception:
                    raise ExecError('provenance_failed', plugin_id=entry['plugin_id'],
                                    item_index=entry['item_index']) from None
        task = self.task_store.get_task(task_id)
        items = copy.deepcopy(task.get('items') or [])
        for item in items:
            if item['status'] == 'pending':
                item['status'] = 'skipped'
        tx['state'] = 'committed'
        tx['committed_at'] = now
        tx['updated_at'] = now
        self.task_store.update_with_transaction(
            task_id, tx,
            lambda current: {'stage': 'succeeded', 'progress': 100, 'items': items,
                             'error': None, 'recovery': {'state': 'none',
                                                         'transaction_id': tx['tx_id'], 'code': None}},
            now=now, event={'code': 'succeeded', 'at': now, 'stage': 'succeeded'})
        try:
            self._cleanup_dir(staging_dir)
        except OSError:
            try:
                self.task_store.add_warning(task_id, {'code': 'cleanup_failed'}, now)
            except TaskStoreError:
                pass

    def _entry_file_state(self, entry):
        kind = entry['action']
        if kind == 'install':
            after = entry.get('after_path')
            if not _exists(after):
                return 'before'
            return 'after' if _hash_or_none(after) == entry.get('after_fingerprint') else 'uncertain'
        if kind in ('replace', 'downgrade'):
            before = entry.get('before_path')
            current = _hash_or_none(before)
            if current == entry.get('before_fingerprint'):
                return 'before'
            if current == entry.get('after_fingerprint'):
                return 'after'
            return 'uncertain'
        if kind in ('disable', 'enable'):
            before = entry.get('before_path')
            after = entry.get('after_path')
            if _hash_or_none(before) == entry.get('before_fingerprint'):
                return 'before'
            if not _exists(before) and _hash_or_none(after) == entry.get('before_fingerprint'):
                return 'after'
            return 'uncertain'
        if kind == 'quarantine':
            before = entry.get('before_path')
            quarantine = entry.get('quarantine_path')
            if _hash_or_none(before) == entry.get('before_fingerprint'):
                return 'before'
            if not _exists(before) and _hash_or_none(quarantine) == entry.get('before_fingerprint'):
                return 'after'
            return 'uncertain'
        if kind == 'reload':
            return 'before' if _hash_or_none(entry.get('before_path')) == entry.get('before_fingerprint') else 'uncertain'
        return 'uncertain'

    def _verify(self, tx):
        copies = _copies(self.server, self.provenance)
        by_id = {}
        for row in copies:
            by_id.setdefault(row['plugin_id'], []).append(row)
        for entry in tx['entries']:
            pid = entry['plugin_id']
            kind = entry['action']
            rows = [row for row in by_id.get(pid, []) if row['metadata_status'] == 'ok']
            index = entry['item_index']
            if kind in ('install', 'replace', 'downgrade'):
                if len(rows) != 1:
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
                row = rows[0]
                if (row['version'] != entry['after_version']
                        or row['enabled'] != entry['enabled_after']
                        or row['loaded'] != entry['loaded_after']
                        or row['fingerprint'] != entry['after_fingerprint']
                        or row['path'] != Path(entry['after_path'])
                        or row['directory_index'] != entry['directory_index']
                        or row['format'] != entry['format']
                        or row['duplicate']):
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
            elif kind == 'disable':
                if len(rows) != 1:
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
                row = rows[0]
                if (row['enabled'] is not False or row['loaded'] is not False
                        or row['version'] != entry['before_version']
                        or row['fingerprint'] != entry['before_fingerprint']
                        or row['path'] != Path(entry['after_path'])
                        or row['duplicate']):
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
            elif kind == 'enable':
                if len(rows) != 1:
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
                row = rows[0]
                if (row['enabled'] is not True or row['loaded'] is not True
                        or row['version'] != entry['before_version']
                        or row['fingerprint'] != entry['before_fingerprint']
                        or row['path'] != Path(entry['after_path'])
                        or row['duplicate']):
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
            elif kind == 'reload':
                if len(rows) != 1:
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
                row = rows[0]
                if (row['enabled'] is not True or row['loaded'] is not True
                        or row['version'] != entry['before_version']
                        or row['fingerprint'] != entry['before_fingerprint']
                        or row['path'] != Path(entry['before_path'])
                        or row['duplicate']):
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
            elif kind == 'quarantine':
                if rows or _exists(entry['before_path']):
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
                if _hash_or_none(entry['quarantine_path']) != entry['before_fingerprint']:
                    raise ExecError('verify_failed', plugin_id=pid, item_index=index)
        start_order = set(tx.get('start_order') or [])
        for rt in tx['runtime']:
            pid = rt['plugin_id']
            rows = [row for row in by_id.get(pid, []) if row['metadata_status'] == 'ok']
            if rt['phase'] == 'start':
                loaded = [row for row in rows if row['loaded']]
                if (len(loaded) != 1 or loaded[0]['version'] != rt['version']
                        or loaded[0]['path'] != Path(rt['path'])
                        or loaded[0]['enabled'] is not True):
                    raise ExecError('verify_failed', plugin_id=pid)
            elif pid not in start_order:
                if any(row['loaded'] for row in rows):
                    raise ExecError('verify_failed', plugin_id=pid)

    def _unload_if_loaded(self, pid):
        copies = _copies(self.server, self.provenance)
        if not any(row['plugin_id'] == pid and row['loaded'] for row in copies):
            return
        try:
            result = self.server.unload_plugin(pid)
        except Exception:
            result = None
        if result is not True:
            raise _Uncertain('unload_failed')
        after = _copies(self.server, self.provenance)
        if any(row['plugin_id'] == pid and row['loaded'] for row in after):
            raise _Uncertain('unload_failed')

    def _restore_runtime_original(self, tx):
        original = tx.get('original_loaded') or {}
        stop_order = tx.get('stop_order') or []
        for pid in reversed(stop_order):
            info = original.get(pid)
            if not info:
                continue
            copies = _copies(self.server, self.provenance)
            loaded = [row for row in copies if row['plugin_id'] == pid and row['loaded']]
            expected_path = Path(info['path'])
            if len(loaded) == 1 and loaded[0]['version'] == info['version'] and loaded[0]['path'] == expected_path:
                continue
            if loaded:
                self._unload_if_loaded(pid)
            if not expected_path.is_file() or _is_link(expected_path):
                raise _Uncertain('rollback_failed')
            try:
                result = self.server.load_plugin(info['raw_path'])
            except Exception:
                result = None
            if result is not True:
                raise _Uncertain('load_failed')
            copies = _copies(self.server, self.provenance)
            loaded = [row for row in copies if row['plugin_id'] == pid and row['loaded']]
            if (len(loaded) != 1 or loaded[0]['version'] != info['version']
                    or loaded[0]['path'] != expected_path):
                raise _Uncertain('load_failed')
        for rt in tx.get('runtime') or []:
            if rt['phase'] == 'start' and rt['plugin_id'] not in original:
                self._unload_if_loaded(rt['plugin_id'])

    def _compensate(self, task_id, tx, original_exc):
        tx['state'] = 'rolling_back'
        tx['updated_at'] = self.now()
        self.task_store.save_transaction(tx)
        pre_states = {entry['index']: self._entry_file_state(entry) for entry in tx['entries']}
        unload_candidates = []
        for entry in reversed(tx['entries']):
            if pre_states.get(entry['index']) == 'after' and entry['action'] in (
                    'install', 'replace', 'downgrade', 'disable', 'enable', 'quarantine'):
                pid = entry['plugin_id']
                if pid not in unload_candidates:
                    unload_candidates.append(pid)
        for pid in unload_candidates:
            self._unload_if_loaded(pid)
            for rt in tx['runtime']:
                if rt['plugin_id'] == pid and rt['status'] in ('stopping', 'stopped', 'starting', 'started', 'failed'):
                    rt['status'] = 'compensated'
                    rt['error'] = None
                    tx['updated_at'] = self.now()
                    self.task_store.save_transaction(tx)

        for entry in reversed(tx['entries']):
            state = self._entry_file_state(entry)
            if state == 'uncertain':
                entry['status'] = 'uncertain'
                tx['updated_at'] = self.now()
                self.task_store.save_transaction(tx)
                raise _Uncertain('state_changed')
            if state == 'before':
                entry['status'] = 'compensated'
                entry['error'] = None
                tx['updated_at'] = self.now()
                self.task_store.save_transaction(tx)
                continue
            kind = entry['action']
            pid = entry['plugin_id']
            try:
                if kind == 'install':
                    dest = self._tx_dir(self.quarantine_root, tx['tx_id']) / (
                        f"rolledback-{entry['index']}-{pid}-{entry['after_fingerprint'][:16]}.bin")
                    _move_to_quarantine(entry['after_path'], dest, entry['after_fingerprint'])
                    entry['rollback_path'] = str(dest)
                    if _exists(entry['after_path']):
                        raise _Uncertain('rollback_failed')
                elif kind in ('replace', 'downgrade'):
                    backup = entry.get('backup_path')
                    if _hash_or_none(backup) != entry['before_fingerprint']:
                        raise _Uncertain('rollback_failed')
                    data = Path(backup).read_bytes()
                    _atomic_replace_bytes(entry['before_path'], data, tx['tx_id'])
                    if _hash_or_none(entry['before_path']) != entry['before_fingerprint']:
                        raise _Uncertain('rollback_failed')
                elif kind == 'disable':
                    before = Path(entry['before_path'])
                    after = Path(entry['after_path'])
                    if _hash_or_none(after) != entry['before_fingerprint'] or _exists(before):
                        raise _Uncertain('rollback_failed')
                    os.replace(after, before)
                    if _exists(after) or _hash_or_none(before) != entry['before_fingerprint']:
                        raise _Uncertain('rollback_failed')
                elif kind == 'enable':
                    before = Path(entry['before_path'])
                    after = Path(entry['after_path'])
                    if _hash_or_none(after) != entry['before_fingerprint'] or _exists(before):
                        raise _Uncertain('rollback_failed')
                    os.replace(after, before)
                    if _exists(after) or _hash_or_none(before) != entry['before_fingerprint']:
                        raise _Uncertain('rollback_failed')
                elif kind == 'quarantine':
                    quarantine = entry.get('quarantine_path')
                    before = Path(entry['before_path'])
                    if _hash_or_none(quarantine) != entry['before_fingerprint']:
                        raise _Uncertain('rollback_failed')
                    data = Path(quarantine).read_bytes()
                    _atomic_replace_bytes(before, data, tx['tx_id'])
                    if _hash_or_none(before) != entry['before_fingerprint']:
                        raise _Uncertain('rollback_failed')
                elif kind == 'reload':
                    pass
            except _Uncertain:
                entry['status'] = 'uncertain'
                tx['updated_at'] = self.now()
                self.task_store.save_transaction(tx)
                raise
            except ExecError:
                entry['status'] = 'uncertain'
                tx['updated_at'] = self.now()
                self.task_store.save_transaction(tx)
                raise _Uncertain('rollback_failed') from None
            except OSError:
                entry['status'] = 'uncertain'
                tx['updated_at'] = self.now()
                self.task_store.save_transaction(tx)
                raise _Uncertain('rollback_failed') from None
            entry['status'] = 'compensated'
            entry['error'] = None
            tx['updated_at'] = self.now()
            self.task_store.save_transaction(tx)

        self._restore_runtime_original(tx)
        copies = _copies(self.server, self.provenance)
        for entry in tx['entries']:
            state = self._entry_file_state(entry)
            if state != 'before':
                raise _Uncertain('rollback_failed')
        original = tx.get('original_loaded') or {}
        by_id = {}
        for row in copies:
            by_id.setdefault(row['plugin_id'], []).append(row)
        for pid, info in original.items():
            loaded = [row for row in by_id.get(pid, []) if row['loaded']]
            if (len(loaded) != 1 or loaded[0]['version'] != info['version']
                    or loaded[0]['path'] != Path(info['path'])):
                raise _Uncertain('rollback_failed')
        for rt in tx['runtime']:
            if rt['phase'] == 'start' and rt['plugin_id'] not in original:
                if any(row['loaded'] for row in by_id.get(rt['plugin_id'], [])):
                    raise _Uncertain('rollback_failed')
            if rt['phase'] == 'stop' and rt['plugin_id'] not in original:
                if any(row['loaded'] for row in by_id.get(rt['plugin_id'], [])):
                    raise _Uncertain('rollback_failed')
        for rt in tx['runtime']:
            if rt['status'] != 'failed':
                rt['status'] = 'compensated'
        tx['updated_at'] = self.now()
        self.task_store.save_transaction(tx)

    def _compensation_items(self, task, tx):
        items = copy.deepcopy(task.get('items') or [])
        entry_by_item = {entry['item_index']: entry for entry in tx.get('entries') or []}
        runtime_pids = {rt['plugin_id']: rt for rt in tx.get('runtime') or []}
        for index, item in enumerate(items):
            if item['status'] in ('pending',):
                item['status'] = 'skipped'
                continue
            if index in entry_by_item:
                entry = entry_by_item[index]
                if entry['status'] == 'compensated':
                    item['status'] = 'rolled_back'
                elif entry['status'] == 'uncertain':
                    item['status'] = 'failed'
                    item['error'] = {'code': 'rollback_failed'}
                elif item['status'] == 'failed':
                    item['status'] = 'failed'
                else:
                    item['status'] = 'rolled_back'
                continue
            rt = runtime_pids.get(item['plugin_id'])
            if rt is not None and item['status'] != 'failed':
                item['status'] = 'rolled_back'
        return items

    def _handle_apply_failure(self, task_id, tx, exc):
        now = self.now()
        task = self.task_store.get_task(task_id)
        if task is None:
            return
        stage_at_failure = task['stage']
        error = _task_error(exc, stage=stage_at_failure)
        tx['state'] = 'rolling_back'
        tx['updated_at'] = now
        try:
            self.task_store.update_with_transaction(
                task_id, tx,
                lambda current: {'stage': 'rolling_back', 'error': error},
                now=now, event={'code': 'rolling_back', 'at': now, 'stage': 'rolling_back'})
        except TaskStoreError:
            return
        try:
            self._compensate(task_id, tx, exc)
        except _Uncertain as uncertain:
            self._enter_recovery_required(task_id, tx, exc, stage_at_failure, uncertain)
            return
        except Exception:
            self._enter_recovery_required(task_id, tx, exc, stage_at_failure, _Uncertain('rollback_failed'))
            return
        tx['state'] = 'rolled_back'
        tx['updated_at'] = now
        self._cleanup_tx_dirs(tx)
        task = self.task_store.get_task(task_id)
        items = self._compensation_items(task, tx)
        try:
            self.task_store.update_with_transaction(
                task_id, tx,
                lambda current: {'stage': 'rolled_back', 'progress': 100, 'items': items,
                                 'error': error,
                                 'recovery': {'state': 'completed',
                                              'transaction_id': tx['tx_id'], 'code': None}},
                now=now, event={'code': 'rolled_back', 'at': now, 'stage': 'rolled_back'})
        except TaskStoreError:
            return
        try:
            self._cleanup_dir(self.staging_root / task_id)
        except OSError:
            try:
                self.task_store.add_warning(task_id, {'code': 'cleanup_failed'}, now)
            except TaskStoreError:
                pass

    def _enter_recovery_required(self, task_id, tx, exc, stage_at_failure, uncertain):
        now = self.now()
        task = self.task_store.get_task(task_id)
        if task is None or task['stage'] in TASK_TERMINAL_STATUSES:
            return
        tx['state'] = 'recovery_required'
        tx['updated_at'] = now
        error = _task_error(exc, stage=stage_at_failure)
        items = self._compensation_items(task, tx)
        try:
            self.task_store.update_with_transaction(
                task_id, tx,
                lambda current: {'stage': 'recovery_required', 'progress': 100, 'items': items,
                                 'error': error,
                                 'recovery': {'state': 'failed',
                                              'transaction_id': tx['tx_id'],
                                              'code': 'rollback_failed'}},
                now=now, event={'code': 'recovery_required', 'at': now,
                                'stage': 'recovery_required'})
        except TaskStoreError:
            pass

    def _emergency_recovery_required(self, task_id, tx):
        now = self.now()
        task = self.task_store.get_task(task_id)
        if task is None or task['stage'] in TASK_TERMINAL_STATUSES:
            return
        if tx is not None:
            tx['state'] = 'recovery_required'
            tx['updated_at'] = now
            try:
                self.task_store.update_with_transaction(
                    task_id, tx,
                    lambda current: {'stage': 'recovery_required', 'progress': 100,
                                     'error': {'code': 'internal_error', 'stage': current['stage']},
                                     'recovery': {'state': 'failed', 'transaction_id': tx['tx_id'],
                                                  'code': 'internal_error'}},
                    now=now, event={'code': 'recovery_required', 'at': now,
                                    'stage': 'recovery_required'})
            except TaskStoreError:
                pass
        else:
            try:
                self.task_store.update_task(
                    task_id,
                    lambda current: {'stage': 'recovery_required', 'progress': 100,
                                     'error': {'code': 'internal_error', 'stage': current['stage']},
                                     'recovery': {'state': 'failed', 'transaction_id': None,
                                                  'code': 'internal_error'}},
                    now=now, event={'code': 'recovery_required', 'at': now,
                                    'stage': 'recovery_required'})
            except TaskStoreError:
                pass

    def _finish_cancelled(self, task_id, tx):
        now = self.now()
        task = self.task_store.get_task(task_id)
        if task is None or task['stage'] in TASK_TERMINAL_STATUSES:
            if tx is not None:
                try:
                    self.task_store.finish_transaction(tx['tx_id'], 'cancelled', now)
                except TaskStoreError:
                    pass
            return
        items = copy.deepcopy(task.get('items') or [])
        for item in items:
            if item['status'] in ('pending', 'running'):
                item['status'] = 'skipped'
        if tx is not None:
            tx['state'] = 'cancelled'
            tx['updated_at'] = now
            try:
                self.task_store.update_with_transaction(
                    task_id, tx,
                    lambda current: {'stage': 'cancelled', 'progress': 100, 'items': items,
                                     'error': None,
                                     'recovery': {'state': 'none',
                                                  'transaction_id': tx['tx_id'], 'code': None}},
                    now=now, event={'code': 'cancelled', 'at': now, 'stage': 'cancelled'})
            except TaskStoreError:
                pass
        else:
            try:
                self.task_store.update_task(
                    task_id,
                    lambda current: {'stage': 'cancelled', 'progress': 100, 'items': items,
                                     'error': None,
                                     'recovery': {'state': 'none', 'transaction_id': None, 'code': None}},
                    now=now, event={'code': 'cancelled', 'at': now, 'stage': 'cancelled'})
            except TaskStoreError:
                pass
        self._cleanup_tx_dirs(tx)

    def _finish_failed_before_apply(self, task_id, tx, exc):
        now = self.now()
        task = self.task_store.get_task(task_id)
        if task is None or task['stage'] in TASK_TERMINAL_STATUSES:
            if tx is not None:
                try:
                    self.task_store.finish_transaction(tx['tx_id'], 'cancelled', now)
                except TaskStoreError:
                    pass
            return
        error = _task_error(exc, stage=task['stage'])
        items = copy.deepcopy(task.get('items') or [])
        if exc.item_index is not None and 0 <= exc.item_index < len(items):
            items[exc.item_index]['status'] = 'failed'
            items[exc.item_index]['error'] = {'code': exc.code}
        for item in items:
            if item['status'] in ('pending', 'running'):
                item['status'] = 'skipped'
        if tx is not None:
            tx['state'] = 'cancelled'
            tx['updated_at'] = now
            try:
                self.task_store.update_with_transaction(
                    task_id, tx,
                    lambda current: {'stage': 'failed', 'progress': 100, 'items': items,
                                     'error': error,
                                     'recovery': {'state': 'none',
                                                  'transaction_id': tx['tx_id'], 'code': None}},
                    now=now, event={'code': 'failed', 'at': now, 'stage': 'failed'})
            except TaskStoreError:
                pass
        else:
            try:
                self.task_store.update_task(
                    task_id,
                    lambda current: {'stage': 'failed', 'progress': 100, 'items': items,
                                     'error': error,
                                     'recovery': {'state': 'none', 'transaction_id': None, 'code': None}},
                    now=now, event={'code': 'failed', 'at': now, 'stage': 'failed'})
            except TaskStoreError:
                pass
        self._cleanup_tx_dirs(tx)

    def recover_pending(self):
        tasks = self.task_store.all_tasks()
        transactions = self.task_store.transactions()
        by_task = {}
        for tx in transactions.values():
            by_task.setdefault(tx['task_id'], []).append(tx)
        for task in tasks:
            if task['executor']['instance_id'] == self.instance_id:
                continue
            if task['stage'] not in TASK_ACTIVE_STATUSES:
                continue
            txs = sorted(by_task.get(task['task_id'], []),
                         key=lambda item: (item.get('updated_at', 0), item.get('tx_id', '')))
            tx = txs[-1] if txs else None
            try:
                self._recover_task(task, tx)
            except Exception:
                self._recover_uncertain(task, tx)
        for tx in transactions.values():
            if tx['state'] in ('committed', 'rolled_back', 'cancelled', 'recovery_required'):
                continue
            task = self.task_store.get_task(tx['task_id'])
            if task is None:
                try:
                    self.task_store.finish_transaction(tx['tx_id'], 'recovery_required', self.now())
                except TaskStoreError:
                    pass

    def _recover_uncertain(self, task, tx):
        now = self.now()
        current = self.task_store.get_task(task['task_id'])
        if current is None or current['stage'] in TASK_TERMINAL_STATUSES:
            return
        if tx is not None:
            tx['state'] = 'recovery_required'
            tx['updated_at'] = now
            try:
                self.task_store.update_with_transaction(
                    task['task_id'], tx,
                    lambda task_value: {'stage': 'recovery_required', 'progress': 100,
                                        'error': {'code': 'recovery_required',
                                                  'stage': task_value['stage']},
                                        'recovery': {'state': 'failed',
                                                     'transaction_id': tx['tx_id'],
                                                     'code': 'rollback_failed'}},
                    now=now, event={'code': 'recovery_required', 'at': now,
                                    'stage': 'recovery_required'})
                return
            except TaskStoreError:
                return
        try:
            self.task_store.update_task(
                task['task_id'],
                lambda task_value: {'stage': 'recovery_required', 'progress': 100,
                                    'error': {'code': 'recovery_required',
                                              'stage': task_value['stage']},
                                    'recovery': {'state': 'failed', 'transaction_id': None,
                                                 'code': 'rollback_failed'}},
                now=now, event={'code': 'recovery_required', 'at': now,
                                'stage': 'recovery_required'})
        except TaskStoreError:
            pass

    def _recover_task(self, task, tx):
        task_id = task['task_id']
        stage = task['stage']
        now = self.now()
        if tx is None:
            if stage in ('queued', 'preparing'):
                items = copy.deepcopy(task.get('items') or [])
                for item in items:
                    if item['status'] in ('pending', 'running'):
                        item['status'] = 'skipped'
                try:
                    self.task_store.update_task(
                        task_id,
                        lambda current: {'stage': 'cancelled', 'progress': 100, 'items': items,
                                         'error': None,
                                         'recovery': {'state': 'none', 'transaction_id': None,
                                                      'code': None}},
                        now=now, event={'code': 'cancelled', 'at': now, 'stage': 'cancelled'})
                except TaskStoreError:
                    pass
                self._cleanup_tx_dirs(tx)
                self._safe_cleanup_dir(self.staging_root / task_id)
            else:
                self._recover_uncertain(task, None)
            return
        state = tx.get('state')
        if state == 'committed':
            items = copy.deepcopy(task.get('items') or [])
            for item in items:
                if item['status'] in ('pending', 'running'):
                    item['status'] = 'skipped'
            try:
                self.task_store.update_task(
                    task_id,
                    lambda current: {'stage': 'succeeded', 'progress': 100, 'items': items,
                                     'error': None,
                                     'recovery': {'state': 'completed',
                                                  'transaction_id': tx['tx_id'], 'code': None}},
                    now=now, event={'code': 'recovered', 'at': now, 'stage': 'succeeded'})
            except TaskStoreError:
                pass
            self._safe_cleanup_dir(self.staging_root / task_id)
            return
        if state == 'cancelled':
            items = copy.deepcopy(task.get('items') or [])
            for item in items:
                if item['status'] in ('pending', 'running'):
                    item['status'] = 'skipped'
            try:
                self.task_store.update_task(
                    task_id,
                    lambda current: {'stage': 'cancelled', 'progress': 100, 'items': items,
                                     'error': None,
                                     'recovery': {'state': 'none', 'transaction_id': tx['tx_id'],
                                                  'code': None}},
                    now=now, event={'code': 'cancelled', 'at': now, 'stage': 'cancelled'})
            except TaskStoreError:
                pass
            self._cleanup_tx_dirs(tx)
            self._safe_cleanup_dir(self.staging_root / task_id)
            return
        if state == 'rolled_back':
            items = self._compensation_items(task, tx)
            try:
                self.task_store.update_task(
                    task_id,
                    lambda current: {'stage': 'rolled_back', 'progress': 100, 'items': items,
                                     'error': task.get('error') or {'code': 'interrupted',
                                                                    'stage': stage},
                                     'recovery': {'state': 'completed',
                                                  'transaction_id': tx['tx_id'], 'code': None}},
                    now=now, event={'code': 'recovered', 'at': now, 'stage': 'rolled_back'})
            except TaskStoreError:
                pass
            self._cleanup_tx_dirs(tx)
            self._safe_cleanup_dir(self.staging_root / task_id)
            return
        if state == 'recovery_required':
            if task['stage'] != 'recovery_required':
                self._recover_uncertain(task, tx)
            return
        entry_states = {entry['index']: self._entry_file_state(entry) for entry in tx.get('entries') or []}
        if any(value == 'uncertain' for value in entry_states.values()):
            self._recover_uncertain(task, tx)
            return
        changed = any(value == 'after' for value in entry_states.values())
        if not changed:
            try:
                self._restore_runtime_original(tx)
            except _Uncertain as uncertain:
                tx['state'] = 'recovery_required'
                tx['updated_at'] = now
                self._recover_uncertain(task, tx)
                return
            tx['state'] = 'cancelled'
            tx['updated_at'] = now
            items = copy.deepcopy(task.get('items') or [])
            for item in items:
                if item['status'] in ('pending', 'running'):
                    item['status'] = 'skipped'
            try:
                self.task_store.update_with_transaction(
                    task_id, tx,
                    lambda current: {'stage': 'cancelled', 'progress': 100, 'items': items,
                                     'error': None,
                                     'recovery': {'state': 'completed',
                                                  'transaction_id': tx['tx_id'], 'code': None}},
                    now=now, event={'code': 'recovered', 'at': now, 'stage': 'cancelled'})
            except TaskStoreError:
                pass
            self._cleanup_tx_dirs(tx)
            self._safe_cleanup_dir(self.staging_root / task_id)
            return
        original_error = ExecError('interrupted', stage=stage)
        tx['state'] = 'rolling_back'
        tx['updated_at'] = now
        try:
            self.task_store.update_with_transaction(
                task_id, tx,
                lambda current: {'stage': 'rolling_back',
                                 'error': {'code': 'interrupted', 'stage': stage}},
                now=now, event={'code': 'recovery_started', 'at': now, 'stage': 'rolling_back'})
        except TaskStoreError:
            return
        try:
            self._compensate(task_id, tx, original_error)
        except (_Uncertain, Exception):
            self._enter_recovery_required(task_id, tx, original_error, stage, _Uncertain('rollback_failed'))
            return
        tx['state'] = 'rolled_back'
        tx['updated_at'] = now
        task = self.task_store.get_task(task_id)
        items = self._compensation_items(task, tx)
        try:
            self.task_store.update_with_transaction(
                task_id, tx,
                lambda current: {'stage': 'rolled_back', 'progress': 100, 'items': items,
                                 'error': {'code': 'interrupted', 'stage': stage},
                                 'recovery': {'state': 'completed',
                                              'transaction_id': tx['tx_id'], 'code': None}},
                now=now, event={'code': 'recovered', 'at': now, 'stage': 'rolled_back'})
        except TaskStoreError:
            pass
        self._cleanup_tx_dirs(tx)
        self._safe_cleanup_dir(self.staging_root / task_id)

    def _evidence_view(self, raw_path, expected_fingerprint):
        if not isinstance(raw_path, str) or not raw_path:
            return None
        path = Path(raw_path)
        present = _exists(path) and not _is_link(path)
        matches = bool(present and expected_fingerprint
                       and _hash_or_none(path) == expected_fingerprint)
        location = None
        try:
            relative = path.resolve().relative_to(self.root.resolve())
            candidate = '/'.join(relative.parts)
            if (len(relative.parts) >= 2 and relative.parts[0] in ('backups', 'quarantine')
                    and RELATIVE_LOCATION_PATTERN.fullmatch(candidate)
                    and '..' not in relative.parts):
                location = candidate
        except (OSError, ValueError):
            location = None
        return {'present': bool(present), 'matches': matches, 'location': location}

    def _current_fingerprint(self, entry):
        keys = ('after_path', 'before_path') if entry.get('action') == 'install' else (
            'before_path', 'after_path')
        for key in keys:
            path = entry.get(key)
            if isinstance(path, str) and _exists(path) and not _is_link(Path(path)):
                return _hash_or_none(path)
        return None

    def runtime_matches_original(self, tx):
        if not isinstance(tx, Mapping):
            return True
        original = tx.get('original_loaded') or {}
        if not isinstance(original, Mapping):
            return False
        try:
            copies = _copies(self.server, self.provenance)
        except Exception:
            return False
        by_id = {}
        for row in copies:
            by_id.setdefault(row['plugin_id'], []).append(row)
        for pid, info in original.items():
            if not isinstance(info, Mapping):
                return False
            loaded = [row for row in by_id.get(pid, []) if row['loaded']]
            try:
                expected_path = Path(info['path'])
            except (KeyError, TypeError):
                return False
            if (len(loaded) != 1 or loaded[0]['version'] != info.get('version')
                    or loaded[0]['path'] != expected_path):
                return False
        for rt in tx.get('runtime') or []:
            pid = rt.get('plugin_id')
            if rt.get('phase') in ('start', 'stop') and pid not in original:
                if any(row['loaded'] for row in by_id.get(pid, [])):
                    return False
        return True

    def _expected_post_state(self, entry):
        return 'before' if entry.get('action') == 'reload' else 'after'

    def _recovery_item(self, task, tx, *, recovery_id=None):
        entries = tx.get('entries') if isinstance(tx, Mapping) else None
        entries = entries if isinstance(entries, list) else []
        entry_views = []
        uncertain = []
        for entry in entries:
            try:
                index = entry['index']
                plugin_id = entry['plugin_id']
                action = entry['action']
                status = entry.get('status') if entry.get('status') in (
                    'pending', 'applying', 'done', 'failed', 'rolled_back', 'compensated',
                    'uncertain') else 'uncertain'
                file_state = self._entry_file_state(entry)
                backup = self._evidence_view(entry.get('backup_path'),
                                             entry.get('before_fingerprint'))
                quarantine = self._evidence_view(entry.get('quarantine_path'),
                                                 entry.get('before_fingerprint'))
                directory_index = entry.get('directory_index')
                if type(directory_index) is not int or directory_index < 0:
                    directory_index = None
                filename = entry.get('filename')
                if (not isinstance(filename, str) or not 1 <= len(filename) <= 128
                        or not filename.isprintable() or '/' in filename or '\\' in filename):
                    filename = None
                view = {
                    'index': index, 'plugin_id': plugin_id, 'action': action,
                    'status': status, 'filename': filename, 'directory_index': directory_index,
                    'from_version': entry.get('from_version'),
                    'to_version': entry.get('to_version'), 'file_state': file_state,
                    'before_fingerprint': entry.get('before_fingerprint'),
                    'after_fingerprint': entry.get('after_fingerprint'),
                    'current_fingerprint': self._current_fingerprint(entry),
                    'backup': backup, 'quarantine': quarantine,
                }
            except Exception:
                continue
            entry_views.append(view)
            if file_state == 'uncertain':
                uncertain.append({'index': index, 'plugin_id': plugin_id, 'reason': 'file_state'})
            if backup is not None and not (backup['present'] and backup['matches']):
                uncertain.append({'index': index, 'plugin_id': plugin_id, 'reason': 'backup_mismatch'})
            if quarantine is not None and not (quarantine['present'] and quarantine['matches']):
                uncertain.append({'index': index, 'plugin_id': plugin_id,
                                  'reason': 'quarantine_mismatch'})
        runtime_views = []
        for rt in (tx.get('runtime') if isinstance(tx, Mapping) else None) or []:
            if not isinstance(rt, Mapping):
                continue
            plugin_id = rt.get('plugin_id')
            phase = rt.get('phase')
            if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
                continue
            if phase not in ('stop', 'start'):
                continue
            status = rt.get('status') if rt.get('status') in (
                'pending', 'stopping', 'stopped', 'starting', 'started', 'failed',
                'compensated') else 'failed'
            error = rt.get('error')
            if not isinstance(error, str) or error not in TASK_ERROR_CODES:
                error = None
            version = rt.get('version')
            if version is not None and (not isinstance(version, str)
                                        or not _VERSION.fullmatch(version)):
                version = None
            runtime_views.append({'plugin_id': plugin_id, 'phase': phase, 'status': status,
                                  'version': version, 'error': error})
            if status == 'failed' or error is not None:
                uncertain.append({'plugin_id': plugin_id, 'reason': 'runtime'})
        states = [view['file_state'] for view in entry_views]
        runtime_ok = self.runtime_matches_original(tx) if isinstance(tx, Mapping) else True
        tx_state = tx.get('state') if isinstance(tx, Mapping) else None
        task_stage = task.get('stage') if isinstance(task, Mapping) else None
        if tx is None:
            if task_stage in ('queued', 'preparing'):
                classification = 'unchanged_cancellable'
                actions = ['cancel_unchanged', 'mark_resolved']
            else:
                classification = 'no_transaction'
                actions = ['mark_resolved']
        elif tx_state == 'committed' and task_stage != 'succeeded':
            expected_ok = all(view['file_state'] == self._expected_post_state(entry)
                              for view, entry in zip(entry_views, entries))
            if expected_ok:
                classification = 'committed_cleanup'
                actions = ['cleanup_only', 'mark_resolved']
            else:
                classification = 'uncertain'
                actions = ['mark_resolved']
        elif all(state == 'before' for state in states) and runtime_ok:
            classification = 'unchanged_cancellable'
            actions = ['cancel_unchanged', 'mark_resolved']
        elif any(state == 'uncertain' for state in states) or not runtime_ok:
            classification = 'uncertain'
            actions = ['mark_resolved']
        elif any(state == 'after' for state in states):
            classification = 'partial_change'
            actions = ['mark_resolved']
        else:
            classification = 'uncertain'
            actions = ['mark_resolved']

        def summary(key):
            views = [view[key] for view in entry_views if view.get(key)]
            locations = sorted({view['location'] for view in views if view.get('location')})
            return {'count': len(views),
                    'matched': sum(1 for view in views
                                   if view.get('present') and view.get('matches')),
                    'missing': sum(1 for view in views
                                   if not (view.get('present') and view.get('matches'))),
                    'locations': locations}

        backup_summary = summary('backup')
        quarantine_summary = summary('quarantine')
        task_id = task.get('task_id') if isinstance(task, Mapping) else None
        staging_present = bool(task_id and _exists(self.staging_root / task_id))
        instructions = ['stop_server_check_files', 'verify_plugin_files', 'compare_fingerprints']
        if backup_summary['count'] or quarantine_summary['count']:
            instructions.append('backup_available_for_restore')
        if classification in ('uncertain', 'partial_change', 'no_transaction'):
            instructions.append('do_not_assume_success')
        if classification == 'unchanged_cancellable':
            instructions.append('safe_to_cancel_unchanged')
        if classification == 'committed_cleanup':
            instructions.append('cleanup_only_after_verify')
        instructions.append('mark_resolved_after_check')
        created_at = task.get('started_at') if isinstance(task, Mapping) else (
            tx.get('created_at') if isinstance(tx, Mapping) else 0)
        updated_candidates = []
        if isinstance(task, Mapping) and isinstance(task.get('updated_at'), int):
            updated_candidates.append(task['updated_at'])
        if isinstance(tx, Mapping) and isinstance(tx.get('updated_at'), int):
            updated_candidates.append(tx['updated_at'])
        updated_at = max([created_at, *updated_candidates])
        if recovery_id is None:
            recovery_id = task_id if task_id is not None else tx.get('tx_id')
        return {
            'recovery_id': recovery_id,
            'kind': 'task' if isinstance(task, Mapping) else 'transaction',
            'task_id': task_id,
            'transaction_id': tx.get('tx_id') if isinstance(tx, Mapping) else None,
            'classification': classification,
            'action': task.get('action') if isinstance(task, Mapping) else (
                tx.get('action') if isinstance(tx, Mapping) else None),
            'plugin_id': task.get('plugin_id') if isinstance(task, Mapping) else (
                tx.get('plugin_id') if isinstance(tx, Mapping) else None),
            'stage': task_stage,
            'error': task.get('error') if isinstance(task, Mapping) else None,
            'recovery': task.get('recovery') if isinstance(task, Mapping) else None,
            'created_at': int(created_at), 'updated_at': int(updated_at),
            'entries': entry_views, 'runtime': runtime_views,
            'uncertain_items': uncertain,
            'backup_summary': backup_summary, 'quarantine_summary': quarantine_summary,
            'staging_present': staging_present, 'actions': actions,
            'instructions': instructions,
        }

    def recovery_items(self):
        tasks = {task['task_id']: task for task in self.task_store.all_tasks()}
        transactions = self.task_store.transactions()
        by_task = {}
        for tx in transactions.values():
            by_task.setdefault(tx['task_id'], []).append(tx)
        items = []
        handled = set()
        for task_id, task in tasks.items():
            if task['stage'] != 'recovery_required':
                continue
            txs = sorted(by_task.get(task_id, []),
                         key=lambda item: (item.get('updated_at', 0), item.get('tx_id', '')))
            tx = txs[-1] if txs else None
            items.append(self._recovery_item(task, tx))
            handled.add(task_id)
            if tx is not None:
                handled.add(tx['tx_id'])
        for tx_id, tx in transactions.items():
            if tx_id in handled or tx.get('state') in ('rolled_back', 'cancelled', 'resolved'):
                continue
            task = tasks.get(tx['task_id'])
            if tx.get('state') == 'committed':
                if task is None or task['stage'] != 'succeeded':
                    items.append(self._recovery_item(task, tx,
                                                     recovery_id=tx_id if task is None else None))
                continue
            if tx.get('state') != 'recovery_required':
                continue
            if task is not None and task['stage'] == 'recovery_required':
                continue
            items.append(self._recovery_item(task, tx,
                                             recovery_id=tx_id if task is None else None))
        items.sort(key=lambda item: (item['updated_at'], item['recovery_id']))
        return items

    def recovery_item(self, recovery_id):
        for item in self.recovery_items():
            if item['recovery_id'] == recovery_id:
                return item
        return None

    def recovery_transaction(self, task, now):
        plan = None
        try:
            plan = self.plan_store.get_plan(task['plan_id'])
        except Exception:
            plan = None
        confirmation = plan.get('confirmation') if isinstance(plan, Mapping) else None
        if not isinstance(confirmation, str) or not _SHA.fullmatch(confirmation):
            confirmation = '0' * 64
        return {
            'tx_id': 'tx-' + uuid4().hex, 'task_id': task['task_id'],
            'plan_id': task['plan_id'], 'confirmation': confirmation,
            'action': task['action'], 'plugin_id': task['plugin_id'],
            'state': 'recovery_required', 'created_at': task['started_at'],
            'updated_at': now, 'committed_at': None, 'entries': [], 'runtime': [],
            'stop_order': [], 'start_order': [], 'original_loaded': {},
        }

    def verify_recovery_cancel(self, task, tx):
        if isinstance(tx, Mapping):
            if not self.runtime_matches_original(tx):
                raise ExecError('recovery_verification_failed')
            for entry in tx.get('entries') or []:
                if self._entry_file_state(entry) != 'before':
                    raise ExecError('recovery_verification_failed')
        return True

    def verify_recovery_cleanup(self, task, tx):
        if not isinstance(tx, Mapping) or tx.get('state') != 'committed':
            raise ExecError('recovery_verification_failed')
        for entry in tx.get('entries') or []:
            if self._entry_file_state(entry) != self._expected_post_state(entry):
                raise ExecError('recovery_verification_failed')
        try:
            self._verify(tx)
        except ExecError:
            raise ExecError('recovery_verification_failed') from None
        except Exception:
            raise ExecError('recovery_verification_failed') from None
        return True

    def cleanup_recovery_staging(self, task_id):
        if isinstance(task_id, str) and task_id:
            return self._safe_cleanup_dir(self.staging_root / task_id)
        return True
