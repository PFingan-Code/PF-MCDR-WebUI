"""WebUI 连接管理。宿主的 on_load/on_unload 只发给当事插件，读取时也需复查。"""

from __future__ import annotations

import threading
import time
from concurrent.futures import Future
from dataclasses import asdict, dataclass
from typing import Literal

from .contract import (API_MAJOR, BINDING_CAPABILITIES, CAPABILITIES, PLAN_CAPABILITIES,
                       PLUGIN_ID, POLICY_CAPABILITIES, QUERY_CAPABILITIES,
                       RECOVERY_CAPABILITIES, STATUS_CAPABILITIES, TASK_CAPABILITIES,
                       normalize_binding_result, normalize_catalogue, normalize_inventory,
                       normalize_plan_result, normalize_policy_result,
                       normalize_recovery_result, normalize_status_result,
                       normalize_task_result, validate_description)
from .inventory import inactive_plugins
from .tasks import snapshot_lock


class PimConnectionError(RuntimeError):
    pass


class PimUnavailableError(PimConnectionError):
    pass


class StaleConnectionError(PimConnectionError):
    pass


@dataclass(frozen=True)
class ConnectionState:
    mode: Literal["embedded", "external"]
    active_provider: str | None
    external_installation: dict
    health: str
    reason_code: str | None
    api_version: int | None
    capabilities: tuple[str, ...]
    generation: int

    def as_dict(self) -> dict:
        return {**asdict(self), "capabilities": list(self.capabilities)}


def _installation(server, loaded: bool) -> dict:
    states = ["loaded"] if loaded else []
    unknown = False
    try:
        from .service import state_root
        root = state_root(server)
    except Exception:
        root = None
    try:
        with snapshot_lock(root):
            for item in inactive_plugins(server, external_loaded=loaded):
                if item.plugin_id == PLUGIN_ID or item.reserved:
                    states.append(item.state)
                elif item.plugin_id is None:
                    unknown = True
    except Exception:
        unknown = True
    if len(states) > 1:
        state = "duplicate"
    elif states:
        state = states[0]
    else:
        state = "unknown" if unknown else "not_installed"
    return {"plugin_id": PLUGIN_ID, "installed": None if state == "unknown" else bool(states), "state": state}


@dataclass(frozen=True)
class ConnectionHandle:
    _manager: PimConnectionManager
    generation: int
    _service: object
    provider: str

    def _check(self):
        if not self._manager.is_generation_current(self.generation):
            raise StaleConnectionError("PIM 连接已切换，请重新查询")

    def describe(self):
        self._check()
        description = self._read("describe")
        validate_description(description)
        self._check()
        return dict(description)

    def _call(self, method, wait=None, stop_event=None, slots=None, **kwargs):
        if stop_event is not None:
            kwargs['stop_event'] = stop_event
        if self.provider == "external":
            return self._manager._external_call(
                slots or self._manager._read_slots,
                lambda: getattr(self._service, method)(**kwargs),
                wait=wait, stop_event=stop_event,
            )
        return getattr(self._service, method)(**kwargs)

    def _read(self, method, **kwargs):
        return self._call(method, wait=15.0 if method in ('search', 'versions') else None, **kwargs)

    def list_installed(self, offset=0, limit=None):
        self._check()
        try:
            result = self._read("list_installed", offset=offset, limit=limit)
            page = normalize_inventory(result, offset, limit)
        except Exception as exc:
            # 失效的请求不重放，下次查询重新发现。
            raise PimUnavailableError("无法读取 PIM 清单，请检查服务状态") from exc
        self._check()
        return page


    def catalogue(self, method, **kwargs):
        self._check()
        if method not in QUERY_CAPABILITIES or method not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持仓库查询，请检查外部插件版本")
        try:
            raw = self._read(method, **kwargs)
            result = normalize_catalogue(raw, method, kwargs)
        except Exception as exc:
            raise PimUnavailableError("无法查询 PIM 仓库，请检查服务状态") from exc
        self._check()
        return result

    def _plan_call(self, method, params, wait=None, **kwargs):
        self._check()
        if method not in PLAN_CAPABILITIES or method not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持计划与审批，请检查外部插件版本")
        try:
            raw = self._call('_host_' + method, wait=wait, **kwargs)
            result = normalize_plan_result(raw, method, params)
        except Exception as exc:
            raise PimUnavailableError("无法处理 PIM 计划，请检查服务状态") from exc
        self._check()
        return result

    def create_plan(self, request, *, admin, generation, server_id='local', provider=None):
        return self._plan_call('create_plan', {}, wait=15.0, request=request, admin=admin,
                               generation=generation, server_id=server_id, provider=provider)

    def get_plan(self, plan_id):
        return self._plan_call('get_plan', {'plan_id': plan_id}, plan_id=plan_id)

    def apply_plan(self, plan_id, confirmation, idempotency_key, *, admin, generation,
                   server_id='local', provider=None):
        return self._plan_call('apply_plan', {'plan_id': plan_id}, wait=15.0,
                               plan_id=plan_id, confirmation=confirmation,
                               idempotency_key=idempotency_key, admin=admin,
                               generation=generation, server_id=server_id, provider=provider)

    def _task_call(self, method, params, wait=None, **kwargs):
        self._check()
        if method not in TASK_CAPABILITIES or method not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持任务查询与取消，请检查外部插件版本")
        try:
            raw = self._call('_host_' + method, wait=wait, **kwargs)
            result = normalize_task_result(raw, method, params)
        except Exception as exc:
            raise PimUnavailableError("无法处理 PIM 任务，请检查服务状态") from exc
        self._check()
        return result

    def get_task(self, task_id, *, after_seq=0, limit=50, admin, server_id='local'):
        return self._task_call('get_task', {'task_id': task_id}, task_id=task_id,
                               after_seq=after_seq, limit=limit, admin=admin, server_id=server_id)

    def cancel_task(self, task_id, *, admin, server_id='local'):
        return self._task_call('cancel_task', {'task_id': task_id}, task_id=task_id,
                               admin=admin, server_id=server_id)

    def list_history(self, *, admin, server_id='local', offset=0, limit=50, stage=None, plugin_id=None):
        return self._task_call('list_history', {'task_id': None}, admin=admin, server_id=server_id,
                               offset=offset, limit=limit, stage=stage, plugin_id=plugin_id)

    def clear_history(self, *, admin, server_id='local'):
        return self._task_call('clear_history', {'task_id': None}, wait=15.0,
                               admin=admin, server_id=server_id)

    def wait_task_events(self, task_id, *, after_seq=0, limit=50, wait=10.0, admin,
                         server_id='local', stop_event=None):
        self._check()
        if 'wait_task_events' not in TASK_CAPABILITIES or 'wait_task_events' not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持任务事件长轮询，请检查外部插件版本")
        try:
            arguments = dict(task_id=task_id, after_seq=after_seq, limit=limit, wait=wait,
                             admin=admin, server_id=server_id, generation=self.generation,
                             provider=self.provider, stop_event=stop_event)
            if self.provider == 'external':
                raw = self._manager._external_call(
                    self._manager._wait_slots,
                    lambda: self._service._host_wait_task_events(**arguments),
                    wait=float(wait) + 1.0, stop_event=stop_event)
            else:
                raw = self._service._host_wait_task_events(**arguments)
            result = normalize_task_result(raw, 'wait_task_events', {'task_id': task_id})
        except Exception as exc:
            raise PimUnavailableError("无法等待 PIM 任务事件，请检查服务状态") from exc
        self._check()
        return result

    def _recovery_call(self, method, params, wait=None, **kwargs):
        self._check()
        if method not in RECOVERY_CAPABILITIES or method not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持人工恢复诊断与处理，请检查外部插件版本")
        try:
            raw = self._call('_host_' + method, wait=wait, **kwargs)
            result = normalize_recovery_result(raw, method, params)
        except Exception as exc:
            raise PimUnavailableError("无法处理 PIM 恢复请求，请检查服务状态") from exc
        self._check()
        return result

    def get_recovery(self, *, admin, server_id='local', generation=0, provider=None):
        return self._recovery_call('get_recovery', {}, admin=admin, server_id=server_id,
                                   generation=generation, provider=provider)

    def resolve_recovery(self, recovery_id, action, confirmation, idempotency_key, *, admin,
                         server_id='local', generation=0, provider=None):
        return self._recovery_call('resolve_recovery', {'recovery_id': recovery_id}, wait=15.0,
                                   recovery_id=recovery_id, action=action,
                                   confirmation=confirmation, idempotency_key=idempotency_key,
                                   admin=admin, server_id=server_id, generation=generation,
                                   provider=provider)

    def _policy_call(self, method, params, wait=None, **kwargs):
        self._check()
        if method not in POLICY_CAPABILITIES or method not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持授权与保护项管理，请检查外部插件版本")
        try:
            raw = self._call('_host_' + method, wait=wait, **kwargs)
            result = normalize_policy_result(raw, method, params)
        except Exception as exc:
            raise PimUnavailableError("无法处理 PIM 策略管理请求，请检查服务状态") from exc
        self._check()
        return result

    def list_authorizations(self, *, admin, server_id='local'):
        return self._policy_call('list_authorizations', {}, admin=admin, server_id=server_id)

    def issue_authorization(self, plugin_id, permissions, *, admin, server_id='local'):
        return self._policy_call('issue_authorization', {'plugin_id': plugin_id}, wait=15.0,
                                 plugin_id=plugin_id, permissions=permissions, admin=admin,
                                 server_id=server_id)

    def revoke_authorization(self, plugin_id, *, admin, server_id='local'):
        return self._policy_call('revoke_authorization', {'plugin_id': plugin_id}, wait=15.0,
                                 plugin_id=plugin_id, admin=admin, server_id=server_id)

    def get_protection(self, *, admin, server_id='local'):
        return self._policy_call('get_protection', {}, admin=admin, server_id=server_id)

    def add_protection(self, plugin_id, *, admin, server_id='local'):
        return self._policy_call('add_protection', {'plugin_id': plugin_id}, wait=15.0,
                                 plugin_id=plugin_id, admin=admin, server_id=server_id)

    def remove_protection(self, plugin_id, *, admin, server_id='local'):
        return self._policy_call('remove_protection', {'plugin_id': plugin_id}, wait=15.0,
                                 plugin_id=plugin_id, admin=admin, server_id=server_id)

    def _binding_call(self, method, params, wait=None, **kwargs):
        self._check()
        if method not in BINDING_CAPABILITIES or method not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持插件来源绑定，请检查外部插件版本")
        try:
            raw = self._call('_host_' + method, wait=wait, **kwargs)
            result = normalize_binding_result(raw, method, params)
        except Exception as exc:
            raise PimUnavailableError("无法处理 PIM 来源绑定请求，请检查服务状态") from exc
        self._check()
        return result

    def list_bindings(self):
        return self._binding_call('list_bindings', {})

    def bind_origin(self, plugin_id, version, sha256, repo_id, *, admin, server_id='local'):
        return self._binding_call(
            'bind_origin',
            {'plugin_id': plugin_id, 'version': version, 'sha256': sha256, 'repo_id': repo_id},
            wait=15.0, plugin_id=plugin_id, version=version, sha256=sha256, repo_id=repo_id,
            admin=admin, server_id=server_id)

    def unbind_origin(self, plugin_id, *, admin, server_id='local'):
        return self._binding_call(
            'unbind_origin', {'plugin_id': plugin_id}, wait=15.0,
            plugin_id=plugin_id, admin=admin, server_id=server_id)

    def get_status(self):
        self._check()
        if 'get_status' not in STATUS_CAPABILITIES or 'get_status' not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持服务状态查询，请检查外部插件版本")
        try:
            raw = self._call('_host_get_status')
            result = normalize_status_result(raw)
        except Exception as exc:
            raise PimUnavailableError("无法读取 PIM 服务状态，请检查服务状态") from exc
        self._check()
        return result

    def noop_task(self, action, plugin_id, message, *, admin, server_id='local'):
        self._check()
        if 'noop_task' not in CAPABILITIES or 'noop_task' not in self._manager.state.capabilities:
            raise PimUnavailableError("当前 PIM 不支持旧版任务记录，请检查外部插件版本")
        try:
            raw = self._call('_host_noop_task', wait=15.0, action=action, plugin_id=plugin_id,
                             message=message, admin=admin, generation=self.generation,
                             server_id=server_id, provider=self.provider)
            result = normalize_task_result(raw, 'noop_task', {})
        except Exception as exc:
            raise PimUnavailableError("无法处理 PIM 任务，请检查服务状态") from exc
        self._check()
        return result


def _handshake(entry):
    api = entry.get_api(major=API_MAJOR)
    description = api.describe()
    identity = validate_description(description)
    capabilities = tuple(name for name in CAPABILITIES if name in description['capabilities'])
    if not all(callable(getattr(api, name, None)) for name in capabilities):
        raise ValueError("Missing PIM method")
    return api, identity, capabilities


class PimConnectionManager:
    def __init__(self, server, embedded_factory, *, timeout: float = 3.0):
        self.server = server
        self._factory = embedded_factory
        self._embedded = None
        self._service = None
        self._entry = None
        self._identity = None
        self._generation = 0
        self._closed = False
        self._lock = threading.Condition()
        self._probing = False
        self._recheck = False
        self._timeout = timeout
        self._handshake_slot = threading.BoundedSemaphore(1)
        self._read_slots = threading.BoundedSemaphore(4)
        self._wait_slots = threading.BoundedSemaphore(8)
        self.refresh()

    def _external_call(self, slots, call, *args, wait=None, stop_event=None, **kwargs):
        # 无法强停第三方同步代码。超时只丢弃结果，直到调用真正结束才归还名额。
        if not slots.acquire(blocking=False):
            raise TimeoutError("PIM external call still running")
        result = Future()

        def run():
            try:
                try:
                    value = call(*args, **kwargs)
                finally:
                    slots.release()
            except BaseException as exc:
                result.set_exception(exc)
            else:
                result.set_result(value)
            with self._lock:
                self._lock.notify_all()

        try:
            threading.Thread(target=run, name="PIM-read", daemon=True).start()
        except RuntimeError:
            slots.release()
            raise
        with self._lock:
            timeout = self._timeout if wait is None else wait
            deadline = time.monotonic() + timeout
            while not (self._closed or result.done()):
                if stop_event is not None and stop_event.is_set():
                    raise TimeoutError("PIM external call aborted")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("PIM external call timed out")
                self._lock.wait(min(remaining, 0.1 if stop_event is not None else remaining))
            if self._closed:
                self._check_open()
            if not result.done():
                raise TimeoutError("PIM external call timed out")
        return result.result()

    @property
    def state(self) -> ConnectionState:
        with self._lock:
            return self._state

    def _check_open(self):
        if self._closed:
            raise StaleConnectionError("WebUI 已断开 PIM")

    def _probe(self):
        # 宿主查询、扫描和外部握手均不得持有状态锁，尤其不能阻塞 WebUI 卸载。
        entry = service = identity = reason = None
        capabilities = CAPABILITIES
        try:
            entry = self.server.get_plugin_instance(PLUGIN_ID)
            if entry is None and self.server.get_plugin_metadata(PLUGIN_ID) is not None:
                reason = "external_not_ready"
        except Exception:
            reason = "external_discovery_failed"
        if reason:
            installation = {"installed": None, "state": "unknown", "plugin_id": PLUGIN_ID}
        else:
            installation = _installation(self.server, entry is not None)
            if entry is not None:
                try:
                    service, identity, capabilities = self._external_call(self._handshake_slot, _handshake, entry)
                except TimeoutError:
                    reason = "external_timeout"
                except Exception:
                    reason = "external_incompatible"
        return entry, service, identity, reason, installation, capabilities

    def _release_embedded(self):
        embedded = self._embedded
        self._embedded = None
        invalidate = getattr(embedded, '_invalidate', None)
        if callable(invalidate):
            invalidate()

    def _publish(self, entry, service, identity, reason, installation, capabilities) -> ConnectionState:
        mode = "external" if entry is not None or reason else "embedded"
        if mode == "embedded":
            service = self._embedded
        else:
            self._release_embedded()
        key = (mode, identity, reason, capabilities)
        if entry is not self._entry or key != self._identity or service is not self._service:
            self._generation += 1
        self._identity, self._entry, self._service = key, entry, service
        self._state = ConnectionState(
            mode, None if reason else mode, installation, "read_only" if reason else "ready",
            reason, None if reason else API_MAJOR, () if reason else capabilities, self._generation,
        )
        return self._state

    def refresh(self, *, notification=False) -> ConnectionState:
        with self._lock:
            self._check_open()
            if notification and self._probing:
                # 回调只标记重查，不等正在进行的宿主调用。旧结果不会被发布。
                self._recheck = True
                return self._state
            if not self._lock.wait_for(lambda: self._closed or not self._probing, timeout=self._timeout):
                raise PimUnavailableError("PIM 连接检查超时，请稍后重试")
            self._check_open()
            self._probing = True

        while True:
            try:
                candidate = self._probe()
            except BaseException:
                with self._lock:
                    self._probing = self._recheck = False
                    self._lock.notify_all()
                raise
            with self._lock:
                if self._recheck and not self._closed:
                    self._recheck = False
                    continue
                self._probing = False
                self._lock.notify_all()
                self._check_open()
                return self._publish(*candidate)

    def notify_event(self, plugin_id: str, event=None) -> ConnectionState:
        return self.refresh(notification=True) if plugin_id == PLUGIN_ID else self.state

    def acquire(self) -> ConnectionHandle:
        self.refresh()
        with self._lock:
            self._check_open()
            state = self._state
            if state.active_provider is None:
                raise PimUnavailableError("外部 PIM 不可用，请检查协议或停用外部插件")
            if state.active_provider == "embedded" and self._embedded is None:
                self._service = self._embedded = self._factory()
            return ConnectionHandle(self, self._generation, self._service, state.active_provider)

    def is_generation_current(self, generation: int) -> bool:
        with self._lock:
            return not self._closed and generation == self._generation

    def close(self):
        # WebUI 不拥有外部服务，不能调用外部插件的 on_unload。
        with self._lock:
            self._closed = True
            self._release_embedded()
            self._entry = self._service = None
            self._lock.notify_all()
