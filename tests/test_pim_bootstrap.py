"""本机外部安装：旧 /pim/bootstrap 接口、资源隔离、冲突与真实 MCDR 生命周期。"""

import io
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from zipfile import ZipFile

from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
import pytest

from guguwebui.dependencies.auth import get_current_admin, get_current_user
from guguwebui.PIM import PimService, PimUnavailableError, create_gateway, StaleConnectionError
from guguwebui.routers import pim_router
from guguwebui.routers.plugin_management_router import router as plugin_management_router
from guguwebui.services.pim_bootstrap import PimBootstrap
from guguwebui.services.plugin_service import PluginService
from guguwebui.structures import BusinessException
from guguwebui.web_server import business_exception_handler, request_validation_handler

SRC = Path(__file__).resolve().parents[1] / "src"


class Host:
    def __init__(self, tmp_path, relative=False):
        self.tmp_path = tmp_path
        if relative:
            self.dirs = [Path("custom"), Path("other")]
            for directory in self.dirs:
                directory.mkdir(exist_ok=True)
        else:
            self.dirs = [tmp_path / "custom", tmp_path / "other"]
            for directory in self.dirs:
                directory.mkdir()
        self.data_folder = tmp_path / "guguwebui"
        self.data_folder.mkdir(exist_ok=True)
        self.target = self.dirs[0] / "pim_helper.mcdr"
        self.entry = self.meta = self.loaded_path = None
        self.mode = "ok"
        self.loads = 0
        self.unloads = 0
        self.disables = 0

    def get_data_folder(self):
        return str(self.data_folder)

    def get_mcdr_config(self):
        return {"plugin_directories": list(map(str, self.dirs))}

    def open_bundled_file(self, name):
        if self.mode == "corrupt" and name.endswith("/service.py"):
            return io.BytesIO(b"# incomplete")
        return (SRC / name).open("rb")

    def get_plugin_instance(self, plugin_id):
        assert plugin_id == "pim_helper"
        return self.entry

    def get_plugin_metadata(self, plugin_id):
        return self.meta

    def get_plugin_file_path(self, plugin_id):
        return self.loaded_path if plugin_id == 'pim_helper' else self.dirs[0] / 'demo.mcdr'

    def get_disabled_plugin_list(self):
        return [p for directory in self.dirs for p in directory.glob("*.disabled")]

    def get_unloaded_plugin_list(self):
        return [p for directory in self.dirs for p in directory.iterdir()
                if p != self.loaded_path and p.suffix in {".mcdr", ".py", ".pyz"}]

    def get_all_metadata(self):
        loaded = {"demo": SimpleNamespace(version="1.4.1")}
        if self.entry is not None:
            loaded['pim_helper'] = self.meta
        return loaded

    def load_plugin(self, path):
        self.loads += 1
        assert Path(path) == self.target
        if self.mode == "false":
            return False
        if self.mode == "missing":
            return True
        with ZipFile(path) as archive:
            self.meta = SimpleNamespace(**json.loads(archive.read("mcdreforged.plugin.json")))
        self.loaded_path = self.target if self.mode != "wrong_path" else self.dirs[1] / "bad.mcdr"
        api = PimService(self)
        self.entry = object() if self.mode == "old" else SimpleNamespace(get_api=lambda major: api)
        return True

    def unload_plugin(self, plugin_id):
        assert plugin_id == "pim_helper"
        self.unloads += 1
        self.entry = self.meta = self.loaded_path = None
        return True

    def disable_plugin(self, plugin_id):
        assert plugin_id == "pim_helper"
        self.disables += 1
        if self.loaded_path is None:
            return False
        path = Path(self.loaded_path)
        if not path.exists():
            return False
        path.rename(path.with_name(path.name + ".disabled"))
        self.entry = self.meta = self.loaded_path = None
        return True


def make_app(host):
    app = FastAPI()
    app.add_exception_handler(BusinessException, business_exception_handler)
    app.add_exception_handler(RequestValidationError, request_validation_handler)
    app.state.config_service = SimpleNamespace(get_config=lambda: {
        "super_admin_account": "admin", "disable_other_admin": True,
        "mcdr_plugins_url": "https://api.mcdreforged.com/catalogue/everything_slim.json.xz",
        "repositories": [],
    })
    app.state.pim_gateway = create_gateway(host)
    app.state.pim_bootstrap = PimBootstrap(host, app.state.pim_gateway)
    app.state.plugin_service = PluginService(
        host,
        config_service=app.state.config_service,
        gateway=app.state.pim_gateway,
        pim_bootstrap=app.state.pim_bootstrap,
    )
    app.include_router(pim_router.router, prefix="/api")
    app.include_router(plugin_management_router, prefix="/api")
    app.dependency_overrides[get_current_user] = lambda: {"username": "admin"}
    app.dependency_overrides[get_current_admin] = lambda: {"username": "admin"}
    return app


@pytest.fixture
def local(tmp_path, monkeypatch):
    host = Host(tmp_path)
    app = make_app(host)
    monkeypatch.setattr(pim_router, "record_operation", lambda *a, **kw: None)
    with TestClient(app) as client:
        yield host, client


def test_layout_and_http_install(local):
    host, client = local
    root = SRC / "guguwebui/PIM"
    assert {f.name for f in root.iterdir() if f.name != "__pycache__"} == {
        "mcdreforged.plugin.json", "__init__.py", "pim_helper",
    }
    status = client.get('/api/pim/status')
    assert status.status_code == 200
    status_data = status.json()['data']
    assert status_data['pim_status'] == 'not_installed'
    assert status_data['message'] == 'PIM插件未安装'
    assert status_data['provider'] == 'embedded' and status_data['health'] == 'ready'
    assert status_data['reason_code'] is None
    assert status_data['external_version'] is None and status_data['bundle_version']
    assert status_data['recovery_required'] is False
    gateway = client.app.state.pim_gateway
    old = gateway.manager.acquire()
    before = gateway.list_installed()
    assert not host.target.exists()
    result = client.post('/api/pim/bootstrap')
    assert result.status_code == 200, result.text
    payload = result.json()
    assert payload['message'] == 'PIM插件已成功安装并加载'
    task_id = payload['data']['task_id']
    assert task_id.startswith('bootstrap-')
    task = client.get(f'/api/pim/tasks/{task_id}').json()['data']['task_info']
    assert task['id'] == task_id and task['status'] == 'completed'
    with ZipFile(host.target) as archive:
        assert set(archive.namelist()) == {"mcdreforged.plugin.json", "pim_helper/__init__.py",
                                           "pim_helper/contract.py", "pim_helper/inventory.py",
                                           "pim_helper/solver.py", "pim_helper/plans.py",
                                           "pim_helper/tasks.py", "pim_helper/executor.py",
                                           "pim_helper/provenance.py", "pim_helper/bindings.py",
                                           "pim_helper/service.py",
                                           "pim_helper/catalogue.py", "pim_helper/repositories.py",
                                           "pim_helper/transport.py", "pim_helper/github_releases.py",
                                           "pim_helper/commands.py", "pim_helper/locales.py",
                                           "pim_helper/state_db.py"}
        assert json.loads(archive.read("mcdreforged.plugin.json")) == json.loads(
            (root / "mcdreforged.plugin.json").read_bytes())
    after = gateway.list_installed()
    assert before["provider"] == "embedded" and after["provider"] == "external"
    demo, installed = after['items']
    assert before['items'] == [demo] and demo['version'] == '1.4.1'
    assert installed['plugin_id'] == 'pim_helper' and installed['loaded'] and not installed['duplicate']
    assert "path" not in after["items"][0]
    with pytest.raises(StaleConnectionError):
        old.list_installed()
    external = gateway.manager.acquire()
    generation = external.generation
    gateway.notify_plugin_event("pim_helper", "loaded")
    assert external.describe()["status"] == "ready" and gateway.state.generation == generation
    again = client.post('/api/pim/bootstrap')
    assert again.status_code == 200 and again.json()['message'] == 'PIM插件已安装'
    assert host.loads == 1
    status = client.get('/api/pim/status')
    status_data = status.json()['data']
    assert status_data['pim_status'] == 'installed'
    assert status_data['message'] == 'PIM插件已安装'
    assert status_data['provider'] == 'external' and status_data['health'] == 'ready'
    assert status_data['external_version'] == status_data['bundle_version']
    assert status_data['recovery_required'] is False


def test_task_permissions_and_legacy_lookup(local):
    _, client = local
    task_id = client.post('/api/pim/bootstrap').json()['data']['task_id']
    assert client.get('/api/pim/tasks/bootstrap-unknown').status_code == 404
    legacy = client.get('/api/pim/tasks/install_1')
    assert legacy.status_code == 404 and legacy.json()['code'] == 'task_not_found'

    client.app.dependency_overrides.clear()
    client.app.dependency_overrides[get_current_user] = lambda: {'username': 'reader'}
    assert client.get('/api/pim/tasks/bootstrap-unknown').status_code == 403
    assert client.get(f'/api/pim/tasks/{task_id}').status_code == 403


def test_closed_gateway_returns_unavailable(local):
    host, client = local
    client.app.state.pim_gateway.close()
    assert client.get('/api/pim/status').status_code == 200
    response = client.post('/api/pim/bootstrap')
    assert response.status_code == 503 and response.json()['code'] == 'pim_unavailable'
    assert host.loads == 0 and not host.target.exists()


def test_permissions_and_body_validation(local):
    host, client = local
    for change in ({'confirmed': True}, {'confirmation_id': 'x'}, {'path': 'elsewhere'}):
        assert client.post('/api/pim/bootstrap', json=change).status_code == 422
    assert client.post('/api/pim/bootstrap?foo=1').status_code == 422
    assert client.post('/api/pim/bootstrap?serverId=a&serverId=b').status_code == 422
    assert client.post('/api/pim/bootstrap?serverId=bad/value').status_code == 422
    client.app.dependency_overrides.clear()
    client.app.dependency_overrides[get_current_user] = lambda: {"username": "reader"}
    for path in ("/api/pim/bootstrap",):
        assert client.post(path).status_code == 403
    for path in ("/api/pim/status",):
        assert client.get(path).status_code == 403
    client.app.dependency_overrides.clear()
    assert client.post('/api/pim/bootstrap').status_code == 401
    assert client.get('/api/pim/status').status_code == 401
    assert not host.target.exists() and host.loads == 0


def test_status_query_param_validation(local):
    _, client = local
    assert client.get('/api/pim/status').status_code == 200
    assert client.get('/api/pim/status?foo=1').status_code == 422
    assert client.get('/api/pim/status?serverId=a&serverId=b').status_code == 422
    assert client.get('/api/pim/status?serverId=bad/value').status_code == 422


@pytest.mark.parametrize("mode,stage", [("false", "load"), ("missing", "verify"),
                                        ("wrong_path", "verify"), ("old", "handshake")])
def test_no_false_success(local, mode, stage):
    host, client = local
    host.mode = mode
    result = client.post("/api/pim/bootstrap")
    assert result.status_code == 500 and result.json()["code"] == "pim_bootstrap_failed"
    assert result.json()["data"]["stage"] == stage
    assert host.target.exists() == (mode in {"old", "wrong_path"})
    for directory in host.dirs:
        assert not [p for p in directory.iterdir() if p.name.startswith(".pim-")]
    if mode == "old":
        response = client.get('/api/plugins/demo/repository')
        assert response.status_code == 503 and response.json()['code'] == 'pim_unavailable'


@pytest.mark.parametrize("name", ["renamed.py.disabled", "other.mcdr", "pim_helper.mcdr.disabled", "pim_helper.mcdr"])
def test_conflicting_copies_are_untouched(local, name):
    host, client = local
    path = host.dirs[1] / name
    if name.endswith(".py.disabled"):
        path.write_text("PLUGIN_METADATA = {'id': 'pim_helper'}\nraise AssertionError()", encoding="utf-8")
    else:
        with ZipFile(path, "w") as archive:
            archive.writestr("mcdreforged.plugin.json", '{"id":"pim_helper"}')
    original = path.read_bytes()
    with pytest.raises(BusinessException) as error:
        client.app.state.pim_bootstrap.install()
    assert error.value.code == 'pim_conflict' and error.value.status_code == 409
    status = client.get("/api/pim/status").json()["data"]
    assert status['pim_status'] in ('installed', 'not_installed')
    assert path.read_bytes() == original and host.loads == 0 and not host.target.exists()


@pytest.mark.parametrize("action", ["install", "update", "uninstall"])
def test_old_routes_cannot_replace_external_plugin(action):
    from guguwebui.routers.plugin_management_router import router

    app = FastAPI()
    app.add_exception_handler(BusinessException, business_exception_handler)
    app.include_router(router, prefix="/api")
    app.dependency_overrides[get_current_admin] = lambda: {"username": "admin"}
    with TestClient(app) as client:
        response = client.post(f"/api/plugins/pim_helper/{action}", json={})
        assert response.status_code == 409 and response.json()["code"] == "pim_host_managed"
        assert client.put('/api/plugins/pim_helper/enabled', json={'enabled': False}).status_code == 409
        assert client.post('/api/plugins/pim_helper/reload').status_code == 409


def test_invalid_bundle_and_changed_directory(local):
    host, client = local
    host.mode = "corrupt"
    response = client.post("/api/pim/bootstrap")
    assert response.status_code == 409 and response.json()['code'] == 'pim_prepare_failed'
    assert host.loads == 0 and all(not list(d.iterdir()) for d in host.dirs)
    host.mode = "ok"
    host.dirs.reverse()
    host.target = host.dirs[0] / 'pim_helper.mcdr'
    response = client.post("/api/pim/bootstrap")
    assert response.status_code == 200, response.text
    assert host.target.exists() and host.loads == 1


@pytest.mark.parametrize("form", ["directory", "archive"])
def test_real_mcdr(tmp_path, form):
    runner = Path(__file__).with_name("pim_mcdr_smoke.py").resolve()
    result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(runner), form], cwd=tmp_path,
                            capture_output=True, encoding="utf-8", timeout=60)
    assert result.returncode == 0, (result.stdout + result.stderr)[-3000:]
    assert "MCDR smoke passed" in result.stdout


def _tamper_target(path):
    with ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()}
    entries['old_marker.txt'] = b'old-copy'
    with ZipFile(path, 'w') as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path.read_bytes()


def test_status_diagnostics_authorizations_and_update_disable(tmp_path):
    from guguwebui.services.pim_bootstrap import _bundle
    host = Host(tmp_path)
    gateway = create_gateway(host)
    bootstrap = PimBootstrap(host, gateway)
    from guguwebui.PIM.pim_helper.plans import issue_authorization
    from guguwebui.PIM.pim_helper.state_db import database_path
    import sqlite3
    auth_dir = host.tmp_path / 'pim_helper' / 'v2'
    auth_dir.mkdir(parents=True, exist_ok=True)
    issue_authorization(auth_dir, 'helper_x', ['propose'], token='a' * 32)
    status = bootstrap.status()
    assert status['bundle_version'] == '2.0.0'
    assert status['authorizations'] == [{'plugin_id': 'helper_x', 'permissions': ['propose']}]
    assert 'a' * 64 not in json.dumps(status)
    assert status['diagnostics']['provider'] == 'embedded'
    assert 'bundle_version' not in status['diagnostics']
    assert status['maintenance']['can_install'] is True and status['maintenance']['can_disable'] is False

    conn = sqlite3.connect(str(database_path(auth_dir)))
    try:
        conn.execute("UPDATE pim_authorizations SET permissions_json='{broken'")
        conn.commit()
    finally:
        conn.close()
    broken = bootstrap.status()
    assert broken['authorizations'] == [] and broken['authorizations_error'] == 'policy_invalid'

    installed = bootstrap.install()
    assert installed['active_provider'] == 'external'
    host.meta.version = '1.0.0'
    old_bytes = _tamper_target(host.target)
    state = bootstrap.status()
    assert state['active_provider'] == 'external'
    assert state['external_version'] == '1.0.0'
    assert state['maintenance']['can_disable'] is True
    update = state['maintenance']['update']
    assert state['maintenance']['can_update'] is True and update['from_version'] == '1.0.0'
    assert update['version'] == '2.0.0' and update['filename'] == 'pim_helper.mcdr'
    with pytest.raises(BusinessException) as error:
        bootstrap.update('stale')
    assert error.value.code == 'pim_confirmation_stale'
    assert host.unloads == 0 and host.target.read_bytes() == old_bytes

    updated = bootstrap.update(update['confirmation_id'])
    assert updated['active_provider'] == 'external' and updated['external_version'] == '2.0.0'
    assert updated['updated_from'] == '1.0.0' and updated['updated_to'] == '2.0.0'
    assert updated['task_id'].startswith('bootstrap-')
    payload, _ = _bundle(host)
    assert host.target.read_bytes() == payload and host.unloads == 1

    disabled = bootstrap.disable()
    assert disabled['active_provider'] == 'embedded' and disabled['health'] == 'ready'
    assert disabled['external_installation']['state'] == 'disabled'
    assert disabled['pim_status'] == 'installed' and disabled['bootstrap'] is None
    assert disabled['maintenance']['can_install'] is False
    assert host.disables == 1 and (host.dirs[0] / 'pim_helper.mcdr.disabled').is_file()
    with pytest.raises(BusinessException) as error:
        bootstrap.disable()
    assert error.value.code == 'pim_conflict'


def test_external_update_with_relative_plugin_directory(tmp_path, monkeypatch):
    from guguwebui.services.pim_bootstrap import _bundle
    monkeypatch.chdir(tmp_path)
    host = Host(tmp_path, relative=True)
    gateway = create_gateway(host)
    bootstrap = PimBootstrap(host, gateway)
    installed = bootstrap.install()
    assert installed['active_provider'] == 'external'
    host.meta.version = "1.0.0"
    old_bytes = _tamper_target(host.target)
    state = bootstrap.status()
    assert state["active_provider"] == "external"
    assert state["maintenance"]["can_update"] is True, state
    update = state["maintenance"]["update"]
    assert update["from_version"] == "1.0.0" and update["version"] == "2.0.0"
    updated = bootstrap.update(update["confirmation_id"])
    assert updated["external_version"] == "2.0.0"
    payload, _ = _bundle(host)
    assert host.target.read_bytes() == payload and host.target.read_bytes() != old_bytes


def test_external_update_failure_restores_old_copy(tmp_path):
    host = Host(tmp_path)
    gateway = create_gateway(host)
    bootstrap = PimBootstrap(host, gateway)
    bootstrap.install()
    host.meta.version = '1.0.0'
    old_bytes = _tamper_target(host.target)
    update = bootstrap.status()['maintenance']['update']
    host.mode = 'false'
    with pytest.raises(BusinessException) as error:
        bootstrap.update(update['confirmation_id'])
    assert error.value.code == 'pim_update_failed'
    assert error.value.data['stage'] == 'load'
    assert host.target.read_bytes() == old_bytes
    assert host.unloads == 1
    for directory in host.dirs:
        assert not [p for p in directory.iterdir() if p.name.startswith('.pim-')]
        assert not (directory / '.pim-restore.tmp').exists()


def test_bundle_manifest_matches_bootstrap_resources():
    from guguwebui.services import pim_bootstrap
    manifest = json.loads((SRC / "guguwebui/services/pim_bundle.json").read_text(encoding="utf8"))
    assert set(manifest) == set(pim_bootstrap._FILES)
    assert "pim_helper/legacy.py" not in pim_bootstrap._FILES
    assert "pim_helper/github_releases.py" in pim_bootstrap._FILES
    assert {"pim_helper/commands.py", "pim_helper/locales.py",
            "pim_helper/bindings.py", "pim_helper/state_db.py"} <= set(pim_bootstrap._FILES)


def test_bootstrap_permissions_and_audit(local, monkeypatch):
    host, client = local
    records = []
    monkeypatch.setattr(pim_router, 'record_operation',
                        lambda user, **kwargs: records.append((user, kwargs)))
    installed = client.post('/api/pim/bootstrap')
    assert installed.status_code == 200
    assert records and records[-1][1]['operation_type'] == 'pim.install_pim_bootstrap'
    detail = records[-1][1]['detail']
    assert detail['result'] == 'succeeded' and detail['task_id'].startswith('bootstrap-')
    assert 'path' not in json.dumps(detail) and 'url' not in json.dumps(detail)
    assert host.loads == 1

    assert client.post('/api/pim/bootstrap?foo=1').status_code == 422
    assert client.post('/api/pim/bootstrap', json={'path': 'x'}).status_code == 422
    client.app.dependency_overrides.clear()
    client.app.dependency_overrides[get_current_user] = lambda: {'username': 'reader'}
    assert client.post('/api/pim/bootstrap').status_code == 403
    assert client.get('/api/pim/status').status_code == 403
    assert host.loads == 1 and host.unloads == 0


def test_bootstrap_conflict_audit_failure(tmp_path, monkeypatch):
    host = Host(tmp_path)
    path = host.dirs[1] / 'pim_helper.py.disabled'
    path.write_text("raise AssertionError()", encoding="utf-8")
    app = make_app(host)
    records = []
    monkeypatch.setattr(pim_router, 'record_operation',
                        lambda user, **kwargs: records.append((user, kwargs)))
    with TestClient(app) as client:
        result = client.post('/api/pim/bootstrap')
        assert result.status_code == 409 and result.json()['code'] == 'pim_conflict'
    assert records[-1][1]['operation_type'] == 'pim.install_pim_bootstrap'
    assert records[-1][1]['detail']['result'] == 'failed'
    assert records[-1][1]['detail']['code'] == 'pim_conflict'


def test_writer_busy_during_bootstrap_returns_structured_error(local, monkeypatch):
    from guguwebui.PIM.pim_helper.tasks import TaskStoreError
    from guguwebui.services import pim_bootstrap
    host, client = local
    records = []
    monkeypatch.setattr(pim_router, 'record_operation',
                        lambda user, **kwargs: records.append((user, kwargs)))

    def busy(root, *, timeout=10.0):
        raise TaskStoreError('writer_busy')

    monkeypatch.setattr(pim_bootstrap, 'snapshot_lock', busy)
    result = client.post('/api/pim/bootstrap')
    assert result.status_code == 503 and result.json()['code'] == 'writer_busy'
    assert records[-1][1]['operation_type'] == 'pim.install_pim_bootstrap'
    assert records[-1][1]['detail']['result'] == 'failed'
    assert records[-1][1]['detail']['code'] == 'writer_busy'
    status = client.app.state.pim_bootstrap.status()
    assert status['reason_code'] == 'writer_busy'


def test_external_update_reports_failure_when_restore_also_fails(tmp_path, monkeypatch):
    from guguwebui.services import pim_bootstrap
    host = Host(tmp_path)
    gateway = create_gateway(host)
    bootstrap = PimBootstrap(host, gateway)
    bootstrap.install()
    host.meta.version = '1.0.0'
    old_bytes = _tamper_target(host.target)
    update = bootstrap.status()['maintenance']['update']
    host.mode = 'false'
    replace = pim_bootstrap.os.replace

    def fail_restore(src, dst, *args, **kwargs):
        if Path(src).name == '.pim-restore.tmp':
            raise OSError('disk full')
        return replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(pim_bootstrap.os, 'replace', fail_restore)
    with pytest.raises(BusinessException) as error:
        bootstrap.update(update['confirmation_id'])
    assert error.value.code == 'pim_update_failed'
    assert error.value.data['stage'] == 'load'
    restore_file = host.target.with_name('.pim-restore.tmp')
    assert restore_file.read_bytes() == old_bytes
