"""M5 可靠执行：任务、单写入者、备份/写前记录、补偿、恢复与 HTTP 任务路由。"""

import hashlib
import io
import json
import os
import sqlite3
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from guguwebui.PIM import PimService, PimUnavailableError, create_gateway
from guguwebui.PIM.pim_helper import connections as connections_module
from guguwebui.PIM.pim_helper import service as service_module
from guguwebui.PIM.pim_helper.contract import (
    normalize_plan_result,
    normalize_task_result,
)
from guguwebui.PIM.pim_helper import executor as executor_module
from guguwebui.PIM.pim_helper.executor import (
    ExecError,
    _validate_archive_entries,
    validate_artifact,
)
from guguwebui.PIM.pim_helper.inventory import inventory, read_metadata
from guguwebui.PIM.pim_helper.plans import (PlanError, PlanStore, issue_authorization,
                                            revoke_authorization)
from guguwebui.PIM.pim_helper.repositories import RepositoryStore
from guguwebui.PIM.pim_helper.state_db import PimStateError, database_path
from guguwebui.PIM.pim_helper.tasks import TaskStore, TaskStoreError, WriterState, snapshot_lock
from guguwebui.constant import MCDR_OFFICIAL_CATALOGUE_URL, PF_PLUGIN_CATALOGUE_URL
from guguwebui.dependencies.auth import get_current_user
from guguwebui.routers.pim_router import router as pim_router
from guguwebui.structures import BusinessException
from guguwebui.web_server import business_exception_handler

ADMIN = {'username': 'admin', 'admin': True}
ENV = {'python': '3.14.7', 'mcdreforged': '2.15.7'}
TERMINAL = ('succeeded', 'blocked', 'cancelled', 'failed', 'rolled_back', 'recovery_required')


class Clock:
    def __init__(self, value=1000):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def make_artifact(plugin_id, version, deps=None):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('mcdreforged.plugin.json', json.dumps({
            'id': plugin_id, 'version': version, 'dependencies': dict(deps or {})}))
        archive.writestr(plugin_id + '.py', f'# {plugin_id} {version}\n')
    return buffer.getvalue()


def sqlite_exec(root, statement, parameters=()):
    conn = sqlite3.connect(str(database_path(root)))
    try:
        conn.execute(statement, parameters)
        conn.commit()
    finally:
        conn.close()


def sqlite_value(root, statement, parameters=()):
    conn = sqlite3.connect(str(database_path(root)))
    try:
        row = conn.execute(statement, parameters).fetchone()
        return row[0] if row is not None else None
    finally:
        conn.close()


def sqlite_count(root, table):
    return sqlite_value(root, f'SELECT COUNT(*) FROM {table}')


def sqlite_rows(root, statement, parameters=()):
    conn = sqlite3.connect(str(database_path(root)))
    try:
        return [tuple(row) for row in conn.execute(statement, parameters).fetchall()]
    finally:
        conn.close()


class Host:
    def __init__(self, tmp_path):
        self.base = tmp_path
        self.plugins = tmp_path / 'plugins'
        self.plugins.mkdir(parents=True, exist_ok=True)
        self.state = tmp_path / 'pim_helper' / 'v2'
        self.loaded = {}
        self.load_result = True
        self.unload_result = True
        self.lifecycle = []
        self.mcdr_version = '2.15.7'
        self.external = None
        self.unload_entered = None
        self.unload_release = None

    def add_artifact(self, plugin_id, version, data, *, deps=None, loaded=False, disabled=False,
                     filename=None):
        name = filename or (plugin_id + '.mcdr' + ('.disabled' if disabled else ''))
        path = self.plugins / name
        path.write_bytes(data)
        if loaded:
            self.loaded[plugin_id] = {'version': version, 'dependencies': dict(deps or {}), 'path': path}
        return path

    def add_solo(self, plugin_id, version, deps=None, *, loaded=False, disabled=False):
        content = (f"PLUGIN_METADATA = {{'id': {plugin_id!r}, 'version': {version!r}, "
                   f"'dependencies': {dict(deps or {})!r}}}\n")
        name = plugin_id + '.py' + ('.disabled' if disabled else '')
        path = self.plugins / name
        path.write_text(content, encoding='utf8')
        if loaded:
            self.loaded[plugin_id] = {'version': version, 'dependencies': dict(deps or {}), 'path': path}
        return path

    def get_mcdr_config(self):
        return {'plugin_directories': [str(self.plugins)]}

    def get_all_metadata(self):
        return {pid: SimpleNamespace(version=info['version'], dependencies=info.get('dependencies', {}))
                for pid, info in self.loaded.items()}

    def get_plugin_file_path(self, plugin_id):
        info = self.loaded.get(plugin_id)
        return str(info['path']) if info else None

    def get_plugin_metadata(self, plugin_id):
        if plugin_id == 'mcdreforged':
            return SimpleNamespace(version=self.mcdr_version)
        info = self.loaded.get(plugin_id)
        if info is None:
            return None
        return SimpleNamespace(version=info['version'], dependencies=info.get('dependencies', {}))

    def get_disabled_plugin_list(self):
        return []

    def get_unloaded_plugin_list(self):
        return []

    def get_plugin_instance(self, plugin_id):
        return self.external if plugin_id == 'pim_helper' else None

    def get_data_folder(self):
        return str(self.base / 'guguwebui')

    def load_plugin(self, path):
        target = Path(os.path.abspath(path))
        self.lifecycle.append(('load', target.name))
        meta = read_metadata(target)
        result = self.load_result
        if isinstance(result, list):
            result = result.pop(0) if result else True
        if result is True:
            self.loaded[meta['id']] = {'version': meta['version'],
                                       'dependencies': meta.get('dependencies', {}),
                                       'path': target}
            return True
        if result == 'true_missing':
            return True
        if result == 'wrong_version':
            self.loaded[meta['id']] = {'version': '9.9.9', 'dependencies': {}, 'path': target}
            return True
        return result

    def unload_plugin(self, plugin_id):
        self.lifecycle.append(('unload', plugin_id))
        if self.unload_entered is not None:
            self.unload_entered.set()
            assert self.unload_release.wait(5)
        if self.unload_result is not True:
            return self.unload_result
        if plugin_id not in self.loaded:
            return None
        del self.loaded[plugin_id]
        return True

    def reload_plugin(self, plugin_id):
        self.lifecycle.append(('reload', plugin_id))
        return True


def make_store(host, artifacts, clock, *, deps_map=None, download=None):
    rows = []
    for pid, versions in artifacts.items():
        for version, data in versions.items():
            deps = (deps_map or {}).get((pid, version), {})
            rows.append({
                'id': pid, 'version': version, 'dependencies': deps,
                'asset': {'name': pid + '.mcdr', 'size': len(data),
                          'hash_sha256': hashlib.sha256(data).hexdigest(),
                          'browser_download_url': f'https://example.invalid/{pid}-{version}.mcdr'},
            })
    index = json.dumps(rows).encode()

    def fetch(url, limit):
        return index if url == MCDR_OFFICIAL_CATALOGUE_URL else b'[]'

    calls = []

    def default_download(url, limit):
        calls.append(url)
        for pid, versions in artifacts.items():
            for version, data in versions.items():
                if url == f'https://example.invalid/{pid}-{version}.mcdr':
                    return data
        raise OSError('unknown artifact')

    store = RepositoryStore(host.state, dict(ENV), fetch=fetch,
                            download=download or default_download, clock=clock, ttl=3600)
    store.download_calls = calls
    return store


def make_api(host, store, clock, provider='embedded'):
    api = PimService(host, root=host.state, repositories=store, clock=clock)
    if provider == 'external':
        host.external = SimpleNamespace(get_api=lambda major: api)
    return api


def create_plan(api, request, **kwargs):
    kwargs.setdefault('provider', 'embedded')
    return api._host_create_plan(request, ADMIN, **kwargs)


def apply_plan(api, plan, key='key-1', **kwargs):
    kwargs.setdefault('provider', 'embedded')
    return api._host_apply_plan(plan['plan_id'], plan['confirmation'], key, ADMIN, **kwargs)


def wait_task(api, task_id, server_id='local', timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = api._host_get_task(task_id, admin=ADMIN, server_id=server_id)
        if 'error' in data:
            raise AssertionError(data)
        task = data['task']
        if task['stage'] in TERMINAL:
            return task, data['events']
        time.sleep(0.02)
    raise AssertionError('task did not finish')


def snapshot_plugins(host):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(host.plugins.iterdir()) if p.is_file()}


def assert_no_tx_dirs(host):
    for name in ('backups', 'quarantine'):
        root = host.state / name
        assert not root.exists() or not any(root.iterdir()), (name, list(root.iterdir()))


def wait_clean(host, task_id=None, timeout=2.0):
    deadline = time.monotonic() + timeout
    while True:
        leftovers = []
        for name in ('backups', 'quarantine'):
            root = host.state / name
            if root.exists():
                leftovers.extend(root.iterdir())
        if task_id and (host.state / 'staging' / task_id).exists():
            leftovers.append(host.state / 'staging' / task_id)
        if not leftovers:
            return
        if time.monotonic() >= deadline:
            raise AssertionError(leftovers)
        time.sleep(0.01)


def find_bytes(root, data):
    target = hashlib.sha256(data).hexdigest()
    for path in Path(root).rglob('*'):
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == target:
            return path
    return None


def test_install_update_downgrade_reload_disable_enable_uninstall_flow(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    fresh1 = make_artifact('fresh', '1.0')
    host.add_artifact('core', '1.0', core1, loaded=True)
    host.add_artifact('top', '1.0', make_artifact('top', '1.0', {'core': '>=1'}), deps={'core': '>=1'}, loaded=True)
    artifacts = {'core': {'1.0': core1, '2.0': core2}, 'fresh': {'1.0': fresh1}}
    store = make_store(host, artifacts, clock)
    api = make_api(host, store, clock)

    # 安装
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    assert plan['status'] == 'pending', plan['blocked']
    applied = apply_plan(api, plan)
    assert 'error' not in applied
    task_id = applied['task']['task_id']
    task, events = wait_task(api, task_id)
    assert task['stage'] == 'succeeded', (task, events)
    assert task['items'][0]['status'] == 'succeeded'
    assert task['progress'] == 100 and task['finished_at'] is not None
    assert [event['code'] for event in events][:2] == ['queued', 'preparing']
    assert (host.plugins / 'fresh.mcdr').read_bytes() == fresh1
    assert host.loaded['fresh']['version'] == '1.0'
    assert api.list_installed()['items']  # 清单可用
    rows = inventory(host, api._provenance)
    fresh_row = next(row for row in rows if row['plugin_id'] == 'fresh')
    assert fresh_row['repo_id'] == 'official' and fresh_row['loaded'] is True
    replay = apply_plan(api, plan)
    assert replay['task']['task_id'] == task_id
    assert replay['acceptance'] == applied['acceptance']

    # 更新：依赖方先停后启，旧文件进入非扫描隔离区
    host.lifecycle.clear()
    plan = create_plan(api, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'})
    assert plan['file_actions'][0]['action'] == 'replace'
    applied = apply_plan(api, plan, key='update-1')
    task, events = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', (task, events)
    assert host.lifecycle == [('unload', 'top'), ('unload', 'core'), ('load', 'core.mcdr'),
                              ('load', 'top.mcdr')]
    assert (host.plugins / 'core.mcdr').read_bytes() == core2
    assert host.loaded['core']['version'] == '2.0' and host.loaded['top']['version'] == '1.0'
    assert find_bytes(host.state, core1) is not None
    rows = inventory(host, api._provenance)
    assert next(row for row in rows if row['plugin_id'] == 'core')['repo_id'] == 'official'

    # 降级
    host.lifecycle.clear()
    plan = create_plan(api, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official',
                             'version': '1.0'})
    assert plan['file_actions'][0]['action'] == 'downgrade'
    applied = apply_plan(api, plan, key='down-1')
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', task
    assert host.loaded['core']['version'] == '1.0'

    # 重载
    host.lifecycle.clear()
    plan = create_plan(api, {'action': 'reload', 'plugin_id': 'top'})
    assert plan['status'] == 'pending' and plan['file_actions'][0]['action'] == 'reload'
    applied = apply_plan(api, plan, key='reload-1')
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', task
    assert ('unload', 'top') in host.lifecycle and ('load', 'top.mcdr') in host.lifecycle
    assert host.loaded['top']['version'] == '1.0'

    # 禁用 / 启用
    plan = create_plan(api, {'action': 'disable', 'plugin_id': 'top'})
    applied = apply_plan(api, plan, key='disable-1')
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', task
    assert (host.plugins / 'top.mcdr.disabled').is_file()
    assert not (host.plugins / 'top.mcdr').exists() and 'top' not in host.loaded
    plan = create_plan(api, {'action': 'enable', 'plugin_id': 'top'})
    applied = apply_plan(api, plan, key='enable-1')
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', task
    assert (host.plugins / 'top.mcdr').is_file() and host.loaded['top']['version'] == '1.0'

    # 卸载无依赖对象
    plan = create_plan(api, {'action': 'uninstall', 'plugin_id': 'fresh'})
    applied = apply_plan(api, plan, key='uninstall-1')
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', task
    assert not (host.plugins / 'fresh.mcdr').exists() and 'fresh' not in host.loaded
    assert find_bytes(host.state, fresh1) is not None

    # 有反向依赖默认拒绝；确认后只动清单允许对象
    blocked = create_plan(api, {'action': 'uninstall', 'plugin_id': 'core'})
    assert blocked['status'] == 'blocked' and blocked['blocked'][0]['code'] == 'reverse_dependencies'
    linked = create_plan(api, {'action': 'uninstall', 'plugin_id': 'core',
                               'link_dependents': 'disable'})
    assert linked['status'] == 'pending', linked['blocked']
    applied = apply_plan(api, linked, key='uninstall-2')
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', task
    assert (host.plugins / 'top.mcdr.disabled').is_file()
    assert not (host.plugins / 'core.mcdr').exists()
    assert 'core' not in host.loaded and 'top' not in host.loaded
    api._invalidate()


def test_install_with_dependency_installs_in_dependency_order(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    lib = make_artifact('lib', '1.0')
    app = make_artifact('app', '1.0', {'lib': '>=1'})
    artifacts = {'lib': {'1.0': lib}, 'app': {'1.0': app}}
    deps_map = {('app', '1.0'): {'lib': '>=1'}}
    store = make_store(host, artifacts, clock, deps_map=deps_map)
    api = make_api(host, store, clock)
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'app', 'repo_id': 'official'})
    assert plan['status'] == 'pending', plan['blocked']
    assert [item['plugin_id'] for item in plan['file_actions']] == ['lib', 'app']
    applied = apply_plan(api, plan)
    task, events = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', (task, events)
    assert [item['plugin_id'] for item in task['items']] == ['lib', 'app']
    assert all(item['status'] == 'succeeded' for item in task['items'])
    assert host.lifecycle == [('load', 'lib.mcdr'), ('load', 'app.mcdr')]
    assert host.loaded['app']['version'] == '1.0' and host.loaded['lib']['version'] == '1.0'
    api._invalidate()


@pytest.mark.parametrize('mode', ['raise', 'mismatch'])
def test_download_failure_or_digest_mismatch_is_zero_downtime(tmp_path, mode):
    host = Host(tmp_path)
    clock = Clock()
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    host.add_artifact('core', '1.0', core1, loaded=True)
    host.add_artifact('top', '1.0', make_artifact('top', '1.0', {'core': '>=1'}), deps={'core': '>=1'}, loaded=True)
    artifacts = {'core': {'1.0': core1, '2.0': core2}}

    def broken_download(url, limit):
        if mode == 'raise':
            raise OSError('download failed')
        return core2 + b'tampered'

    store = make_store(host, artifacts, clock, download=broken_download)
    api = make_api(host, store, clock)
    before = snapshot_plugins(host)
    loaded_before = dict(host.loaded)
    plan = create_plan(api, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'})
    applied = apply_plan(api, plan)
    task, _ = wait_task(api, applied['task']['task_id'])
    expected = 'download_failed' if mode == 'raise' else 'artifact_mismatch'
    assert task['stage'] == 'failed', task
    assert task['error']['code'] == expected
    assert task['items'][0]['status'] == 'failed'
    assert task['items'][0]['error']['code'] == expected
    assert host.lifecycle == [] and host.unload_result is True
    assert snapshot_plugins(host) == before
    assert host.loaded == loaded_before
    api._invalidate()


def test_queue_limit_rejects_new_apply_without_creating_task(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    host.add_artifact('core', '1.0', core1, loaded=True)
    artifacts = {'core': {'1.0': core1, '2.0': core2}}
    store = make_store(host, artifacts, clock)
    api = make_api(host, store, clock)
    plan = create_plan(api, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'})
    api._ensure_engine()
    now = int(clock())
    for index in range(16):
        snapshot = {
            'task_id': 'task-' + f'{index:032x}', 'plan_id': plan['plan_id'], 'action': 'update',
            'plugin_id': 'core',
            'initiator': {'kind': 'web_admin', 'username': 'admin'},
            'approver': {'kind': 'web_admin', 'username': 'admin'},
            'executor': {'provider': 'embedded', 'instance_id': 'inst-test',
                         'generation': 0, 'server_id': 'local'},
            'stage': 'queued', 'progress': 0, 'event_seq': 0,
            'started_at': now, 'finished_at': None, 'updated_at': now,
            'items': [], 'warnings': [], 'error': None,
            'recovery': {'state': 'none', 'transaction_id': None, 'code': None},
        }
        api._tasks.create_task(snapshot, event={'code': 'queued', 'at': now, 'stage': 'queued'})
    assert api._tasks.active_count() == 16
    assert apply_plan(api, plan, key='over-limit') == {'error': 'queue_limit'}
    assert len(api._tasks.all_tasks()) == 16
    api._invalidate()


@pytest.mark.parametrize('result', [False, None])
def test_unload_false_or_none_is_not_success_and_rolls_back(tmp_path, result):
    host = Host(tmp_path)
    clock = Clock()
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    host.add_artifact('core', '1.0', core1, loaded=True)
    host.add_artifact('top', '1.0', make_artifact('top', '1.0', {'core': '>=1'}), deps={'core': '>=1'}, loaded=True)
    artifacts = {'core': {'1.0': core1, '2.0': core2}}
    store = make_store(host, artifacts, clock)
    api = make_api(host, store, clock)
    before = snapshot_plugins(host)
    plan = create_plan(api, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'})
    host.unload_result = result
    applied = apply_plan(api, plan)
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'rolled_back', task
    assert task['error']['code'] == 'unload_failed'
    assert task['recovery']['state'] == 'completed'
    assert snapshot_plugins(host) == before
    assert host.loaded['core']['version'] == '1.0' and host.loaded['top']['version'] == '1.0'
    wait_clean(host, task['task_id'])
    api._invalidate()


@pytest.mark.parametrize('load_result', ['true_missing', 'wrong_version'])
def test_verify_failure_after_replace_rolls_back_and_never_reports_success(tmp_path, load_result):
    host = Host(tmp_path)
    clock = Clock()
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    host.add_artifact('core', '1.0', core1, loaded=True)
    host.add_artifact('top', '1.0', make_artifact('top', '1.0', {'core': '>=1'}), deps={'core': '>=1'}, loaded=True)
    artifacts = {'core': {'1.0': core1, '2.0': core2}}
    store = make_store(host, artifacts, clock)
    api = make_api(host, store, clock)
    before = snapshot_plugins(host)
    plan = create_plan(api, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'})
    host.load_result = [load_result, True]
    applied = apply_plan(api, plan)
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'rolled_back', task
    assert task['error']['code'] == 'verify_failed'
    assert snapshot_plugins(host) == before
    assert host.loaded['core']['version'] == '1.0' and host.loaded['top']['version'] == '1.0'
    wait_clean(host, task['task_id'])
    api._invalidate()


@pytest.mark.parametrize('mode', ['update', 'downgrade'])
def test_replace_busy_maps_to_structured_error_and_rolls_back(tmp_path, monkeypatch, mode):
    host = Host(tmp_path)
    clock = Clock()
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    host.add_artifact('core', '1.0', core1, loaded=True)
    store = make_store(host, {'core': {'1.0': core1, '2.0': core2}}, clock)
    api = make_api(host, store, clock)
    if mode == 'downgrade':
        plan = create_plan(api, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'})
        applied = apply_plan(api, plan, key='upgrade')
        task, _ = wait_task(api, applied['task']['task_id'])
        assert task['stage'] == 'succeeded', task
        request = {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official', 'version': '1.0'}
        expected_version, expected_bytes = '2.0', core2
        expected_action = 'downgrade'
    else:
        request = {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'}
        expected_version, expected_bytes = '1.0', core1
        expected_action = 'replace'
    plan = create_plan(api, request)
    assert plan['file_actions'][0]['action'] == expected_action
    before = snapshot_plugins(host)
    target = host.plugins / 'core.mcdr'
    real_replace = os.replace

    def busy_replace(src, dst, *args, **kwargs):
        if os.path.normcase(os.path.abspath(dst)) == os.path.normcase(os.path.abspath(target)):
            raise PermissionError(13, 'file busy')
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, 'replace', busy_replace)
    applied = apply_plan(api, plan, key='busy-' + mode)
    task, events = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'rolled_back', (task, events)
    assert task['error'] == {'code': 'replace_failed', 'stage': 'applying',
                             'plugin_id': 'core', 'item_index': 0}
    assert task['recovery']['state'] == 'completed'
    assert snapshot_plugins(host) == before
    assert target.read_bytes() == expected_bytes
    assert host.loaded['core']['version'] == expected_version
    failed_tx = task['recovery']['transaction_id']
    assert failed_tx
    assert not (host.state / 'quarantine' / failed_tx).exists()
    assert not (host.state / 'backups' / failed_tx).exists()
    if mode == 'update':
        wait_clean(host, task['task_id'])
    api._invalidate()


def test_enable_busy_maps_to_structured_error_and_rolls_back(tmp_path, monkeypatch):
    host = Host(tmp_path)
    clock = Clock()
    host.add_solo('top', '1.0', disabled=True)
    store = make_store(host, {}, clock)
    api = make_api(host, store, clock)
    plan = create_plan(api, {'action': 'enable', 'plugin_id': 'top'})
    assert plan['file_actions'][0]['action'] == 'enable'
    target = host.plugins / 'top.py'
    real_replace = os.replace

    def busy_replace(src, dst, *args, **kwargs):
        if os.path.normcase(os.path.abspath(dst)) == os.path.normcase(os.path.abspath(target)):
            raise PermissionError(13, 'file busy')
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, 'replace', busy_replace)
    applied = apply_plan(api, plan, key='busy-enable')
    task, events = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'rolled_back', (task, events)
    assert task['error'] == {'code': 'enable_failed', 'stage': 'applying',
                             'plugin_id': 'top', 'item_index': 0}
    assert (host.plugins / 'top.py.disabled').is_file() and not target.exists()
    assert 'top' not in host.loaded
    wait_clean(host, task['task_id'])
    api._invalidate()


def test_backup_failure_during_record_cleans_tx_dirs_and_keeps_old_copy(tmp_path, monkeypatch):
    from guguwebui.PIM.pim_helper import executor as executor_module
    host = Host(tmp_path)
    clock = Clock()
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    host.add_artifact('core', '1.0', core1, loaded=True)
    store = make_store(host, {'core': {'1.0': core1, '2.0': core2}}, clock)
    api = make_api(host, store, clock)
    before = snapshot_plugins(host)
    plan = create_plan(api, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'})

    def fail_copy(source, dest, expected_sha, *, code='backup_failed'):
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        Path(dest).write_bytes(b'partial')
        raise ExecError(code)

    monkeypatch.setattr(executor_module, '_copy_verified', fail_copy)
    applied = apply_plan(api, plan, key='backup-fail')
    task_id = applied['task']['task_id']
    task, _ = wait_task(api, task_id)
    assert task['stage'] == 'failed', task
    assert task['error']['code'] == 'backup_failed'
    assert snapshot_plugins(host) == before
    assert host.loaded['core']['version'] == '1.0'
    wait_clean(host, task_id)
    api._invalidate()


def test_snapshot_lock_is_reentrant_and_excludes_other_threads(tmp_path):
    state = tmp_path / 'pim_helper' / 'v2'
    state.mkdir(parents=True)
    entered = threading.Event()

    def other():
        with snapshot_lock(state):
            entered.set()

    with snapshot_lock(state):
        with snapshot_lock(state):
            thread = threading.Thread(target=other)
            thread.start()
            time.sleep(0.1)
            assert not entered.is_set()
        thread.join(timeout=0.1)
        assert not entered.is_set()
    thread.join(timeout=5)
    assert entered.is_set()


def test_probe_and_inventory_wait_for_writer_lock(tmp_path, monkeypatch):
    host = Host(tmp_path)
    host.state.mkdir(parents=True, exist_ok=True)
    clock = Clock()
    store = make_store(host, {}, clock)
    api = make_api(host, store, clock)

    probe_called = threading.Event()

    def fake_inactive(server, **kwargs):
        probe_called.set()
        return []

    monkeypatch.setattr(connections_module, 'inactive_plugins', fake_inactive)
    manager = connections_module.PimConnectionManager(host, lambda: None)
    probe_called.clear()
    with snapshot_lock(host.state):
        probe_thread = threading.Thread(target=manager.refresh)
        probe_thread.start()
        time.sleep(0.2)
        assert not probe_called.is_set()
    probe_thread.join(timeout=5)
    assert probe_called.is_set()

    inventory_called = threading.Event()

    def fake_inventory(server, provenance=None):
        inventory_called.set()
        return []

    monkeypatch.setattr(service_module, 'inventory', fake_inventory)
    result = []
    with snapshot_lock(host.state):
        inventory_thread = threading.Thread(target=lambda: result.append(api.list_installed()))
        inventory_thread.start()
        time.sleep(0.2)
        assert not inventory_called.is_set()
    inventory_thread.join(timeout=5)
    assert inventory_called.is_set() and result == [{'items': [], 'total': 0, 'offset': 0, 'limit': None}]
    api._invalidate()


def test_cancel_while_preparing_and_reject_cancel_after_writing_starts(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    fresh = make_artifact('fresh', '1.0')
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    host.add_artifact('core', '1.0', core1, loaded=True)
    entered, release = threading.Event(), threading.Event()

    def slow_download(url, limit):
        entered.set()
        assert release.wait(5)
        return fresh

    store = make_store(host, {'fresh': {'1.0': fresh}}, clock, download=slow_download)
    api = make_api(host, store, clock)
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    applied = apply_plan(api, plan, key='cancel-prepare')
    task_id = applied['task']['task_id']
    assert entered.wait(3)
    cancelled = api._host_cancel_task(task_id, ADMIN)
    assert cancelled['task']['stage'] == 'preparing'
    assert cancelled['task']['event_seq'] >= 2
    release.set()
    task, events = wait_task(api, task_id)
    assert task['stage'] == 'cancelled'
    assert 'cancelled' in [event['code'] for event in events]
    assert not (host.plugins / 'fresh.mcdr').exists() and host.lifecycle == []
    assert not (host.state / 'staging' / task_id).exists()
    # 终态再取消返回明确错误
    assert api._host_cancel_task(task_id, ADMIN) == {'error': 'task_terminal'}
    api._invalidate()

    # 写入阶段拒绝强停
    host2 = Host(tmp_path / 'second')
    (tmp_path / 'second').mkdir(exist_ok=True)
    host2.plugins.mkdir(exist_ok=True)
    host2.add_artifact('core', '1.0', core1, loaded=True)
    store2 = make_store(host2, {'core': {'1.0': core1, '2.0': core2}}, clock)
    api2 = make_api(host2, store2, clock)
    entered2, release2 = threading.Event(), threading.Event()
    host2.unload_entered, host2.unload_release = entered2, release2
    plan2 = create_plan(api2, {'action': 'update', 'plugin_id': 'core', 'repo_id': 'official'})
    applied2 = apply_plan(api2, plan2, key='cancel-apply')
    task_id2 = applied2['task']['task_id']
    assert entered2.wait(3)
    rejected = api2._host_cancel_task(task_id2, ADMIN)
    assert rejected == {'error': 'task_not_cancellable'}
    release2.set()
    task2, _ = wait_task(api2, task_id2)
    assert task2['stage'] == 'succeeded', task2
    api2._invalidate()


def test_writer_generation_lock_and_task_not_replayed_on_switch(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    fresh = make_artifact('fresh', '1.0')
    store = make_store(host, {'fresh': {'1.0': fresh}}, clock)
    api1 = make_api(host, store, clock)
    api1._ensure_engine()
    assert api1._writer_generation == 1
    assert api1._writer.verify(api1._instance_id, 1) is True

    # 同一规范路径的系统文件锁互斥
    other = WriterState(host.state, clock=clock)
    assert other.path == api1._writer.path and other.lock_path == api1._writer.lock_path
    with other.file_lock(timeout=1.0):
        try:
            with api1._writer.file_lock(timeout=0.1):
                raise AssertionError('file lock should be exclusive')
        except TaskStoreError as exc:
            assert exc.code == 'writer_busy'
    assert other.claim('otherinstance', 'embedded', 'local', 1001) == 2
    assert api1._writer.verify(api1._instance_id, 1) is False

    # 新服务提升代次并恢复旧实例未开始的任务：不重放，标记 cancelled
    api2 = make_api(host, store, clock)
    api2._ensure_engine()
    assert api2._writer_generation == 3
    plan = create_plan(api2, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    api2._start_worker = lambda: None
    applied = apply_plan(api2, plan, key='switch-1')
    task_id = applied['task']['task_id']
    api3 = make_api(host, store, clock)
    api3._ensure_engine()
    snapshot = api3._tasks.get_task(task_id)
    assert snapshot['stage'] == 'cancelled'
    assert not (host.plugins / 'fresh.mcdr').exists() and host.lifecycle == []
    # 旧计划在新实例下 stale
    plan2 = create_plan(api3, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    applied2 = apply_plan(api3, plan2, key='switch-2')
    assert applied2['task']['task_id'] != task_id
    task, _ = wait_task(api3, applied2['task']['task_id'])
    assert task['stage'] == 'succeeded', task
    # 同键重放仍指向同一任务，不创建第二个
    replay = api3._host_apply_plan(plan2['plan_id'], plan2['confirmation'], 'switch-2', ADMIN,
                                   provider='embedded')
    assert replay['task']['task_id'] == task['task_id']
    assert len(api3._host_list_history(ADMIN)['items']) == 2
    api1._invalidate()
    api2._invalidate()
    api3._invalidate()


def seed_snapshot(task_id, plan_id, *, stage='applying', action='update', plugin_id='core',
                  item_status='running', server_id='local', instance_id='oldinstance'):
    item_action = {'update': 'replace', 'uninstall': 'quarantine', 'install': 'install',
                   'enable': 'enable', 'disable': 'disable', 'reload': 'reload'}[action]
    return {
        'task_id': task_id, 'plan_id': plan_id, 'action': action, 'plugin_id': plugin_id,
        'initiator': {'kind': 'web_admin', 'username': 'admin'},
        'approver': {'kind': 'web_admin', 'username': 'admin'},
        'executor': {'provider': 'embedded', 'instance_id': instance_id, 'generation': 0,
                     'server_id': server_id},
        'stage': stage, 'progress': 50, 'event_seq': 0, 'started_at': 1000,
        'finished_at': None, 'updated_at': 1000,
        'items': [{'plugin_id': plugin_id, 'action': item_action, 'status': item_status,
                   'from_version': '1.0', 'to_version': '2.0', 'repo_id': 'official',
                   'sha256': None, 'error': None}],
        'warnings': [], 'error': None,
        'recovery': {'state': 'none', 'transaction_id': None, 'code': None},
    }


def seed_transaction(host, task_id, plan_id, tx_id, *, entries, runtime, stop_order, start_order,
                     original_loaded, state='applying'):
    tx = {
        'tx_id': tx_id, 'task_id': task_id, 'plan_id': plan_id, 'confirmation': 'a' * 64,
        'action': 'update', 'plugin_id': 'core', 'state': state, 'created_at': 1000,
        'updated_at': 1000, 'committed_at': 1000 if state == 'committed' else None,
        'entries': entries, 'runtime': runtime, 'stop_order': stop_order,
        'start_order': start_order, 'original_loaded': original_loaded,
    }
    TaskStore(host.state, clock=lambda: 1000).save_transaction(tx)
    return tx


def partial_replace_setup(host, tmp_path, *, target_bytes=None, loaded_version='2.0',
                          backup_exists=True, tx_state='applying', task_stage='applying'):
    core1, core2 = make_artifact('core', '1.0'), make_artifact('core', '2.0')
    host.add_artifact('core', '2.0', target_bytes if target_bytes is not None else core2,
                      loaded=True, filename='core.mcdr')
    host.loaded['core']['version'] = loaded_version
    top_path = host.add_artifact('top', '1.0', make_artifact('top', '1.0', {'core': '>=1'}),
                                 deps={'core': '>=1'}, loaded=True)
    tx_id = 'tx-' + '3' * 32
    task_id = 'task-' + '2' * 32
    plan_id = 'plan-' + '1' * 32
    backup = host.state / 'quarantine' / tx_id / '0-core-1.0.bin'
    backup.parent.mkdir(parents=True, exist_ok=True)
    if backup_exists:
        backup.write_bytes(core1)
    entries = [{
        'index': 0, 'item_index': 0, 'plugin_id': 'core', 'action': 'replace',
        'status': 'done', 'target_path': str(host.plugins / 'core.mcdr'),
        'raw_target': str(host.plugins / 'core.mcdr'),
        'before_path': str(host.plugins / 'core.mcdr'),
        'after_path': str(host.plugins / 'core.mcdr'),
        'raw_before': str(host.plugins / 'core.mcdr'),
        'raw_after': str(host.plugins / 'core.mcdr'),
        'quarantine_path': str(backup), 'backup_path': str(backup), 'staged_path': None,
        'before_fingerprint': hashlib.sha256(core1).hexdigest(),
        'after_fingerprint': hashlib.sha256(core2).hexdigest(),
        'before_version': '1.0', 'after_version': '2.0', 'from_version': '1.0',
        'to_version': '2.0', 'repo_id': 'official', 'sha256': hashlib.sha256(core2).hexdigest(),
        'size': len(core2), 'format': 'archive', 'enabled_before': True, 'enabled_after': True,
        'loaded_before': True, 'loaded_after': True, 'directory_index': 0,
        'filename': 'core.mcdr', 'error': None, 'done_at': 1000,
    }]
    runtime = [
        {'plugin_id': 'top', 'phase': 'stop', 'status': 'stopped', 'version': '1.0',
         'enabled': True, 'restart': True, 'path': str(top_path),
         'raw_path': str(top_path), 'directory_index': 0, 'filename': 'top.mcdr', 'error': None},
        {'plugin_id': 'core', 'phase': 'stop', 'status': 'stopped', 'version': '1.0',
         'enabled': True, 'restart': True, 'path': str(host.plugins / 'core.mcdr'),
         'raw_path': str(host.plugins / 'core.mcdr'), 'directory_index': 0,
         'filename': 'core.mcdr', 'error': None},
        {'plugin_id': 'core', 'phase': 'start', 'status': 'started', 'version': '2.0',
         'enabled': True, 'restart': False, 'path': str(host.plugins / 'core.mcdr'),
         'raw_path': str(host.plugins / 'core.mcdr'), 'directory_index': 0,
         'filename': 'core.mcdr', 'error': None},
        {'plugin_id': 'top', 'phase': 'start', 'status': 'started', 'version': '1.0',
         'enabled': True, 'restart': False, 'path': str(top_path),
         'raw_path': str(top_path), 'directory_index': 0, 'filename': 'top.mcdr', 'error': None},
    ]
    original = {
        'top': {'version': '1.0', 'enabled': True, 'path': str(top_path),
                'raw_path': str(top_path), 'directory_index': 0, 'filename': 'top.mcdr'},
        'core': {'version': '1.0', 'enabled': True, 'path': str(host.plugins / 'core.mcdr'),
                 'raw_path': str(host.plugins / 'core.mcdr'), 'directory_index': 0,
                 'filename': 'core.mcdr'},
    }
    store = TaskStore(host.state, clock=lambda: 1000)
    store.create_task(seed_snapshot(task_id, plan_id, stage=task_stage,
                                    item_status='succeeded' if task_stage == 'verifying' else 'running'))
    seed_transaction(host, task_id, plan_id, tx_id, entries=entries, runtime=runtime,
                     stop_order=['top', 'core'], start_order=['core', 'top'],
                     original_loaded=original, state=tx_state)
    return task_id, tx_id, core1, core2, backup


def test_restart_recovery_cancels_unstarted_and_rolls_back_partial_replace(tmp_path):
    # 未开始的任务：未变更现场可取消
    host0 = Host(tmp_path / 'a')
    (tmp_path / 'a').mkdir(exist_ok=True)
    host0.plugins.mkdir(exist_ok=True)
    TaskStore(host0.state).create_task(seed_snapshot('task-' + '4' * 32, 'plan-' + '5' * 32,
                                                     stage='queued', item_status='pending'))
    store0 = make_store(host0, {}, Clock())
    api0 = make_api(host0, store0, Clock())
    api0._ensure_engine()
    assert api0._tasks.get_task('task-' + '4' * 32)['stage'] == 'cancelled'
    assert host0.lifecycle == []
    api0._invalidate()

    # 部分替换：按指纹幂等恢复并重新加载旧版本
    base = tmp_path / 'b'
    base.mkdir()
    host = Host(base)
    host.plugins.mkdir(exist_ok=True)
    task_id, tx_id, core1, core2, backup = partial_replace_setup(host, base)
    store = make_store(host, {'core': {'1.0': core1, '2.0': core2}}, Clock())
    api = make_api(host, store, Clock())
    api._ensure_engine()
    snapshot = api._tasks.get_task(task_id)
    assert snapshot['stage'] == 'rolled_back', snapshot
    assert snapshot['error']['code'] == 'interrupted'
    assert snapshot['recovery'] == {'state': 'completed', 'transaction_id': tx_id, 'code': None}
    assert (host.plugins / 'core.mcdr').read_bytes() == core1
    assert host.loaded['core']['version'] == '1.0'
    assert host.loaded['top']['version'] == '1.0'
    assert ('load', 'core.mcdr') in host.lifecycle
    assert api._tasks.get_transaction(tx_id)['state'] == 'rolled_back'
    assert not backup.exists() and not (host.state / 'quarantine' / tx_id).exists()
    assert_no_tx_dirs(host)
    api._invalidate()


def test_restart_recovery_committed_only_cleans_up_and_unknown_conflict_requires_recovery(tmp_path):
    # 已提交事务只收尾，不重复安装
    base = tmp_path / 'c'
    base.mkdir()
    host = Host(base)
    host.plugins.mkdir(exist_ok=True)
    task_id, tx_id, core1, core2, _ = partial_replace_setup(
        host, base, tx_state='committed', task_stage='verifying')
    store = make_store(host, {'core': {'1.0': core1, '2.0': core2}}, Clock())
    api = make_api(host, store, Clock())
    api._ensure_engine()
    snapshot = api._tasks.get_task(task_id)
    assert snapshot['stage'] == 'succeeded'
    assert snapshot['recovery']['state'] == 'completed'
    assert host.lifecycle == []
    assert (host.plugins / 'core.mcdr').read_bytes() == core2
    api._invalidate()

    # 用户后续修改导致状态不确定：保留证据并暂停新变更
    base2 = tmp_path / 'd'
    base2.mkdir()
    host2 = Host(base2)
    host2.plugins.mkdir(exist_ok=True)
    task_id2, tx_id2, core1, core2, backup = partial_replace_setup(
        host2, base2, target_bytes=b'user-modified-content', loaded_version='2.0')
    fresh = make_artifact('fresh', '1.0')
    store2 = make_store(host2, {'core': {'1.0': core1, '2.0': core2}, 'fresh': {'1.0': fresh}},
                        Clock())
    api2 = make_api(host2, store2, Clock())
    api2._ensure_engine()
    snapshot2 = api2._tasks.get_task(task_id2)
    assert snapshot2['stage'] == 'recovery_required', snapshot2
    assert snapshot2['recovery']['state'] == 'failed'
    assert api2._tasks.has_recovery_required() is True
    assert backup.is_file() and backup.read_bytes() == core1
    plan = create_plan(api2, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    assert plan['status'] == 'pending', plan
    assert apply_plan(api2, plan, key='blocked-by-recovery') == {'error': 'recovery_required'}
    api2._invalidate()


def test_restart_recovery_rollback_failure_stays_recovery_required(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    task_id, tx_id, core1, core2, _ = partial_replace_setup(host, tmp_path)
    host.unload_result = False
    store = make_store(host, {'core': {'1.0': core1, '2.0': core2}}, clock)
    api = make_api(host, store, clock)
    api._ensure_engine()
    snapshot = api._tasks.get_task(task_id)
    assert snapshot['stage'] == 'recovery_required', snapshot
    assert snapshot['recovery']['code'] == 'rollback_failed'
    assert (host.plugins / 'core.mcdr').read_bytes() == core2
    assert api._tasks.get_transaction(tx_id)['state'] == 'recovery_required'
    api._invalidate()


def test_task_store_persistence_corruption_version_limits_and_failed_write(tmp_path):
    root = tmp_path / 'state'
    clock = Clock()
    store = TaskStore(root, clock=clock, max_tasks=3)
    snapshot = seed_snapshot('task-' + 'a' * 32, 'plan-' + 'b' * 32, stage='queued',
                             item_status='pending')
    created = store.create_task(snapshot, event={'code': 'queued', 'at': 1000, 'stage': 'queued'})
    assert created['event_seq'] == 1
    for code in ('preparing', 'applying'):
        store.update_task(snapshot['task_id'], lambda task: {}, now=1000,
                          event={'code': code, 'at': 1000, 'stage': code})
    events = store.get_events(snapshot['task_id'], after_seq=1, limit=1)
    assert [event['code'] for event in events] == ['preparing']
    events2 = store.get_events(snapshot['task_id'], after_seq=2, limit=10)
    assert [event['code'] for event in events2] == ['applying']
    assert store.get_events(snapshot['task_id'], after_seq=3, limit=10) == []
    assert sqlite_count(root, 'pim_tasks') == 1
    assert not (root / 'tasks.json').exists()

    # 损坏行只读拒写，证据保留
    sqlite_exec(root, "UPDATE pim_tasks SET snapshot_json='{broken' WHERE task_id=?",
                (snapshot['task_id'],))
    reloaded = TaskStore(root, clock=clock)
    assert reloaded.get_task(snapshot['task_id']) is None
    with pytest.raises(TaskStoreError) as error:
        reloaded.create_task(snapshot)
    assert error.value.code == 'state_unavailable'
    assert sqlite_value(root, 'SELECT snapshot_json FROM pim_tasks WHERE task_id=?',
                        (snapshot['task_id'],)) == '{broken'

    # 未知更高版本只读：可读已有数据但拒绝写入
    fresh = tmp_path / 'version'
    store_version = TaskStore(fresh, clock=clock)
    store_version.create_task(snapshot)
    sqlite_exec(fresh, "INSERT OR REPLACE INTO pim_meta(meta_key, meta_value) "
                       "VALUES('version:tasks', '2')")
    newer = TaskStore(fresh, clock=clock)
    assert newer.get_task(snapshot['task_id'])['task_id'] == snapshot['task_id']
    before = sqlite_value(fresh, 'SELECT snapshot_json FROM pim_tasks WHERE task_id=?',
                          (snapshot['task_id'],))
    with pytest.raises(TaskStoreError) as error:
        newer.create_task(seed_snapshot('task-' + 'c' * 32, 'plan-' + 'b' * 32, stage='queued'))
    assert error.value.code == 'state_version_unsupported'
    assert sqlite_value(fresh, 'SELECT snapshot_json FROM pim_tasks WHERE task_id=?',
                        (snapshot['task_id'],)) == before

    # 失败写入保留旧数据且不产生数据文件
    state = tmp_path / 'fail'
    store2 = TaskStore(state, clock=clock)
    store2.create_task(snapshot)

    def fail_write(*args, **kwargs):
        raise PimStateError('state_unavailable')

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr('guguwebui.PIM.pim_helper.state_db.PimDatabase.run_write', fail_write)
        with pytest.raises(TaskStoreError) as error:
            store2.create_task(seed_snapshot('task-' + 'd' * 32, 'plan-' + 'b' * 32, stage='queued'))
        assert error.value.code == 'state_unavailable'
    assert TaskStore(state, clock=clock).get_task(snapshot['task_id'])['task_id'] == snapshot['task_id']
    assert not (state / 'tasks.json').exists() and not (state / 'tasks.lock').exists()

    # 条数淘汰与并发写入
    state3 = tmp_path / 'concurrent'
    stores = [TaskStore(state3, clock=clock) for _ in range(4)]
    items = [seed_snapshot('task-' + f'{index:032x}', 'plan-' + f'{index:032x}',
                           stage='queued', item_status='pending') for index in range(16)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda pair: pair[0].create_task(pair[1]),
                      [(stores[index % 4], items[index]) for index in range(16)]))
    assert sqlite_count(state3, 'pim_tasks') == 16

    prune_state = tmp_path / 'prune'
    pruner = TaskStore(prune_state, clock=clock, max_tasks=3)
    for index in range(5):
        pruner.create_task(seed_snapshot('task-' + f'{index:032x}', 'plan-' + f'{index:032x}',
                                         stage='succeeded', item_status='succeeded'))
    assert sqlite_count(prune_state, 'pim_tasks') == 3


def test_third_party_revocation_visibility_and_provider_parity(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    fresh = make_artifact('fresh', '1.0')
    store = make_store(host, {'fresh': {'1.0': fresh}}, clock)
    api = make_api(host, store, clock)
    host.state.mkdir(parents=True, exist_ok=True)
    grant = {'plugin_id': 'helper_x', 'token': 'secret-token-123'}
    issue_authorization(host.state, 'helper_x', ['propose'], token=grant['token'])
    request = {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'}
    proposal = api.create_plan(request, grant=grant)
    assert proposal['status'] == 'pending', proposal
    # 权限撤销后重新检查
    revoke_authorization(host.state, 'helper_x')
    denied = api._host_apply_plan(proposal['plan_id'], proposal['confirmation'], 'revoked', ADMIN)
    assert denied == {'error': 'permission_denied'}
    issue_authorization(host.state, 'helper_x', ['propose'], token=grant['token'])
    approved = api._host_apply_plan(proposal['plan_id'], proposal['confirmation'], 'revoked', ADMIN)
    assert 'error' not in approved
    task_id = approved['task']['task_id']
    task, _ = wait_task(api, task_id)
    assert task['stage'] == 'succeeded'
    other = {'plugin_id': 'helper_y', 'token': 'secret-token-123'}
    assert api.get_task(task_id, grant=other) == {'error': 'permission_denied'}
    assert api.get_task(task_id, grant=grant)['task']['task_id'] == task_id
    assert api.cancel_task(task_id, grant=grant) == {'error': 'admin_required'}
    assert api.list_history(grant=grant)['total'] == 1
    assert api.list_history() == {'error': 'permission_denied'}
    api._invalidate()

    # 内置与外部提供方任务结果语义一致
    results = {}
    for provider in ('embedded', 'external'):
        base = tmp_path / provider
        base.mkdir()
        h = Host(base)
        h.plugins.mkdir(exist_ok=True)
        s = make_store(h, {'fresh': {'1.0': fresh}}, Clock())
        service = make_api(h, s, Clock(), provider=provider)
        gateway = create_gateway(h, embedded_factory=lambda: service)
        plan = gateway.create_plan(request, admin={'username': 'admin'})
        applied = gateway.apply_plan(plan['plan_id'], plan['confirmation'], 'same-key',
                                     admin={'username': 'admin'})
        assert 'error' not in applied
        task_id = applied['task']['task_id']
        for _ in range(200):
            page = gateway.get_task(task_id, admin={'username': 'admin'})
            if page['task']['stage'] in TERMINAL:
                break
            time.sleep(0.02)
        results[provider] = (applied, page)
        assert gateway.list_history(admin={'username': 'admin'})['total'] == 1
        service._invalidate()
    assert results['embedded'][0]['acceptance']['status'] == results['external'][0]['acceptance']['status']
    assert results['embedded'][1]['task']['stage'] == results['external'][1]['task']['stage'] == 'succeeded'
    assert results['embedded'][1]['task']['items'] == results['external'][1]['task']['items']


def test_contract_task_projection_drops_leaks_and_rejects_unknown_codes(tmp_path):
    snapshot = seed_snapshot('task-' + 'e' * 32, 'plan-' + 'f' * 32, stage='queued',
                             item_status='pending')
    snapshot.update({'path': 'C:/secret', 'download_url': 'https://evil', 'message': 'secret'})
    projected = normalize_task_result({'task': snapshot, 'events': [], 'after_seq': 0},
                                      'get_task', {'task_id': snapshot['task_id']})
    assert 'path' not in projected['task'] and 'message' not in projected['task']
    assert 'download_url' not in json.dumps(projected)
    with pytest.raises(ValueError):
        normalize_task_result({'error': 'unexpected_internal'}, 'get_task', {})
    with pytest.raises(ValueError):
        normalize_task_result({'task': {**snapshot, 'error': {'code': 'https://evil'}}},
                              'get_task', {'task_id': snapshot['task_id']})
    with pytest.raises(ValueError):
        normalize_task_result({'task': {**snapshot, 'stage': 'unknown'}},
                              'get_task', {'task_id': snapshot['task_id']})
    with pytest.raises(ValueError):
        normalize_task_result({'task': {**snapshot, 'executor': {'instance_id': 'x'}}},
                              'get_task', {'task_id': snapshot['task_id']})
    plan_id = 'plan-' + 'a' * 32
    acceptance = {
        'acceptance_id': 'acc-' + 'b' * 32, 'plan_id': plan_id, 'confirmation': 'c' * 64,
        'idempotency_key': 'k', 'status': 'accepted',
        'execution': {'status': 'queued', 'task_id': snapshot['task_id']},
        'initiator': {'kind': 'web_admin', 'username': 'admin'},
        'approver': {'kind': 'web_admin', 'username': 'admin'}, 'accepted_at': 1000,
    }
    apply_snapshot = {**seed_snapshot(snapshot['task_id'], plan_id, stage='queued',
                                      item_status='pending')}
    projected_apply = normalize_plan_result(
        {'acceptance': {**acceptance, 'message': 'leak'}, 'task': apply_snapshot},
        'apply_plan', {'plan_id': plan_id})
    assert projected_apply['acceptance']['execution']['task_id'] == snapshot['task_id']
    assert 'message' not in projected_apply['acceptance']


def test_validate_artifact_rejects_unsafe_archives_and_metadata_mismatch():
    good = make_artifact('demo', '1.0')
    info = validate_artifact(good, 'demo', '1.0', {})
    assert info['format'] == 'archive' and info['extension'] == '.mcdr'
    with pytest.raises(ExecError) as error:
        validate_artifact(good, 'other', '1.0')
    assert error.value.code == 'artifact_mismatch'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('../evil.py', 'x')
        archive.writestr('mcdreforged.plugin.json', json.dumps({'id': 'demo', 'version': '1.0'}))
    with pytest.raises(ExecError):
        validate_artifact(buffer.getvalue(), 'demo', '1.0')
    solo = b"PLUGIN_METADATA = {'id': 'solo', 'version': '1.0'}\n"
    assert validate_artifact(solo, 'solo', '1.0')['format'] == 'solo'


def make_archive(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for entry in entries:
            if isinstance(entry, zipfile.ZipInfo):
                archive.writestr(entry, b'')
                continue
            name, data = entry
            if '\\' in name:
                info = zipfile.ZipInfo('placeholder')
                info.filename = name
                archive.writestr(info, data)
            else:
                archive.writestr(name, data)
    return buffer.getvalue()


def test_validate_artifact_accepts_directory_entries_including_fastapi_shape():
    metadata = {'id': 'fastapi_mcdr', 'version': '2.1.0',
                'dependencies': {'mcdreforged': '>=2.3'}}
    data = make_archive([
        ('mcdreforged.plugin.json', json.dumps(metadata)),
        ('fastapi_mcdr/', b''),
        ('fastapi_mcdr/__init__.py', b'# fastapi_mcdr 2.1.0\n'),
        ('requirements.txt', b''),
    ])
    info = validate_artifact(data, 'fastapi_mcdr', '2.1.0', {'mcdreforged': '>=2.3'})
    assert info['format'] == 'archive' and info['extension'] == '.mcdr'
    assert info['metadata'] == metadata
    assert info['dependencies'] == {'mcdreforged': '>=2.3'}

    directory = zipfile.ZipInfo('pkg/')
    directory.external_attr = 0o040755 << 16
    nested = zipfile.ZipInfo('pkg/nested/')
    nested.external_attr = 0o040755 << 16
    data = make_archive([
        directory,
        nested,
        ('pkg/nested/__init__.py', b'x'),
        ('mcdreforged.plugin.json', json.dumps({'id': 'pkg', 'version': '1.0'})),
    ])
    assert validate_artifact(data, 'pkg', '1.0')['format'] == 'archive'


@pytest.mark.parametrize('entries', [
    [('../evil/', b'')],
    [('/abs/', b'')],
    [('a//b/', b'')],
    [('a//', b'')],
    [('C:/dir/', b'')],
    [('C:/dir/file.py', b'x')],
    [(r'C:\x/', b'')],
    [('dup/', b''), ('dup/', b'')],
    [('dup.py', b'x'), ('dup.py', b'x')],
    [('conflict', b'x'), ('conflict/', b'')],
    [('conflict/', b''), ('conflict', b'x')],
    [('parent', b'x'), ('parent/child/', b'')],
    [('parent/child/', b''), ('parent', b'x')],
])
def test_validate_artifact_rejects_unsafe_directory_entries(entries):
    data = make_archive([
        ('mcdreforged.plugin.json', json.dumps({'id': 'demo', 'version': '1.0'})),
        *entries,
    ])
    with pytest.raises(ExecError) as error:
        validate_artifact(data, 'demo', '1.0')
    assert error.value.code == 'invalid_artifact'


def test_validate_archive_entries_rejects_raw_backslash_names():
    for name in (r'a\b/', r'a\b', 'C:\\x'):
        info = SimpleNamespace(filename=name, file_size=0, external_attr=0)
        with pytest.raises(ExecError) as error:
            _validate_archive_entries([info])
        assert error.value.code == 'invalid_artifact'


def test_validate_artifact_rejects_symlink_and_oversized_archives(monkeypatch):
    link = zipfile.ZipInfo('link/')
    link.external_attr = 0o120777 << 16
    data = make_archive([
        link,
        ('mcdreforged.plugin.json', json.dumps({'id': 'demo', 'version': '1.0'})),
    ])
    with pytest.raises(ExecError) as error:
        validate_artifact(data, 'demo', '1.0')
    assert error.value.code == 'invalid_artifact'

    data = make_archive([
        ('mcdreforged.plugin.json', json.dumps({'id': 'demo', 'version': '1.0'})),
        ('pkg/', b''),
        ('pkg/data.bin', b'x' * 32),
    ])
    monkeypatch.setattr(executor_module, 'MAX_UNPACKED', 16)
    with pytest.raises(ExecError) as error:
        validate_artifact(data, 'demo', '1.0')
    assert error.value.code == 'invalid_artifact'

    monkeypatch.setattr(executor_module, 'MAX_UNPACKED', 256 << 20)
    monkeypatch.setattr(executor_module, 'MAX_ARCHIVE_ENTRIES', 2)
    with pytest.raises(ExecError) as error:
        validate_artifact(data, 'demo', '1.0')
    assert error.value.code == 'invalid_artifact'


def test_install_and_update_with_directory_entries_and_reject_unsafe_archive(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    deps = {'mcdreforged': '>=2.3'}
    v210 = make_archive([
        ('mcdreforged.plugin.json', json.dumps({
            'id': 'fastapi_mcdr', 'version': '2.1.0', 'dependencies': deps})),
        ('fastapi_mcdr/', b''),
        ('fastapi_mcdr/__init__.py', b'# fastapi_mcdr 2.1.0\n'),
        ('requirements.txt', b''),
    ])
    v220 = make_archive([
        ('mcdreforged.plugin.json', json.dumps({
            'id': 'fastapi_mcdr', 'version': '2.2.0', 'dependencies': deps})),
        ('fastapi_mcdr/', b''),
        ('fastapi_mcdr/__init__.py', b'# fastapi_mcdr 2.2.0\n'),
    ])
    unsafe = make_archive([
        ('mcdreforged.plugin.json', json.dumps({'id': 'evil_dir', 'version': '1.0'})),
        ('../escape/', b''),
    ])
    artifacts = {'fastapi_mcdr': {'2.1.0': v210, '2.2.0': v220},
                 'evil_dir': {'1.0': unsafe}}
    store = make_store(host, artifacts, clock,
                       deps_map={('fastapi_mcdr', '2.1.0'): deps,
                                 ('fastapi_mcdr', '2.2.0'): deps})
    api = make_api(host, store, clock)

    plan = create_plan(api, {'action': 'install', 'plugin_id': 'fastapi_mcdr',
                             'repo_id': 'official', 'version': '2.1.0'})
    assert plan['status'] == 'pending', plan['blocked']
    applied = apply_plan(api, plan, key='dir-install-1')
    task, events = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', (task, events)
    assert (host.plugins / 'fastapi_mcdr.mcdr').read_bytes() == v210
    assert host.loaded['fastapi_mcdr']['version'] == '2.1.0'
    assert read_metadata(host.plugins / 'fastapi_mcdr.mcdr')['id'] == 'fastapi_mcdr'
    rows = inventory(host, api._provenance)
    row = next(row for row in rows if row['plugin_id'] == 'fastapi_mcdr')
    assert row['repo_id'] == 'official' and row['format'] == 'archive'

    plan = create_plan(api, {'action': 'update', 'plugin_id': 'fastapi_mcdr',
                             'repo_id': 'official'})
    assert plan['file_actions'][0]['action'] == 'replace'
    applied = apply_plan(api, plan, key='dir-update-1')
    task, events = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', (task, events)
    assert (host.plugins / 'fastapi_mcdr.mcdr').read_bytes() == v220
    assert host.loaded['fastapi_mcdr']['version'] == '2.2.0'

    before = snapshot_plugins(host)
    loaded_before = dict(host.loaded)
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'evil_dir',
                             'repo_id': 'official'})
    assert plan['status'] == 'pending', plan['blocked']
    applied = apply_plan(api, plan, key='dir-install-2')
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'failed', task
    assert task['error']['code'] == 'invalid_artifact'
    assert task['items'][0]['status'] == 'failed'
    assert task['items'][0]['error']['code'] == 'invalid_artifact'
    assert snapshot_plugins(host) == before and host.loaded == loaded_before
    assert not (host.plugins / 'evil_dir.mcdr').exists()
    api._invalidate()


def _authorization_file(host, plugin_id='helper_x', token='secret-token-123'):
    host.state.mkdir(parents=True, exist_ok=True)
    try:
        revoke_authorization(host.state, plugin_id)
    except PlanError:
        pass
    issue_authorization(host.state, plugin_id, ['propose'], token=token)
    return {'plugin_id': plugin_id, 'token': token}


def test_task_events_long_poll_subscriptions_reload_and_visibility(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    fresh = make_artifact('fresh', '1.0')
    store = make_store(host, {'fresh': {'1.0': fresh}}, clock)
    api = make_api(host, store, clock)
    api._start_worker = lambda: None
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    applied = apply_plan(api, plan, key='events-1')
    task_id = applied['task']['task_id']
    assert applied['task']['stage'] == 'queued'

    # 初始事件与按序号续查
    first = api._host_wait_task_events(task_id, after_seq=0, wait=0.0, admin=ADMIN)
    assert 'error' not in first and first['state'] == 'events'
    assert [event['code'] for event in first['events']] == ['queued']
    tail = api._host_wait_task_events(task_id, after_seq=1, wait=0.05, admin=ADMIN)
    assert tail['state'] == 'timeout' and tail['events'] == []

    # 阻塞等待在有新事件时立即唤醒
    result = {}
    def waiter():
        started = time.monotonic()
        result['data'] = api._host_wait_task_events(task_id, after_seq=1, wait=3.0, admin=ADMIN)
        result['elapsed'] = time.monotonic() - started
    thread = threading.Thread(target=waiter)
    thread.start()
    time.sleep(0.15)
    api._tasks.update_task(task_id, lambda task: {'stage': 'preparing'}, now=1001,
                           event={'code': 'preparing', 'stage': 'preparing'})
    thread.join(3.0)
    assert not thread.is_alive()
    assert result['data']['state'] == 'events' and result['elapsed'] < 2.0
    assert result['data']['events'][-1]['code'] == 'preparing'

    # stop_event 提前结束等待
    stop = threading.Event()
    stop.set()
    started = time.monotonic()
    stopped = api._host_wait_task_events(task_id, after_seq=2, wait=5.0, admin=ADMIN,
                                         stop_event=stop)
    assert stopped['state'] == 'timeout' and time.monotonic() - started < 1.0

    # 取消进入终态后立即结束
    cancelled = api._host_cancel_task(task_id, ADMIN)
    assert cancelled['task']['stage'] == 'preparing'
    assert api._tasks.checkpoint_cancel(task_id, 1004)['stage'] == 'cancelled'
    terminal = api._host_wait_task_events(task_id, after_seq=2, wait=1.0, admin=ADMIN)
    assert terminal['state'] == 'terminal' and terminal['task']['stage'] == 'cancelled'

    # 参数与权限校验
    assert api._host_wait_task_events(task_id, wait=26, admin=ADMIN) == {'error': 'invalid_request'}
    assert api._host_wait_task_events('task-' + '0' * 32, admin=ADMIN) == {'error': 'task_not_found'}
    assert api._host_wait_task_events(task_id, admin={'username': 'admin', 'admin': False}) == {
        'error': 'permission_denied'}
    assert api._host_wait_task_events(task_id, admin=ADMIN, server_id='other') == {
        'error': 'cross_server'}
    assert api._host_wait_task_events(task_id, admin={'username': 'other', 'admin': True}) == {
        'error': 'cross_subject'}

    # 第三方订阅：可释放、按授权校验、服务重载后旧句柄明确失效
    grant = _authorization_file(host)
    proposal = api.create_plan({'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'},
                               grant=grant)
    assert proposal['status'] == 'pending', proposal
    approved = api._host_apply_plan(proposal['plan_id'], proposal['confirmation'], 'events-plugin',
                                    ADMIN, provider='embedded')
    plugin_task = approved['task']['task_id']
    api._start_worker = lambda: None
    subscription = api.subscribe(plugin_task, after_seq=0, grant=grant)
    assert subscription['subscription_id'].startswith('sub-')
    assert subscription['task']['task_id'] == plugin_task
    assert [event['code'] for event in subscription['events']] == ['queued']
    sub_id = subscription['subscription_id']
    timeout = api.poll_subscription(sub_id, wait=0.05, grant=grant)
    assert timeout['state'] == 'timeout' and timeout['events'] == []
    api._tasks.update_task(plugin_task, lambda task: {'stage': 'preparing'}, now=1002,
                           event={'code': 'preparing', 'stage': 'preparing'})
    polled = api.poll_subscription(sub_id, wait=1.0, grant=grant)
    assert polled['state'] == 'events' and polled['events'][-1]['code'] == 'preparing'
    assert api.poll_subscription(sub_id, wait=0.0, grant=None) == {'error': 'permission_denied'}
    other = {'plugin_id': 'helper_y', 'token': 'secret-token-123'}
    assert api.poll_subscription(sub_id, grant=other)['error'] in ('permission_denied',
                                                                  'authorization_conflict')
    assert api.subscribe(plugin_task, grant=None) == {'error': 'permission_denied'}
    assert api.wait_task_events(plugin_task, after_seq=0, wait=0.0, grant=grant)['task']['task_id'] == plugin_task
    # 其他插件任务对第三方不可见
    other_plan = create_plan(api, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    other_apply = apply_plan(api, other_plan, key='events-admin')
    assert api.wait_task_events(other_apply['task']['task_id'], wait=0.0, grant=grant) == {
        'error': 'permission_denied'}
    assert api.subscribe(other_apply['task']['task_id'], grant=grant) == {'error': 'permission_denied'}
    released = api.unsubscribe(sub_id, grant=grant)
    assert released == {'subscription_id': sub_id, 'released': True}
    assert api.unsubscribe(sub_id, grant=grant) == {'error': 'subscription_invalid'}
    assert api.poll_subscription(sub_id, grant=grant) == {'error': 'subscription_invalid'}
    # 重载后旧服务句柄明确报错；新服务不识别旧订阅，不重放
    second = api.subscribe(plugin_task, after_seq=0, grant=grant)
    api._invalidate()
    assert api.poll_subscription(second['subscription_id'], grant=grant) == {'error': 'service_reloaded'}
    assert api.unsubscribe(second['subscription_id'], grant=grant) == {'error': 'service_reloaded'}
    reloaded = make_api(host, store, clock)
    reloaded._ensure_engine()
    assert reloaded.poll_subscription(second['subscription_id'], grant=grant) == {
        'error': 'subscription_invalid'}
    assert reloaded.unsubscribe(second['subscription_id'], grant=grant) == {
        'error': 'subscription_invalid'}
    # 授权撤销后订阅与长轮询明确拒绝
    third = reloaded.subscribe(plugin_task, after_seq=0, grant=grant)
    assert third['subscription_id'].startswith('sub-')
    revoke_authorization(host.state, 'helper_x')
    assert reloaded.poll_subscription(third['subscription_id'], wait=0.0, grant=grant) == {
        'error': 'permission_denied'}
    assert reloaded.wait_task_events(plugin_task, wait=0.0, grant=grant) == {
        'error': 'permission_denied'}
    reloaded._invalidate()


def test_clear_history_keeps_active_recovery_and_scopes_visibility(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    api = make_api(host, make_store(host, {}, clock), clock)
    api._ensure_engine()
    store = TaskStore(host.state, clock=clock)
    counter = [0]

    def add(stage, *, username='admin', server_id='local'):
        counter[0] += 1
        task_id = 'task-' + f'{counter[0]:032x}'
        plan_id = 'plan-' + f'{counter[0]:032x}'
        snapshot = seed_snapshot(task_id, plan_id, stage=stage, server_id=server_id,
                                 instance_id=api._instance_id)
        snapshot['initiator'] = {'kind': 'web_admin', 'username': username}
        snapshot['approver'] = {'kind': 'web_admin', 'username': username}
        snapshot['finished_at'] = 1001 if stage in TERMINAL else None
        snapshot['updated_at'] = 1001
        store.create_task(snapshot, event={'code': 'queued', 'at': 1000, 'stage': 'queued'})
        return task_id, plan_id

    success_id, success_plan = add('succeeded')
    failed_id, failed_plan = add('failed')
    recovery_id, recovery_plan = add('recovery_required')
    active_id, active_plan = add('applying')
    other_user_id, other_user_plan = add('succeeded', username='other')
    other_server_id, other_server_plan = add('succeeded', server_id='server-b')
    blocked_commit_id, blocked_commit_plan = add('failed')
    tx_success = 'tx-' + '1' * 32
    tx_failed = 'tx-' + '2' * 32
    tx_recovery = 'tx-' + '3' * 32
    tx_blocked = 'tx-' + '4' * 32
    for task_id, plan_id, tx_id, state in (
        (success_id, success_plan, tx_success, 'committed'),
        (failed_id, failed_plan, tx_failed, 'rolled_back'),
        (recovery_id, recovery_plan, tx_recovery, 'recovery_required'),
        (blocked_commit_id, blocked_commit_plan, tx_blocked, 'committed'),
    ):
        seed_transaction(host, task_id, plan_id, tx_id, entries=[], runtime=[],
                         stop_order=[], start_order=[], original_loaded={}, state=state)

    assert api._host_clear_history({'username': 'admin', 'admin': False}) == {
        'error': 'permission_denied'}
    assert api.clear_history() == {'error': 'permission_denied'}
    assert api._host_clear_history(ADMIN) == {'cleared': 2, 'remaining': 3}

    fresh = TaskStore(host.state, clock=clock)
    assert fresh.get_task(success_id) is None
    assert fresh.get_task(failed_id) is None
    assert fresh.get_events(success_id) == [] and fresh.get_events(failed_id) == []
    assert fresh.get_task(recovery_id) is not None
    assert fresh.get_task(active_id) is not None
    assert fresh.get_task(blocked_commit_id) is not None
    assert fresh.get_task(other_user_id) is not None
    assert fresh.get_task(other_server_id) is not None
    assert fresh.get_transaction(tx_success) is None
    assert fresh.get_transaction(tx_failed) is None
    assert fresh.get_transaction(tx_recovery) is not None
    assert fresh.get_transaction(tx_blocked) is not None

    assert api._host_clear_history({'username': 'other', 'admin': True}) == {
        'cleared': 1, 'remaining': 0}
    assert api._host_clear_history(ADMIN, server_id='server-b') == {
        'cleared': 1, 'remaining': 0}

    with pytest.raises(TaskStoreError) as error:
        fresh.clear_history(['bad'])
    assert error.value.code == 'invalid_request'
    assert normalize_task_result({'cleared': 2, 'remaining': 1}, 'clear_history', {}) == {
        'cleared': 2, 'remaining': 1}
    with pytest.raises(ValueError):
        normalize_task_result({'cleared': -1, 'remaining': 0}, 'clear_history', {})
    api._invalidate()


def test_http_old_task_route_and_missing_external_capability(tmp_path):
    from guguwebui.dependencies.auth import get_current_admin
    from guguwebui.routers.plugin_management_router import router as plugin_router
    from guguwebui.services.plugin_service import PluginService

    host = Host(tmp_path)
    clock = Clock()
    fresh = make_artifact('fresh', '1.0')
    store = make_store(host, {'fresh': {'1.0': fresh}}, clock)
    api = make_api(host, store, clock)
    api._start_worker = lambda: None
    gateway = create_gateway(host, embedded_factory=lambda: api)
    app = FastAPI()
    app.add_exception_handler(BusinessException, business_exception_handler)
    app.state.config_service = SimpleNamespace(get_config=lambda: {
        'super_admin_account': 'admin', 'disable_other_admin': True,
        'mcdr_plugins_url': MCDR_OFFICIAL_CATALOGUE_URL, 'repositories': [],
    })
    app.state.pim_gateway = gateway
    app.state.plugin_service = PluginService(
        host, config_service=app.state.config_service, gateway=gateway)
    app.dependency_overrides[get_current_user] = lambda: {'username': 'admin'}
    app.dependency_overrides[get_current_admin] = lambda: {'username': 'admin'}
    app.include_router(plugin_router, prefix='/api')
    app.include_router(pim_router, prefix='/api')
    plan = api._host_create_plan(
        {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'}, ADMIN,
        server_id='server-a')
    applied = api._host_apply_plan(
        plan['plan_id'], plan['confirmation'], 'legacy-http-task', ADMIN,
        server_id='server-a')
    task_id = applied['task']['task_id']
    with TestClient(app) as client:
        url = '/api/pim/tasks/' + task_id
        page = client.get(url + '?serverId=server-a')
        assert page.status_code == 200, page.text
        info = page.json()['data']['task_info']
        assert info['id'] == task_id and info['plugin_id'] == 'fresh'
        assert info['status'] == 'running' and info['stage'] == 'queued'
        assert info['all_messages']
        assert client.get(url + '?foo=1').status_code == 422
        assert client.get(url + '?serverId=a&serverId=b').status_code == 422
        assert client.get(url + '?serverId=bad/value').status_code == 422
        assert client.get('/api/pim/tasks/task-' + '0' * 32).status_code == 404
        assert client.get(url.replace('server-a', 'server-b')).status_code == 403

    class OldExternal:
        def get_api(self, major=2):
            return self

        def describe(self):
            return {'api_version': '2.0', 'instance_id': 'old', 'status': 'ready',
                    'capabilities': ['list_installed']}

        def list_installed(self, offset=0, limit=None):
            return []

    host.external = SimpleNamespace(get_api=lambda major: OldExternal())
    old_gateway = create_gateway(host, embedded_factory=lambda: pytest.fail('unexpected embedded'))
    old_app = FastAPI()
    old_app.add_exception_handler(BusinessException, business_exception_handler)
    old_app.state.config_service = SimpleNamespace(get_config=lambda: {
        'super_admin_account': 'admin', 'disable_other_admin': True})
    old_app.state.pim_gateway = old_gateway
    old_app.state.plugin_service = PluginService(
        host, config_service=old_app.state.config_service, gateway=old_gateway)
    old_app.dependency_overrides[get_current_user] = lambda: {'username': 'admin'}
    old_app.dependency_overrides[get_current_admin] = lambda: {'username': 'admin'}
    old_app.include_router(pim_router, prefix='/api')
    with TestClient(old_app) as client:
        missing = client.get('/api/pim/tasks/' + task_id)
        assert missing.status_code == 503 and missing.json()['code'] == 'pim_unavailable'
    api._invalidate()


def test_recovery_diagnostics_and_controlled_resolution(tmp_path):
    # 不确定状态：用户修改导致无法自动恢复，保留备份并暂停新变更
    base = tmp_path / 'uncertain'
    base.mkdir()
    host = Host(base)
    host.plugins.mkdir(exist_ok=True)
    task_id, tx_id, core1, core2, backup = partial_replace_setup(
        host, base, target_bytes=b'user-modified-content', loaded_version='2.0')
    fresh = make_artifact('fresh', '1.0')
    store = make_store(host, {'core': {'1.0': core1, '2.0': core2}, 'fresh': {'1.0': fresh}},
                       Clock())
    api = make_api(host, store, Clock())
    api._ensure_engine()
    assert api._tasks.get_task(task_id)['stage'] == 'recovery_required'
    snapshot = api._host_get_recovery(ADMIN, server_id='local', generation=7, provider='embedded')
    assert snapshot['required'] is True and snapshot['hidden'] == 0
    assert len(snapshot['items']) == 1
    item = snapshot['items'][0]
    assert item['recovery_id'] == task_id and item['kind'] == 'task'
    assert item['transaction_id'] == tx_id and item['classification'] == 'uncertain'
    assert item['actions'] == ['mark_resolved']
    assert item['entries'][0]['file_state'] == 'uncertain'
    assert item['entries'][0]['backup']['present'] is True
    assert item['entries'][0]['backup']['matches'] is True
    assert item['entries'][0]['backup']['location'].startswith('quarantine/')
    assert item['entries'][0]['current_fingerprint'] == hashlib.sha256(
        b'user-modified-content').hexdigest()
    assert item['backup_summary']['count'] == 1 and item['backup_summary']['matched'] == 1
    assert any(entry['reason'] == 'file_state' for entry in item['uncertain_items'])
    assert 'do_not_assume_success' in item['instructions']
    assert 'do_not_assume_success' in snapshot['instructions']
    assert len(item['confirmation']) == 64
    serialized = json.dumps(snapshot)
    assert str(base) not in serialized and 'user-modified-content' not in serialized
    assert str(host.plugins) not in serialized
    assert backup.is_file() and backup.read_bytes() == core1
    assert backup.parent == host.state / 'quarantine' / tx_id

    # 恢复暂停期间拒绝新变更
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    assert plan['status'] == 'pending', plan
    assert apply_plan(api, plan, key='paused') == {'error': 'recovery_required'}

    # 受控动作校验：管理员、确认摘要、代次、动作范围、幂等
    assert api._host_resolve_recovery(task_id, 'mark_resolved', item['confirmation'], 'r1',
                                      {'username': 'admin', 'admin': False}) == {
        'error': 'permission_denied'}
    assert api._host_resolve_recovery(task_id, 'mark_resolved', '0' * 64, 'r1', ADMIN,
                                      generation=7, provider='embedded') == {
        'error': 'recovery_confirmation_mismatch'}
    assert api._host_resolve_recovery(task_id, 'cleanup_only', item['confirmation'], 'r1', ADMIN,
                                      generation=7, provider='embedded') == {
        'error': 'recovery_action_not_allowed'}
    assert api._host_resolve_recovery(task_id, 'cancel_unchanged', item['confirmation'], 'r1',
                                      ADMIN, generation=7, provider='embedded') == {
        'error': 'recovery_action_not_allowed'}
    assert api._host_resolve_recovery(task_id, 'mark_resolved', item['confirmation'], 'r1', ADMIN,
                                      generation=8, provider='embedded') == {
        'error': 'recovery_confirmation_mismatch'}
    assert api._host_resolve_recovery(task_id, 'mark_resolved', item['confirmation'], 'r1', ADMIN,
                                      generation=7, provider='embedded', server_id='other') == {
        'error': 'cross_server'}
    assert api._host_resolve_recovery('task-' + '0' * 32, 'mark_resolved',
                                      item['confirmation'], 'r1', ADMIN,
                                      generation=7, provider='embedded') == {
        'error': 'recovery_not_found'}
    assert api._host_get_recovery({'username': 'admin', 'admin': True}, server_id='local',
                                  generation=7, provider='embedded')['required'] is True

    # 明确核对后标记已解决：保留证据、不伪造成功、可幂等重放、恢复新变更
    before_error = api._tasks.get_task(task_id)['error']
    assert before_error and before_error['code'] in ('recovery_required', 'rollback_failed')
    resolved = api._host_resolve_recovery(task_id, 'mark_resolved', item['confirmation'], 'r1',
                                          ADMIN, generation=7, provider='embedded')
    assert resolved['resolved'] is True and resolved['required'] is False
    assert resolved['task']['stage'] == 'failed'
    assert resolved['task']['recovery']['state'] == 'resolved'
    assert resolved['task']['error'] == before_error
    assert api._tasks.get_transaction(tx_id)['state'] == 'resolved'
    assert backup.is_file() and backup.read_bytes() == core1
    assert backup.parent.is_dir()
    assert (host.plugins / 'core.mcdr').read_bytes() == b'user-modified-content'
    assert api._tasks.has_recovery_required() is False
    after = api._host_get_recovery(ADMIN, server_id='local', generation=7, provider='embedded')
    assert after['required'] is False and after['items'] == []
    replay = api._host_resolve_recovery(task_id, 'mark_resolved', item['confirmation'], 'r1',
                                        ADMIN, generation=7, provider='embedded')
    assert replay['resolved'] is True and replay['task']['task_id'] == task_id
    assert api._host_resolve_recovery(task_id, 'mark_resolved', item['confirmation'], 'r1',
                                      ADMIN, generation=7, provider='embedded',
                                      server_id='other') == {'error': 'idempotency_conflict'}
    assert api._host_resolve_recovery(task_id, 'mark_resolved', item['confirmation'], 'r1',
                                      ADMIN, generation=7, provider='embedded') == replay
    conflict = api._host_resolve_recovery(task_id, 'mark_resolved', 'a' * 64, 'r1', ADMIN,
                                          generation=7, provider='embedded')
    assert conflict == {'error': 'idempotency_conflict'}
    assert api._host_resolve_recovery(task_id, 'mark_resolved', item['confirmation'], 'r2',
                                      ADMIN, generation=7, provider='embedded') == {
        'error': 'recovery_not_required'}
    plan2 = create_plan(api, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    assert plan2['status'] == 'pending'
    applied = apply_plan(api, plan2, key='after-recovery')
    assert 'error' not in applied
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded'
    api._invalidate()

    # 未变更现场可取消：只清理暂存，不丢证据
    base_cancel = tmp_path / 'cancel'
    base_cancel.mkdir()
    host_cancel = Host(base_cancel)
    host_cancel.plugins.mkdir(exist_ok=True)
    core1_expected = make_artifact('core', '1.0')
    task_id_c, tx_id_c, core1_c, core2_c, backup_c = partial_replace_setup(
        host_cancel, base_cancel, target_bytes=core1_expected, loaded_version='1.0',
        tx_state='recovery_required', task_stage='recovery_required')
    assert core1_c == core1_expected
    store_c = make_store(host_cancel, {'core': {'1.0': core1_c, '2.0': core2_c}}, Clock())
    api_c = make_api(host_cancel, store_c, Clock())
    api_c._ensure_engine()
    snap_c = api_c._host_get_recovery(ADMIN, server_id='local', generation=1, provider='embedded')
    item_c = snap_c['items'][0]
    assert item_c['classification'] == 'unchanged_cancellable'
    assert item_c['actions'] == ['cancel_unchanged', 'mark_resolved']
    assert item_c['entries'][0]['file_state'] == 'before'
    assert 'safe_to_cancel_unchanged' in item_c['instructions']
    resolved_c = api_c._host_resolve_recovery(task_id_c, 'cancel_unchanged',
                                              item_c['confirmation'], 'cancel-1', ADMIN,
                                              generation=1, provider='embedded')
    assert resolved_c['task']['stage'] == 'cancelled'
    assert resolved_c['task']['recovery']['state'] == 'resolved'
    assert api_c._tasks.get_transaction(tx_id_c)['state'] == 'cancelled'
    assert backup_c.is_file() and backup_c.read_bytes() == core1_c
    assert api_c._tasks.has_recovery_required() is False
    api_c._invalidate()

    # 已提交仅收尾：核对文件与加载状态后清理暂存，不重复安装，保留备份
    base_clean = tmp_path / 'cleanup'
    base_clean.mkdir()
    host_clean = Host(base_clean)
    host_clean.plugins.mkdir(exist_ok=True)
    task_id_k, tx_id_k, core1_k, core2_k, backup_k = partial_replace_setup(
        host_clean, base_clean, tx_state='committed', task_stage='recovery_required')
    store_k = make_store(host_clean, {'core': {'1.0': core1_k, '2.0': core2_k}}, Clock())
    api_k = make_api(host_clean, store_k, Clock())
    api_k._ensure_engine()
    snap_k = api_k._host_get_recovery(ADMIN, server_id='local', generation=2, provider='embedded')
    item_k = snap_k['items'][0]
    assert item_k['classification'] == 'committed_cleanup'
    assert item_k['actions'] == ['cleanup_only', 'mark_resolved']
    assert 'cleanup_only_after_verify' in item_k['instructions']
    resolved_k = api_k._host_resolve_recovery(task_id_k, 'cleanup_only', item_k['confirmation'],
                                              'clean-1', ADMIN, generation=2, provider='embedded')
    assert resolved_k['task']['stage'] == 'succeeded'
    assert resolved_k['task']['recovery']['state'] == 'resolved'
    assert api_k._tasks.get_transaction(tx_id_k)['state'] == 'committed'
    assert backup_k.is_file() and backup_k.read_bytes() == core1_k
    assert (host_clean.plugins / 'core.mcdr').read_bytes() == core2_k
    assert api_k._tasks.has_recovery_required() is False
    api_k._invalidate()

    # 无事务的应急恢复：标记已解决时生成受控解决记录，不伪造成功
    base_none = tmp_path / 'none'
    base_none.mkdir()
    host_none = Host(base_none)
    host_none.plugins.mkdir(exist_ok=True)
    task_none = 'task-' + '9' * 32
    TaskStore(host_none.state, clock=lambda: 1000).create_task(
        seed_snapshot(task_none, 'plan-' + '8' * 32, stage='recovery_required', item_status='pending'))
    store_none = make_store(host_none, {}, Clock())
    api_none = make_api(host_none, store_none, Clock())
    api_none._ensure_engine()
    snap_none = api_none._host_get_recovery(ADMIN, server_id='local', generation=3,
                                            provider='embedded')
    item_none = snap_none['items'][0]
    assert item_none['classification'] == 'no_transaction'
    assert item_none['actions'] == ['mark_resolved']
    resolved_none = api_none._host_resolve_recovery(
        task_none, 'mark_resolved', item_none['confirmation'], 'none-1', ADMIN,
        generation=3, provider='embedded')
    assert resolved_none['task']['stage'] == 'failed'
    assert resolved_none['task']['recovery']['state'] == 'resolved'
    assert resolved_none['task']['error']['code'] == 'recovery_required'
    assert api_none._tasks.has_recovery_required() is False
    api_none._invalidate()


def test_committed_transaction_without_task_cleanup_only_is_removed_from_recovery(tmp_path):
    host = Host(tmp_path)
    host.plugins.mkdir(exist_ok=True)
    tx_id = 'tx-' + '4' * 32
    seed_transaction(host, 'task-' + '5' * 32, 'plan-' + '6' * 32, tx_id, entries=[], runtime=[],
                     stop_order=[], start_order=[], original_loaded={}, state='committed')
    store = make_store(host, {}, Clock())
    api = make_api(host, store, Clock())
    api._ensure_engine()
    snapshot = api._host_get_recovery(ADMIN, server_id='local', generation=1, provider='embedded')
    assert [item['recovery_id'] for item in snapshot['items']] == [tx_id]
    item = snapshot['items'][0]
    assert item['classification'] == 'committed_cleanup'
    assert item['actions'] == ['cleanup_only', 'mark_resolved']
    resolved = api._host_resolve_recovery(tx_id, 'cleanup_only', item['confirmation'], 'tx-clean-1',
                                          ADMIN, generation=1, provider='embedded')
    assert resolved['resolved'] is True and resolved['required'] is False
    assert api._tasks.get_transaction(tx_id)['state'] == 'resolved'
    after = api._host_get_recovery(ADMIN, server_id='local', generation=1, provider='embedded')
    assert after['required'] is False and after['items'] == []
    api._invalidate()


def test_authorization_and_protection_management_domain(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    fresh = make_artifact('fresh', '1.0')
    store = make_store(host, {'fresh': {'1.0': fresh}}, clock)
    api = make_api(host, store, clock)
    assert api._host_list_authorizations(ADMIN) == {'items': []}
    issued = api._host_issue_authorization('helper_x', ['propose'], ADMIN)
    assert 'error' not in issued
    token = issued['token']
    assert isinstance(token, str) and len(token) >= 16
    assert issued['authorization'] == {'plugin_id': 'helper_x', 'permissions': ['propose']}
    assert issued['items'] == [{'plugin_id': 'helper_x', 'permissions': ['propose']}]
    digest = hashlib.sha256(token.encode()).hexdigest()
    assert token not in json.dumps(issued['items']) and digest not in json.dumps(issued)
    stored = sqlite_rows(host.state,
                         'SELECT plugin_id, token_sha256, permissions_json FROM pim_authorizations')
    assert stored == [('helper_x', digest, '["propose"]')]
    assert token.encode() not in database_path(host.state).read_bytes()
    listed = api._host_list_authorizations(ADMIN)
    assert listed == {'items': [{'plugin_id': 'helper_x', 'permissions': ['propose']}]}
    assert digest not in json.dumps(listed)
    assert api._host_issue_authorization('helper_x', ['propose'], ADMIN) == {
        'error': 'authorization_conflict'}
    assert api._host_issue_authorization('Bad-ID', ['propose'], ADMIN) == {
        'error': 'authorization_invalid'}
    assert api._host_issue_authorization('helper_y', ['admin'], ADMIN) == {
        'error': 'authorization_invalid'}
    assert api._host_issue_authorization('helper_y', [], ADMIN) == {'error': 'authorization_invalid'}
    assert api._host_issue_authorization('helper_y', ['propose'], {'username': 'admin', 'admin': False}) == {
        'error': 'permission_denied'}

    # 签发令牌可生成提案；撤销后重新拒绝，已有计划也无法提交
    grant = {'plugin_id': 'helper_x', 'token': token}
    proposal = api.create_plan({'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'},
                               grant=grant)
    assert proposal['status'] == 'pending', proposal
    assert api.create_plan({'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'},
                           grant={'plugin_id': 'helper_x', 'token': 'wrong-token-123'}) == {
        'error': 'permission_denied'}
    revoked = api._host_revoke_authorization('helper_x', ADMIN)
    assert revoked['items'] == [] and revoked['plugin_id'] == 'helper_x' and revoked['revoked'] is True
    assert api._host_revoke_authorization('helper_x', ADMIN) == {'error': 'authorization_not_found'}
    assert api.create_plan({'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'},
                           grant=grant) == {'error': 'permission_denied'}
    assert api._host_apply_plan(proposal['plan_id'], proposal['confirmation'], 'revoked-key',
                                ADMIN, provider='embedded') == {'error': 'permission_denied'}
    # 第三方不能管理授权与保护项
    assert api.list_authorizations(grant=grant) == {'error': 'permission_denied'}
    assert api.issue_authorization('helper_z', ['propose'], grant=grant) == {
        'error': 'permission_denied'}
    assert api.get_recovery(grant=grant) == {'error': 'permission_denied'}

    # 损坏数据明确报错且不覆盖
    issue_authorization(host.state, 'helper_x', ['propose'], token='b' * 32)
    sqlite_exec(host.state, "UPDATE pim_authorizations SET permissions_json='{broken' "
                            "WHERE plugin_id='helper_x'")
    assert api._host_list_authorizations(ADMIN) == {'error': 'policy_invalid'}
    assert api._host_issue_authorization('helper_z', ['propose'], ADMIN) == {
        'error': 'policy_invalid'}
    assert sqlite_value(host.state, "SELECT permissions_json FROM pim_authorizations "
                                    "WHERE plugin_id='helper_x'") == '{broken'

    # 保护项管理
    protection = api._host_get_protection(ADMIN)
    assert protection['items'] == []
    assert set(protection['defaults']) == {'guguwebui', 'pim_helper'}
    assert set(protection['environment']) == {'python', 'mcdreforged'}
    added = api._host_add_protection('demo', ADMIN)
    assert added['items'] == ['demo'] and added['added'] == 'demo'
    assert api._host_add_protection('demo', ADMIN) == {'error': 'protection_conflict'}
    assert api._host_add_protection('guguwebui', ADMIN) == {'error': 'protection_conflict'}
    assert api._host_add_protection('Bad-ID', ADMIN) == {'error': 'protection_conflict'}
    blocked = create_plan(api, {'action': 'install', 'plugin_id': 'demo', 'repo_id': 'official'})
    assert blocked['status'] == 'blocked'
    assert any(item['code'] == 'protected_object' for item in blocked['blocked'])
    removed = api._host_remove_protection('demo', ADMIN)
    assert removed['items'] == [] and removed['removed'] == 'demo'
    assert api._host_remove_protection('demo', ADMIN) == {'error': 'protection_not_found'}
    assert api._host_remove_protection('guguwebui', ADMIN) == {'error': 'protection_not_found'}
    sqlite_exec(host.state, "INSERT INTO pim_protection(plugin_id) VALUES('Bad-ID')")
    assert api._host_get_protection(ADMIN) == {'error': 'policy_invalid'}
    assert api._host_add_protection('demo', ADMIN) == {'error': 'policy_invalid'}

    # 内置/外部提供方结果一致；旧外部缺能力明确报错
    api._invalidate()
    for provider in ('embedded', 'external'):
        base = tmp_path / ('provider-' + provider)
        base.mkdir()
        h = Host(base)
        h.plugins.mkdir(exist_ok=True)
        s = make_store(h, {'fresh': {'1.0': fresh}}, Clock())
        service = make_api(h, s, Clock(), provider=provider)
        gateway = create_gateway(h, embedded_factory=lambda: service)
        result = gateway.issue_authorization('helper_p', ['propose'],
                                             admin={'username': 'admin'})
        assert result['authorization']['plugin_id'] == 'helper_p' and len(result['token']) >= 16
        assert gateway.list_authorizations(admin={'username': 'admin'})['items'] == [
            {'plugin_id': 'helper_p', 'permissions': ['propose']}]
        assert gateway.get_protection(admin={'username': 'admin'})['items'] == []
        assert gateway.add_protection('demo', admin={'username': 'admin'})['items'] == ['demo']
        assert gateway.remove_protection('demo', admin={'username': 'admin'})['items'] == []
        assert gateway.revoke_authorization('helper_p', admin={'username': 'admin'})['items'] == []
        service._invalidate()

    class OldExternal:
        def get_api(self, major=2):
            return self

        def describe(self):
            return {'api_version': '2.0', 'instance_id': 'old', 'status': 'ready',
                    'capabilities': ['list_installed']}

        def list_installed(self, offset=0, limit=None):
            return []

    host.external = SimpleNamespace(get_api=lambda major: OldExternal())
    old_gateway = create_gateway(host, embedded_factory=lambda: pytest.fail('unexpected embedded'))
    for call in (
        lambda: old_gateway.list_authorizations(admin={'username': 'admin'}),
        lambda: old_gateway.issue_authorization('helper_x', ['propose'], admin={'username': 'admin'}),
        lambda: old_gateway.revoke_authorization('helper_x', admin={'username': 'admin'}),
        lambda: old_gateway.get_protection(admin={'username': 'admin'}),
        lambda: old_gateway.add_protection('demo', admin={'username': 'admin'}),
        lambda: old_gateway.remove_protection('demo', admin={'username': 'admin'}),
        lambda: old_gateway.get_recovery(admin={'username': 'admin'}),
        lambda: old_gateway.resolve_recovery('task-' + '0' * 32, 'mark_resolved', 'a' * 64,
                                             'k', admin={'username': 'admin'}),
        lambda: old_gateway.wait_task_events('task-' + '0' * 32, wait=0.0,
                                             admin={'username': 'admin'}),
    ):
        with pytest.raises(PimUnavailableError):
            call()


def test_pf_github_release_install_pins_digest_and_reuses_preview_cache(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    data = make_artifact('pf_demo', '1.2.0')
    sha = hashlib.sha256(data).hexdigest()
    pf_payload = json.dumps([{
        'id': 'pf_demo', 'name': 'PF Demo', 'version': '1.2.0', 'latest_version': '1.2.0',
        'dependencies': {}, 'repository_url': 'https://github.com/PFingan-Code/pf_demo',
    }]).encode()
    api_body = json.dumps([{
        'tag_name': 'v1.2.0', 'draft': False, 'prerelease': False,
        'assets': [{
            'name': 'pf_demo-v1.2.0.mcdr', 'size': len(data), 'digest': 'sha256:' + sha,
            'browser_download_url': 'https://github.com/PFingan-Code/pf_demo/releases/download/v1.2.0/pf_demo-v1.2.0.mcdr',
        }],
    }]).encode()
    calls = {'api': [], 'download': []}

    def fetch(url, limit):
        if url == PF_PLUGIN_CATALOGUE_URL:
            return pf_payload
        if url == MCDR_OFFICIAL_CATALOGUE_URL:
            return b'[]'
        raise AssertionError(url)

    def github_fetch(url, limit):
        calls['api'].append(url)
        return api_body

    def download(url, limit):
        calls['download'].append(url)
        assert url == 'https://github.com/PFingan-Code/pf_demo/releases/download/v1.2.0/pf_demo-v1.2.0.mcdr'
        return data

    store = RepositoryStore(host.state, dict(ENV), fetch=fetch, download=download,
                            github_fetch=github_fetch, clock=clock, ttl=3600)
    api = make_api(host, store, clock)
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'pf_demo', 'repo_id': 'pf'})
    assert plan['status'] == 'pending', plan['blocked']
    assert plan['file_actions'][0]['sha256'] == sha and plan['file_actions'][0]['size'] == len(data)
    assert calls['api'] == [
        'https://api.github.com/repos/PFingan-Code/pf_demo/releases?per_page=100']
    assert calls['download'] == [] and list(host.plugins.iterdir()) == []
    assert sqlite_count(host.state, 'pim_github_cache') == 1

    applied = apply_plan(api, plan)
    assert 'acceptance' in applied, applied
    task, events = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'succeeded', (task, events)
    assert calls['api'] == [
        'https://api.github.com/repos/PFingan-Code/pf_demo/releases?per_page=100']
    assert calls['download'] == [
        'https://github.com/PFingan-Code/pf_demo/releases/download/v1.2.0/pf_demo-v1.2.0.mcdr']
    assert (host.plugins / 'pf_demo.mcdr').read_bytes() == data


def test_pf_github_release_apply_error_is_structured_without_plugin_changes(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    data = make_artifact('pf_demo', '1.2.0')
    sha = hashlib.sha256(data).hexdigest()
    pf_payload = json.dumps([{
        'id': 'pf_demo', 'name': 'PF Demo', 'version': '1.2.0', 'latest_version': '1.2.0',
        'dependencies': {}, 'repository_url': 'https://github.com/PFingan-Code/pf_demo',
    }]).encode()
    api_body = json.dumps([{
        'tag_name': 'v1.2.0', 'draft': False, 'prerelease': False,
        'assets': [{
            'name': 'pf_demo-v1.2.0.mcdr', 'size': len(data), 'digest': 'sha256:' + sha,
            'browser_download_url': 'https://github.com/PFingan-Code/pf_demo/releases/download/v1.2.0/pf_demo-v1.2.0.mcdr',
        }],
    }]).encode()
    state = {'limited': False}

    def fetch(url, limit):
        if url == PF_PLUGIN_CATALOGUE_URL:
            return pf_payload
        if url == MCDR_OFFICIAL_CATALOGUE_URL:
            return b'[]'
        raise AssertionError(url)

    def github_fetch(url, limit):
        if state['limited']:
            from guguwebui.PIM.pim_helper.transport import ResponseStatusError
            raise ResponseStatusError(403, {'x-ratelimit-remaining': '0'})
        return api_body

    def download(url, limit):
        return data

    store = RepositoryStore(host.state, dict(ENV), fetch=fetch, download=download,
                            github_fetch=github_fetch, clock=clock, ttl=3600)
    api = make_api(host, store, clock)
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'pf_demo', 'repo_id': 'pf'})
    assert plan['status'] == 'pending', plan['blocked']
    sqlite_exec(host.state, 'DELETE FROM pim_github_cache')
    state['limited'] = True
    applied = apply_plan(api, plan)
    assert 'acceptance' in applied, applied
    task, _ = wait_task(api, applied['task']['task_id'])
    assert task['stage'] == 'failed'
    assert task['error']['code'] == 'github_rate_limited'
    assert list(host.plugins.iterdir()) == []
