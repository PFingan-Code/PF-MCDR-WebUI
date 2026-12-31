"""内置与外部共用的服务，无 WebUI、账户库或事件循环依赖。"""

import copy
import hashlib
import json
import platform
import re
import time
from collections.abc import Mapping
from pathlib import Path
from threading import Event, Lock, Thread
from uuid import uuid4

from .contract import (API_MAJOR, CAPABILITIES, CONFIRMATION_PATTERN, IDEMPOTENCY_PATTERN,
                       PLAN_ACTIONS, PLUGIN_ID, PLUGIN_ID_PATTERN, PLAN_ID_PATTERN, REPO_ID_PATTERN,
                       SAFE_NAME_PATTERN, TASK_ID_PATTERN, TASK_STATUSES, VERSION_PATTERN)
from .bindings import BindingStore
from .executor import ExecutionEngine
from .github_releases import GitHubReleaseError
from .inventory import inventory
from .plans import (DEFAULT_PROTECTED, PlanError, PlanStore, PlanStoreError, build_plan,
                    compute_stale_diff, has_proposal_grant, has_proposal_permission, load_protected,
                    normalize_request, validate_proposal_grant,
                    list_authorizations as _list_authorizations,
                    issue_authorization as _issue_authorization,
                    revoke_authorization as _revoke_authorization,
                    get_protection as _get_protection,
                    add_protection as _add_protection,
                    remove_protection as _remove_protection)
from .provenance import ProvenanceStore
from .repositories import RepositoryStore, config_loader_for_server
from .solver import ENV_DEPENDENCIES
from .tasks import TaskStore, TaskStoreError, WriterState, snapshot_lock

MAX_PENDING_TASKS = 16


def state_root(server):
    # 宿主可能返回相对路径。在插件装配时固定位置，之后的请求不依赖当前目录。
    if not hasattr(server, 'get_data_folder'):
        return None
    try:
        folder = Path(server.get_data_folder()).absolute()
        if folder.name not in ('guguwebui', PLUGIN_ID) or folder.resolve() != folder:
            return None
    except (OSError, ValueError, RuntimeError):
        return None
    return folder.parent / PLUGIN_ID / 'v2'


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def _sha256(value):
    return hashlib.sha256(value.encode('utf8')).hexdigest()


class PimService:
    def __init__(self, server, *, root=None, repositories=None, provenance=None, bindings=None,
                 clock=time.time, config_loader=None):
        self._server = server
        self._root = root
        self._repositories = repositories
        self._repositories_injected = repositories is not None
        self._config_loader = config_loader
        self._provenance = provenance if provenance is not None else (
            ProvenanceStore(root) if root is not None else None)
        self._bindings = bindings if bindings is not None else (
            BindingStore(root) if root is not None else None)
        self._clock = clock
        self._init_lock = Lock()
        self._plan_lock = Lock()
        self._plans = None
        self._instance_id = uuid4().hex
        self._closed = Event()
        self._engine_lock = Lock()
        self._engine = None
        self._tasks = None
        self._writer = None
        self._writer_generation = None
        self._worker = None
        self._worker_lock = Lock()
        self._worker_event = Event()
        self._subscriptions = {}
        self._subscription_lock = Lock()

    def _invalidate(self):
        self._closed.set()
        self._worker_event.set()
        with self._subscription_lock:
            self._subscriptions.clear()

    def _check(self):
        if self._closed.is_set():
            raise RuntimeError("PIM service has been unloaded")

    def _authorize_plan(self, plan):
        initiator = plan.get('initiator') if isinstance(plan, Mapping) else None
        if not isinstance(initiator, Mapping) or initiator.get('kind') != 'plugin':
            return True
        return has_proposal_permission(self._root, initiator.get('plugin_id'))

    def _ensure_engine(self):
        if self._engine is not None:
            return self._engine
        with self._engine_lock:
            if self._engine is not None:
                return self._engine
            if self._root is None:
                raise TaskStoreError('state_unavailable')
            try:
                tasks = TaskStore(self._root, clock=self._clock)
                writer = WriterState(self._root, clock=self._clock)
                now = int(self._clock())
                with writer.file_lock(timeout=5.0):
                    generation = writer.claim_locked(self._instance_id, None, 'local', now)
                    engine = ExecutionEngine(
                        self._server, self._root, task_store=tasks,
                        plan_store=self._plan_store(), repositories=self._get_repositories,
                        provenance=self._provenance, clock=self._clock,
                        instance_id=self._instance_id, writer=writer,
                        writer_generation=generation, protected_loader=self._protected,
                        authorize_check=self._authorize_plan)
                    engine.recover_pending()
            except TaskStoreError:
                raise
            except PlanStoreError as exc:
                raise TaskStoreError(exc.code) from None
            except PlanError as exc:
                raise TaskStoreError(exc.code) from None
            except (OSError, ValueError):
                raise TaskStoreError('state_unavailable') from None
            self._tasks, self._writer = tasks, writer
            self._writer_generation = generation
            self._engine = engine
            return engine

    def _start_worker(self):
        with self._worker_lock:
            if self._closed.is_set():
                return
            if self._worker is not None and self._worker.is_alive():
                self._worker_event.set()
                return
            self._worker_event.clear()
            self._worker = Thread(target=self._worker_loop, name='PIM-task', daemon=True)
            self._worker.start()

    def _worker_loop(self):
        while not self._closed.is_set():
            task_id = None
            try:
                queued = self._tasks.queued_tasks(self._instance_id)
                if queued:
                    task_id = queued[0]['task_id']
            except Exception:
                queued = []
            if task_id is not None:
                try:
                    self._engine.execute_task(task_id)
                except BaseException:
                    pass
                continue
            self._worker_event.wait(0.05)
            self._worker_event.clear()

    def _visible_task(self, task, username, server_id):
        if task is None:
            return {'error': 'task_not_found'}
        if task['executor']['server_id'] != server_id:
            return {'error': 'cross_server'}
        approver = task.get('approver') or {}
        if approver.get('username') != username:
            return {'error': 'cross_subject'}
        return None

    def describe(self) -> dict:
        self._check()
        return {"api_version": API_MAJOR, "instance_id": self._instance_id,
                "capabilities": list(CAPABILITIES), "status": "ready"}

    def list_installed(self, offset: int = 0, limit: int | None = None) -> dict:
        self._check()
        if type(offset) is not int or offset < 0 or (
            limit is not None and (type(limit) is not int or not 1 <= limit <= 500)
        ):
            raise ValueError("Invalid page")
        with snapshot_lock(self._root):
            rows = inventory(self._server, self._provenance)
        self._check()
        return {"items": rows[offset:None if limit is None else offset + limit],
                "total": len(rows), "offset": offset, "limit": limit}

    def _environment(self):
        environment = {'python': platform.python_version()}
        try:
            meta = self._server.get_plugin_metadata('mcdreforged')
            if meta is not None:
                version = meta.get('version') if isinstance(meta, dict) else getattr(meta, 'version', None)
                if version is not None:
                    environment['mcdreforged'] = str(version)
        except Exception:
            pass
        return environment

    def _get_repositories(self):
        with self._init_lock:
            if self._repositories is None:
                if self._root is None:
                    raise PlanError('repository_config_invalid')
                try:
                    loader = self._config_loader or config_loader_for_server(self._server)
                    self._repositories = RepositoryStore(
                        self._root, self._environment(), config_loader=loader)
                except (ValueError, OSError, RuntimeError):
                    raise PlanError('repository_config_invalid') from None
            return self._repositories

    def _catalogue(self, method, *args):
        self._check()
        try:
            store = self._get_repositories()
        except PlanError:
            return {'error': 'repository_config_invalid'}
        try:
            result = getattr(store, method)(*args)
        except ValueError as exc:
            if str(exc) == 'repository_config_invalid':
                return {'error': 'repository_config_invalid'}
            raise
        self._check()
        return result

    def list_repositories(self) -> dict:
        return self._catalogue('list_repositories')

    def search(self, repo_id: str, q: str = '', offset: int = 0, limit: int = 50) -> dict:
        return self._catalogue('search', repo_id, q, offset, limit)

    def versions(self, repo_id: str, plugin_id: str, version: str | None = None,
                 offset: int = 0, limit: int = 50) -> dict:
        return self._catalogue('versions', repo_id, plugin_id, version, offset, limit)

    def _plan_store(self):
        with self._plan_lock:
            if self._root is None:
                raise PlanStoreError('state_unavailable')
            if self._plans is None:
                try:
                    self._plans = PlanStore(self._root, clock=self._clock)
                except (ValueError, OSError):
                    raise PlanStoreError('state_unavailable') from None
            return self._plans

    def _protected(self):
        protected = set(DEFAULT_PROTECTED)
        protected.update(load_protected(self._root))
        return protected

    def _instance(self, generation=0, server_id='local', provider=None):
        return {'instance_id': self._instance_id, 'generation': int(generation),
                'provider': provider, 'server_id': server_id}

    def _plugin_directory_count(self):
        try:
            directories = self._server.get_mcdr_config().get('plugin_directories', ())
            return len(directories) if isinstance(directories, (list, tuple)) else 0
        except Exception:
            return 0

    def _resolve_candidates(self, store, items):
        resolver = getattr(store, 'resolve_release', None)
        resolved_count = 0
        result = []
        for raw in items:
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            if item.get('sha256') is None and item.get('repository_url'):
                if item.get('compatible') is False:
                    pass
                elif resolver is None or resolved_count >= 20:
                    item['resolution_error'] = 'github_unavailable'
                else:
                    resolved_count += 1
                    try:
                        resolved = resolver(item['repository_url'], item['version'])
                    except GitHubReleaseError as exc:
                        item['resolution_error'] = exc.code
                    except Exception:
                        item['resolution_error'] = 'github_unavailable'
                    else:
                        item['sha256'] = resolved['sha256']
                        item['size'] = resolved['size']
                        item['download_url'] = resolved['download_url']
                        item['asset_name'] = resolved.get('asset_name')
                        item['tag'] = resolved.get('tag')
            result.append(item)
        return result

    def _collect_candidates(self, store, requested_repo, target, target_version):
        items = store.list_repositories()['items']
        registered = {item['repo_id']: item for item in items}
        if requested_repo not in registered:
            return {'error': 'repo_not_found'}
        if registered[requested_repo].get('allow_install') is not True:
            return {'error': 'repo_not_installable'}
        allowed = [item['repo_id'] for item in items if item.get('allow_install') is True]

        def fetch(repo, pid):
            try:
                result = store.candidates(repo, pid)
            except (ValueError, OSError):
                return {'error': 'source_unavailable'}
            if 'error' in result:
                return result
            return {**result, 'items': self._resolve_candidates(store, result['items'])}

        target_result = fetch(requested_repo, target)
        if 'error' in target_result:
            if target_result['error'] in ('source_unavailable', 'repository_config_invalid',
                                          'repo_not_found'):
                return {'error': target_result['error']}
            return {'error': 'plugin_not_found'}
        target_items = target_result['items']
        if not target_items:
            return {'error': 'plugin_not_found'}
        if target_version is not None and not any(item['version'] == target_version for item in target_items):
            return {'error': 'version_not_found'}
        mapping = {target: target_items}
        queue = []
        for item in target_items:
            for dep in (item.get('dependencies') or {}):
                if dep not in ENV_DEPENDENCIES and dep not in queue:
                    queue.append(dep)
        seen = {target}
        while queue and len(seen) < 128:
            pid = queue.pop(0)
            if pid in seen:
                continue
            seen.add(pid)
            collected = []
            for repo in [requested_repo] + [item for item in allowed if item != requested_repo]:
                result = fetch(repo, pid)
                if 'error' in result:
                    if result['error'] == 'source_unavailable':
                        return {'error': 'source_unavailable'}
                    continue
                collected.extend(result['items'])
                if collected:
                    break
            mapping[pid] = collected
            for item in collected:
                for dep in (item.get('dependencies') or {}):
                    if dep not in ENV_DEPENDENCIES and dep not in seen and dep not in queue:
                        queue.append(dep)
        return {'candidates': mapping}

    def _build_plan_internal(self, request, *, initiator, instance):
        self._check()
        try:
            req = normalize_request(request)
        except PlanError as exc:
            return {'error': exc.code, **exc.extra}
        try:
            store = self._plan_store()
        except PlanStoreError as exc:
            return {'error': exc.code}
        try:
            protected = self._protected()
        except PlanError as exc:
            return {'error': exc.code}
        try:
            repositories = self._get_repositories()
            policy_items = repositories.list_repositories()['items']
        except PlanError as exc:
            return {'error': exc.code}
        candidates = {}
        if req['action'] in ('install', 'update') and req['plugin_id'] not in protected:
            collected = self._collect_candidates(repositories, req['repo_id'],
                                                 req['plugin_id'], req.get('version'))
            if 'error' in collected:
                return collected
            candidates = collected['candidates']
        try:
            with snapshot_lock(self._root):
                rows = inventory(self._server, self._provenance)
        except Exception:
            return {'error': 'inventory_unavailable'}
        try:
            plan = build_plan(
                req, inventory_rows=rows, candidates=candidates,
                environment=self._environment(), protected=protected,
                policy={'repositories': policy_items}, instance=instance,
                initiator=initiator, now=int(self._clock()),
                plugin_directory_count=self._plugin_directory_count(),
            )
        except PlanError as exc:
            return {'error': exc.code, **exc.extra}
        try:
            store.save_plan(plan)
        except PlanStoreError as exc:
            return {'error': exc.code}
        self._check()
        return plan

    @staticmethod
    def _admin_subject(admin):
        if not isinstance(admin, Mapping) or admin.get('admin') is not True:
            return None
        username = admin.get('username')
        if not isinstance(username, str) or not 1 <= len(username) <= 128 or not username.isprintable():
            return None
        return username

    def _host_create_plan(self, request, admin, generation=0, server_id='local', provider=None):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        return self._build_plan_internal(
            request, initiator={'kind': 'web_admin', 'username': username},
            instance=self._instance(generation, server_id, provider))

    def _host_get_plan(self, plan_id):
        self._check()
        try:
            store = self._plan_store()
        except PlanStoreError as exc:
            return {'error': exc.code}
        plan = store.get_plan(plan_id)
        if plan is None:
            return {'error': 'plan_not_found'}
        return plan

    @staticmethod
    def _initial_items(plan):
        items = []
        file_pids = set()
        for action in plan['file_actions']:
            pid = action['plugin_id']
            file_pids.add(pid)
            items.append({
                'plugin_id': pid, 'action': action['action'], 'status': 'pending',
                'from_version': action.get('from_version'), 'to_version': action.get('to_version'),
                'repo_id': action.get('repo_id'), 'sha256': action.get('sha256'), 'error': None,
            })
        for entry in (plan.get('downtime_scope') or {}).get('start') or []:
            pid = entry['plugin_id']
            if pid not in file_pids:
                items.append({
                    'plugin_id': pid, 'action': 'restart', 'status': 'pending',
                    'from_version': entry.get('version'), 'to_version': entry.get('version'),
                    'repo_id': None, 'sha256': None, 'error': None,
                })
        return items

    @staticmethod
    def _initial_warnings(plan):
        result = []
        for warning in plan.get('warnings') or []:
            if not isinstance(warning, Mapping) or 'code' not in warning:
                continue
            entry = {'code': warning['code']}
            for key in ('plugin_id', 'plugin_ids', 'repo_id'):
                if key in warning:
                    entry[key] = warning[key]
            result.append(entry)
        return result

    def _host_apply_plan(self, plan_id, confirmation, idempotency_key, admin, generation=0,
                         server_id='local', provider=None):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if not isinstance(plan_id, str) or not PLAN_ID_PATTERN.fullmatch(plan_id):
            return {'error': 'invalid_request'}
        if not isinstance(confirmation, str) or not CONFIRMATION_PATTERN.fullmatch(confirmation):
            return {'error': 'plan_confirmation_mismatch'}
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_PATTERN.fullmatch(idempotency_key):
            return {'error': 'invalid_idempotency_key'}
        try:
            store = self._plan_store()
        except PlanStoreError as exc:
            return {'error': exc.code}
        request_digest = _sha256(_canonical({'plan_id': plan_id, 'confirmation': confirmation,
                                             'approver': username, 'server_id': server_id}))
        try:
            existing = store.find_idempotency(idempotency_key)
        except PlanStoreError as exc:
            return {'error': exc.code}
        if existing is not None:
            if existing['request_digest'] != request_digest:
                return {'error': 'idempotency_conflict'}
            acceptance = existing['acceptance']
            if acceptance.get('execution', {}).get('status') == 'not_implemented':
                return {'error': 'execution_not_implemented', 'acceptance': acceptance}
            try:
                self._ensure_engine()
            except TaskStoreError as exc:
                return {'error': exc.code}
            task_id = acceptance.get('execution', {}).get('task_id')
            snapshot = self._tasks.get_task(task_id) if task_id else None
            if snapshot is None:
                return {'error': 'task_not_found'}
            return {'acceptance': acceptance, 'task': snapshot}
        plan = store.get_plan(plan_id)
        if plan is None:
            return {'error': 'plan_not_found'}
        now = int(self._clock())
        if now >= plan['expires_at']:
            return {'error': 'plan_expired'}
        if confirmation != plan['confirmation']:
            return {'error': 'plan_confirmation_mismatch'}
        initiator = plan['initiator']
        is_plugin_plan = initiator['kind'] == 'plugin'
        if initiator['kind'] == 'web_admin' and initiator['username'] != username:
            return {'error': 'cross_subject'}
        if not is_plugin_plan and plan['instance']['server_id'] != server_id:
            return {'error': 'cross_server'}
        if is_plugin_plan and not has_proposal_permission(self._root, initiator.get('plugin_id')):
            return {'error': 'permission_denied'}
        if plan.get('acceptance_id') is not None or plan['approval']['status'] == 'approved':
            return {'error': 'plan_already_accepted'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        if self._tasks.has_recovery_required():
            return {'error': 'recovery_required'}
        if self._tasks.active_count() >= MAX_PENDING_TASKS:
            return {'error': 'queue_limit'}
        diffs = []
        current_instance = self._instance(generation, server_id, provider)
        for field, name in (('instance_id', 'instance'), ('generation', 'generation'),
                            ('provider', 'provider')):
            if is_plugin_plan and field in ('generation', 'provider'):
                continue
            if plan['instance'].get(field) != current_instance.get(field):
                diffs.append({'field': name, 'before': plan['instance'].get(field),
                              'after': current_instance.get(field)})
        try:
            protected = self._protected()
        except PlanError as exc:
            return {'error': exc.code}
        try:
            repositories = self._get_repositories()
            policy_items = repositories.list_repositories()['items']
        except PlanError as exc:
            return {'error': exc.code}
        try:
            with snapshot_lock(self._root):
                rows = inventory(self._server, self._provenance)
        except Exception:
            return {'error': 'inventory_unavailable'}
        diffs.extend(compute_stale_diff(plan, inventory_rows=rows, protected=protected,
                                        repositories=policy_items))
        if diffs:
            return {'error': 'plan_stale', 'diff': diffs[:64]}
        if plan['blocked']:
            return {'error': 'plan_blocked', 'blocked': plan['blocked']}
        if plan['status'] == 'no_changes' or not plan['file_actions']:
            return {'error': 'no_changes'}
        approver = {'kind': 'web_admin', 'username': username}
        acceptance_id = 'acc-' + uuid4().hex
        task_id = 'task-' + uuid4().hex
        snapshot = {
            'task_id': task_id, 'plan_id': plan_id, 'action': plan['action'],
            'plugin_id': plan['plugin_id'], 'initiator': plan['initiator'], 'approver': approver,
            'executor': {'provider': provider, 'instance_id': self._instance_id,
                         'generation': int(generation), 'server_id': server_id},
            'stage': 'queued', 'progress': 0, 'event_seq': 0,
            'started_at': now, 'finished_at': None, 'updated_at': now,
            'items': self._initial_items(plan), 'warnings': self._initial_warnings(plan),
            'error': None, 'recovery': {'state': 'none', 'transaction_id': None, 'code': None},
        }
        try:
            task_snapshot = self._tasks.create_task(
                snapshot, event={'code': 'queued', 'at': now, 'stage': 'queued'})
        except TaskStoreError as exc:
            return {'error': exc.code}
        execution = {'status': 'queued', 'task_id': task_id}
        try:
            result = store.finalize_acceptance(
                plan_id, confirmation, idempotency_key, request_digest,
                approver, now, acceptance_id, execution)
        except PlanStoreError as exc:
            self._tasks.discard_task(task_id)
            return {'error': exc.code}
        except Exception:
            self._tasks.discard_task(task_id)
            return {'error': 'state_unavailable'}
        if 'error' in result:
            self._tasks.discard_task(task_id)
            return result
        self._start_worker()
        return {'acceptance': result['acceptance'], 'task': task_snapshot}

    def _host_noop_task(self, action, plugin_id, message, admin, generation=0, server_id='local',
                        provider=None):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if (action not in PLAN_ACTIONS or not isinstance(plugin_id, str)
                or not PLUGIN_ID_PATTERN.fullmatch(plugin_id)
                or not isinstance(message, str) or not 1 <= len(message) <= 256
                or not message.isprintable()):
            return {'error': 'invalid_request'}
        if (type(generation) is not int or generation < 0
                or provider not in (None, 'embedded', 'external')
                or not isinstance(server_id, str) or not SAFE_NAME_PATTERN.fullmatch(server_id)):
            return {'error': 'invalid_request'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        now = int(self._clock())
        task_id = 'task-' + uuid4().hex
        version = None
        prefix = f'插件 {plugin_id} 已是版本 '
        if action == 'update' and message.startswith(prefix):
            candidate = message[len(prefix):]
            if VERSION_PATTERN.fullmatch(candidate):
                version = candidate
        snapshot = {
            'task_id': task_id, 'plan_id': 'plan-' + uuid4().hex, 'action': action,
            'plugin_id': plugin_id, 'version': version,
            'initiator': {'kind': 'web_admin', 'username': username},
            'approver': {'kind': 'web_admin', 'username': username},
            'executor': {'provider': provider, 'instance_id': self._instance_id,
                         'generation': generation, 'server_id': server_id},
            'stage': 'succeeded', 'progress': 100, 'event_seq': 0,
            'started_at': now, 'finished_at': now, 'updated_at': now,
            'items': [], 'warnings': [], 'error': None,
            'recovery': {'state': 'none', 'transaction_id': None, 'code': None},
        }
        try:
            created = self._tasks.create_task(
                snapshot, event={'code': 'succeeded', 'at': now, 'stage': 'succeeded',
                                 'plugin_id': plugin_id, 'progress': 100})
        except TaskStoreError as exc:
            return {'error': exc.code}
        self._check()
        return {'task': created}

    def _host_get_task(self, task_id, after_seq=0, limit=50, admin=None, server_id='local'):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return {'error': 'task_not_found'}
        if type(after_seq) is not int or after_seq < 0 or type(limit) is not int or not 1 <= limit <= 200:
            return {'error': 'invalid_request'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        task = self._tasks.get_task(task_id)
        error = self._visible_task(task, username, server_id)
        if error:
            return error
        events = self._tasks.get_events(task_id, after_seq, limit)
        return {'task': task, 'events': events, 'after_seq': after_seq}

    def _host_cancel_task(self, task_id, admin, server_id='local'):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return {'error': 'task_not_found'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        task = self._tasks.get_task(task_id)
        error = self._visible_task(task, username, server_id)
        if error:
            return error
        try:
            result = self._tasks.request_cancel(task_id, int(self._clock()))
        except TaskStoreError as exc:
            return {'error': exc.code}
        if 'error' in result:
            return result
        return {'task': result['task']}

    def _host_list_history(self, admin, server_id='local', offset=0, limit=50, stage=None,
                           plugin_id=None):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if (type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200
                or (stage is not None and stage not in TASK_STATUSES)
                or (plugin_id is not None and (not isinstance(plugin_id, str)
                                               or not PLUGIN_ID_PATTERN.fullmatch(plugin_id)))):
            return {'error': 'invalid_request'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        rows = []
        for task in self._tasks.all_tasks():
            if self._visible_task(task, username, server_id) is not None:
                continue
            if stage is not None and task['stage'] != stage:
                continue
            if plugin_id is not None and task['plugin_id'] != plugin_id:
                continue
            rows.append(task)
        rows.sort(key=lambda item: (item['started_at'], item['task_id']), reverse=True)
        total = len(rows)
        return {'items': rows[offset:offset + limit], 'total': total, 'offset': offset, 'limit': limit}

    def _host_clear_history(self, admin, server_id='local'):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if not isinstance(server_id, str) or not SAFE_NAME_PATTERN.fullmatch(server_id):
            return {'error': 'invalid_request'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        task_ids = [
            task['task_id'] for task in self._tasks.all_tasks()
            if self._visible_task(task, username, server_id) is None
        ]
        try:
            result = self._tasks.clear_history(task_ids)
        except TaskStoreError as exc:
            return {'error': exc.code}
        remaining = sum(
            1 for task in self._tasks.all_tasks()
            if self._visible_task(task, username, server_id) is None
        )
        return {'cleared': result['cleared'], 'remaining': remaining}

    def create_plan(self, request, *, grant=None):
        """第三方插件入口：默认只读，只有管理员登记的提案授权才能生成待批准计划。"""
        self._check()
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        return self._build_plan_internal(
            request, initiator={'kind': 'plugin', 'plugin_id': plugin_id},
            instance=self._instance(0, 'local', None))

    def get_plan(self, plan_id, *, grant=None):
        self._check()
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        try:
            store = self._plan_store()
        except PlanStoreError as exc:
            return {'error': exc.code}
        plan = store.get_plan(plan_id)
        if plan is None:
            return {'error': 'plan_not_found'}
        initiator = plan['initiator']
        if initiator.get('kind') != 'plugin' or initiator.get('plugin_id') != plugin_id:
            return {'error': 'permission_denied'}
        return plan

    def apply_plan(self, plan_id, confirmation=None, idempotency_key=None, *, grant=None):
        """第三方插件不能批准或提交变更；审批只走 WebUI 管理员路径。"""
        self._check()
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        return {'error': 'admin_required'}

    def get_task(self, task_id, *, grant=None):
        """第三方插件只能查询自己提案产生的任务。"""
        self._check()
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return {'error': 'task_not_found'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        task = self._tasks.get_task(task_id)
        if task is None:
            return {'error': 'task_not_found'}
        plan = self._plan_store().get_plan(task['plan_id'])
        initiator = plan.get('initiator') if isinstance(plan, Mapping) else None
        if not isinstance(initiator, Mapping) or initiator.get('kind') != 'plugin' \
                or initiator.get('plugin_id') != plugin_id:
            return {'error': 'permission_denied'}
        events = self._tasks.get_events(task_id, 0, 50)
        return {'task': task, 'events': events, 'after_seq': 0}

    def cancel_task(self, task_id, *, grant=None):
        """取消同样只走管理员路径；第三方插件没有强制取消授权。"""
        self._check()
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        return {'error': 'admin_required'}

    def clear_history(self, *, grant=None):
        """第三方插件不能清除管理员任务历史。"""
        self._check()
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        return {'error': 'admin_required'}

    def list_history(self, offset=0, limit=50, *, grant=None):
        """第三方插件只看到自己提案产生的任务。"""
        self._check()
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
            return {'error': 'invalid_request'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        rows = []
        for task in self._tasks.all_tasks():
            plan = self._plan_store().get_plan(task['plan_id'])
            initiator = plan.get('initiator') if isinstance(plan, Mapping) else None
            if isinstance(initiator, Mapping) and initiator.get('kind') == 'plugin' \
                    and initiator.get('plugin_id') == plugin_id:
                rows.append(task)
        rows.sort(key=lambda item: (item['started_at'], item['task_id']), reverse=True)
        return {'items': rows[offset:offset + limit], 'total': len(rows),
                'offset': offset, 'limit': limit}

    @staticmethod
    def _valid_wait(wait):
        return type(wait) in (int, float) and 0 <= float(wait) <= 25.0

    def _visible_plugin_task(self, task, plugin_id):
        if task is None:
            return {'error': 'task_not_found'}
        try:
            plan = self._plan_store().get_plan(task['plan_id'])
        except PlanStoreError as exc:
            return {'error': exc.code}
        initiator = plan.get('initiator') if isinstance(plan, Mapping) else None
        if (not isinstance(initiator, Mapping) or initiator.get('kind') != 'plugin'
                or initiator.get('plugin_id') != plugin_id):
            return {'error': 'permission_denied'}
        return None

    def _wait_events_common(self, task_id, after_seq, limit, wait, *, stop_event=None):
        result = self._tasks.wait_events(task_id, after_seq, limit, wait, stop_event=stop_event)
        if result is None:
            return {'error': 'task_not_found'}
        task, events, state = result
        return {'task': task, 'events': events, 'after_seq': after_seq, 'state': state}

    def _host_wait_task_events(self, task_id, after_seq=0, limit=50, wait=0.0, admin=None,
                               server_id='local', generation=0, provider=None, stop_event=None):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return {'error': 'task_not_found'}
        if (type(after_seq) is not int or after_seq < 0
                or type(limit) is not int or not 1 <= limit <= 200
                or not self._valid_wait(wait)):
            return {'error': 'invalid_request'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        task = self._tasks.get_task(task_id)
        error = self._visible_task(task, username, server_id)
        if error:
            return error
        return self._wait_events_common(task_id, after_seq, limit, wait, stop_event=stop_event)

    def wait_task_events(self, task_id, after_seq=0, limit=50, wait=0.0, *, grant=None,
                         stop_event=None):
        """第三方插件受限长轮询：只查询自己提案产生的任务。"""
        if self._closed.is_set():
            return {'error': 'service_reloaded'}
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return {'error': 'task_not_found'}
        if (type(after_seq) is not int or after_seq < 0
                or type(limit) is not int or not 1 <= limit <= 200
                or not self._valid_wait(wait)):
            return {'error': 'invalid_request'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        task = self._tasks.get_task(task_id)
        error = self._visible_plugin_task(task, plugin_id)
        if error:
            return error
        return self._wait_events_common(task_id, after_seq, limit, wait, stop_event=stop_event)

    def subscribe(self, task_id, after_seq=0, limit=50, *, grant=None):
        """返回可释放的任务事件订阅；服务重载后旧句柄明确失效。"""
        if self._closed.is_set():
            return {'error': 'service_reloaded'}
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return {'error': 'task_not_found'}
        if (type(after_seq) is not int or after_seq < 0
                or type(limit) is not int or not 1 <= limit <= 200):
            return {'error': 'invalid_request'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        task = self._tasks.get_task(task_id)
        error = self._visible_plugin_task(task, plugin_id)
        if error:
            return error
        events = self._tasks.get_events(task_id, after_seq, limit)
        last_seq = events[-1]['seq'] if events else after_seq
        subscription_id = 'sub-' + uuid4().hex
        with self._subscription_lock:
            if len(self._subscriptions) >= 256:
                oldest = min(self._subscriptions.items(),
                             key=lambda pair: (pair[1]['created_at'], pair[0]))[0]
                del self._subscriptions[oldest]
            self._subscriptions[subscription_id] = {
                'task_id': task_id, 'plugin_id': plugin_id,
                'token_digest': _sha256(grant['token']), 'after_seq': last_seq,
                'created_at': int(self._clock()),
            }
        return {'subscription_id': subscription_id, 'task_id': task_id,
                'after_seq': last_seq, 'task': task, 'events': events,
                'state': 'terminal' if task['stage'] in ('succeeded', 'blocked', 'cancelled',
                                                         'failed', 'rolled_back',
                                                         'recovery_required') else 'active'}

    def poll_subscription(self, subscription_id, wait=0.0, limit=50, *, grant=None,
                          stop_event=None):
        if self._closed.is_set():
            return {'error': 'service_reloaded'}
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        if not isinstance(subscription_id, str) or not re.fullmatch(r'sub-[a-f0-9]{32}', subscription_id):
            return {'error': 'subscription_invalid'}
        if type(limit) is not int or not 1 <= limit <= 200 or not self._valid_wait(wait):
            return {'error': 'invalid_request'}
        with self._subscription_lock:
            subscription = self._subscriptions.get(subscription_id)
            if subscription is None:
                return {'error': 'subscription_invalid'}
            if subscription['plugin_id'] != plugin_id:
                return {'error': 'permission_denied'}
            if not has_proposal_grant(self._root, plugin_id, subscription['token_digest']):
                self._subscriptions.pop(subscription_id, None)
                return {'error': 'permission_denied'}
            task_id = subscription['task_id']
            after_seq = subscription['after_seq']
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        task = self._tasks.get_task(task_id)
        error = self._visible_plugin_task(task, plugin_id)
        if error:
            with self._subscription_lock:
                self._subscriptions.pop(subscription_id, None)
            return error
        result = self._tasks.wait_events(task_id, after_seq, limit, wait, stop_event=stop_event)
        if result is None:
            with self._subscription_lock:
                self._subscriptions.pop(subscription_id, None)
            return {'error': 'task_not_found'}
        task, events, state = result
        with self._subscription_lock:
            current = self._subscriptions.get(subscription_id)
            if current is None:
                return {'error': 'subscription_invalid'}
            if events:
                current['after_seq'] = events[-1]['seq']
        return {'subscription_id': subscription_id, 'task_id': task_id, 'task': task,
                'events': events, 'after_seq': after_seq, 'state': state}

    def unsubscribe(self, subscription_id, *, grant=None):
        if self._closed.is_set():
            return {'error': 'service_reloaded'}
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        if not isinstance(subscription_id, str) or not re.fullmatch(r'sub-[a-f0-9]{32}', subscription_id):
            return {'error': 'subscription_invalid'}
        with self._subscription_lock:
            subscription = self._subscriptions.get(subscription_id)
            if subscription is None:
                return {'error': 'subscription_invalid'}
            if subscription['plugin_id'] != plugin_id:
                return {'error': 'permission_denied'}
            del self._subscriptions[subscription_id]
        return {'subscription_id': subscription_id, 'released': True}

    @staticmethod
    def _recovery_confirmation(item, *, generation, provider, server_id):
        body = {'item': item, 'generation': int(generation) if type(generation) is int else 0,
                'provider': provider, 'server_id': server_id}
        return _sha256(_canonical(body))

    def _host_get_recovery(self, admin, server_id='local', generation=0, provider=None):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        items = []
        hidden = 0
        instructions = []
        try:
            with snapshot_lock(self._root):
                raw_items = self._engine.recovery_items()
        except TaskStoreError as exc:
            return {'error': exc.code}
        for raw_item in raw_items:
            if raw_item.get('task_id') is not None:
                task = self._tasks.get_task(raw_item['task_id'])
                if self._visible_task(task, username, server_id):
                    hidden += 1
                    continue
            elif server_id != 'local':
                hidden += 1
                continue
            item = dict(raw_item)
            item['confirmation'] = self._recovery_confirmation(
                item, generation=generation, provider=provider, server_id=server_id)
            items.append(item)
            for code in item['instructions']:
                if code not in instructions:
                    instructions.append(code)
        required = self._tasks.has_recovery_required()
        if not instructions and (required or hidden):
            instructions = ['stop_server_check_files', 'verify_plugin_files',
                            'compare_fingerprints', 'mark_resolved_after_check']
        return {'required': required, 'items': items, 'hidden': hidden,
                'instructions': instructions}

    def _host_resolve_recovery(self, recovery_id, action, confirmation, idempotency_key, admin,
                               server_id='local', generation=0, provider=None):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if (not isinstance(recovery_id, str)
                or not re.fullmatch(r'(?:task|tx)-[a-f0-9]{32}', recovery_id)):
            return {'error': 'recovery_not_found'}
        if action not in ('mark_resolved', 'cleanup_only', 'cancel_unchanged'):
            return {'error': 'invalid_request'}
        if not isinstance(confirmation, str) or not CONFIRMATION_PATTERN.fullmatch(confirmation):
            return {'error': 'recovery_confirmation_mismatch'}
        if not isinstance(idempotency_key, str) or not IDEMPOTENCY_PATTERN.fullmatch(idempotency_key):
            return {'error': 'invalid_idempotency_key'}
        try:
            self._ensure_engine()
        except TaskStoreError as exc:
            return {'error': exc.code}
        request_digest = _sha256(_canonical({
            'recovery_id': recovery_id, 'action': action, 'confirmation': confirmation,
            'approver': username, 'server_id': server_id}))
        existing = self._tasks.find_resolution(idempotency_key)
        if existing is not None:
            resolution = existing['resolution']
            if resolution['request_digest'] != request_digest:
                return {'error': 'idempotency_conflict'}
            task = self._tasks.get_task(existing['task_id'])
            if task is not None:
                error = self._visible_task(task, username, server_id)
                if error:
                    return error
            elif server_id != 'local':
                return {'error': 'cross_server'}
            return {'recovery_id': recovery_id, 'action': resolution['action'], 'resolved': True,
                    'task': task, 'transaction_id': existing['tx_id'],
                    'required': self._tasks.has_recovery_required()}
        try:
            with snapshot_lock(self._root):
                item = self._engine.recovery_item(recovery_id)
        except TaskStoreError as exc:
            return {'error': exc.code}
        if item is None:
            tx = self._tasks.get_transaction(recovery_id)
            if tx is not None:
                if server_id != 'local':
                    return {'error': 'cross_server'}
                if tx.get('resolution'):
                    return {'error': 'recovery_not_required'}
                return {'error': 'recovery_not_required'}
            task = self._tasks.get_task(recovery_id)
            if task is None:
                return {'error': 'recovery_not_found'}
            error = self._visible_task(task, username, server_id)
            if error:
                return error
            return {'error': 'recovery_not_required'}
        if item.get('task_id') is not None:
            task = self._tasks.get_task(item['task_id'])
            error = self._visible_task(task, username, server_id)
            if error:
                return error
        elif server_id != 'local':
            return {'error': 'cross_server'}
        expected = self._recovery_confirmation(item, generation=generation, provider=provider,
                                               server_id=server_id)
        if confirmation != expected:
            return {'error': 'recovery_confirmation_mismatch'}
        if action not in item['actions']:
            return {'error': 'recovery_action_not_allowed'}
        try:
            with self._writer.file_lock(timeout=5.0):
                if not self._writer.verify(self._instance_id, self._writer_generation):
                    return {'error': 'stale_executor'}
                item = self._engine.recovery_item(recovery_id)
                if item is None:
                    return {'error': 'recovery_not_required'}
                if item.get('task_id') is not None:
                    task = self._tasks.get_task(item['task_id'])
                    error = self._visible_task(task, username, server_id)
                    if error:
                        return error
                else:
                    task = None
                expected = self._recovery_confirmation(
                    item, generation=generation, provider=provider, server_id=server_id)
                if confirmation != expected:
                    return {'error': 'recovery_confirmation_mismatch'}
                if action not in item['actions']:
                    return {'error': 'recovery_action_not_allowed'}
                now = int(self._clock())
                tx = (self._tasks.get_transaction(item['transaction_id'])
                      if item.get('transaction_id') else None)
                if tx is None and task is not None:
                    tx = self._engine.recovery_transaction(task, now)
                if tx is None:
                    return {'error': 'recovery_not_found'}
                tx = copy.deepcopy(tx)
                resolution = {'action': action, 'approver': username, 'resolved_at': now,
                              'idempotency_key': idempotency_key,
                              'request_digest': request_digest}
                updated_task = None
                if action == 'mark_resolved':
                    tx['state'] = 'resolved'
                    tx['resolution'] = resolution
                    if task is not None:
                        def mutate_mark(current):
                            items = copy.deepcopy(current.get('items') or [])
                            for entry in items:
                                if entry.get('status') in ('pending', 'running'):
                                    entry['status'] = 'skipped'
                            error = current.get('error') or {
                                'code': 'recovery_required', 'stage': current['stage']}
                            return {'stage': 'failed', 'progress': 100, 'items': items,
                                    'error': error,
                                    'recovery': {'state': 'resolved',
                                                 'transaction_id': tx['tx_id'], 'code': None}}
                        updated_task = self._tasks.resolve_recovery(
                            task['task_id'], tx, mutate_mark, now=now,
                            event={'code': 'recovery_resolved', 'at': now, 'stage': 'failed'})
                    else:
                        self._tasks.resolve_recovery(None, tx, lambda current: {}, now=now)
                elif action == 'cancel_unchanged':
                    try:
                        self._engine.verify_recovery_cancel(task, tx)
                    except Exception as exc:
                        code = getattr(exc, 'code', None)
                        return {'error': code if isinstance(code, str) else 'recovery_verification_failed'}
                    tx['state'] = 'cancelled'
                    tx['resolution'] = resolution
                    if task is not None:
                        def mutate_cancel(current):
                            items = copy.deepcopy(current.get('items') or [])
                            for entry in items:
                                if entry.get('status') in ('pending', 'running'):
                                    entry['status'] = 'skipped'
                            return {'stage': 'cancelled', 'progress': 100, 'items': items,
                                    'error': None,
                                    'recovery': {'state': 'resolved',
                                                 'transaction_id': tx['tx_id'], 'code': None}}
                        updated_task = self._tasks.resolve_recovery(
                            task['task_id'], tx, mutate_cancel, now=now,
                            event={'code': 'recovery_resolved', 'at': now, 'stage': 'cancelled'})
                        self._engine.cleanup_recovery_staging(task['task_id'])
                    else:
                        self._tasks.resolve_recovery(None, tx, lambda current: {}, now=now)
                        self._engine.cleanup_recovery_staging(tx.get('task_id'))
                else:
                    try:
                        self._engine.verify_recovery_cleanup(task, tx)
                    except Exception as exc:
                        code = getattr(exc, 'code', None)
                        return {'error': code if isinstance(code, str) else 'recovery_verification_failed'}
                    tx['resolution'] = resolution
                    if task is not None:
                        def mutate_cleanup(current):
                            items = copy.deepcopy(current.get('items') or [])
                            for entry in items:
                                if entry.get('status') in ('pending', 'running'):
                                    entry['status'] = 'skipped'
                            return {'stage': 'succeeded', 'progress': 100, 'items': items,
                                    'error': None,
                                    'recovery': {'state': 'resolved',
                                                 'transaction_id': tx['tx_id'], 'code': None}}
                        updated_task = self._tasks.resolve_recovery(
                            task['task_id'], tx, mutate_cleanup, now=now,
                            event={'code': 'recovery_resolved', 'at': now, 'stage': 'succeeded'})
                        self._engine.cleanup_recovery_staging(task['task_id'])
                    else:
                        tx['state'] = 'resolved'
                        self._tasks.resolve_recovery(None, tx, lambda current: {}, now=now)
                        self._engine.cleanup_recovery_staging(tx.get('task_id'))
                return {'recovery_id': recovery_id, 'action': action, 'resolved': True,
                        'task': updated_task if task is not None else None,
                        'transaction_id': tx['tx_id'],
                        'required': self._tasks.has_recovery_required()}
        except TaskStoreError as exc:
            if exc.code == 'task_terminal':
                return {'error': 'recovery_not_required'}
            return {'error': exc.code}

    def _policy_call(self, func, *args):
        self._check()
        try:
            result = func(self._root, *args)
        except PlanError as exc:
            return {'error': exc.code}
        self._check()
        return result

    def _host_list_bindings(self):
        self._check()
        if self._bindings is None:
            return {'items': []}
        try:
            items = self._bindings.list()
        except (OSError, ValueError):
            return {'error': 'state_unavailable'}
        self._check()
        return {'items': items}

    def _host_bind_origin(self, plugin_id, version, sha256, repo_id, admin=None,
                          server_id='local'):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if (not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id)
                or not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version)
                or not isinstance(sha256, str) or not CONFIRMATION_PATTERN.fullmatch(sha256)
                or not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id)
                or not isinstance(server_id, str) or not SAFE_NAME_PATTERN.fullmatch(server_id)):
            return {'error': 'invalid_request'}
        if plugin_id in ('guguwebui', PLUGIN_ID):
            return {'error': 'protected_object'}
        if self._bindings is None:
            return {'error': 'state_unavailable'}
        try:
            repositories = self._get_repositories().list_repositories()['items']
        except PlanError as exc:
            return {'error': exc.code}
        except ValueError:
            return {'error': 'repository_config_invalid'}
        if repo_id not in {item.get('repo_id') for item in repositories}:
            return {'error': 'repo_not_found'}
        now = int(self._clock())
        try:
            self._bindings.bind(plugin_id, version, sha256, repo_id, username, bound_at=now)
        except ValueError as exc:
            code = str(exc)
            if code in ('binding_invalid', 'binding_limit', 'state_version_unsupported'):
                return {'error': code}
            return {'error': 'binding_invalid'}
        except OSError:
            return {'error': 'state_unavailable'}
        self._check()
        return {'binding': {
            'plugin_id': plugin_id, 'version': version, 'sha256': sha256,
            'repo_id': repo_id, 'bound_at': now, 'bound_by': username,
        }}

    def _host_unbind_origin(self, plugin_id, admin=None, server_id='local'):
        self._check()
        username = self._admin_subject(admin)
        if username is None:
            return {'error': 'permission_denied'}
        if (not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id)
                or not isinstance(server_id, str) or not SAFE_NAME_PATTERN.fullmatch(server_id)):
            return {'error': 'invalid_request'}
        if plugin_id in ('guguwebui', PLUGIN_ID):
            return {'error': 'protected_object'}
        if self._bindings is None:
            return {'error': 'state_unavailable'}
        try:
            removed = self._bindings.unbind(plugin_id)
        except ValueError as exc:
            code = str(exc)
            if code in ('binding_invalid', 'state_version_unsupported'):
                return {'error': code}
            return {'error': 'binding_invalid'}
        except OSError:
            return {'error': 'state_unavailable'}
        self._check()
        return {'plugin_id': plugin_id, 'removed': removed}

    def _host_get_status(self):
        self._check()
        required = False
        if self._root is not None:
            try:
                from .state_db import database_path
                if Path(self._root).is_dir() and database_path(self._root).is_file():
                    required = TaskStore(self._root, clock=self._clock).has_recovery_required()
            except TaskStoreError as exc:
                return {'error': exc.code}
            except (OSError, ValueError):
                return {'error': 'state_unavailable'}
        self._check()
        return {'recovery_required': bool(required)}

    def list_bindings(self):
        return self._host_list_bindings()

    def get_status(self):
        return self._host_get_status()

    def bind_origin(self, plugin_id, version, sha256, repo_id, *, grant=None):
        return self._plugin_policy_stub(grant)

    def unbind_origin(self, plugin_id, *, grant=None):
        return self._plugin_policy_stub(grant)

    def _plugin_policy_stub(self, grant):
        self._check()
        try:
            plugin_id = validate_proposal_grant(self._root, grant)
        except PlanError as exc:
            return {'error': exc.code}
        if plugin_id is None:
            return {'error': 'permission_denied'}
        return {'error': 'admin_required'}

    def _host_list_authorizations(self, admin, server_id='local'):
        if self._admin_subject(admin) is None:
            return {'error': 'permission_denied'}
        return self._policy_call(_list_authorizations)

    def _host_issue_authorization(self, plugin_id, permissions, admin, server_id='local'):
        if self._admin_subject(admin) is None:
            return {'error': 'permission_denied'}
        return self._policy_call(_issue_authorization, plugin_id, permissions)

    def _host_revoke_authorization(self, plugin_id, admin, server_id='local'):
        if self._admin_subject(admin) is None:
            return {'error': 'permission_denied'}
        return self._policy_call(_revoke_authorization, plugin_id)

    def _host_get_protection(self, admin, server_id='local'):
        if self._admin_subject(admin) is None:
            return {'error': 'permission_denied'}
        return self._policy_call(_get_protection)

    def _host_add_protection(self, plugin_id, admin, server_id='local'):
        if self._admin_subject(admin) is None:
            return {'error': 'permission_denied'}
        return self._policy_call(_add_protection, plugin_id)

    def _host_remove_protection(self, plugin_id, admin, server_id='local'):
        if self._admin_subject(admin) is None:
            return {'error': 'permission_denied'}
        return self._policy_call(_remove_protection, plugin_id)

    def list_authorizations(self, *, grant=None):
        return self._plugin_policy_stub(grant)

    def issue_authorization(self, plugin_id, permissions=None, *, grant=None):
        return self._plugin_policy_stub(grant)

    def revoke_authorization(self, plugin_id, *, grant=None):
        return self._plugin_policy_stub(grant)

    def get_protection(self, *, grant=None):
        return self._plugin_policy_stub(grant)

    def add_protection(self, plugin_id, *, grant=None):
        return self._plugin_policy_stub(grant)

    def remove_protection(self, plugin_id, *, grant=None):
        return self._plugin_policy_stub(grant)

    def get_recovery(self, *, grant=None):
        return self._plugin_policy_stub(grant)

    def resolve_recovery(self, recovery_id, action, confirmation, idempotency_key, *, grant=None):
        return self._plugin_policy_stub(grant)

    def noop_task(self, action, plugin_id, message, *, grant=None):
        return self._plugin_policy_stub(grant)
