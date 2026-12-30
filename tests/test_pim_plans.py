"""M4 计划与审批：求解结果、反向影响、保护对象、复核、幂等与越权拒绝。"""

import hashlib
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from guguwebui.PIM import PimService, PimUnavailableError, create_gateway
from guguwebui.PIM.pim_helper.contract import normalize_plan_result
from guguwebui.PIM.pim_helper.plans import (PlanStore, add_protection, build_plan,
                                            issue_authorization, remove_protection)
from guguwebui.PIM.pim_helper.state_db import PimStateError, database_path
from guguwebui.PIM.pim_helper.repositories import RepositoryStore
from guguwebui.PIM.pim_helper.transport import ResponseStatusError
from guguwebui.constant import MCDR_OFFICIAL_CATALOGUE_URL, PF_PLUGIN_CATALOGUE_URL
from guguwebui.dependencies.auth import get_current_user
from guguwebui.routers.pim_router import router as pim_router
from guguwebui.structures import BusinessException
from guguwebui.web_server import business_exception_handler, request_validation_handler

ADMIN = {'username': 'admin', 'admin': True}
ENV = {'python': '3.14.7', 'mcdreforged': '2.15.7'}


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


class Clock:
    def __init__(self, value=1000):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


class Host:
    def __init__(self, tmp_path):
        self.base = tmp_path
        self.plugins = tmp_path / 'plugins'
        self.plugins.mkdir()
        self.state = tmp_path / 'pim_helper' / 'v2'
        self.loaded = {}
        self.external = None
        self.mcdr_version = '2.15.7'
        self.lifecycle_calls = []

    def add_loaded(self, plugin_id, version, deps=None, *, content=None, path=None):
        target = Path(path) if path is not None else self.plugins / (plugin_id + '.py')
        if content is None:
            content = (f"PLUGIN_METADATA = {{'id': {plugin_id!r}, 'version': {version!r}, "
                       f"'dependencies': {dict(deps or {})!r}}}\n")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding='utf8')
        self.loaded[plugin_id] = {'version': version, 'dependencies': dict(deps or {}), 'path': target}
        return target

    def add_inactive(self, plugin_id, version, deps=None, *, disabled=False, filename=None, content=None):
        name = filename or (plugin_id + '.py' + ('.disabled' if disabled else ''))
        target = self.plugins / name
        if content is None:
            content = (f"PLUGIN_METADATA = {{'id': {plugin_id!r}, 'version': {version!r}, "
                       f"'dependencies': {dict(deps or {})!r}}}\n")
        target.write_text(content, encoding='utf8')
        return target

    def add_directory(self, plugin_id, version):
        target = self.plugins / (plugin_id + '_dir')
        target.mkdir()
        (target / 'mcdreforged.plugin.json').write_text(
            json.dumps({'id': plugin_id, 'version': version}), encoding='utf8')
        return target

    def add_dynamic(self, filename='dynamic.py'):
        target = self.plugins / filename
        target.write_text("PLUGIN_METADATA = {'id': 'unknown', **extra}\n", encoding='utf8')
        return target

    def get_mcdr_config(self):
        return {'plugin_directories': [str(self.plugins)]}

    def get_all_metadata(self):
        return {pid: {'version': info['version'], 'dependencies': info['dependencies']}
                for pid, info in self.loaded.items()}

    def get_plugin_file_path(self, plugin_id):
        info = self.loaded.get(plugin_id)
        return str(info['path']) if info else None

    def get_disabled_plugin_list(self):
        return []

    def get_unloaded_plugin_list(self):
        return []

    def get_plugin_metadata(self, plugin_id):
        if plugin_id == 'mcdreforged':
            return SimpleNamespace(version=self.mcdr_version)
        return None

    def get_plugin_instance(self, plugin_id):
        return self.external if plugin_id == 'pim_helper' else None

    def get_data_folder(self):
        return str(self.base / 'guguwebui')

    def load_plugin(self, *args, **kwargs):
        self.lifecycle_calls.append('load')
        raise AssertionError('unexpected plugin load')

    def unload_plugin(self, *args, **kwargs):
        self.lifecycle_calls.append('unload')
        raise AssertionError('unexpected plugin unload')

    def reload_plugin(self, *args, **kwargs):
        self.lifecycle_calls.append('reload')
        raise AssertionError('unexpected plugin reload')


def catalogue_bytes(plugins):
    rows = []
    for plugin_id, versions in plugins.items():
        for version, spec in versions.items():
            spec = spec or {}
            deps = spec.get('dependencies', {})
            digest = spec.get('sha256', hashlib.sha256(f'{plugin_id}-{version}'.encode()).hexdigest())
            rows.append({
                'id': plugin_id, 'version': version, 'dependencies': deps,
                'prerelease': spec.get('prerelease', False),
                'asset': {'name': plugin_id + '.mcdr', 'size': spec.get('size', 100),
                          'hash_sha256': digest,
                          'browser_download_url': f'https://example.invalid/{plugin_id}-{version}.mcdr'},
            })
    return json.dumps(rows).encode()


def make_store(host, plugins, clock):
    payload = catalogue_bytes(plugins)
    calls = []

    def fetch(url, limit):
        calls.append(url)
        return payload if url == MCDR_OFFICIAL_CATALOGUE_URL else b'[]'

    def offline(url, limit):
        raise OSError('offline fixture')

    store = RepositoryStore(host.state, dict(ENV), fetch=fetch, download=offline,
                            clock=clock, ttl=3600)
    return store, calls


def wait_task(api, task_id, server_id='local', username='admin', timeout=5.0):
    import time as _time
    deadline = _time.monotonic() + timeout
    while _time.monotonic() < deadline:
        data = api._host_get_task(task_id, admin={'username': username, 'admin': True},
                                  server_id=server_id)
        if 'error' in data:
            raise AssertionError(data)
        task = data['task']
        if task['stage'] in ('succeeded', 'blocked', 'cancelled', 'failed', 'rolled_back',
                             'recovery_required'):
            return task
        _time.sleep(0.02)
    raise AssertionError('task did not finish')


def make_api(host, plugins, clock, provider='embedded'):
    store, calls = make_store(host, plugins, clock)
    api = PimService(host, root=host.state, repositories=store, clock=clock)
    entry = SimpleNamespace(get_api=lambda major: api)
    if provider == 'external':
        host.external = entry
    return api, store, calls, entry


def create_plan(api, request, *, generation=0, server_id='local', provider='embedded', admin=ADMIN):
    return api._host_create_plan(request, admin, generation=generation, server_id=server_id,
                                 provider=provider)


def apply_plan(api, plan_id, confirmation, key, *, generation=0, server_id='local',
               provider='embedded', admin=ADMIN):
    return api._host_apply_plan(plan_id, confirmation, key, admin, generation=generation,
                                server_id=server_id, provider=provider)


def http_app(host, api, config=None):
    app = FastAPI()
    app.add_exception_handler(BusinessException, business_exception_handler)
    app.add_exception_handler(RequestValidationError, request_validation_handler)
    app.state.config_service = SimpleNamespace(get_config=lambda: config or {
        'super_admin_account': 'admin', 'disable_other_admin': True})
    app.state.pim_gateway = create_gateway(host, embedded_factory=lambda: api)
    app.include_router(pim_router, prefix='/api')
    return app


def login(app, username='admin'):
    app.dependency_overrides[get_current_user] = lambda: {'username': username}


def snapshot_dir(root):
    result = {}
    for path in sorted(Path(root).rglob('*')):
        if path.is_file():
            result[path.relative_to(root).as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return result


def test_reverse_impact_downtime_and_disabled_copies(tmp_path):
    host = Host(tmp_path)
    host.add_loaded('base', '1.0')
    host.add_loaded('mid', '1.0', {'base': '>=1'})
    host.add_loaded('top', '1.0', {'mid': '>=1'})
    host.add_inactive('old_top', '0.5', {'base': ''}, disabled=True)
    plugins = {'base': {'2.0': {}, '1.0': {}}}
    clock = Clock()
    api, _, _, _ = make_api(host, plugins, clock)

    plan = create_plan(api, {'action': 'update', 'plugin_id': 'base', 'repo_id': 'official'})
    assert plan['status'] == 'pending', plan['blocked']
    assert plan['file_actions'] == [{
        'plugin_id': 'base', 'action': 'replace', 'from_version': '1.0', 'to_version': '2.0',
        'repo_id': 'official', 'sha256': hashlib.sha256(b'base-2.0').hexdigest(), 'size': 100,
        'directory_index': 0, 'format': 'solo',
        'fingerprint': hashlib.sha256((host.plugins / 'base.py').read_bytes()).hexdigest(),
        'loaded': True, 'enabled': True, 'reason': 'target'}]
    assert plan['pinned'][0]['plugin_id'] == 'base' and plan['pinned'][0]['version'] == '2.0'
    assert plan['dependency_order'] == ['base']
    assert plan['cleanup_actions'][0]['action'] == 'quarantine_old'
    dependents = {(item['plugin_id'], item['distance'], item['enabled'])
                  for item in plan['reverse_impact']['dependents']}
    assert ('mid', 1, True) in dependents and ('top', 2, True) in dependents
    assert ('old_top', 1, False) in dependents  # 禁用副本也计入反向影响
    assert [item['plugin_id'] for item in plan['downtime_scope']['stop']] == ['top', 'mid', 'base']
    assert all(item['restart'] for item in plan['downtime_scope']['stop'])
    assert [item['plugin_id'] for item in plan['downtime_scope']['start']] == ['base', 'mid', 'top']

    blocked = create_plan(api, {'action': 'uninstall', 'plugin_id': 'base'})
    assert blocked['status'] == 'blocked'
    assert blocked['blocked'][0]['code'] == 'reverse_dependencies'
    assert set(blocked['blocked'][0]['plugin_ids']) == {'mid', 'top', 'old_top'}
    assert blocked['file_actions'] == [] and blocked['cleanup_actions'] == []

    linked = create_plan(api, {'action': 'uninstall', 'plugin_id': 'base',
                               'link_dependents': 'disable'})
    assert linked['status'] == 'pending', linked['blocked']
    assert [(item['plugin_id'], item['action']) for item in linked['file_actions']] == [
        ('top', 'disable'), ('mid', 'disable'), ('base', 'quarantine')]
    assert 'old_top' not in {item['plugin_id'] for item in linked['file_actions']}
    assert linked['dependency_order'] == ['top', 'mid', 'base']
    assert [item['plugin_id'] for item in linked['downtime_scope']['stop']] == ['top', 'mid', 'base']
    assert linked['downtime_scope']['start'] == []
    assert linked['cleanup_actions'] == [{
        'action': 'quarantine', 'plugin_id': 'base', 'version': '1.0',
        'fingerprint': hashlib.sha256((host.plugins / 'base.py').read_bytes()).hexdigest(),
        'directory_index': 0}]


def test_reload_requires_single_loaded_enabled_copy_and_reports_blockers(tmp_path):
    host = Host(tmp_path)
    host.add_loaded('live', '1.0')
    host.add_inactive('off', '1.0', disabled=True)
    host.add_inactive('idle', '1.0', disabled=False)
    clock = Clock()
    api, _, _, _ = make_api(host, {}, clock)

    plan = create_plan(api, {'action': 'reload', 'plugin_id': 'live'})
    assert plan['status'] == 'pending', plan['blocked']
    assert [(item['plugin_id'], item['action']) for item in plan['file_actions']] == [('live', 'reload')]
    assert plan['pinned'][0]['plugin_id'] == 'live'
    assert [item['plugin_id'] for item in plan['downtime_scope']['stop']] == ['live']
    assert [item['plugin_id'] for item in plan['downtime_scope']['start']] == ['live']

    disabled = create_plan(api, {'action': 'reload', 'plugin_id': 'off'})
    assert disabled['status'] == 'blocked'
    assert disabled['blocked'][0]['code'] == 'disabled_copy'
    assert disabled['file_actions'] == [] and disabled['cleanup_actions'] == []

    unloaded = create_plan(api, {'action': 'reload', 'plugin_id': 'idle'})
    assert unloaded['status'] == 'blocked'
    assert unloaded['blocked'][0]['code'] == 'not_loaded'
    assert unloaded['file_actions'] == [] and unloaded['cleanup_actions'] == []


def test_unsafe_copies_directory_dynamic_unknown_are_never_overwritten_or_deleted(tmp_path):
    host = Host(tmp_path)
    host.add_directory('dirdemo', '1.0')
    host.add_dynamic()
    outside = tmp_path / 'outside.py'
    outside.write_text("PLUGIN_METADATA = {'id': 'outside', 'version': '1.0'}\n", encoding='utf8')
    host.add_loaded('outside', '1.0', path=outside)
    host.add_loaded('dup', '1.0')
    host.add_inactive('dup', '1.0', filename='dup_copy.py')
    host.add_inactive('dis', '1.0', disabled=True)
    plugins = {'dirdemo': {'2.0': {}}, 'outside': {'2.0': {}}, 'dup': {'2.0': {}},
               'dis': {'2.0': {}}, 'fresh': {'1.0': {}}}
    clock = Clock()
    api, _, _, _ = make_api(host, plugins, clock)
    before = snapshot_dir(host.plugins)

    for request, code, plugin_id in [
        ({'action': 'update', 'plugin_id': 'dirdemo', 'repo_id': 'official'}, 'unsafe_copy', 'dirdemo'),
        ({'action': 'uninstall', 'plugin_id': 'outside'}, 'unsafe_copy', 'outside'),
        ({'action': 'update', 'plugin_id': 'dup', 'repo_id': 'official'}, 'duplicate_copies', 'dup'),
        ({'action': 'update', 'plugin_id': 'dis', 'repo_id': 'official'}, 'disabled_copy', 'dis'),
        ({'action': 'install', 'plugin_id': 'dirdemo', 'repo_id': 'official'}, 'unsafe_copy', 'dirdemo'),
        ({'action': 'install', 'plugin_id': 'dis', 'repo_id': 'official'}, 'disabled_copy', 'dis'),
    ]:
        plan = create_plan(api, request)
        assert plan['status'] == 'blocked', (request, plan)
        assert plan['blocked'][0]['code'] == code and plan['blocked'][0]['plugin_id'] == plugin_id
        assert plan['file_actions'] == [] and plan['cleanup_actions'] == []

    confirmed = create_plan(api, {'action': 'update', 'plugin_id': 'dis', 'repo_id': 'official',
                                  'confirm_disabled': True})
    assert confirmed['status'] == 'pending', confirmed['blocked']
    assert confirmed['file_actions'][0]['enabled'] is False
    assert confirmed['downtime_scope']['stop'] == [] and confirmed['downtime_scope']['start'] == []
    forced_install = create_plan(api, {'action': 'install', 'plugin_id': 'dis', 'repo_id': 'official',
                                       'confirm_disabled': True})
    assert forced_install['status'] == 'blocked'
    assert forced_install['blocked'][0]['code'] == 'disabled_copy'
    assert forced_install['file_actions'] == [] and forced_install['cleanup_actions'] == []

    fresh = create_plan(api, {'action': 'install', 'plugin_id': 'fresh', 'repo_id': 'official'})
    assert fresh['status'] == 'pending', fresh['blocked']
    assert fresh['reverse_impact']['unknown_copies'] == 1
    assert all(item['plugin_id'] != 'dynamic' for item in fresh['file_actions'])
    assert snapshot_dir(host.plugins) == before

    not_installed = create_plan(api, {'action': 'uninstall', 'plugin_id': 'ghost'})
    assert not_installed['status'] == 'blocked'
    assert not_installed['blocked'][0]['code'] == 'not_installed'
    assert snapshot_dir(host.plugins) == before


def test_protected_objects_checked_for_target_dependencies_reverse_and_cleanup(tmp_path):
    host = Host(tmp_path)
    host.add_loaded('guguwebui', '1.0', {'corelib': ''})
    host.add_loaded('pim_helper', '1.0')
    host.add_loaded('corelib', '1.0')
    host.add_loaded('custom_protect', '1.0')
    host.add_loaded('lib', '1.0')
    add_protection(host.state, 'custom_protect')
    plugins = {
        'guguwebui': {'2.0': {}}, 'pim_helper': {'2.0': {}}, 'custom_protect': {'2.0': {}},
        'needs_web': {'1.0': {'dependencies': {'guguwebui': '>=2'}}},
        'needs_web_ok': {'1.0': {'dependencies': {'guguwebui': '>=1'}}},
    }
    clock = Clock()
    api, _, _, _ = make_api(host, plugins, clock)

    for plugin_id in ('guguwebui', 'pim_helper', 'custom_protect'):
        for request in (
            {'action': 'update', 'plugin_id': plugin_id, 'repo_id': 'official'},
            {'action': 'uninstall', 'plugin_id': plugin_id},
            {'action': 'disable', 'plugin_id': plugin_id},
        ):
            plan = create_plan(api, request)
            assert plan['status'] == 'blocked', (request, plan)
            assert plan['blocked'][0]['code'] == 'protected_object'
            assert plan['blocked'][0]['plugin_id'] == plugin_id
            assert plan['file_actions'] == [] and plan['cleanup_actions'] == []

    dependency = create_plan(api, {'action': 'install', 'plugin_id': 'needs_web', 'repo_id': 'official'})
    assert dependency['status'] == 'blocked'
    assert dependency['blocked'][0] == {'code': 'protected_object', 'plugin_id': 'guguwebui'}

    keep_dependency = create_plan(api, {'action': 'install', 'plugin_id': 'needs_web_ok',
                                        'repo_id': 'official'})
    assert keep_dependency['status'] == 'pending', keep_dependency['blocked']
    assert [item['plugin_id'] for item in keep_dependency['file_actions']] == ['needs_web_ok']

    reverse = create_plan(api, {'action': 'uninstall', 'plugin_id': 'corelib',
                                'link_dependents': 'disable'})
    assert reverse['status'] == 'blocked'
    assert reverse['blocked'][0] == {'code': 'protected_object', 'plugin_id': 'guguwebui'}

    disable = create_plan(api, {'action': 'disable', 'plugin_id': 'corelib'})
    assert disable['status'] == 'blocked'
    assert disable['blocked'][0] == {'code': 'protected_object', 'plugin_id': 'guguwebui'}

    environment = build_plan(
        {'action': 'install', 'plugin_id': 'needs_py', 'repo_id': 'official'},
        inventory_rows=[], environment={'python': '3.10', 'mcdreforged': '2.15.7'},
        candidates={'needs_py': [{'repo_id': 'official', 'version': '1.0', 'compatible': True,
                                  'prerelease': False, 'dependencies': {'python': '>=3.12'},
                                  'sha256': 'a' * 64, 'size': 1}]},
        protected=set(), policy={'repositories': [{'repo_id': 'official', 'allow_install': True}]},
        instance={'instance_id': 'a' * 32, 'generation': 0, 'provider': 'embedded', 'server_id': 'local'},
        initiator={'kind': 'web_admin', 'username': 'admin'}, now=1000, plugin_directory_count=1)
    assert environment['status'] == 'blocked'
    assert environment['blocked'][0]['code'] == 'environment_unsatisfied'
    assert environment['blocked'][0]['dependency'] == 'python'
    assert environment['environment']['satisfied'] is False
    assert all(item['plugin_id'] not in ('python', 'mcdreforged') for item in environment['file_actions'])


def test_plan_stale_rechecks_fingerprint_inventory_policy_instance_generation_and_expiry(tmp_path):
    host = Host(tmp_path)
    demo = host.add_loaded('demo', '1.0')
    plugins = {'demo': {'2.0': {}, '1.0': {}}}
    clock = Clock()
    api, repo_store, _, _ = make_api(host, plugins, clock)
    store = api._plan_store()
    request = {'action': 'update', 'plugin_id': 'demo', 'repo_id': 'official'}

    plan = create_plan(api, request)
    assert plan['status'] == 'pending'
    original = demo.read_bytes()
    demo.write_bytes(original + b'# changed\n')
    stale = apply_plan(api, plan['plan_id'], plan['confirmation'], 'key-fp')
    assert stale['error'] == 'plan_stale'
    assert any(item.get('plugin_id') == 'demo' and item['field'] == 'fingerprint'
               for item in stale['diff'])
    assert store.find_idempotency('key-fp') is None
    demo.write_bytes(original)

    plan = create_plan(api, request)
    host.add_inactive('unrelated', '1.0')
    stale = apply_plan(api, plan['plan_id'], plan['confirmation'], 'key-inv')
    assert stale['error'] == 'plan_stale' and stale['diff']
    (host.plugins / 'unrelated.py').unlink()

    plan = create_plan(api, request)
    add_protection(host.state, 'extra_guard')
    stale = apply_plan(api, plan['plan_id'], plan['confirmation'], 'key-policy')
    assert stale['error'] == 'plan_stale'
    assert any(item['field'] == 'policy' for item in stale['diff'])
    remove_protection(host.state, 'extra_guard')

    plan = create_plan(api, request)
    stale = apply_plan(api, plan['plan_id'], plan['confirmation'], 'key-gen', generation=7)
    assert stale['error'] == 'plan_stale'
    assert any(item['field'] == 'generation' for item in stale['diff'])

    plan = create_plan(api, request)
    fresh_api = PimService(host, root=host.state, repositories=repo_store, clock=clock)
    stale = apply_plan(fresh_api, plan['plan_id'], plan['confirmation'], 'key-inst')
    assert stale['error'] == 'plan_stale'
    assert any(item['field'] == 'instance' for item in stale['diff'])

    plan = create_plan(api, request)
    clock.advance(600)
    expired = apply_plan(api, plan['plan_id'], plan['confirmation'], 'key-exp')
    assert expired['error'] == 'plan_expired'
    assert store.find_idempotency('key-exp') is None


def test_idempotency_keys_and_connection_switch(tmp_path):
    host = Host(tmp_path)
    host.add_loaded('demo', '1.0')
    plugins = {'demo': {'2.0': {}, '1.0': {}}}
    clock = Clock()
    api, _, _, _ = make_api(host, plugins, clock, provider='embedded')
    store = api._plan_store()
    gateway = create_gateway(host, embedded_factory=lambda: api)
    plan = gateway.create_plan({'action': 'update', 'plugin_id': 'demo', 'repo_id': 'official'},
                               admin={'username': 'admin'})
    assert plan['status'] == 'pending'

    first = gateway.apply_plan(plan['plan_id'], plan['confirmation'], 'req-1',
                               admin={'username': 'admin'})
    assert 'error' not in first
    acceptance = first['acceptance']
    assert acceptance['status'] == 'accepted'
    assert acceptance['execution']['status'] == 'queued'
    assert acceptance['execution']['task_id'] == first['task']['task_id']
    assert acceptance['initiator'] == {'kind': 'web_admin', 'username': 'admin'}
    assert acceptance['approver'] == {'kind': 'web_admin', 'username': 'admin'}
    assert store.get_plan(plan['plan_id'])['status'] == 'approved'
    failed = wait_task(api, first['task']['task_id'])
    assert failed['stage'] == 'failed' and failed['error']['code'] == 'download_failed'

    replay = gateway.apply_plan(plan['plan_id'], plan['confirmation'], 'req-1',
                                admin={'username': 'admin'})
    assert 'error' not in replay
    assert replay['acceptance'] == acceptance
    assert replay['task']['task_id'] == first['task']['task_id']
    assert sqlite_count(host.state, 'pim_idempotency') == 1

    second_plan = gateway.create_plan({'action': 'update', 'plugin_id': 'demo', 'repo_id': 'official'},
                                      admin={'username': 'admin'})
    conflict = gateway.apply_plan(second_plan['plan_id'], second_plan['confirmation'], 'req-1',
                                  admin={'username': 'admin'})
    assert conflict['error'] == 'idempotency_conflict'
    already = gateway.apply_plan(plan['plan_id'], plan['confirmation'], 'req-2',
                                 admin={'username': 'admin'})
    assert already['error'] == 'plan_already_accepted'

    # 切到外部提供方：幂等记录仍可重放，但切换前生成的旧计划必须重新确认。
    external_api, _, _, _ = make_api(host, plugins, clock, provider='external')
    external_gateway = create_gateway(host)
    assert external_gateway.state.active_provider == 'external'
    switched = external_gateway.apply_plan(plan['plan_id'], plan['confirmation'], 'req-1',
                                           admin={'username': 'admin'})
    assert 'error' not in switched
    assert switched['acceptance'] == acceptance
    assert switched['task']['task_id'] == first['task']['task_id']

    old_plan = create_plan(api, {'action': 'update', 'plugin_id': 'demo', 'repo_id': 'official'})
    stale = external_gateway.apply_plan(old_plan['plan_id'], old_plan['confirmation'], 'req-3',
                                        admin={'username': 'admin'})
    assert stale['error'] == 'plan_stale'
    fields = {item['field'] for item in stale['diff']}
    assert {'instance', 'generation', 'provider'} <= fields


def test_third_party_read_only_proposal_and_self_report_rejected(tmp_path):
    host = Host(tmp_path)
    plugins = {'demo': {'1.0': {}}}
    clock = Clock()
    api, _, _, _ = make_api(host, plugins, clock)
    request = {'action': 'install', 'plugin_id': 'demo', 'repo_id': 'official'}

    assert api.create_plan(request)['error'] == 'permission_denied'
    fake_grant = {'plugin_id': 'helper_x', 'token': 'secret-token-123'}
    assert api.create_plan(request, grant=fake_grant)['error'] == 'permission_denied'
    assert api.create_plan(request, grant={'kind': 'web_admin', 'username': 'admin'})['error'] == 'permission_denied'

    issue_authorization(host.state, 'helper_x', ['propose'], token=fake_grant['token'])
    forged = {**request, 'admin': True, 'initiator': {'kind': 'web_admin', 'username': 'admin'}}
    assert api.create_plan(forged, grant=fake_grant)['error'] == 'invalid_request'
    assert api.create_plan({**request, 'approved_by': 'admin'}, grant=fake_grant)['error'] == 'invalid_request'

    proposal = api.create_plan(request, grant=fake_grant)
    assert proposal['status'] == 'pending', proposal
    assert proposal['initiator'] == {'kind': 'plugin', 'plugin_id': 'helper_x'}
    assert proposal['approval'] == {'required': True, 'status': 'pending',
                                    'approver': None, 'approved_at': None}
    assert api.get_plan(proposal['plan_id'], grant=fake_grant)['plan_id'] == proposal['plan_id']
    assert api.get_plan(proposal['plan_id'])['error'] == 'permission_denied'
    other = {'plugin_id': 'helper_y', 'token': 'secret-token-123'}
    assert api.get_plan(proposal['plan_id'], grant=other)['error'] == 'permission_denied'
    assert api.apply_plan(proposal['plan_id'], proposal['confirmation'], 'key')['error'] == 'permission_denied'
    assert api.apply_plan(proposal['plan_id'], proposal['confirmation'], 'key',
                          grant=fake_grant)['error'] == 'admin_required'

    approved = api._host_apply_plan(proposal['plan_id'], proposal['confirmation'], 'admin-key',
                                    ADMIN, generation=4, server_id='some-server', provider='external')
    assert 'error' not in approved
    assert approved['acceptance']['initiator'] == {'kind': 'plugin', 'plugin_id': 'helper_x'}
    assert approved['acceptance']['approver'] == {'kind': 'web_admin', 'username': 'admin'}
    assert approved['task']['executor']['server_id'] == 'some-server'
    wait_task(api, approved['task']['task_id'], server_id='some-server')


def test_persistence_corruption_unknown_version_limits_and_failed_write(tmp_path, monkeypatch):
    host = Host(tmp_path)
    plugins = {'demo': {'1.0': {}}}
    clock = Clock()
    api, store, _, _ = make_api(host, plugins, clock)
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'demo', 'repo_id': 'official'})
    assert sqlite_count(host.state, 'pim_plans') == 1
    assert not (host.state / 'plans.json').exists()

    # 损坏行只读拒写并保留证据
    sqlite_exec(host.state, "UPDATE pim_plans SET plan_json='{broken' WHERE plan_id=?",
                (plan['plan_id'],))
    reloaded = PimService(host, root=host.state, repositories=store, clock=clock)
    assert reloaded._host_get_plan(plan['plan_id'])['error'] == 'plan_not_found'
    refused = reloaded._host_create_plan({'action': 'install', 'plugin_id': 'demo',
                                          'repo_id': 'official'}, ADMIN, provider='embedded')
    assert refused['error'] == 'state_unavailable'
    assert sqlite_value(host.state, 'SELECT plan_json FROM pim_plans WHERE plan_id=?',
                        (plan['plan_id'],)) == '{broken'

    # 未知更高版本只读：可读已有数据但拒绝写入
    (tmp_path / 'version').mkdir()
    host2 = Host(tmp_path / 'version')
    host2.plugins.mkdir(exist_ok=True)
    api2, store2, _, _ = make_api(host2, plugins, clock)
    repaired = api2._host_create_plan({'action': 'install', 'plugin_id': 'demo',
                                       'repo_id': 'official'}, ADMIN, provider='embedded')
    assert repaired['status'] == 'pending'
    sqlite_exec(host2.state, "INSERT OR REPLACE INTO pim_meta(meta_key, meta_value) "
                             "VALUES('version:plans', '2')")
    newer = PimService(host2, root=host2.state, repositories=store2, clock=clock)
    assert newer._host_get_plan(repaired['plan_id'])['plan_id'] == repaired['plan_id']
    before = sqlite_value(host2.state, 'SELECT plan_json FROM pim_plans WHERE plan_id=?',
                          (repaired['plan_id'],))
    refused_version = newer._host_create_plan({'action': 'install', 'plugin_id': 'demo',
                                               'repo_id': 'official'}, ADMIN, provider='embedded')
    assert refused_version['error'] == 'state_version_unsupported'
    assert sqlite_value(host2.state, 'SELECT plan_json FROM pim_plans WHERE plan_id=?',
                        (repaired['plan_id'],)) == before

    # 上限、失败回滚与并发写入
    limit_state = tmp_path / 'limit'
    limited = PlanStore(limit_state, clock=clock, max_plans=3, max_bytes=10)
    with pytest.raises(Exception) as error:
        limited.save_plan(plan)
    assert getattr(error.value, 'code', None) == 'plan_store_limit'
    assert sqlite_count(limit_state, 'pim_plans') == 0
    assert not (limit_state / 'plans.json').exists() and not (limit_state / 'plans.lock').exists()

    state = tmp_path / 'store'
    store = PlanStore(state, clock=clock, max_plans=3)
    store.save_plan(plan)
    assert sqlite_count(state, 'pim_plans') == 1
    assert not (state / 'plans.json').exists() and not (state / 'plans.lock').exists()

    def fail_write(*args, **kwargs):
        raise PimStateError('state_unavailable')

    with monkeypatch.context() as patch:
        patch.setattr('guguwebui.PIM.pim_helper.state_db.PimDatabase.run_write', fail_write)
        with pytest.raises(Exception) as error:
            store.save_plan(dict(plan, plan_id='plan-' + '2' * 32))
        assert getattr(error.value, 'code', None) == 'state_unavailable'
    assert sqlite_count(state, 'pim_plans') == 1
    assert PlanStore(state, clock=clock).get_plan(plan['plan_id'])['plan_id'] == plan['plan_id']

    store2 = PlanStore(state, clock=clock, max_plans=3)
    for index in range(5):
        item = dict(plan, plan_id='plan-' + f'{index:032x}', created_at=1000 + index)
        store2.save_plan(item)
    assert sqlite_count(state, 'pim_plans') == 3
    assert sqlite_value(state, "SELECT COUNT(*) FROM pim_plans WHERE plan_id=?",
                        ('plan-' + f'{0:032x}',)) == 0

    concurrent_state = tmp_path / 'concurrent'
    stores = [PlanStore(concurrent_state, clock=clock) for _ in range(4)]
    items = [dict(plan, plan_id='plan-' + f'{index:032x}', created_at=1000 + index)
             for index in range(16)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda pair: pair[0].save_plan(pair[1]),
                      [(stores[i % 4], items[i]) for i in range(16)]))
    assert sqlite_count(concurrent_state, 'pim_plans') == 16


@pytest.mark.parametrize('provider', ['embedded', 'external'])
def test_provider_parity_for_plan_get_and_apply(tmp_path, provider):
    host = Host(tmp_path)
    host.add_loaded('demo', '1.0')
    plugins = {'demo': {'2.0': {}, '1.0': {}}}
    clock = Clock()
    api, _, calls, _ = make_api(host, plugins, clock, provider=provider)
    gateway = create_gateway(host, embedded_factory=lambda: api)
    plan = gateway.create_plan({'action': 'update', 'plugin_id': 'demo', 'repo_id': 'official'},
                               admin={'username': 'admin'})
    assert plan['provider'] == provider
    assert plan['status'] == 'pending' and plan['action'] == 'update'
    fetched = gateway.get_plan(plan['plan_id'])
    assert fetched['plan_id'] == plan['plan_id'] and fetched['provider'] == provider
    result = gateway.apply_plan(plan['plan_id'], plan['confirmation'], 'same-key',
                                admin={'username': 'admin'})
    assert 'error' not in result
    assert result['acceptance']['execution']['status'] == 'queued'
    assert result['acceptance']['execution']['task_id'] == result['task']['task_id']
    wait_task(api, result['task']['task_id'])
    assert len(calls) >= 1


def test_provider_results_are_equivalent(tmp_path):
    results = {}
    for provider in ('embedded', 'external'):
        base = tmp_path / provider
        base.mkdir()
        host = Host(base)
        host.add_loaded('base', '1.0')
        host.add_loaded('top', '1.0', {'base': '>=1'})
        plugins = {'base': {'2.0': {}, '1.0': {}}}
        clock = Clock()
        api, _, _, _ = make_api(host, plugins, clock, provider=provider)
        gateway = create_gateway(host, embedded_factory=lambda: api)
        plan = gateway.create_plan({'action': 'update', 'plugin_id': 'base', 'repo_id': 'official'},
                                   admin={'username': 'admin'})
        applied = gateway.apply_plan(plan['plan_id'], plan['confirmation'], 'key',
                                     admin={'username': 'admin'})
        task = wait_task(api, applied['task']['task_id'])
        results[provider] = (plan, applied, task)
    for key in ('status', 'action', 'plugin_id', 'repo_id', 'version', 'pinned',
                'dependency_order', 'file_actions', 'cleanup_actions', 'downtime_scope',
                'reverse_impact', 'environment', 'blocked', 'warnings', 'changed', 'approval'):
        assert results['embedded'][0][key] == results['external'][0][key], key
    assert 'error' not in results['embedded'][1] and 'error' not in results['external'][1]
    assert results['embedded'][1]['acceptance']['status'] == results['external'][1]['acceptance']['status']
    assert results['embedded'][1]['acceptance']['initiator'] == results['external'][1]['acceptance']['initiator']
    assert results['embedded'][2]['stage'] == results['external'][2]['stage'] == 'failed'
    assert results['embedded'][2]['error'] == results['external'][2]['error']


def test_old_external_without_plan_capability_reports_explicit_error(tmp_path):
    host = Host(tmp_path)
    host.add_loaded('demo', '1.0')
    clock = Clock()
    api, _, _, _ = make_api(host, {'demo': {'2.0': {}}}, clock)

    class OldExternal:
        def get_api(self, major=2):
            return self

        def describe(self):
            return {'api_version': '2.0', 'instance_id': 'old', 'status': 'ready',
                    'capabilities': ['list_installed']}

        def list_installed(self, offset=0, limit=None):
            return api.list_installed(offset=offset, limit=limit)

    host.external = SimpleNamespace(get_api=lambda major: OldExternal())
    gateway = create_gateway(host, embedded_factory=lambda: pytest.fail('unexpected embedded'))
    assert gateway.state.active_provider == 'external'
    assert 'create_plan' not in gateway.state.capabilities
    with pytest.raises(PimUnavailableError):
        gateway.create_plan({'action': 'install', 'plugin_id': 'demo', 'repo_id': 'official'},
                            admin={'username': 'admin'})
    with pytest.raises(PimUnavailableError):
        gateway.get_plan('plan-' + '0' * 32)
    with pytest.raises(PimUnavailableError):
        gateway.apply_plan('plan-' + '0' * 32, 'a' * 64, 'key', admin={'username': 'admin'})
    with pytest.raises(PimUnavailableError):
        gateway.get_task('task-' + '0' * 32, admin={'username': 'admin'})
    with pytest.raises(PimUnavailableError):
        gateway.cancel_task('task-' + '0' * 32, admin={'username': 'admin'})
    with pytest.raises(PimUnavailableError):
        gateway.list_history(admin={'username': 'admin'})


def test_contract_projection_drops_leaks_and_rejects_unknown_codes(tmp_path):
    host = Host(tmp_path)
    clock = Clock()
    api, _, _, _ = make_api(host, {'demo': {'1.0': {}}}, clock)
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'demo', 'repo_id': 'official'})
    leaked = dict(plan, download_url='https://secret.example/file', path='C:/secret/demo.py',
                  message='C:\\secret\\path')
    projected = normalize_plan_result(leaked, 'create_plan', {})
    assert 'download_url' not in projected and 'path' not in projected and 'message' not in projected
    assert projected['plan_id'] == plan['plan_id']

    slash_admin = create_plan(api, {'action': 'install', 'plugin_id': 'demo', 'repo_id': 'official'},
                              admin={'username': 'org/admin', 'admin': True})
    assert slash_admin['initiator']['username'] == 'org/admin'
    projected_slash = normalize_plan_result(slash_admin, 'create_plan', {})
    assert projected_slash['initiator']['username'] == 'org/admin'

    stale = normalize_plan_result({
        'error': 'plan_stale', 'message': 'C:\\secret https://evil',
        'diff': [{'plugin_id': 'demo', 'field': 'fingerprint',
                  'before': 'a' * 64, 'after': 'b' * 64}],
    }, 'apply_plan', {'plan_id': plan['plan_id']})
    assert set(stale) == {'error', 'diff'} and 'secret' not in json.dumps(stale)
    with pytest.raises(ValueError):
        normalize_plan_result({'error': 'unexpected_internal_error'}, 'create_plan', {})
    with pytest.raises(ValueError):
        normalize_plan_result({
            'error': 'plan_stale',
            'diff': [{'field': 'fingerprint', 'before': 'C:/secret/path', 'after': 'x'}],
        }, 'apply_plan', {'plan_id': plan['plan_id']})
    with pytest.raises(ValueError):
        normalize_plan_result(dict(plan, plan_id='bad-id'), 'create_plan', {})


def test_pf_github_release_plan_pins_digest_and_reports_explicit_block(tmp_path):
    data = b'pf-demo-artifact'
    sha = hashlib.sha256(data).hexdigest()

    def pf_payload(rows):
        return json.dumps(rows).encode()

    rows = [{
        'id': 'pf_demo', 'name': 'PF Demo', 'version': '1.2.0', 'latest_version': '1.2.0',
        'dependencies': {}, 'repository_url': 'https://github.com/PFingan-Code/pf_demo',
    }]
    api_body = json.dumps([{
        'tag_name': 'v1.2.0', 'draft': False, 'prerelease': False,
        'assets': [{
            'name': 'pf_demo-v1.2.0.mcdr', 'size': len(data), 'digest': 'sha256:' + sha,
            'browser_download_url': 'https://github.com/PFingan-Code/pf_demo/releases/download/v1.2.0/pf_demo-v1.2.0.mcdr',
        }],
    }]).encode()

    def make(pf_rows, github_fetch):
        directory = tmp_path / ('case-' + str(len(list(tmp_path.iterdir()))))
        directory.mkdir()
        host = Host(directory)
        github_calls = []

        def fetch(url, limit):
            if url == PF_PLUGIN_CATALOGUE_URL:
                return pf_payload(pf_rows)
            if url == MCDR_OFFICIAL_CATALOGUE_URL:
                return b'[]'
            raise AssertionError(url)

        def wrapped(url, limit):
            github_calls.append(url)
            return github_fetch(url, limit)

        def offline(url, limit):
            raise OSError('offline fixture')

        store = RepositoryStore(host.state, dict(ENV), fetch=fetch, download=offline,
                                github_fetch=wrapped, clock=Clock())
        api = PimService(host, root=host.state, repositories=store, clock=Clock())
        return host, api, github_calls

    host, api, github_calls = make(rows, lambda url, limit: api_body)
    plan = create_plan(api, {'action': 'install', 'plugin_id': 'pf_demo', 'repo_id': 'pf'})
    assert plan['status'] == 'pending', plan['blocked']
    assert plan['file_actions'] == [{
        'plugin_id': 'pf_demo', 'action': 'install', 'from_version': None, 'to_version': '1.2.0',
        'repo_id': 'pf', 'sha256': sha, 'size': len(data), 'directory_index': 0,
        'format': None, 'fingerprint': None, 'loaded': False, 'enabled': True, 'reason': 'target',
    }]
    assert plan['pinned'][0]['sha256'] == sha and plan['pinned'][0]['size'] == len(data)
    serialized = json.dumps(plan)
    assert 'github.com' not in serialized and 'api.github.com' not in serialized
    assert 'https://' not in serialized
    assert github_calls == [
        'https://api.github.com/repos/PFingan-Code/pf_demo/releases?per_page=100']
    assert list(host.plugins.iterdir()) == []

    def rate_limited(url, limit):
        raise ResponseStatusError(403, {'x-ratelimit-remaining': '0'})

    host2, api2, _ = make(rows, rate_limited)
    blocked = create_plan(api2, {'action': 'install', 'plugin_id': 'pf_demo', 'repo_id': 'pf'})
    assert blocked['status'] == 'blocked' and blocked['changed'] is False
    assert blocked['blocked'] == [{'code': 'github_rate_limited', 'plugin_id': 'pf_demo'}]
    assert blocked['file_actions'] == []
    assert list(host2.plugins.iterdir()) == []

    host3, api3, _ = make([{'id': 'plain', 'name': 'Plain', 'version': '1.0.0',
                            'latest_version': '1.0.0', 'dependencies': {}}],
                          lambda url, limit: api_body)
    missing = create_plan(api3, {'action': 'install', 'plugin_id': 'plain', 'repo_id': 'pf'})
    assert missing['status'] == 'blocked'
    assert missing['blocked'] == [{'code': 'digest_missing', 'plugin_id': 'plain'}]
