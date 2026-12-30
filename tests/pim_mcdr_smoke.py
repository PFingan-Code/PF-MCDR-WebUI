"""在临时工作目录的独立进程中运行真实 MCDR 插件管理器，不启动游戏、联网或监听端口。"""

import hashlib
import io
import json
import logging
import os
from pathlib import Path
import sys
import time
import zipfile
from zipfile import ZipFile

from fastapi.testclient import TestClient
from mcdreforged.mcdr_server import MCDReforgedServer
from mcdreforged.mcdr_server_args import MCDReforgedServerArgs


# 只替换 WebUI 启动入口，跳过依赖安装、联网检查、监控和端口绑定。
WEB_ENTRY = '''
import json
from pathlib import Path

from .web_server import app, init_pim
from .dependencies.auth import get_current_admin, get_current_user
from .services.plugin_service import PluginService

class Config:
    def get_config(self):
        return {
            "super_admin_account": "tester",
            "disable_other_admin": True,
            "mcdr_plugins_url": "https://api.mcdreforged.com/catalogue/everything_slim.json.xz",
            "repositories": [{"name": "Sample", "url": "https://catalogue.example/index"}],
        }

def on_load(server, old):
    app.state.config_service = Config()
    app.state.server_interface = server
    app.dependency_overrides[get_current_user] = lambda: {"username": "tester"}
    app.dependency_overrides[get_current_admin] = lambda: {"username": "tester"}
    init_pim(app, server)
    app.state.plugin_service = PluginService(
        server, config_service=app.state.config_service,
        gateway=app.state.pim_gateway, pim_bootstrap=app.state.pim_bootstrap,
    )

def on_unload(server):
    app.state.pim_gateway.close()
'''

PROBE = '''
PLUGIN_METADATA = {"id": "pim_probe", "version": "1.0.0"}

def on_load(server, old):
    global host
    host = server

def api():
    return host.get_plugin_instance("pim_helper").get_api(major=2)
'''

OFFICIAL_URL = "https://api.mcdreforged.com/catalogue/everything_slim.json.xz"
PF_URL = "https://pfingan-code.github.io/PluginCatalogue/plugins.json"
SAMPLE_URL = "https://catalogue.example/index"
CONFIG = {
    "mcdr_plugins_url": OFFICIAL_URL,
    "repositories": [{"name": "Sample", "url": SAMPLE_URL}],
}


def make_webui(packed):
    src = Path(__file__).resolve().parents[1] / "src"
    meta = json.loads((src / "mcdreforged.plugin.json").read_bytes())
    meta["entrypoint"] = "guguwebui.smoke_entry"
    package = src / "guguwebui"
    files = {p.relative_to(src).as_posix(): p.read_bytes() for p in package.rglob("*.py")
             if "frontend" not in p.parts and "PIM_legacy" not in p.parts}
    for name in ("guguwebui/PIM/mcdreforged.plugin.json", "guguwebui/services/pim_bundle.json"):
        files[name] = (src / name).read_bytes()
    files["mcdreforged.plugin.json"] = json.dumps(meta).encode()
    files["guguwebui/smoke_entry.py"] = WEB_ENTRY.encode()
    if packed:
        with ZipFile("plugins/webui.mcdr", "w") as archive:
            # 显式写入包目录，匹配 CI 的 zip -r。
            for directory in sorted({str(Path(f).parent.as_posix()) for f in files} - {"."}):
                archive.writestr(directory + "/", b"")
            for name, content in files.items():
                archive.writestr(name, content)
    else:
        for name, content in files.items():
            path = Path("plugins/webui") / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
    Path("plugins/pim_probe.py").write_text(PROBE, encoding="utf-8")
    Path("plugins/smoke_target.py").write_text(
        "PLUGIN_METADATA = {'id': 'smoke_target', 'version': '1.0.0'}\n", encoding="utf-8")
    Path("plugins/other.py.disabled").write_text(
        "PLUGIN_METADATA = {'id': 'pim_probe', 'version': '0.1.0'}\nraise AssertionError()", encoding="utf-8")


def make_package(plugin_id, version, marker):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("mcdreforged.plugin.json", json.dumps({
            "id": plugin_id, "version": version,
            "dependencies": {"mcdreforged": ">=2.3"},
        }))
        archive.writestr(f"{plugin_id}/", b"")
        archive.writestr(f"{plugin_id}/__init__.py", f"# {marker}\n")
    return buffer.getvalue()


def tamper_external(path, version):
    with ZipFile(path) as archive:
        entries = {name: archive.read(name) for name in archive.namelist()
                   if not name.endswith("/")}
    metadata = json.loads(entries["mcdreforged.plugin.json"])
    metadata["version"] = version
    entries["mcdreforged.plugin.json"] = json.dumps(metadata).encode()
    entries["old_marker.txt"] = b"old-copy"
    with ZipFile(path, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return path.read_bytes()


def wait_http_task(client, task_id, *, timeout=20.0):
    deadline = time.monotonic() + timeout
    info = None
    while time.monotonic() < deadline:
        response = client.get(f"/api/pim/tasks/{task_id}")
        assert response.status_code == 200, response.text
        info = response.json()["data"]["task_info"]
        if info["status"] in ("completed", "failed"):
            return info
        time.sleep(0.02)
    raise AssertionError(f"task did not finish: {task_id} {info}")


def run(packed):
    assert not os.listdir(), "Smoke test requires a new empty directory"
    host = MCDReforgedServer(MCDReforgedServerArgs(initialize_environment=True, no_server_start=True))
    host.task_executor.start()
    host.async_task_executor.start()
    try:
        host.plugin_manager.register_builtin_plugins()
        make_webui(packed)
        host.task_executor.submit(host.load_plugins).result(timeout=15)
        server = host.basic_server_interface
        web = server.get_plugin_instance("guguwebui")
        probe = server.get_plugin_instance("pim_probe")
        assert web and probe

        import socket
        from unittest.mock import patch
        from guguwebui.PIM.pim_helper.repositories import (
            RepositoryStore,
            read_webui_config,
            repository_entries,
        )
        config_path = Path('config/guguwebui/config.json')
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps(CONFIG), encoding='utf-8')
        root = Path('config/pim_helper/v2').absolute()
        root.mkdir(parents=True, exist_ok=True)

        smoke1 = make_package("smoke_pkg", "1.0.0", "v1")
        smoke2 = make_package("smoke_pkg", "2.0.0", "v2")
        rows = [
            {"id": "demo", "version": "1", "dependencies": {"mcdreforged": ">=2.3"}},
            {"id": "demo", "version": "2", "dependencies": {"mcdreforged": ">=99"}},
            {"id": "smoke_pkg", "version": "1.0.0", "dependencies": {"mcdreforged": ">=2.3"},
             "asset": {"name": "smoke_pkg.mcdr", "size": len(smoke1),
                       "hash_sha256": hashlib.sha256(smoke1).hexdigest(),
                       "browser_download_url": "https://example.invalid/smoke_pkg-1.0.0.mcdr"}},
            {"id": "smoke_pkg", "version": "2.0.0", "dependencies": {"mcdreforged": ">=2.3"},
             "asset": {"name": "smoke_pkg.mcdr", "size": len(smoke2),
                       "hash_sha256": hashlib.sha256(smoke2).hexdigest(),
                       "browser_download_url": "https://example.invalid/smoke_pkg-2.0.0.mcdr"}},
        ]
        fixture = json.dumps(rows).encode()
        artifacts = {
            "https://example.invalid/smoke_pkg-1.0.0.mcdr": smoke1,
            "https://example.invalid/smoke_pkg-2.0.0.mcdr": smoke2,
        }

        def fetch(url, limit):
            if url == PF_URL:
                return b'[]'
            return fixture

        def loader():
            return read_webui_config(config_path)

        source = RepositoryStore(root, {}, fetch=fetch, config_loader=loader)
        entries = repository_entries(read_webui_config(config_path))
        assert [e['repo_id'] for e in entries][:2] == ['official', 'pf']
        custom_id = entries[-1]['repo_id']
        assert source.search('official')['total'] == 2
        assert source.search('pf')['total'] == 0
        assert source.search(custom_id)['total'] == 2

        def patch_transport():
            patched = 0
            for name, module in list(sys.modules.items()):
                if (name == 'pim_helper.transport' or name.endswith('.pim_helper.transport')) \
                        and hasattr(module, '_download'):
                    module._download = lambda url, limit, deadline: artifacts[url]
                    patched += 1
            return patched

        assert patch_transport() >= 1
        with patch.object(socket, 'getaddrinfo', side_effect=AssertionError('unexpected network')), TestClient(web.app) as client:
            gateway = client.app.state.pim_gateway
            status_data = client.get('/api/pim/status').json()['data']
            assert status_data['pim_status'] == 'not_installed'
            assert status_data['message'] == 'PIM插件未安装'
            assert status_data['provider'] == 'embedded'
            assert status_data['recovery_required'] is False

            online = client.get('/api/plugins/online', params={'repo_url': OFFICIAL_URL})
            assert online.status_code == 200, online.text
            online_items = online.json()['data']['items']
            assert {row['id'] for row in online_items} >= {'demo', 'smoke_pkg'}
            repository = client.get('/api/plugins/smoke_pkg/repository')
            assert repository.status_code == 200, repository.text
            assert repository.json()['data']['repository']['name_key'] == 'official'
            versions = client.get('/api/plugins/smoke_pkg/versions',
                                  params={'repo_url': OFFICIAL_URL})
            assert versions.status_code == 200, versions.text
            assert [row['version'] for row in versions.json()['data']['versions']] == [
                '2.0.0', '1.0.0']
            assert client.get('/api/plugins/online', params={
                'repo_url': 'https://evil.example/index'}).status_code == 404

            before = gateway.list_installed()
            assert before["provider"] == "embedded"
            copies = [row for row in before["items"] if row["plugin_id"] == "pim_probe"]
            assert [(r['enabled'], r['duplicate'], r['directory_index']) for r in copies] == [
                (True, True, 0), (False, True, 0)]
            status = client.app.state.pim_bootstrap.status()
            assert status["bootstrap"], status
            assert status["bundle_version"] and status["external_version"] is None
            assert status["maintenance"]["can_install"] is True

            assert client.post('/api/plugins/pim_helper/update', json={}).status_code == 409
            assert client.post('/api/plugins/guguwebui/install', json={}).status_code == 400
            legacy_task = client.get('/api/pim/tasks/legacy-task-id')
            assert legacy_task.status_code == 404 and legacy_task.json()['code'] == 'task_not_found'

            response = client.post('/api/pim/bootstrap')
            assert response.status_code == 200, response.text
            installed_task = response.json()['data']['task_id']
            assert installed_task.startswith('bootstrap-')
            installed_info = wait_http_task(client, installed_task)
            assert installed_info['status'] == 'completed'
            status_data = client.get('/api/pim/status').json()['data']
            assert status_data['pim_status'] == 'installed'
            assert status_data['message'] == 'PIM插件已安装'
            assert status_data['provider'] == 'external'
            assert status_data['external_version'] == status_data['bundle_version']
            assert status_data['recovery_required'] is False
            assert gateway.list_installed()['provider'] == 'external'
            installed = client.app.state.pim_bootstrap.status()
            assert installed["active_provider"] == "external" and installed["health"] == "ready"
            assert installed["external_version"] == installed["bundle_version"]
            assert probe.api().search('official')['items']
            assert [row['compatible'] for row in probe.api().versions('official', 'demo')['items']] == [False, True]
            assert patch_transport() >= 2

            target_file = Path('plugins/smoke_target.py')
            target_bytes = target_file.read_bytes()
            disabled = client.put('/api/plugins/smoke_target/enabled', json={'enabled': False})
            assert disabled.status_code == 200, disabled.text
            assert disabled.json()['message'] == '插件 smoke_target 已禁用'
            assert Path('plugins/smoke_target.py.disabled').read_bytes() == target_bytes
            assert not target_file.exists()
            row = next(r for r in gateway.list_installed()['items']
                       if r['plugin_id'] == 'smoke_target')
            assert row['enabled'] is False and row['loaded'] is False

            enabled = client.put('/api/plugins/smoke_target/enabled', json={'enabled': True})
            assert enabled.status_code == 200, enabled.text
            assert target_file.read_bytes() == target_bytes
            row = next(r for r in gateway.list_installed()['items']
                       if r['plugin_id'] == 'smoke_target')
            assert row['enabled'] is True and row['loaded'] is True

            reloaded = client.post('/api/plugins/smoke_target/reload')
            assert reloaded.status_code == 200, reloaded.text
            assert reloaded.json()['message'] == '插件 smoke_target 已重载'

            installed_pkg = client.post('/api/plugins/smoke_pkg/install', json={
                'version': '1.0.0', 'repo_url': OFFICIAL_URL})
            assert installed_pkg.status_code == 200, installed_pkg.text
            task_info = wait_http_task(client, installed_pkg.json()['data']['task_id'])
            assert task_info['status'] == 'completed', task_info
            assert task_info['plugin_id'] == 'smoke_pkg' and task_info['all_messages']
            pkg_file = Path('plugins/smoke_pkg.mcdr')
            assert pkg_file.read_bytes() == smoke1
            row = next(r for r in gateway.list_installed()['items']
                       if r['plugin_id'] == 'smoke_pkg')
            assert row['version'] == '1.0.0' and row['loaded'] is True and row['repo_id'] == 'official'

            same = client.post('/api/plugins/smoke_pkg/update', json={
                'version': '1.0.0', 'repo_url': OFFICIAL_URL})
            assert same.status_code == 200, same.text
            same_info = wait_http_task(client, same.json()['data']['task_id'])
            assert same_info['status'] == 'completed', same_info
            assert same_info['message'] == '插件 smoke_pkg 已是版本 1.0.0'
            assert pkg_file.read_bytes() == smoke1

            updated = client.post('/api/plugins/smoke_pkg/update', json={
                'version': '2.0.0', 'repo_url': OFFICIAL_URL})
            assert updated.status_code == 200, updated.text
            task_info = wait_http_task(client, updated.json()['data']['task_id'])
            assert task_info['status'] == 'completed', task_info
            assert pkg_file.read_bytes() == smoke2
            row = next(r for r in gateway.list_installed()['items']
                       if r['plugin_id'] == 'smoke_pkg')
            assert row['version'] == '2.0.0' and row['loaded'] is True

            downgraded = client.post('/api/plugins/smoke_pkg/update', json={
                'version': '1.0.0', 'repo_url': OFFICIAL_URL})
            assert downgraded.status_code == 200, downgraded.text
            task_info = wait_http_task(client, downgraded.json()['data']['task_id'])
            assert task_info['status'] == 'completed', task_info
            assert pkg_file.read_bytes() == smoke1

            uninstalled = client.post('/api/plugins/smoke_pkg/uninstall')
            assert uninstalled.status_code == 200, uninstalled.text
            task_info = wait_http_task(client, uninstalled.json()['data']['task_id'])
            assert task_info['status'] == 'completed', task_info
            assert not pkg_file.exists()
            assert all(r['plugin_id'] != 'smoke_pkg'
                       for r in gateway.list_installed()['items'])

            assert probe.api().create_plan({'action': 'disable', 'plugin_id': 'smoke_target'}) == {
                'error': 'permission_denied'}
            assert probe.api().apply_plan('plan-' + '0' * 32)['error'] == 'permission_denied'
            assert probe.api().get_task('task-' + '0' * 32)['error'] == 'permission_denied'
            assert probe.api().list_history()['error'] == 'permission_denied'

        handle = probe.api()
        assert not hasattr(handle, "apply")
        assert [r for r in handle.list_installed()["items"] if r["plugin_id"] == "pim_probe"] == copies
        assert server.reload_plugin("guguwebui")
        assert probe.api() is handle
        assert handle.describe()["status"] == "ready"
        web = server.get_plugin_instance("guguwebui")
        with TestClient(web.app) as client:
            assert client.get('/api/pim/status').status_code == 200
            assert server.reload_plugin("pim_helper")
            assert probe.api() is not handle
            try:
                handle.list_installed()
            except RuntimeError:
                pass
            else:
                raise AssertionError("Stale external API still usable")
            assert server.unload_plugin("pim_helper")
            assert client.app.state.pim_gateway.list_installed()['provider'] == 'embedded'

            target = Path('plugins/pim_helper.mcdr')
            assert server.load_plugin('plugins/pim_helper.mcdr') is True
            bootstrap = web.app.state.pim_bootstrap
            state = bootstrap.status()
            assert state['active_provider'] == 'external' and state['external_version'] == '2.0.0', state
            assert server.unload_plugin('pim_helper') is True
            old_bytes = tamper_external(target, '1.9.0')
            assert server.load_plugin('plugins/pim_helper.mcdr') is True
            state = bootstrap.status()
            assert state['active_provider'] == 'external' and state['external_version'] == '1.9.0', state
            assert state['maintenance']['can_update'] is True, state
            update = state['maintenance']['update']
            assert update['from_version'] == '1.9.0' and update['version'] == '2.0.0', update
            assert update['filename'] == 'pim_helper.mcdr'

            bootstrap_server = bootstrap.server
            real_load = bootstrap_server.load_plugin
            fail_once = {'armed': True}

            def flaky_load(path):
                if fail_once['armed'] and str(path).replace('\\', '/').endswith('pim_helper.mcdr'):
                    fail_once['armed'] = False
                    return False
                return real_load(path)

            bootstrap_server.load_plugin = flaky_load
            try:
                try:
                    bootstrap.update(update['confirmation_id'])
                except Exception as exc:
                    failure = exc
                else:
                    raise AssertionError('expected update failure')
            finally:
                bootstrap_server.load_plugin = real_load
            assert getattr(failure, 'code', None) == 'pim_update_failed', failure
            assert failure.data.get('stage') == 'load', failure.data
            assert target.read_bytes() == old_bytes
            restored = bootstrap.status()
            assert restored['active_provider'] == 'external' and restored['external_version'] == '1.9.0', restored
            old_handle = probe.api()
            assert old_handle.describe()['status'] == 'ready'

            update = restored['maintenance']['update']
            updated = bootstrap.update(update['confirmation_id'])
            assert updated['active_provider'] == 'external', updated
            assert updated['external_version'] == '2.0.0', updated
            assert updated['updated_from'] == '1.9.0' and updated['updated_to'] == '2.0.0'
            with ZipFile(target) as archive:
                assert 'old_marker.txt' not in archive.namelist()
            try:
                old_handle.list_installed()
            except RuntimeError:
                pass
            else:
                raise AssertionError('Stale external API still usable after update')
            updated_api = probe.api()
            assert updated_api.describe()['status'] == 'ready'

            disabled_state = bootstrap.disable()
            assert disabled_state['active_provider'] == 'embedded', disabled_state
            assert disabled_state['health'] == 'ready', disabled_state
            assert disabled_state['external_installation']['state'] == 'disabled', disabled_state
            assert Path('plugins/pim_helper.mcdr.disabled').is_file()
            assert not target.exists()
            assert server.get_plugin_instance('pim_helper') is None
            assert client.app.state.pim_gateway.list_installed()['provider'] == 'embedded'

            Path('plugins/pim_helper.mcdr.disabled').rename(target)
            assert server.load_plugin('plugins/pim_helper.mcdr') is True
            state = bootstrap.status()
            assert state['active_provider'] == 'external' and state['external_version'] == '2.0.0', state
            reenabled_api = probe.api()
            assert reenabled_api.describe()['status'] == 'ready'

            assert server.unload_plugin('pim_helper') is True
            target.unlink()
            state = bootstrap.status()
            assert state['active_provider'] == 'embedded' and state['health'] == 'ready', state
            assert state['external_installation']['state'] == 'not_installed', state
            assert state['external_installation']['installed'] is False, state
            assert state['maintenance']['can_install'] is True, state
            assert server.get_plugin_instance('pim_helper') is None
            assert client.app.state.pim_gateway.list_installed()['provider'] == 'embedded'
        print("MCDR smoke passed:", "archive" if packed else "directory")
    finally:
        host.task_executor.soft_stop()
        host.task_executor.join(timeout=5)
        host.async_task_executor.stop()
        host.async_task_executor.join(timeout=5)
        logging.shutdown()


if __name__ == "__main__":
    run(sys.argv[1] == "archive")
