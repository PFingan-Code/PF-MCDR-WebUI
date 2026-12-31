"""旧插件 HTTP 接口驱动 PIM 2 引擎：路由契约、仓库配置、任务投影与审计。"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from guguwebui.PIM import PimConnectionError
from guguwebui.constant import MCDR_OFFICIAL_CATALOGUE_URL, PF_PLUGIN_CATALOGUE_URL
from guguwebui.dependencies.auth import (
    get_current_admin, get_current_user, get_current_user_or_chat_session,
)
from guguwebui.routers import plugin_management_router as plugin_router_module
from guguwebui.routers import pim_router as pim_router_module
from guguwebui.routers.pim_router import router as pim_router
from guguwebui.routers.plugin_management_router import router as plugin_management_router
from guguwebui.services import plugin_service as plugin_service_module
from guguwebui.services.plugin_service import PluginService
from guguwebui.structures import BusinessException
from guguwebui.web_server import business_exception_handler, request_validation_handler

CUSTOM = 'https://catalogue.example/index.json'
CUSTOM_ID = 'custom-' + hashlib.sha256(CUSTOM.encode()).hexdigest()[:12]


def _server(tmp_path):
    data = tmp_path / 'guguwebui'
    data.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        get_data_folder=lambda: str(data),
        get_plugin_instance=lambda plugin_id: None,
        logger=SimpleNamespace(
            debug=lambda *a, **k: None, warning=lambda *a, **k: None,
            error=lambda *a, **k: None, info=lambda *a, **k: None,
        ),
    )


def _config(extra=None):
    config = {
        'super_admin_account': 'admin',
        'disable_other_admin': True,
        'mcdr_plugins_url': MCDR_OFFICIAL_CATALOGUE_URL,
        'repositories': [{'name': 'Community', 'url': CUSTOM}],
    }
    if extra:
        config.update(extra)
    return config


def _app(service, config=None):
    app = FastAPI()
    app.add_exception_handler(BusinessException, business_exception_handler)
    app.add_exception_handler(RequestValidationError, request_validation_handler)
    app.state.config_service = SimpleNamespace(get_config=lambda: config or _config())
    app.state.plugin_service = service
    app.include_router(plugin_management_router, prefix='/api')
    app.include_router(pim_router, prefix='/api')
    app.dependency_overrides[get_current_user] = lambda: {'username': 'admin'}
    app.dependency_overrides[get_current_admin] = lambda: {'username': 'admin'}
    app.dependency_overrides[get_current_user_or_chat_session] = lambda: {'username': 'admin'}
    return app


def _plan(status='pending', action='install', plugin_id='demo', blocked=None):
    return {
        'plan_id': 'plan-' + 'a' * 32,
        'status': status,
        'action': action,
        'plugin_id': plugin_id,
        'confirmation': 'b' * 64,
        'blocked': blocked or [],
    }


def _task(stage='succeeded', plugin_id='demo', action='install', error=None):
    return {
        'task_id': 'task-' + 'c' * 32,
        'plan_id': 'plan-' + 'a' * 32,
        'action': action,
        'plugin_id': plugin_id,
        'stage': stage,
        'progress': 100 if stage == 'succeeded' else 10,
        'event_seq': 1,
        'started_at': 1000,
        'finished_at': 1005 if stage == 'succeeded' else None,
        'updated_at': 1005,
        'items': [],
        'warnings': [],
        'error': error,
        'recovery': {'state': 'none', 'transaction_id': None, 'code': None},
    }


class FakeGateway:
    def __init__(self):
        self.calls = []
        self.repositories = [
            {'repo_id': 'official', 'name': 'MCDReforged', 'priority': 0, 'allow_install': True},
            {'repo_id': 'pf', 'name': 'PF', 'priority': 1, 'allow_install': True},
        ]
        self.search_results = {
            'official': {'items': [{
                'plugin_id': 'demo', 'latest_version': '2.0', 'version_count': 2,
                'name': 'Demo', 'version': '2.0', 'description': 'demo desc',
                'authors': [{'name': 'Alice', 'link': 'https://alice.example'}],
                'labels': ['tool'], 'repository_url': 'https://github.com/a/demo',
                'license': 'MIT', 'license_url': 'https://license.example',
                'downloads': 12, 'readme_url': 'https://readme.example',
                'last_update_time': 1700000000, 'dependencies': {'python': '>=3.10'},
            }]},
            'pf': {'items': []},
        }
        self.versions_results = {}
        self.installed = []
        self.plans = []
        self.apply_result = {'task': _task()}
        self.apply_error = None
        self.task_results = []
        self.noop_result = {'task': _task(action='update', plugin_id='demo')}
        self.bindings = []
        self.installed_rows = None
        self.status_result = {'recovery_required': False}
        self.raise_on = set()

    def _maybe_raise(self, name):
        if name in self.raise_on:
            raise PimConnectionError('当前 PIM 不支持该能力，请检查外部插件版本')

    def list_repositories(self):
        self.calls.append(('list_repositories', {}))
        self._maybe_raise('list_repositories')
        return {'items': list(self.repositories)}

    def search(self, repo_id, q='', offset=0, limit=50):
        self.calls.append(('search', {'repo_id': repo_id, 'q': q, 'offset': offset, 'limit': limit}))
        self._maybe_raise('search')
        data = self.search_results.get(repo_id, {'items': []})
        if 'error' in data:
            return dict(data)
        items = [row for row in data['items'] if q.lower() in row['plugin_id'].lower()]
        return {'items': items[offset:offset + limit], 'total': len(items), 'offset': offset,
                'limit': limit, 'repo_id': repo_id, 'stale': False, 'fetched_at': 1}

    def versions(self, repo_id, plugin_id, version=None, offset=0, limit=50):
        self.calls.append(('versions', {'repo_id': repo_id, 'plugin_id': plugin_id,
                                        'version': version, 'offset': offset, 'limit': limit}))
        self._maybe_raise('versions')
        data = self.versions_results.get((repo_id, plugin_id), {'items': []})
        if 'error' in data:
            return dict(data)
        items = data['items']
        return {'items': items[offset:offset + limit], 'total': len(items), 'offset': offset,
                'limit': limit, 'repo_id': repo_id, 'stale': False, 'fetched_at': 1}

    def list_installed(self, offset=0, limit=None):
        self.calls.append(('list_installed', {'offset': offset, 'limit': limit}))
        self._maybe_raise('list_installed')
        if self.installed_rows is not None:
            items = list(self.installed_rows)
        else:
            items = [{'plugin_id': pid} for pid in self.installed]
        return {'items': items, 'total': len(items), 'offset': offset, 'limit': limit}

    def list_bindings(self):
        self.calls.append(('list_bindings', {}))
        self._maybe_raise('list_bindings')
        return {'items': list(self.bindings)}

    def bind_origin(self, plugin_id, version, sha256, repo_id, *, admin, server_id='local'):
        self.calls.append(('bind_origin', {
            'plugin_id': plugin_id, 'version': version, 'sha256': sha256,
            'repo_id': repo_id, 'admin': admin, 'server_id': server_id,
        }))
        self._maybe_raise('bind_origin')
        binding = {
            'plugin_id': plugin_id, 'version': version, 'sha256': sha256,
            'repo_id': repo_id, 'bound_at': 123,
            'bound_by': admin.get('username', 'admin') if isinstance(admin, dict) else 'admin',
        }
        self.bindings = [item for item in self.bindings
                         if item.get('plugin_id') != plugin_id] + [binding]
        return {'binding': binding}

    def unbind_origin(self, plugin_id, *, admin, server_id='local'):
        self.calls.append(('unbind_origin', {
            'plugin_id': plugin_id, 'admin': admin, 'server_id': server_id,
        }))
        self._maybe_raise('unbind_origin')
        removed = len([item for item in self.bindings if item.get('plugin_id') == plugin_id])
        self.bindings = [item for item in self.bindings
                         if item.get('plugin_id') != plugin_id]
        return {'plugin_id': plugin_id, 'removed': removed}

    def get_status(self):
        self.calls.append(('get_status', {}))
        self._maybe_raise('get_status')
        return dict(self.status_result)

    def create_plan(self, request, *, admin, server_id='local'):
        self.calls.append(('create_plan', {'request': dict(request), 'admin': admin,
                                           'server_id': server_id}))
        self._maybe_raise('create_plan')
        result = self.plans.pop(0) if self.plans else _plan()
        return dict(result)

    def apply_plan(self, plan_id, confirmation, idempotency_key, *, admin, server_id='local'):
        self.calls.append(('apply_plan', {'plan_id': plan_id, 'confirmation': confirmation,
                                          'idempotency_key': idempotency_key, 'admin': admin,
                                          'server_id': server_id}))
        self._maybe_raise('apply_plan')
        if self.apply_error is not None:
            return dict(self.apply_error)
        return dict(self.apply_result)

    def get_task(self, task_id, *, after_seq=0, limit=50, admin, server_id='local'):
        self.calls.append(('get_task', {'task_id': task_id, 'after_seq': after_seq,
                                        'limit': limit, 'admin': admin,
                                        'server_id': server_id}))
        self._maybe_raise('get_task')
        task = self.task_results.pop(0) if self.task_results else _task()
        return {'task': task, 'events': [{'seq': 1, 'code': 'queued', 'stage': 'queued',
                                          'plugin_id': task.get('plugin_id'), 'progress': 0}],
                'after_seq': after_seq}

    def noop_task(self, action, plugin_id, message, *, admin, server_id='local'):
        self.calls.append(('noop_task', {'action': action, 'plugin_id': plugin_id,
                                         'message': message, 'admin': admin,
                                         'server_id': server_id}))
        self._maybe_raise('noop_task')
        return dict(self.noop_result)


class _ForbiddenService:
    def __getattr__(self, name):
        raise AssertionError(f'plugin_service.{name} must not be called')


def test_plugin_write_guards_and_query_validation():
    app = _app(_ForbiddenService())
    with TestClient(app) as client:
        for action in ('install', 'update', 'uninstall'):
            response = client.post(f'/api/plugins/pim_helper/{action}', json={})
            assert response.status_code == 409 and response.json()['code'] == 'pim_host_managed'
        assert client.put('/api/plugins/pim_helper/enabled', json={'enabled': False}).status_code == 409
        assert client.post('/api/plugins/pim_helper/reload').status_code == 409
        for action, message in (('install', '不允许安装 WebUI 自身'),
                                ('update', '不允许更新 WebUI 自身'),
                                ('uninstall', '不允许卸载 WebUI 自身')):
            response = client.post(f'/api/plugins/guguwebui/{action}', json={})
            assert response.status_code == 400
            assert response.json()['code'] == 'webui_self_operation'
            assert response.json()['message'] == message
        response = client.put('/api/plugins/guguwebui/enabled', json={'enabled': True})
        assert response.status_code == 400 and response.json()['code'] == 'webui_self_operation'
        response = client.post('/api/plugins/guguwebui/reload')
        assert response.status_code == 400 and response.json()['code'] == 'webui_self_operation'

        for path in ('/api/plugins', '/api/plugins/online',
                     '/api/plugins/demo/repository', '/api/plugins/demo/versions',
                     '/api/pim/status', '/api/pim/bootstrap', '/api/pim/tasks/task-abc'):
            method = client.post if path in ('/api/pim/bootstrap',) else client.get
            assert method(path + '?foo=1').status_code == 422, path
            assert method(path + '?serverId=a&serverId=b').status_code == 422, path
            assert method(path + '?serverId=bad/value').status_code == 422, path
        for path in ('/api/plugins/demo/install', '/api/plugins/demo/update',
                     '/api/plugins/demo/uninstall', '/api/plugins/demo/reload',
                     '/api/plugins/demo/enabled'):
            assert client.post(path + '?foo=1', json={}).status_code in (405, 422), path
            assert client.put(path + '?foo=1', json={}).status_code in (405, 422), path

        assert client.post('/api/plugins/demo/install', json={'path': 'x'}).status_code == 422
        assert client.post('/api/plugins/demo/update', json={'url': 'https://x'}).status_code == 422
        assert client.post('/api/plugins/demo/uninstall', json={'force': True}).status_code == 422
        assert client.post('/api/plugins/demo/reload', json={'x': 1}).status_code == 422
        assert client.put('/api/plugins/demo/enabled',
                          json={'enabled': True, 'x': 1}).status_code == 422
        for payload in ({'enabled': 'true'}, {'enabled': 'false'}, {'enabled': 1},
                        {'enabled': 0}, {'enabled': None}, {'enabled': []}, {}):
            response = client.put('/api/plugins/demo/enabled', json=payload)
            assert response.status_code == 422, payload
            assert response.json()['code'] == 'validation_error'
        assert client.post('/api/pim/bootstrap', json={'confirmed': True}).status_code == 422


def test_plugin_write_routes_forward_target_server(tmp_path, monkeypatch):
    gateway = FakeGateway()
    gateway.installed_rows = [
        {'plugin_id': 'demo', 'version': '1.0', 'fingerprint': 'a' * 64,
         'repo_id': None, 'loaded': True},
    ]
    gateway.search_results['official']['items'].append(
        {'plugin_id': 'fresh', 'latest_version': '1.0', 'version_count': 1})
    monkeypatch.setattr(plugin_router_module, 'record_operation', lambda admin, **kwargs: None)
    loaded = {'value': True}
    server = _server(tmp_path)
    server.get_plugin_instance = lambda plugin_id: object() if loaded['value'] else None
    service = PluginService(server, gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    headers = {'X-Target-Server': 'slave-1'}
    relevant = ('create_plan', 'apply_plan', 'get_task', 'bind_origin', 'unbind_origin')

    def assert_slave_calls():
        calls = [payload for name, payload in gateway.calls if name in relevant]
        assert calls and all(payload.get('server_id') == 'slave-1' for payload in calls), calls

    with TestClient(_app(service)) as client:
        gateway.plans = [_plan(action='install', plugin_id='fresh')]
        gateway.apply_result = {'task': _task(action='install', plugin_id='fresh')}
        response = client.post('/api/plugins/fresh/install', json={}, headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()

        gateway.plans = [_plan(action='update', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='update', plugin_id='demo')}
        response = client.post('/api/plugins/demo/update', json={}, headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()

        gateway.plans = [_plan(action='uninstall', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='uninstall', plugin_id='demo')}
        response = client.post('/api/plugins/demo/uninstall', headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()

        loaded['value'] = False
        gateway.plans = [_plan(action='enable', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='enable', plugin_id='demo')}
        response = client.put('/api/plugins/demo/enabled', json={'enabled': True},
                              headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()

        loaded['value'] = True
        gateway.plans = [_plan(action='disable', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='disable', plugin_id='demo')}
        response = client.put('/api/plugins/demo/enabled', json={'enabled': False},
                              headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()

        gateway.plans = [_plan(action='reload', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='reload', plugin_id='demo')}
        response = client.post('/api/plugins/demo/reload', headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()

        response = client.post('/api/plugins/demo/repository',
                               json={'repo_url': CUSTOM}, headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()
        response = client.delete('/api/plugins/demo/repository', headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()

        response = client.get('/api/pim/tasks/task-' + 'c' * 32, headers=headers)
        assert response.status_code == 200, response.text
        assert_slave_calls()


def test_plugins_list_and_old_read_routes(tmp_path, monkeypatch):
    gateway = FakeGateway()
    gateway.repositories.append(
        {'repo_id': CUSTOM_ID, 'name': 'Community', 'priority': 2,
         'allow_install': True})
    custom_id = CUSTOM_ID
    gateway.search_results[custom_id] = {'items': [{
        'plugin_id': 'demo2', 'latest_version': '3.0', 'version_count': 1,
        'name': 'Demo2', 'version': '3.0', 'description': 'custom desc',
        'authors': [], 'labels': [], 'repository_url': 'https://github.com/a/demo2',
        'license': '未知', 'license_url': '', 'downloads': 0, 'readme_url': '',
        'last_update_time': None, 'dependencies': {},
    }]}
    gateway.versions_results[('official', 'demo')] = {'items': [{
        'plugin_id': 'demo', 'version': '2.0', 'tag_name': 'v2.0', 'prerelease': False,
        'compatible': True, 'has_digest': True, 'digest_resolvable': True, 'size': 10,
        'released_at': 1700000000, 'download_url': 'https://download.example/demo.mcdr',
        'download_count': 42, 'description': 'release desc',
    }]}
    monkeypatch.setattr(plugin_service_module, 'get_plugins_info', lambda server: [
        {'id': 'demo', 'version': '1.0', 'version_latest': '1.0'},
        {'id': 'other', 'version': '1.0', 'version_latest': '1.0'},
    ])
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    with TestClient(_app(service)) as client:
        listed = client.get('/api/plugins')
        assert listed.status_code == 200, listed.text
        plugins = listed.json()['data']['plugins']
        by_id = {p['id']: p for p in plugins}
        assert by_id['demo']['version_latest'] == '1.0'
        assert by_id['other']['version_latest'] == '1.0'
        assert not [call for call in gateway.calls if call[0] in (
            'list_repositories', 'search', 'versions', 'list_installed', 'list_bindings')]
        updates = client.get('/api/plugins/update-status')
        assert updates.status_code == 200, updates.text
        update_by_id = {p['plugin_id']: p for p in updates.json()['data']['items']}
        assert update_by_id['demo']['version_latest'] == '2.0'
        assert update_by_id['demo']['origin_status'] == 'inferred'
        assert update_by_id['demo']['origin_repo_id'] == 'official'
        assert update_by_id['other']['version_latest'] == '1.0'
        assert update_by_id['other']['origin_status'] == 'unknown'

        online = client.get('/api/plugins/online', params={'repo_url': CUSTOM})
        assert online.status_code == 200, online.text
        items = online.json()['data']['items']
        assert len(items) == 1
        row = items[0]
        assert row['id'] == 'demo2' and row['name'] == 'Demo2'
        assert row['version'] == '3.0' and row['latest_version'] == '3.0'
        assert row['repository_url'] == 'https://github.com/a/demo2'
        assert row['link'] == 'https://github.com/a/demo2'
        assert row['description'] == 'custom desc'
        assert row['authors'] == [] and row['dependencies'] == {} and row['labels'] == []
        assert row['license'] == '未知' and row['downloads'] == 0
        assert row['last_update_time'] is None
        search_calls = [c for c in gateway.calls if c[0] == 'search']
        assert search_calls[-1][1]['repo_id'] == custom_id

        before = len(gateway.calls)
        bad = client.get('/api/plugins/online', params={'repo_url': 'https://evil.example/x'})
        assert bad.status_code == 404 and bad.json()['code'] == 'repo_not_found'
        assert len(gateway.calls) == before

        official = client.get('/api/plugins/online', params={'repo_url': MCDR_OFFICIAL_CATALOGUE_URL})
        assert official.status_code == 200
        first = official.json()['data']['items'][0]
        assert first['id'] == 'demo' and first['name'] == 'Demo'
        assert first['authors'] == [{'name': 'Alice', 'link': 'https://alice.example'}]
        assert first['dependencies'] == {'python': '>=3.10'}
        assert first['downloads'] == 12 and first['last_update_time'] == 1700000000

        gateway.search_results['pf'] = {'error': 'source_unavailable'}
        unavailable = client.get('/api/plugins/online', params={'repo_url': PF_PLUGIN_CATALOGUE_URL})
        assert unavailable.status_code == 200 and unavailable.json()['data']['items'] == []

        gateway.search_results['pf'] = {'error': 'repository_config_invalid'}
        invalid = client.get('/api/plugins/online', params={'repo_url': PF_PLUGIN_CATALOGUE_URL})
        assert invalid.status_code == 503 and invalid.json()['code'] == 'repository_config_invalid'
        gateway.search_results['pf'] = {'items': []}

        repository = client.get('/api/plugins/demo/repository')
        assert repository.status_code == 200, repository.text
        repository_data = repository.json()['data']
        assert repository_data['repository'] == {
            'repo_id': 'official', 'url': MCDR_OFFICIAL_CATALOGUE_URL, 'is_official': True,
            'name_key': 'official', 'name': None,
        }
        assert repository_data['origin_status'] == 'inferred'
        assert repository_data['origin_label'] == 'MCDReforged'
        assert repository_data['origin_repo_id'] == 'official'
        custom_repo = client.get('/api/plugins/demo2/repository')
        assert custom_repo.status_code == 200
        assert custom_repo.json()['data']['repository'] == {
            'repo_id': custom_id, 'url': CUSTOM, 'is_official': False,
            'name_key': 'custom', 'name': 'Community',
        }
        assert custom_repo.json()['data']['origin_status'] == 'inferred'
        assert custom_repo.json()['data']['origin_label'] == 'Community'
        assert custom_repo.json()['data']['origin_repo_id'] == custom_id
        missing = client.get('/api/plugins/ghost/repository')
        assert missing.status_code == 200
        assert missing.json()['data'] == {
            'repository': None, 'origin_status': 'unknown', 'origin_label': None,
            'origin_repo_id': None,
        }

        online_by_id = client.get('/api/plugins/online', params={'repo_id': custom_id})
        assert online_by_id.status_code == 200, online_by_id.text
        assert [row['id'] for row in online_by_id.json()['data']['items']] == ['demo2']
        assert [c for c in gateway.calls if c[0] == 'search'][-1][1]['repo_id'] == custom_id
        assert client.get('/api/plugins/online',
                          params={'repo_id': custom_id, 'repo_url': CUSTOM}).status_code == 422
        unknown_id = client.get('/api/plugins/online', params={'repo_id': 'missing-repo'})
        assert unknown_id.status_code == 404 and unknown_id.json()['code'] == 'repo_not_found'

        versions = client.get('/api/plugins/demo/versions',
                              params={'repo_url': MCDR_OFFICIAL_CATALOGUE_URL})
        assert versions.status_code == 200, versions.text
        assert versions.json()['data']['versions'] == [{
            'version': '2.0', 'tag_name': 'v2.0', 'prerelease': False,
            'released_at': 1700000000, 'download_url': 'https://download.example/demo.mcdr',
            'download_count': 42, 'size': 10, 'description': 'release desc',
        }]
        versions_by_id = client.get('/api/plugins/demo/versions',
                                    params={'repo_id': 'official'})
        assert versions_by_id.status_code == 200
        assert versions_by_id.json()['data']['versions'] == versions.json()['data']['versions']
        missing_versions = client.get('/api/plugins/ghost/versions',
                                      params={'repo_url': MCDR_OFFICIAL_CATALOGUE_URL})
        assert missing_versions.status_code == 200
        assert missing_versions.json()['data']['versions'] == []
        bad_versions = client.get('/api/plugins/demo/versions',
                                  params={'repo_url': 'https://evil.example/x'})
        assert bad_versions.status_code == 404 and bad_versions.json()['code'] == 'repo_not_found'
        bad_versions_id = client.get('/api/plugins/demo/versions',
                                     params={'repo_id': 'missing-repo'})
        assert bad_versions_id.status_code == 404
        assert bad_versions_id.json()['code'] == 'repo_not_found'

    gateway.raise_on.add('search')
    gateway.raise_on.add('versions')
    with TestClient(_app(service)) as client:
        response = client.get('/api/plugins/online',
                              params={'repo_url': MCDR_OFFICIAL_CATALOGUE_URL})
        assert response.status_code == 503 and response.json()['code'] == 'pim_unavailable'
        response = client.get('/api/plugins/demo/repository')
        assert response.status_code == 503 and response.json()['code'] == 'pim_unavailable'
        response = client.get('/api/plugins/demo/versions',
                              params={'repo_url': MCDR_OFFICIAL_CATALOGUE_URL})
        assert response.status_code == 503 and response.json()['code'] == 'pim_unavailable'


def test_install_update_uninstall_routes_use_plans_and_tasks(tmp_path, monkeypatch):
    gateway = FakeGateway()
    gateway.installed = ['demo']
    records = []
    monkeypatch.setattr(plugin_router_module, 'record_operation',
                        lambda admin, **kwargs: records.append((admin, kwargs)))
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    with TestClient(_app(service)) as client:
        response = client.post('/api/plugins/fresh/install',
                               json={'version': '1.0', 'repo_url': CUSTOM})
        assert response.status_code == 200, response.text
        assert response.json()['data']['task_id'] == 'task-' + 'c' * 32
        plan_call = [c for c in gateway.calls if c[0] == 'create_plan'][-1][1]
        assert plan_call['request'] == {
            'action': 'install', 'plugin_id': 'fresh', 'repo_id': CUSTOM_ID,
            'confirm_disabled': True, 'version': '1.0',
        }
        response = client.post('/api/plugins/fresh/install',
                               json={'version': '1.0', 'repo_id': CUSTOM_ID})
        assert response.status_code == 200, response.text
        plan_call = [c for c in gateway.calls if c[0] == 'create_plan'][-1][1]
        assert plan_call['request'] == {
            'action': 'install', 'plugin_id': 'fresh', 'repo_id': CUSTOM_ID,
            'confirm_disabled': True, 'version': '1.0',
        }
        response = client.post('/api/plugins/fresh/install',
                               json={'repo_id': 'missing-repo'})
        assert response.status_code == 404 and response.json()['code'] == 'repo_not_found'
        response = client.post('/api/plugins/fresh/install',
                               json={'repo_id': CUSTOM_ID, 'repo_url': CUSTOM})
        assert response.status_code == 422
        apply_call = [c for c in gateway.calls if c[0] == 'apply_plan'][-1][1]
        assert apply_call['confirmation'] == 'b' * 64
        assert apply_call['idempotency_key'].startswith('legacy-')
        assert records[-1][1]['operation_type'] == 'pim.install_plugin'
        assert records[-1][1]['detail']['plugin_id'] == 'fresh'
        assert records[-1][1]['detail']['task_id'] == 'task-' + 'c' * 32

        gateway.plans = [_plan(action='update', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='update', plugin_id='demo')}
        response = client.post('/api/plugins/demo/update', json={})
        assert response.status_code == 200, response.text
        plan_call = [c for c in gateway.calls if c[0] == 'create_plan'][-1][1]
        assert plan_call['request']['action'] == 'update'
        assert plan_call['request']['repo_id'] == 'official'
        assert records[-1][1]['operation_type'] == 'pim.update_plugin'

        gateway.plans = [_plan(action='update', plugin_id='demo')]
        response = client.post('/api/plugins/demo/update', json={'repo_id': CUSTOM_ID})
        assert response.status_code == 200, response.text
        plan_call = [c for c in gateway.calls if c[0] == 'create_plan'][-1][1]
        assert plan_call['request']['action'] == 'update'
        assert plan_call['request']['repo_id'] == CUSTOM_ID
        response = client.post('/api/plugins/demo/update', json={'repo_id': 'missing-repo'})
        assert response.status_code == 404 and response.json()['code'] == 'repo_not_found'

        gateway.plans = [_plan(status='no_changes', action='update', plugin_id='demo')]
        gateway.noop_result = {'task': _task(action='update', plugin_id='demo')}
        before_apply = len([c for c in gateway.calls if c[0] == 'apply_plan'])
        response = client.post('/api/plugins/demo/update', json={})
        assert response.status_code == 200, response.text
        noop_call = [c for c in gateway.calls if c[0] == 'noop_task'][-1][1]
        assert noop_call['action'] == 'update' and noop_call['plugin_id'] == 'demo'
        assert noop_call['message'] == '插件 demo 已是最新版本'
        assert len([c for c in gateway.calls if c[0] == 'apply_plan']) == before_apply

        gateway.plans = [_plan(status='blocked', plugin_id='demo',
                               blocked=[{'code': 'protected_object', 'plugin_id': 'demo'}])]
        response = client.post('/api/plugins/demo/update', json={})
        assert response.status_code == 500
        assert response.json()['code'] == 'pim_task_create_failed'
        assert '受保护' in response.json()['message']

        gateway.plans = [{'error': 'plugin_not_found'}]
        response = client.post('/api/plugins/ghost/install', json={})
        assert response.status_code == 500 and response.json()['code'] == 'pim_task_create_failed'
        assert '未收录' in response.json()['message']

        before = len(gateway.calls)
        response = client.post('/api/plugins/fresh/install',
                               json={'repo_url': 'https://evil.example/x'})
        assert response.status_code == 404 and response.json()['code'] == 'repo_not_found'
        assert len(gateway.calls) == before

        gateway.plans = [_plan()]
        gateway.apply_error = {'error': 'plan_stale'}
        response = client.post('/api/plugins/demo/update', json={})
        assert response.status_code == 500 and response.json()['code'] == 'pim_task_create_failed'
        assert '刷新' in response.json()['message']
        gateway.apply_error = None

        gateway.plans = [_plan(action='uninstall', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='uninstall', plugin_id='demo')}
        response = client.post('/api/plugins/demo/uninstall')
        assert response.status_code == 200, response.text
        plan_call = [c for c in gateway.calls if c[0] == 'create_plan'][-1][1]
        assert plan_call['request'] == {
            'action': 'uninstall', 'plugin_id': 'demo', 'link_dependents': 'disable',
        }
        assert records[-1][1]['operation_type'] == 'pim.uninstall_plugin'

        gateway.plans = [_plan(status='blocked', action='uninstall', plugin_id='ghost',
                               blocked=[{'code': 'not_installed', 'plugin_id': 'ghost'}])]
        response = client.post('/api/plugins/ghost/uninstall')
        assert response.status_code == 500 and '未安装' in response.json()['message']

    gateway.plans = []
    gateway.raise_on.add('create_plan')
    with TestClient(_app(service)) as client:
        response = client.post('/api/plugins/demo/update', json={})
        assert response.status_code == 503 and response.json()['code'] == 'pim_unavailable'


def test_toggle_and_reload_sync_actions(tmp_path, monkeypatch):
    gateway = FakeGateway()
    records = []
    monkeypatch.setattr(plugin_router_module, 'record_operation',
                        lambda admin, **kwargs: records.append((admin, kwargs)))
    state = {'loaded': True, 'unloaded': {}}
    server = _server(tmp_path)
    server.get_plugin_instance = lambda plugin_id: object() if state['loaded'] else None
    server.load_plugin = lambda path: state.setdefault('load_result', True)
    monkeypatch.setattr(plugin_service_module, 'load_plugin_info',
                        lambda server: ({}, state['unloaded'], [], []))
    service = PluginService(server, gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    with TestClient(_app(service)) as client:
        response = client.put('/api/plugins/demo/enabled', json={'enabled': True})
        assert response.status_code == 200, response.text
        assert response.json()['message'] == '插件 demo 已处于加载状态'
        assert not gateway.calls

        state['loaded'] = False
        response = client.put('/api/plugins/demo/enabled', json={'enabled': False})
        assert response.status_code == 400 and response.json()['code'] == 'plugin_action_failed'
        assert '当前未加载，无需禁用' in response.json()['message']

        gateway.plans = [_plan(action='enable', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='enable', plugin_id='demo')}
        gateway.task_results = [_task(action='enable', plugin_id='demo')]
        response = client.put('/api/plugins/demo/enabled', json={'enabled': True})
        assert response.status_code == 200, response.text
        assert response.json()['message'] == '插件 demo 已启用'
        assert records[-1][1]['operation_type'] == 'plugin.toggle'

        state['loaded'] = True
        gateway.plans = [_plan(action='disable', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='disable', plugin_id='demo')}
        gateway.task_results = [_task(action='disable', plugin_id='demo')]
        response = client.put('/api/plugins/demo/enabled', json={'enabled': False})
        assert response.status_code == 200, response.text
        assert response.json()['message'] == '插件 demo 已禁用'

        gateway.plans = [_plan(action='reload', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='reload', plugin_id='demo')}
        gateway.task_results = [_task(action='reload', plugin_id='demo')]
        response = client.post('/api/plugins/demo/reload')
        assert response.status_code == 200, response.text
        assert response.json()['message'] == '插件 demo 已重载'
        assert records[-1][1]['operation_type'] == 'plugin.reload'

        gateway.plans = [_plan(action='reload', plugin_id='demo')]
        gateway.apply_result = {'task': _task(action='reload', plugin_id='demo')}
        gateway.task_results = [_task(stage='failed', action='reload', plugin_id='demo',
                                      error={'code': 'load_failed'})]
        response = client.post('/api/plugins/demo/reload')
        assert response.status_code == 400 and response.json()['code'] == 'plugin_action_failed'
        assert '加载插件失败' in response.json()['message']

        state['loaded'] = False
        state['unloaded'] = {'demo': {'path': '/tmp/demo.py'}}
        gateway.plans = [_plan(status='no_changes', action='enable', plugin_id='demo')]
        state['load_result'] = True
        response = client.put('/api/plugins/demo/enabled', json={'enabled': True})
        assert response.status_code == 200, response.text
        assert response.json()['message'] == '插件 demo 已加载'

        state['loaded'] = True
        gateway.plans = []
        gateway.raise_on.add('create_plan')
        response = client.put('/api/plugins/demo/enabled', json={'enabled': False})
        assert response.status_code == 400 and response.json()['code'] == 'plugin_action_failed'
        assert '当前 PIM 不支持' in response.json()['message']
        response = client.post('/api/plugins/demo/reload')
        assert response.status_code == 400 and response.json()['code'] == 'plugin_action_failed'
        assert '当前 PIM 不支持' in response.json()['message']


def test_task_status_pim_status_and_bootstrap_routes(tmp_path, monkeypatch):
    records = []
    monkeypatch.setattr(pim_router_module, 'record_operation',
                        lambda admin, **kwargs: records.append((admin, kwargs)))
    info = {
        'id': 'task-' + 'c' * 32, 'plugin_id': 'demo', 'action': 'install',
        'status': 'completed', 'message': '操作完成', 'all_messages': ['#1 succeeded:succeeded'],
    }
    calls = []
    service = SimpleNamespace(
        get_task_status=lambda **kwargs: calls.append(kwargs) or info,
        check_pim_status=lambda **kwargs: calls.append(kwargs) or {
            'status': 'success', 'pim_status': 'installed', 'message': 'PIM插件已安装'},
        install_pim_plugin_action=None,
    )
    async def install_success(**kwargs):
        return {'status': 'success', 'message': 'PIM插件已成功安装并加载', 'task_id': 'bootstrap-abc'}
    service.install_pim_plugin_action = install_success
    bootstrap = SimpleNamespace(completed_task=lambda task_id: (
        {'id': task_id, 'status': 'completed', 'message': '已连接外部 PIM',
         'all_messages': []} if task_id == 'bootstrap-abc' else None))
    app = _app(service)
    app.state.pim_bootstrap = bootstrap
    with TestClient(app) as client:
        task = client.get('/api/pim/tasks/' + 'task-' + 'c' * 32)
        assert task.status_code == 200, task.text
        assert task.json()['data']['task_info'] == info
        assert calls[-1]['task_id'] == 'task-' + 'c' * 32
        assert calls[-1]['admin'] == {'username': 'admin'}
        hidden = client.get('/api/pim/tasks/bootstrap-abc')
        assert hidden.status_code == 200
        assert hidden.json()['data']['task_info']['id'] == 'bootstrap-abc'
        assert client.get('/api/pim/tasks/bootstrap-unknown').status_code == 404

        status = client.get('/api/pim/status')
        assert status.status_code == 200
        assert status.json()['data'] == {'pim_status': 'installed', 'message': 'PIM插件已安装'}
        assert calls[-1]['admin'] == {'username': 'admin'} and calls[-1]['server_id'] == 'local'

        installed = client.post('/api/pim/bootstrap')
        assert installed.status_code == 200, installed.text
        assert installed.json()['message'] == 'PIM插件已成功安装并加载'
        assert installed.json()['data'] == {'task_id': 'bootstrap-abc'}
        assert records[-1][1]['operation_type'] == 'pim.install_pim_bootstrap'
        assert records[-1][1]['detail']['result'] == 'succeeded'
        assert records[-1][1]['detail']['task_id'] == 'bootstrap-abc'

        async def install_conflict(**kwargs):
            return {'status': 'error', 'message': '已有 PIM 副本，请先核对或启用它',
                    'code': 'pim_conflict', 'status_code': 409}
        service.install_pim_plugin_action = install_conflict
        conflict = client.post('/api/pim/bootstrap')
        assert conflict.status_code == 409 and conflict.json()['code'] == 'pim_conflict'
        assert records[-1][1]['detail']['result'] == 'failed'
        assert records[-1][1]['detail']['code'] == 'pim_conflict'

        service.get_task_status = lambda **kwargs: None
        missing = client.get('/api/pim/tasks/task-' + '0' * 32)
        assert missing.status_code == 404 and missing.json()['code'] == 'task_not_found'


def test_single_plugin_route_still_accepts_chat_session_query(tmp_path):
    service = SimpleNamespace(get_plugins_list=lambda: [{'id': 'guguwebui', 'version': '2.0'}])
    app = _app(service)
    with TestClient(app) as client:
        response = client.get('/api/plugins/guguwebui', params={'session_id': 'chat-session'})
        assert response.status_code == 200, response.text
        assert response.json()['data']['plugin']['id'] == 'guguwebui'
