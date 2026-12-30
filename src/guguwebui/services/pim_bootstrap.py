"""由 WebUI 宿主负责将随包资源安装至本机，不经待安装的 PIM 自身。"""

import functools
import hashlib
import io
import json
import os
import tempfile
import threading
import zipfile
from collections import deque
from time import time
from pathlib import Path
from uuid import uuid4

from guguwebui.PIM.pim_helper.contract import METADATA, PLUGIN_ID
from guguwebui.PIM.pim_helper.inventory import is_link
from guguwebui.PIM.pim_helper.service import state_root
from guguwebui.PIM.pim_helper.tasks import TaskStoreError, snapshot_lock
from guguwebui.structures import BusinessException

_RESOURCE_ROOT = "guguwebui/PIM/"
_FILES = (METADATA, "pim_helper/__init__.py", "pim_helper/contract.py",
          "pim_helper/inventory.py", "pim_helper/solver.py", "pim_helper/plans.py",
          "pim_helper/tasks.py", "pim_helper/executor.py", "pim_helper/provenance.py",
          "pim_helper/bindings.py", "pim_helper/state_db.py",
          "pim_helper/service.py", "pim_helper/catalogue.py",
          "pim_helper/repositories.py", "pim_helper/transport.py",
          "pim_helper/github_releases.py", "pim_helper/commands.py",
          "pim_helper/locales.py")
_MAX_BYTES = 512 * 1024


def _resource(server, name):
    with server.open_bundled_file(_RESOURCE_ROOT + name) as stream:
        data = stream.read(_MAX_BYTES + 1)
    if not data or len(data) > _MAX_BYTES:
        raise ValueError("Invalid PIM resource size")
    return data.replace(b"\r\n", b"\n")


def _bundle(server):
    # 摘要清单只用于检测损坏/漏包，不作为发布者身份证明。
    with server.open_bundled_file("guguwebui/services/pim_bundle.json") as stream:
        manifest = json.loads(stream.read(8192))
    if set(manifest) != set(_FILES):
        raise ValueError("Unexpected PIM manifest")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in _FILES:
            data = _resource(server, name)
            if hashlib.sha256(data).hexdigest() != manifest[name]:
                raise ValueError("PIM resource mismatch")
            if name == METADATA:
                metadata = json.loads(data)
                if metadata["id"] != PLUGIN_ID or not metadata["version"]:
                    raise ValueError("Invalid PIM metadata")
            else:
                compile(data, name, "exec")
            archive.writestr(zipfile.ZipInfo(name), data)
    return buffer.getvalue(), metadata["version"]


def _bundle_version(server):
    try:
        metadata = json.loads(_resource(server, METADATA))
        version = metadata.get("version")
        return str(version) if isinstance(version, str) and version else None
    except Exception:
        return None


def _installed_version(server):
    try:
        metadata = server.get_plugin_metadata(PLUGIN_ID)
    except Exception:
        metadata = None
    if metadata is None:
        return None
    version = getattr(metadata, "version", None)
    if version is None and isinstance(metadata, dict):
        version = metadata.get("version")
    return str(version) if version else None


def _authorization_summary(server):
    root = state_root(server)
    if root is None:
        return [], None
    try:
        from guguwebui.PIM.pim_helper.plans import PlanError, _authorizations
        entries = _authorizations(root)
    except Exception as exc:
        code = getattr(exc, "code", None)
        return [], code if isinstance(code, str) else "policy_invalid"
    return [{"plugin_id": entry["plugin_id"], "permissions": list(entry["permissions"])}
            for entry in entries], None


def _plugin_directories(server):
    dirs = server.get_mcdr_config()["plugin_directories"]
    if not isinstance(dirs, list) or not dirs:
        raise ValueError("No plugin directory")
    validated = []
    for item in dirs:
        directory = Path(item)
        if not directory.is_dir() or is_link(directory) or directory.absolute() != directory.resolve():
            raise ValueError("Unsafe plugin directory")
        validated.append(directory)
    return validated


def _target(server):
    dirs = _plugin_directories(server)
    for directory in dirs:
        # 包括宿主尚未识别的目标、损坏文件、目录、禁用副本和悬空链接。
        for child in directory.iterdir():
            name = child.name.casefold().removesuffix(".disabled")
            if name in {PLUGIN_ID, PLUGIN_ID + ".mcdr", PLUGIN_ID + ".pyz", PLUGIN_ID + ".py"}:
                raise BusinessException("已有 PIM 副本，请先核对或启用它", 409, code="pim_conflict")
    # MCDR 按配置原始 Path 比较；相对目录不能改成绝对路径传给 load_plugin。
    return Path(dirs[0]) / (PLUGIN_ID + ".mcdr")


def _existing_target(server):
    dirs = _plugin_directories(server)
    loaded = server.get_plugin_file_path(PLUGIN_ID)
    if not loaded:
        raise BusinessException("外部 PIM 未加载", 409, code="pim_conflict")
    path = Path(loaded)
    resolved = path if path.is_absolute() else (Path.cwd() / path)
    resolved = resolved.resolve()
    if is_link(resolved) or not resolved.is_file():
        raise BusinessException("外部 PIM 文件不安全，无法更新", 409, code="pim_conflict")
    if resolved.name.casefold() not in {PLUGIN_ID + ".mcdr", PLUGIN_ID + ".pyz"}:
        raise BusinessException("外部 PIM 文件类型不受支持", 409, code="pim_conflict")
    parent = resolved.parent
    if not any(parent == directory.resolve() for directory in dirs):
        raise BusinessException("外部 PIM 不在已配置的插件目录中", 409, code="pim_conflict")
    for directory in dirs:
        for child in directory.iterdir():
            if os.path.normcase(os.path.abspath(child)) == os.path.normcase(str(resolved)):
                continue
            name = child.name.casefold().removesuffix(".disabled")
            if name in {PLUGIN_ID, PLUGIN_ID + ".mcdr", PLUGIN_ID + ".pyz", PLUGIN_ID + ".py"}:
                raise BusinessException("发现其他 PIM 副本，请先核对", 409, code="pim_conflict")
    return str(loaded), resolved


def _serialized(method):
    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        entered = False
        try:
            with snapshot_lock(state_root(self.server), timeout=15.0):
                entered = True
                return method(self, *args, **kwargs)
        except TaskStoreError as exc:
            if not entered and exc.code == 'writer_busy':
                raise BusinessException("PIM 写入者正忙，请稍后重试", 503, code="writer_busy") from exc
            raise
    return wrapper


class PimBootstrap:
    def __init__(self, server, gateway):
        self.server = server
        self.gateway = gateway
        self._lock = threading.Lock()
        self._instance = uuid4().bytes
        self._completed = deque(maxlen=16)

    def completed_task(self, task_id):
        for item in self._completed.copy():
            if item["id"] == task_id and time() - item["end_time"] < 1800:
                return dict(item)
        return None

    @_serialized
    def _prepare(self):
        try:
            target = _target(self.server)
            payload, version = _bundle(self.server)
        except BusinessException:
            raise
        except Exception as exc:
            raise BusinessException("请检查 WebUI 随包资源和 MCDR 插件目录", 409, code="pim_prepare_failed") from exc
        digest = hashlib.sha256(self._instance + os.fsencode(target.resolve()) + payload).hexdigest()
        preview = {"confirmation_id": digest, "version": version,
                   "directory": target.parent.resolve().name, "filename": target.name}
        return target, payload, preview

    @_serialized
    def _prepare_update(self):
        try:
            loaded, target = _existing_target(self.server)
            payload, version = _bundle(self.server)
        except BusinessException:
            raise
        except Exception as exc:
            raise BusinessException("请检查 WebUI 随包资源和外部 PIM 文件", 409, code="pim_prepare_failed") from exc
        old = target.read_bytes() if target.stat().st_size <= _MAX_BYTES else b""
        digest = hashlib.sha256(self._instance + os.fsencode(target) + old + payload).hexdigest()
        preview = {"confirmation_id": digest, "from_version": _installed_version(self.server),
                   "version": version, "directory": target.parent.name, "filename": target.name}
        return loaded, target, payload, preview

    def summary(self):
        state = self.gateway.status()
        external = state["external_installation"]
        return {
            "provider": state.get("active_provider"),
            "health": state.get("health"),
            "reason_code": state.get("reason_code"),
            "external_version": _installed_version(self.server) if external.get("state") == "loaded" else None,
            "bundle_version": _bundle_version(self.server),
        }

    def status(self):
        state = self.gateway.status()
        external = state["external_installation"]
        state["pim_status"] = {True: "installed", False: "not_installed", None: "unknown"}[external["installed"]]
        state["message"] = external["state"]
        bundle_version = _bundle_version(self.server)
        external_version = _installed_version(self.server) if external.get("state") == "loaded" else None
        authorizations, authorization_error = _authorization_summary(self.server)
        maintenance = {"can_install": False, "can_update": False, "can_disable": False, "update": None}
        state["bundle_version"] = bundle_version
        state["external_version"] = external_version
        state["authorizations"] = authorizations
        state["authorizations_error"] = authorization_error
        state["diagnostics"] = {
            "provider": state.get("active_provider"),
            "health": state.get("health"),
            "reason_code": state.get("reason_code"),
            "api_version": state.get("api_version"),
            "capabilities": list(state.get("capabilities") or []),
            "generation": state.get("generation"),
            "external_state": external.get("state"),
            "external_version": external_version,
        }
        state["bootstrap"] = None
        if state["active_provider"] == "embedded" and external["installed"] is False:
            try:
                _, _, state["bootstrap"] = self._prepare()
                maintenance["can_install"] = True
            except BusinessException as exc:
                state["reason_code"] = exc.code
        if state.get("active_provider") == "external" and external.get("state") == "loaded":
            maintenance["can_disable"] = True
            if bundle_version and external_version != bundle_version:
                try:
                    _, _, _, preview = self._prepare_update()
                    maintenance["can_update"] = True
                    maintenance["update"] = preview
                except BusinessException:
                    pass
        state["maintenance"] = maintenance
        return state

    @_serialized
    def install(self, confirmation_id: str | None = None):
        if not self._lock.acquire(blocking=False):
            raise BusinessException("正在安装外部 PIM", 409, code="pim_busy")
        try:
            state = self.gateway.status()
            if state["active_provider"] != "embedded" or state["external_installation"]["installed"] is not False:
                raise BusinessException("外部插件存在或状态不明，请刷新后核对", 409, code="pim_conflict")
            target, payload, preview = self._prepare()
            if confirmation_id is not None and confirmation_id != preview["confirmation_id"]:
                raise BusinessException("安装目标已变化，请刷新并重新确认", 409, code="pim_confirmation_stale")
            started = time()
            state = self._publish(target, payload, preview["version"])
            task_id = "bootstrap-" + uuid4().hex
            self._completed.append({
                "id": task_id, "plugin_id": PLUGIN_ID, "action": "bootstrap", "status": "completed",
                "progress": 100, "message": "已连接外部 PIM", "start_time": started, "end_time": time(),
            })
            final = self.status()
            final["task_id"] = task_id
            return final
        finally:
            self._lock.release()

    @_serialized
    def disable(self):
        if not self._lock.acquire(blocking=False):
            raise BusinessException("正在处理外部 PIM", 409, code="pim_busy")
        try:
            state = self.gateway.status()
            if state["active_provider"] != "external" or state["external_installation"]["state"] != "loaded":
                raise BusinessException("外部 PIM 当前未连接", 409, code="pim_conflict")
            started = time()
            try:
                self.server.disable_plugin(PLUGIN_ID)
            except Exception as exc:
                raise BusinessException("停用外部 PIM 失败，请检查宿主日志", 500,
                                        code="pim_disable_failed", data={"stage": "disable"}) from exc
            state = self.gateway.status()
            if (state.get("active_provider") != "embedded" or state.get("health") != "ready"
                    or state.get("external_installation", {}).get("state") != "disabled"):
                raise BusinessException("未能确认外部 PIM 已停用，请检查插件状态", 500,
                                        code="pim_disable_failed", data={"stage": "verify"})
            task_id = "bootstrap-" + uuid4().hex
            self._completed.append({
                "id": task_id, "plugin_id": PLUGIN_ID, "action": "disable", "status": "completed",
                "progress": 100, "message": "已停用外部 PIM，切回内置", "start_time": started,
                "end_time": time(),
            })
            final = self.status()
            final["task_id"] = task_id
            return final
        finally:
            self._lock.release()

    def _restore_external(self, loaded, target, old_bytes):
        try:
            if self.server.get_plugin_instance(PLUGIN_ID) is not None:
                try:
                    self.server.unload_plugin(PLUGIN_ID)
                except Exception:
                    pass
            restore = target.with_name(".pim-restore.tmp")
            restore.write_bytes(old_bytes)
            os.replace(restore, target)
            try:
                self.server.load_plugin(loaded)
            except Exception:
                pass
        finally:
            try:
                self.gateway.status()
            except Exception:
                pass

    @_serialized
    def update(self, confirmation_id: str):
        if not self._lock.acquire(blocking=False):
            raise BusinessException("正在处理外部 PIM", 409, code="pim_busy")
        try:
            state = self.gateway.status()
            if state["active_provider"] != "external" or state["external_installation"]["state"] != "loaded":
                raise BusinessException("外部 PIM 当前未连接", 409, code="pim_conflict")
            loaded, target, payload, preview = self._prepare_update()
            if confirmation_id != preview["confirmation_id"]:
                raise BusinessException("更新目标已变化，请刷新并重新确认", 409, code="pim_confirmation_stale")
            if preview["from_version"] == preview["version"]:
                raise BusinessException("外部 PIM 已是最新随包版本", 409, code="pim_up_to_date")
            started = time()
            stage = "stage"
            old_bytes = target.read_bytes()
            try:
                with tempfile.TemporaryDirectory(prefix=".pim-", dir=target.parent) as tmp:
                    staged = Path(tmp) / "plugin.tmp"
                    staged.write_bytes(payload)
                    with zipfile.ZipFile(staged) as archive:
                        if archive.namelist() != list(_FILES) or archive.testzip() is not None:
                            raise ValueError("Invalid PIM bundle")
                    stage = "unload"
                    self.server.unload_plugin(PLUGIN_ID)
                    if self.server.get_plugin_instance(PLUGIN_ID) is not None:
                        raise RuntimeError("Plugin still loaded")
                    stage = "publish"
                    os.replace(staged, target)
                    stage = "load"
                    if self.server.load_plugin(loaded) is not True:
                        raise RuntimeError("Load failed")
                    stage = "verify"
                    meta = self.server.get_plugin_metadata(PLUGIN_ID)
                    path = self.server.get_plugin_file_path(PLUGIN_ID)
                    if (not path or Path(path).resolve() != target.resolve()
                            or target.read_bytes() != payload
                            or str(getattr(meta, "version", None)) != preview["version"]):
                        raise RuntimeError("Loaded plugin mismatch")
                    stage = "handshake"
                    new_state = self.gateway.status()
                    if (new_state.get("active_provider") != "external" or new_state.get("health") != "ready"
                            or new_state["external_installation"].get("state") != "loaded"):
                        raise RuntimeError("PIM handshake failed")
                    task_id = "bootstrap-" + uuid4().hex
                    self._completed.append({
                        "id": task_id, "plugin_id": PLUGIN_ID, "action": "update", "status": "completed",
                        "progress": 100, "message": "已更新外部 PIM", "start_time": started,
                        "end_time": time(),
                    })
                    final = self.status()
                    final["task_id"] = task_id
                    final["updated_from"] = preview["from_version"]
                    final["updated_to"] = preview["version"]
                    return final
            except Exception as exc:
                if stage in ("publish", "load", "verify", "handshake"):
                    try:
                        self._restore_external(loaded, target, old_bytes)
                    except Exception:
                        pass
                elif stage == "unload":
                    try:
                        self.server.load_plugin(loaded)
                    except Exception:
                        pass
                    try:
                        self.gateway.status()
                    except Exception:
                        pass
                if isinstance(exc, BusinessException):
                    raise
                raise BusinessException("外部 PIM 更新失败，已尽量恢复原副本", 500,
                                        code="pim_update_failed", data={"stage": stage}) from exc
        finally:
            self._lock.release()

    def _publish(self, target, payload, version):
        stage = "stage"
        try:
            # .tmp 不属于 MCDR 扫描类型。原子创建硬链接，任何平台都不覆盖同名文件。
            with tempfile.TemporaryDirectory(prefix=".pim-", dir=target.parent) as tmp:
                staged = Path(tmp) / "plugin.tmp"
                staged.write_bytes(payload)
                with zipfile.ZipFile(staged) as archive:
                    if archive.namelist() != list(_FILES) or archive.testzip() is not None:
                        raise ValueError("Invalid PIM bundle")
                stage = "publish"
                if _target(self.server) != target or self.gateway.status()["external_installation"]["installed"] is not False:
                    raise BusinessException("插件目录已变化，请重新确认", 409, code="pim_conflict")
                os.link(staged, target)
                try:
                    stage = "load"
                    if self.server.load_plugin(str(target)) is not True:
                        raise RuntimeError("Load failed")
                    stage = "verify"
                    meta = self.server.get_plugin_metadata(PLUGIN_ID)
                    path = self.server.get_plugin_file_path(PLUGIN_ID)
                    if (not path or Path(path).resolve() != target.resolve() or not target.samefile(staged)
                            or meta.id != PLUGIN_ID or str(meta.version) != version or target.read_bytes() != payload):
                        raise RuntimeError("Loaded plugin mismatch")
                    stage = "handshake"
                    state = self.gateway.status()
                    if (state["active_provider"] != "external" or state["health"] != "ready"
                            or state["external_installation"]["state"] != "loaded"):
                        raise RuntimeError("PIM handshake failed")
                    return state
                except Exception:
                    # 不停止身份不确定的服务；只清理本次创建且确认未加载、未更改的文件。
                    if (self.server.get_plugin_instance(PLUGIN_ID) is None
                            and self.server.get_plugin_metadata(PLUGIN_ID) is None
                            and self.server.get_plugin_file_path(PLUGIN_ID) is None
                            and target.exists() and not is_link(target) and target.samefile(staged)
                            and target.read_bytes() == payload):
                        target.unlink()
                    self.gateway.status()
                    raise
        except BusinessException:
            raise
        except Exception as exc:
            raise BusinessException("未能确认外部 PIM 接管，请检查插件状态", 500,
                                    data={"stage": stage}, code="pim_bootstrap_failed") from exc
