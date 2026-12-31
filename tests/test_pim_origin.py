"""旧版接口的 PIM 2 来源状态、手动绑定、更新检查、错误消息与状态字段。"""

from __future__ import annotations

import asyncio
import hashlib
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from guguwebui.PIM import (PimConnectionError, PimService, PimUnavailableError,
                           create_gateway)
from guguwebui.PIM.pim_helper import bindings as bindings_module
from guguwebui.PIM.pim_helper.bindings import BindingStore
from guguwebui.PIM.pim_helper.state_db import database_path
from guguwebui.constant import DEFALUT_CONFIG, MCDR_OFFICIAL_CATALOGUE_URL, PF_PLUGIN_CATALOGUE_URL
from guguwebui.dependencies.auth import (
    get_current_admin, get_current_user, get_current_user_or_chat_session,
)
from guguwebui.routers import plugin_management_router as plugin_router_module
from guguwebui.routers.plugin_management_router import router as plugin_management_router
from guguwebui.routers.pim_router import router as pim_router
from guguwebui.services import plugin_service as plugin_service_module
from guguwebui.services.config_service import ConfigService
from guguwebui.services.plugin_service import PluginService, _blocked_message, _project_task
from guguwebui.structures import BusinessException
from guguwebui.web_server import business_exception_handler, request_validation_handler

CUSTOM = 'https://catalogue.example/index.json'
BROWSE = 'https://catalogue.example/browse.json'
CUSTOM_ID = 'custom-' + hashlib.sha256(CUSTOM.encode()).hexdigest()[:12]
BROWSE_ID = 'custom-' + hashlib.sha256(BROWSE.encode()).hexdigest()[:12]
SHA_A = 'a' * 64
SHA_B = 'b' * 64
SHA_C = 'c' * 64
SHA_D = 'd' * 64
SHA_E = 'e' * 64
SHA_F = 'f' * 64
SHA_G = '1' * 64


def _server(tmp_path):
    data = tmp_path / 'guguwebui'
    data.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(
        get_data_folder=lambda: str(data),
        get_plugin_instance=lambda plugin_id: None,
        get_plugin_metadata=lambda plugin_id: None,
        get_mcdr_config=lambda: {'plugin_directories': []},
        get_all_metadata=lambda: {},
        get_plugin_file_path=lambda plugin_id: None,
        get_disabled_plugin_list=lambda: [],
        get_unloaded_plugin_list=lambda: [],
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
        'repositories': [
            {'name': 'Community', 'url': CUSTOM},
            {'name': 'BrowseOnly', 'url': BROWSE},
        ],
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


class FakeGateway:
    def __init__(self):
        self.calls = []
        self.repositories = [
            {'repo_id': 'official', 'name': 'MCDReforged', 'priority': 0, 'allow_install': True},
            {'repo_id': 'pf', 'name': 'PF', 'priority': 1, 'allow_install': True},
            {'repo_id': CUSTOM_ID, 'name': 'Community', 'priority': 2, 'allow_install': True},
            {'repo_id': BROWSE_ID, 'name': 'BrowseOnly', 'priority': 3, 'allow_install': False},
        ]
        self.search_results = {}
        self.versions_results = {}
        self.installed_rows = []
        self.bindings = []
        self.status_result = {'recovery_required': False}
        self.connection_state = {
            'active_provider': 'embedded', 'health': 'ready', 'reason_code': None,
        }
        self.raise_on = set()

    def _maybe_raise(self, name):
        if name in self.raise_on:
            raise PimConnectionError('当前 PIM 不支持该能力，请检查外部插件版本')

    def list_repositories(self):
        self.calls.append(('list_repositories', {}))
        self._maybe_raise('list_repositories')
        return {'items': list(self.repositories)}

    def search(self, repo_id, q='', offset=0, limit=50):
        self.calls.append(('search', {'repo_id': repo_id, 'q': q,
                                      'offset': offset, 'limit': limit}))
        self._maybe_raise('search')
        data = self.search_results.get(repo_id, {'items': []})
        if 'error' in data:
            return dict(data)
        items = [row for row in data['items']
                 if q.lower() in str(row.get('plugin_id', '')).lower()]
        return {'items': items[offset:offset + limit], 'total': len(items),
                'offset': offset, 'limit': limit, 'repo_id': repo_id,
                'stale': False, 'fetched_at': 1}

    def versions(self, repo_id, plugin_id, version=None, offset=0, limit=50):
        self.calls.append(('versions', {'repo_id': repo_id, 'plugin_id': plugin_id,
                                        'version': version, 'offset': offset,
                                        'limit': limit}))
        self._maybe_raise('versions')
        data = self.versions_results.get((repo_id, plugin_id), {'items': []})
        if 'error' in data:
            return dict(data)
        items = data['items']
        return {'items': items[offset:offset + limit], 'total': len(items),
                'offset': offset, 'limit': limit, 'repo_id': repo_id,
                'stale': False, 'fetched_at': 1}

    def list_installed(self, offset=0, limit=None):
        self.calls.append(('list_installed', {'offset': offset, 'limit': limit}))
        self._maybe_raise('list_installed')
        items = list(self.installed_rows)
        end = None if limit is None else offset + limit
        return {'items': items[offset:end], 'total': len(items),
                'offset': offset, 'limit': limit}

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

    def status(self):
        self.calls.append(('status', {}))
        self._maybe_raise('status')
        return dict(self.connection_state)


def _search_row(plugin_id):
    return {'plugin_id': plugin_id, 'latest_version': '1.0', 'version_count': 1,
            'name': plugin_id, 'version': '1.0', 'description': '',
            'authors': [], 'labels': [], 'repository_url': '', 'license': '未知',
            'license_url': '', 'downloads': 0, 'readme_url': '',
            'last_update_time': None, 'dependencies': {}}


def _version(version, *, prerelease=False, compatible=True):
    return {'plugin_id': 'demo', 'version': version, 'tag_name': version,
            'prerelease': prerelease, 'compatible': compatible, 'has_digest': True,
            'digest_resolvable': True, 'size': 10, 'released_at': 1,
            'download_url': '', 'download_count': 0, 'description': ''}


def _plugin(plugin_id, version='1.0'):
    return {'id': plugin_id, 'name': plugin_id, 'version': version,
            'version_latest': version, 'status': 'loaded'}


def test_plugins_version_latest_uses_origin_priority_installability_and_compatibility(
        tmp_path, monkeypatch):
    gateway = FakeGateway()
    gateway.search_results = {
        'official': {'items': [_search_row(pid) for pid in (
            'verified_p', 'bound_p', 'inferred_p', 'no_update',
            'incompatible_only')]},
        'pf': {'items': [_search_row('verified_p'), _search_row('inferred_p'),
                         _search_row('pf_only')]},
        CUSTOM_ID: {'items': [_search_row('bound_p')]},
        BROWSE_ID: {'items': [_search_row('browse_p')]},
    }
    gateway.versions_results = {
        ('pf', 'verified_p'): {'items': [_version('2.0')]},
        ('official', 'verified_p'): {'items': [_version('9.0')]},
        (CUSTOM_ID, 'bound_p'): {'items': [_version('3.0')]},
        ('official', 'bound_p'): {'items': [_version('8.0')]},
        ('official', 'inferred_p'): {'items': [
            _version('1.0'), _version('2.0', prerelease=True),
            _version('3.0', compatible=False), _version('4.0')]},
        ('pf', 'pf_only'): {'items': [
            _version('1.2.0'), _version('1.10.0'), _version('2.0.0', prerelease=True)]},
        (BROWSE_ID, 'browse_p'): {'items': [_version('5.0')]},
        ('official', 'no_update'): {'items': [_version('2.0')]},
        ('official', 'incompatible_only'): {'items': [
            _version('3.0', compatible=False), _version('1.5', prerelease=True)]},
    }
    gateway.installed_rows = [
        {'plugin_id': 'verified_p', 'version': '1.0', 'fingerprint': SHA_A,
         'repo_id': 'pf', 'loaded': True},
        {'plugin_id': 'bound_p', 'version': '1.0', 'fingerprint': SHA_B,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'inferred_p', 'version': '1.0', 'fingerprint': SHA_C,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'pf_only', 'version': '1.0', 'fingerprint': SHA_D,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'browse_p', 'version': '1.0', 'fingerprint': SHA_E,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'no_update', 'version': '2.0', 'fingerprint': SHA_F,
         'repo_id': 'official', 'loaded': True},
        {'plugin_id': 'incompatible_only', 'version': '1.0', 'fingerprint': SHA_G,
         'repo_id': 'official', 'loaded': True},
    ]
    gateway.bindings = [{
        'plugin_id': 'bound_p', 'version': '1.0', 'sha256': SHA_B,
        'repo_id': CUSTOM_ID, 'bound_at': 1, 'bound_by': 'admin',
    }]
    ids = ('verified_p', 'bound_p', 'inferred_p', 'pf_only', 'browse_p',
           'no_update', 'incompatible_only', 'unknown_p')
    monkeypatch.setattr(plugin_service_module, 'get_plugins_info',
                        lambda server: [_plugin(pid, '2.0' if pid == 'no_update' else '1.0')
                                        for pid in ids])
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    with TestClient(_app(service)) as client:
        fast = client.get('/api/plugins')
        assert fast.status_code == 200, fast.text
        assert not gateway.calls
        response = client.get('/api/plugins/update-status')
        assert response.status_code == 200, response.text
    by_id = {row['plugin_id']: row for row in response.json()['data']['items']}
    assert by_id['verified_p']['version_latest'] == '2.0'
    assert by_id['verified_p']['origin_status'] == 'verified'
    assert by_id['verified_p']['origin_repo_id'] == 'pf'
    assert by_id['verified_p']['repository'] == {
        'repo_id': 'pf', 'is_official': False, 'name_key': 'loose_repo', 'name': None,
    }
    assert by_id['bound_p']['origin_status'] == 'bound'
    assert by_id['bound_p']['repository']['repo_id'] == CUSTOM_ID
    assert by_id['inferred_p']['origin_status'] == 'inferred'
    assert by_id['inferred_p']['repository']['name_key'] == 'official'
    assert by_id['unknown_p']['origin_status'] == 'unknown'
    assert by_id['unknown_p']['repository'] is None
    assert by_id['bound_p']['version_latest'] == '3.0'
    assert by_id['inferred_p']['version_latest'] == '4.0'
    assert by_id['pf_only']['version_latest'] == '1.10.0'
    assert by_id['browse_p']['version_latest'] == '1.0'
    assert by_id['no_update']['version_latest'] == '2.0'
    assert by_id['incompatible_only']['version_latest'] == '1.0'
    assert by_id['unknown_p']['version_latest'] == '1.0'
    version_calls = [call[1] for call in gateway.calls if call[0] == 'versions']
    assert ('official', 'verified_p') not in [
        (call['repo_id'], call['plugin_id']) for call in version_calls]
    assert ('official', 'bound_p') not in [
        (call['repo_id'], call['plugin_id']) for call in version_calls]
    assert ('pf', 'verified_p') in [
        (call['repo_id'], call['plugin_id']) for call in version_calls]
    assert not [call for call in version_calls if call['plugin_id'] == 'browse_p']


def test_plugin_repository_origin_status_priority_and_invalidation(tmp_path):
    gateway = FakeGateway()
    gateway.search_results = {
        'official': {'items': [_search_row(pid) for pid in (
            'verified_p', 'bound_p', 'inferred_p', 'changed_p', 'version_changed_p',
            'missing_repo_p')]},
        'pf': {'items': [_search_row('verified_p'), _search_row('inferred_p')]},
    }
    gateway.installed_rows = [
        {'plugin_id': 'verified_p', 'version': '1.0', 'fingerprint': SHA_A,
         'repo_id': 'pf', 'loaded': True},
        {'plugin_id': 'bound_p', 'version': '1.0', 'fingerprint': SHA_B,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'inferred_p', 'version': '1.0', 'fingerprint': SHA_C,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'changed_p', 'version': '1.0', 'fingerprint': SHA_D,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'version_changed_p', 'version': '2.0', 'fingerprint': SHA_E,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'missing_repo_p', 'version': '1.0', 'fingerprint': SHA_F,
         'repo_id': None, 'loaded': True},
    ]
    gateway.bindings = [
        {'plugin_id': 'verified_p', 'version': '1.0', 'sha256': SHA_A,
         'repo_id': CUSTOM_ID, 'bound_at': 1, 'bound_by': 'admin'},
        {'plugin_id': 'bound_p', 'version': '1.0', 'sha256': SHA_B,
         'repo_id': CUSTOM_ID, 'bound_at': 1, 'bound_by': 'admin'},
        {'plugin_id': 'changed_p', 'version': '1.0', 'sha256': SHA_A,
         'repo_id': CUSTOM_ID, 'bound_at': 1, 'bound_by': 'admin'},
        {'plugin_id': 'version_changed_p', 'version': '1.0', 'sha256': SHA_E,
         'repo_id': CUSTOM_ID, 'bound_at': 1, 'bound_by': 'admin'},
        {'plugin_id': 'missing_repo_p', 'version': '1.0', 'sha256': SHA_F,
         'repo_id': 'custom-deadbeef0000', 'bound_at': 1, 'bound_by': 'admin'},
    ]
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    with TestClient(_app(service)) as client:
        verified = client.get('/api/plugins/verified_p/repository').json()['data']
        assert verified['origin_status'] == 'verified'
        assert verified['origin_label'] == 'PF'
        assert verified['origin_repo_id'] == 'pf'
        assert verified['repository'] == {
            'repo_id': 'pf', 'url': PF_PLUGIN_CATALOGUE_URL, 'is_official': False,
            'name_key': 'loose_repo', 'name': None,
        }
        bound = client.get('/api/plugins/bound_p/repository').json()['data']
        assert bound['origin_status'] == 'bound'
        assert bound['origin_label'] == 'Community'
        assert bound['origin_repo_id'] == CUSTOM_ID
        assert bound['repository'] == {
            'repo_id': CUSTOM_ID, 'url': CUSTOM, 'is_official': False,
            'name_key': 'custom', 'name': 'Community',
        }
        inferred = client.get('/api/plugins/inferred_p/repository').json()['data']
        assert inferred['origin_status'] == 'inferred'
        assert inferred['origin_label'] == 'MCDReforged'
        assert inferred['origin_repo_id'] == 'official'
        assert inferred['repository']['name_key'] == 'official'
        unknown = client.get('/api/plugins/unknown_p/repository').json()['data']
        assert unknown == {'repository': None, 'origin_status': 'unknown',
                           'origin_label': None, 'origin_repo_id': None}
        # 指纹变化 / 版本变化 / 绑定来源已从配置移除时绑定失效，回落到推断来源。
        for plugin_id in ('changed_p', 'version_changed_p', 'missing_repo_p'):
            data = client.get(f'/api/plugins/{plugin_id}/repository').json()['data']
            assert data['origin_status'] == 'inferred', plugin_id
            assert data['repository']['name_key'] == 'official', plugin_id

    bad_config = PluginService(
        _server(tmp_path), gateway=gateway,
        config_service=SimpleNamespace(get_config=lambda: (_ for _ in ()).throw(ValueError('bad'))))
    with TestClient(_app(bad_config)) as client:
        response = client.get('/api/plugins/inferred_p/repository')
        assert response.status_code == 503
        assert response.json()['code'] == 'repository_config_invalid'


def test_bind_and_unbind_routes_validate_audit_and_guard(tmp_path, monkeypatch):
    gateway = FakeGateway()
    gateway.search_results = {'official': {'items': [_search_row('demo')]}}
    gateway.installed_rows = [
        {'plugin_id': 'demo', 'version': '1.0', 'fingerprint': SHA_A,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'nofp', 'version': '1.0', 'fingerprint': None,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'dup', 'version': '1.0', 'fingerprint': SHA_B,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'dup', 'version': '1.0', 'fingerprint': SHA_C,
         'repo_id': None, 'loaded': True},
    ]
    records = []
    monkeypatch.setattr(plugin_router_module, 'record_operation',
                        lambda admin, **kwargs: records.append((admin, kwargs)))
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    app = _app(service)
    with TestClient(app) as client:
        response = client.post('/api/plugins/demo/repository', json={'repo_url': CUSTOM})
        assert response.status_code == 200, response.text
        data = response.json()['data']
        assert data['origin_status'] == 'bound' and data['origin_label'] == 'Community'
        assert data['origin_repo_id'] == CUSTOM_ID
        assert data['repository'] == {
            'repo_id': CUSTOM_ID, 'url': CUSTOM, 'is_official': False,
            'name_key': 'custom', 'name': 'Community',
        }
        bind_call = [call for call in gateway.calls if call[0] == 'bind_origin'][-1][1]
        assert bind_call == {
            'plugin_id': 'demo', 'version': '1.0', 'sha256': SHA_A,
            'repo_id': CUSTOM_ID, 'admin': {'username': 'admin', 'admin': True},
            'server_id': 'local',
        }
        assert records[-1][1]['operation_type'] == 'pim.plugin_repository_bind'
        assert records[-1][1]['detail'] == {
            'plugin_id': 'demo', 'repo_id': CUSTOM_ID, 'version': '1.0',
            'result': 'succeeded',
        }
        assert CUSTOM not in str(records[-1])
        assert client.get('/api/plugins/demo/repository').json()['data']['origin_status'] == 'bound'

        for name, expected in (('Community', CUSTOM_ID), ('official', 'official'),
                               ('PF', 'pf'), ('loose_repo', 'pf'),
                               (CUSTOM_ID, CUSTOM_ID)):
            response = client.post('/api/plugins/demo/repository', json={'name': name})
            assert response.status_code == 200, (name, response.text)
            assert response.json()['data']['binding']['repo_id'] == expected

        removed = client.delete('/api/plugins/demo/repository')
        assert removed.status_code == 200, removed.text
        assert removed.json()['data'] == {'plugin_id': 'demo', 'removed': 1}
        assert records[-1][1]['operation_type'] == 'pim.plugin_repository_unbind'
        assert records[-1][1]['detail']['plugin_id'] == 'demo'
        assert client.get('/api/plugins/demo/repository').json()['data']['origin_status'] == 'inferred'

        by_id = client.post('/api/plugins/demo/repository', json={'repo_id': CUSTOM_ID})
        assert by_id.status_code == 200, by_id.text
        assert by_id.json()['data']['binding']['repo_id'] == CUSTOM_ID
        assert by_id.json()['data']['origin_repo_id'] == CUSTOM_ID
        assert by_id.json()['data']['origin_status'] == 'bound'
        assert client.delete('/api/plugins/demo/repository').status_code == 200

        before = len(gateway.calls)
        unknown_url = client.post('/api/plugins/demo/repository',
                                  json={'repo_url': 'https://evil.example/x'})
        assert unknown_url.status_code == 404 and unknown_url.json()['code'] == 'repo_not_found'
        unknown_id = client.post('/api/plugins/demo/repository',
                                 json={'repo_id': 'missing-repo'})
        assert unknown_id.status_code == 404 and unknown_id.json()['code'] == 'repo_not_found'
        unknown_name = client.post('/api/plugins/demo/repository', json={'name': 'nope'})
        assert unknown_name.status_code == 404 and unknown_name.json()['code'] == 'repo_not_found'
        assert len(gateway.calls) == before

        missing_plugin = client.post('/api/plugins/ghost/repository', json={'repo_url': CUSTOM})
        assert missing_plugin.status_code == 404
        assert missing_plugin.json()['code'] == 'plugin_not_found'
        no_fp = client.post('/api/plugins/nofp/repository', json={'repo_url': CUSTOM})
        assert no_fp.status_code == 400 and no_fp.json()['code'] == 'binding_unavailable'
        duplicate = client.post('/api/plugins/dup/repository', json={'repo_url': CUSTOM})
        assert duplicate.status_code == 409 and duplicate.json()['code'] == 'duplicate_copies'

        for payload in ({'path': 'x'}, {'repo_url': 1}, {'name': 123},
                        {'repo_url': CUSTOM, 'name': 'Community'}, {}, {'repo_url': '  '},
                        {'repo_url': CUSTOM, 'x': 1}, {'repo_id': 1}, {'repo_id': ''},
                        {'repo_id': '  '}, {'repo_id': 'bad/id'},
                        {'repo_id': CUSTOM_ID, 'repo_url': CUSTOM},
                        {'repo_id': CUSTOM_ID, 'name': 'Community'}):
            response = client.post('/api/plugins/demo/repository', json=payload)
            assert response.status_code == 422, payload
            assert response.json()['code'] == 'validation_error'

        for query in ('?foo=1', '?serverId=a&serverId=b', '?serverId=bad/value'):
            assert client.post('/api/plugins/demo/repository' + query,
                               json={'repo_url': CUSTOM}).status_code == 422
            assert client.delete('/api/plugins/demo/repository' + query).status_code == 422

        for plugin_id, status, code in (('guguwebui', 400, 'webui_self_operation'),
                                        ('pim_helper', 409, 'pim_host_managed')):
            posted = client.post(f'/api/plugins/{plugin_id}/repository',
                                 json={'repo_url': CUSTOM})
            assert posted.status_code == status, (plugin_id, posted.text)
            assert posted.json()['code'] == code
            deleted = client.delete(f'/api/plugins/{plugin_id}/repository')
            assert deleted.status_code == status, (plugin_id, deleted.text)
            assert deleted.json()['code'] == code

        # 绑定后文件指纹变化：绑定失效，回落推断来源。
        response = client.post('/api/plugins/demo/repository', json={'repo_url': CUSTOM})
        assert response.status_code == 200
        gateway.installed_rows[0]['fingerprint'] = SHA_G
        changed = client.get('/api/plugins/demo/repository').json()['data']
        assert changed['origin_status'] == 'inferred'
        gateway.installed_rows[0]['fingerprint'] = SHA_A

        # 权限：非管理员 403，未登录 401。
        app.dependency_overrides.clear()
        app.dependency_overrides[get_current_user] = lambda: {'username': 'reader'}
        assert client.post('/api/plugins/demo/repository',
                           json={'repo_url': CUSTOM}).status_code == 403
        assert client.delete('/api/plugins/demo/repository').status_code == 403
        app.dependency_overrides.clear()
        assert client.post('/api/plugins/demo/repository',
                           json={'repo_url': CUSTOM}).status_code == 401
        assert client.delete('/api/plugins/demo/repository').status_code == 401


def test_old_external_without_binding_or_status_capability_returns_503(tmp_path):
    gateway = FakeGateway()
    gateway.search_results = {'official': {'items': [_search_row('demo')]}}
    gateway.installed_rows = [
        {'plugin_id': 'demo', 'version': '1.0', 'fingerprint': SHA_A,
         'repo_id': None, 'loaded': True},
    ]
    gateway.raise_on = {'list_bindings', 'bind_origin', 'unbind_origin', 'get_status'}
    monkeypatch_get_plugins = [_plugin('demo')]
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    original = plugin_service_module.get_plugins_info
    plugin_service_module.get_plugins_info = lambda server: list(monkeypatch_get_plugins)
    try:
        with TestClient(_app(service)) as client:
            assert client.post('/api/plugins/demo/repository',
                               json={'repo_url': CUSTOM}).status_code == 503
            assert client.post('/api/plugins/demo/repository',
                               json={'repo_url': CUSTOM}).json()['code'] == 'pim_unavailable'
            response = client.delete('/api/plugins/demo/repository')
            assert response.status_code == 503 and response.json()['code'] == 'pim_unavailable'
            repository = client.get('/api/plugins/demo/repository')
            assert repository.status_code == 200
            assert repository.json()['data']['origin_status'] == 'inferred'
            listed = client.get('/api/plugins')
            assert listed.status_code == 200
            assert listed.json()['data']['plugins'][0]['version_latest'] == '1.0'
    finally:
        plugin_service_module.get_plugins_info = original


def test_repo_id_queries_and_legacy_repo_url_compat(tmp_path):
    gateway = FakeGateway()
    gateway.search_results = {
        'official': {'items': [_search_row('demo')]},
        'pf': {'items': [_search_row('pf_demo')]},
        CUSTOM_ID: {'items': [_search_row('custom_demo')]},
    }
    gateway.versions_results = {
        ('official', 'demo'): {'items': [_version('2.0')]},
        (CUSTOM_ID, 'demo'): {'items': [_version('3.0')]},
    }
    gateway.installed_rows = [
        {'plugin_id': 'demo', 'version': '1.0', 'fingerprint': SHA_A,
         'repo_id': None, 'loaded': True},
        {'plugin_id': 'custom_demo', 'version': '1.0', 'fingerprint': SHA_B,
         'repo_id': None, 'loaded': True},
    ]
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    with TestClient(_app(service)) as client:
        by_id = client.get('/api/plugins/online', params={'repo_id': CUSTOM_ID})
        assert by_id.status_code == 200, by_id.text
        assert [row['id'] for row in by_id.json()['data']['items']] == ['custom_demo']
        search_call = [call for call in gateway.calls if call[0] == 'search'][-1][1]
        assert search_call['repo_id'] == CUSTOM_ID

        legacy = client.get('/api/plugins/online', params={'repo_url': CUSTOM})
        assert legacy.status_code == 200, legacy.text
        assert [row['id'] for row in legacy.json()['data']['items']] == ['custom_demo']
        assert [call for call in gateway.calls if call[0] == 'search'][-1][1]['repo_id'] == CUSTOM_ID

        both = client.get('/api/plugins/online',
                          params={'repo_id': CUSTOM_ID, 'repo_url': CUSTOM})
        assert both.status_code == 422 and both.json()['code'] == 'invalid_query'
        before = len(gateway.calls)
        unknown = client.get('/api/plugins/online', params={'repo_id': 'missing-repo'})
        assert unknown.status_code == 404 and unknown.json()['code'] == 'repo_not_found'
        assert len(gateway.calls) == before
        blank = client.get('/api/plugins/online', params={'repo_id': ''})
        assert blank.status_code == 200
        assert {row['id'] for row in blank.json()['data']['items']} == {
            'demo', 'pf_demo', 'custom_demo'}

        versions = client.get('/api/plugins/demo/versions', params={'repo_id': CUSTOM_ID})
        assert versions.status_code == 200, versions.text
        assert versions.json()['data']['versions'][0]['version'] == '3.0'
        assert [call for call in gateway.calls if call[0] == 'versions'][-1][1]['repo_id'] == CUSTOM_ID
        legacy_versions = client.get('/api/plugins/demo/versions', params={'repo_url': CUSTOM})
        assert legacy_versions.status_code == 200
        assert legacy_versions.json()['data']['versions'][0]['version'] == '3.0'
        bad_versions = client.get('/api/plugins/demo/versions',
                                  params={'repo_id': 'missing-repo'})
        assert bad_versions.status_code == 404 and bad_versions.json()['code'] == 'repo_not_found'
        conflict_versions = client.get('/api/plugins/demo/versions',
                                       params={'repo_id': CUSTOM_ID, 'repo_url': CUSTOM})
        assert conflict_versions.status_code == 422

        repo = client.get('/api/plugins/custom_demo/repository',
                          params={'repo_id': CUSTOM_ID})
        assert repo.status_code == 200, repo.text
        repo_data = repo.json()['data']
        assert repo_data['origin_status'] == 'inferred'
        assert repo_data['origin_repo_id'] == CUSTOM_ID
        assert repo_data['repository']['repo_id'] == CUSTOM_ID
        legacy_repo = client.get('/api/plugins/custom_demo/repository',
                                 params={'repo_url': CUSTOM})
        assert legacy_repo.status_code == 200
        assert legacy_repo.json()['data']['origin_repo_id'] == CUSTOM_ID
        wrong_repo = client.get('/api/plugins/demo/repository', params={'repo_id': 'pf'})
        assert wrong_repo.status_code == 200
        assert wrong_repo.json()['data'] == {
            'repository': None, 'origin_status': 'unknown',
            'origin_label': None, 'origin_repo_id': None,
        }
        bad_repo = client.get('/api/plugins/demo/repository',
                              params={'repo_id': 'missing-repo'})
        assert bad_repo.status_code == 404 and bad_repo.json()['code'] == 'repo_not_found'
        conflict_repo = client.get('/api/plugins/demo/repository',
                                   params={'repo_id': CUSTOM_ID, 'repo_url': CUSTOM})
        assert conflict_repo.status_code == 422


class _WebConfigServer:
    def load_config_simple(self, *args, **kwargs):
        config = dict(DEFALUT_CONFIG)
        config.update(_config())
        return config


def test_web_config_repository_sources_use_repo_id_without_urls():
    data = asyncio.run(ConfigService(_WebConfigServer()).get_web_config())
    sources = data['repository_sources']
    assert [source['repo_id'] for source in sources] == [
        'official', 'pf', CUSTOM_ID, BROWSE_ID]
    assert sources[0] == {
        'repo_id': 'official', 'name': 'MCDReforged', 'name_key': 'official',
        'is_official': True, 'is_loose': False, 'allow_install': True,
    }
    assert sources[1] == {
        'repo_id': 'pf', 'name': 'PF', 'name_key': 'loose_repo',
        'is_official': False, 'is_loose': True, 'allow_install': True,
    }
    assert sources[2] == {
        'repo_id': CUSTOM_ID, 'name': 'Community', 'name_key': 'custom',
        'is_official': False, 'is_loose': False, 'allow_install': True,
    }
    for source in sources:
        assert 'url' not in source
    rendered = str(sources)
    assert CUSTOM not in rendered and BROWSE not in rendered
    assert MCDR_OFFICIAL_CATALOGUE_URL not in rendered
    assert PF_PLUGIN_CATALOGUE_URL not in rendered


def test_binding_store_sqlite_persistence_invalidation_and_limits(tmp_path, monkeypatch):
    config = tmp_path / 'config'
    root = config / 'pim_helper' / 'v2'
    root.mkdir(parents=True)
    store = BindingStore(root)
    assert store.list() == [] and store.get('demo', '1.0', SHA_A) is None
    store.bind('demo', '1.0', SHA_A, 'official', 'admin', bound_at=10)
    assert store.get('demo', '1.0', SHA_A) == 'official'
    assert store.get('demo', '1.0', SHA_B) is None
    assert store.get('demo', '2.0', SHA_A) is None
    assert store.get('other', '1.0', SHA_A) is None
    db_path = database_path(root)
    assert db_path == config / 'guguwebui' / 'guguwebui.sqlite3'
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute('SELECT plugin_id, version, sha256, repo_id, bound_by '
                           'FROM pim_bindings').fetchone()
        assert row == ('demo', '1.0', SHA_A, 'official', 'admin')
    finally:
        conn.close()
    fresh = BindingStore(root)
    assert fresh.get('demo', '1.0', SHA_A) == 'official'
    assert fresh.list() == [{
        'plugin_id': 'demo', 'version': '1.0', 'sha256': SHA_A,
        'repo_id': 'official', 'bound_at': 10, 'bound_by': 'admin',
    }]
    # 重新绑定新文件后旧指纹记录被替换，回滚也不会重新生效。
    store.bind('demo', '2.0', SHA_B, 'pf', 'admin', bound_at=20)
    assert store.get('demo', '1.0', SHA_A) is None
    assert store.get('demo', '2.0', SHA_B) == 'pf'
    assert store.list(plugin_id='demo') == [{
        'plugin_id': 'demo', 'version': '2.0', 'sha256': SHA_B,
        'repo_id': 'pf', 'bound_at': 20, 'bound_by': 'admin',
    }]
    assert store.list(plugin_id='bad id') == []
    for args in [('bad id', '1.0', SHA_A, 'official', 'admin'),
                 ('demo', '1.0', SHA_A.upper(), 'official', 'admin'),
                 ('demo', '1.0', SHA_A, 'bad/repo', 'admin'),
                 ('demo', '1.0', 'a' * 63, 'official', 'admin'),
                 ('demo', '1.0', SHA_A, 'official', '')]:
        with pytest.raises(ValueError):
            store.bind(*args, bound_at=1)
    with pytest.raises(ValueError):
        store.bind('demo', '1.0', SHA_A, 'official', 'admin', bound_at=-1)
    assert store.unbind('demo') == 1
    assert store.unbind('demo') == 0 and store.list() == []
    assert BindingStore(tmp_path / 'missing').unbind('demo') == 0

    store.bind('demo', '1.0', SHA_A, 'official', 'admin', bound_at=1)
    monkeypatch.setattr(bindings_module, '_MAX_BYTES', 1)
    with pytest.raises(ValueError) as error:
        store.bind('other', '1.0', SHA_B, 'pf', 'admin', bound_at=2)
    assert str(error.value) == 'binding_limit'
    assert store.get('demo', '1.0', SHA_A) == 'official'
    assert store.get('other', '1.0', SHA_B) is None
    monkeypatch.undo()

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("UPDATE pim_bindings SET repo_id='bad/repo' WHERE plugin_id='demo'")
        conn.commit()
    finally:
        conn.close()
    assert store.get('demo', '1.0', SHA_A) is None
    assert store.list() == []

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("INSERT OR REPLACE INTO pim_meta(meta_key, meta_value) "
                     "VALUES('version:binding', '2')")
        conn.commit()
    finally:
        conn.close()
    assert store.list() == [] and store.get('demo', '1.0', SHA_A) is None
    with pytest.raises(ValueError) as error:
        store.bind('demo', '1.0', SHA_A, 'official', 'admin', bound_at=1)
    assert str(error.value) == 'state_version_unsupported'
    with pytest.raises(ValueError):
        store.unbind('demo')

    corrupt = tmp_path / 'corrupt' / 'pim_helper' / 'v2'
    corrupt.mkdir(parents=True)
    corrupt_db = database_path(corrupt)
    corrupt_db.parent.mkdir(parents=True, exist_ok=True)
    corrupt_db.write_bytes(b'not a sqlite database')
    assert BindingStore(corrupt).list() == []
    assert BindingStore(corrupt).get('demo', '1.0', SHA_A) is None
    with pytest.raises(OSError) as error:
        BindingStore(corrupt).bind('demo', '1.0', SHA_A, 'official', 'admin', bound_at=1)
    assert str(error.value) == 'state_unavailable'
    assert corrupt_db.read_bytes() == b'not a sqlite database'


class FakeRepoStore:
    def list_repositories(self):
        return {'items': [
            {'repo_id': 'official', 'name': 'MCDReforged', 'priority': 0, 'allow_install': True},
            {'repo_id': 'pf', 'name': 'PF', 'priority': 1, 'allow_install': True},
        ]}


def _admin(username='admin'):
    return {'username': username, 'admin': True}


def test_service_binding_host_methods_public_stubs_and_status(tmp_path):
    root = tmp_path / 'config' / 'pim_helper' / 'v2'
    root.mkdir(parents=True)
    server = _server(tmp_path)
    api = PimService(server, root=root, repositories=FakeRepoStore())
    result = api._host_bind_origin('demo', '1.0', SHA_A, 'pf', admin=_admin())
    assert result == {'binding': {
        'plugin_id': 'demo', 'version': '1.0', 'sha256': SHA_A,
        'repo_id': 'pf', 'bound_at': result['binding']['bound_at'], 'bound_by': 'admin',
    }}
    assert api._host_list_bindings() == {'items': [result['binding']]}
    assert api.list_bindings() == {'items': [result['binding']]}
    assert api._host_bind_origin('demo', '1.0', SHA_A, 'pf', admin=None) == {
        'error': 'permission_denied'}
    assert api._host_bind_origin('demo', '1.0', SHA_A, 'missing', admin=_admin()) == {
        'error': 'repo_not_found'}
    assert api._host_bind_origin('guguwebui', '1.0', SHA_A, 'pf', admin=_admin()) == {
        'error': 'protected_object'}
    assert api._host_bind_origin('pim_helper', '1.0', SHA_A, 'pf', admin=_admin()) == {
        'error': 'protected_object'}
    assert api._host_bind_origin('demo', 'bad version!', SHA_A, 'pf', admin=_admin()) == {
        'error': 'invalid_request'}
    assert api._host_bind_origin('demo', '1.0', 'a' * 63, 'pf', admin=_admin()) == {
        'error': 'invalid_request'}
    assert api._host_bind_origin('demo', '1.0', SHA_A, 'bad/repo', admin=_admin()) == {
        'error': 'invalid_request'}
    assert api._host_unbind_origin('demo', admin=None) == {'error': 'permission_denied'}
    assert api._host_unbind_origin('guguwebui', admin=_admin()) == {'error': 'protected_object'}
    assert api._host_unbind_origin('demo', admin=_admin()) == {
        'plugin_id': 'demo', 'removed': 1}
    assert api._host_list_bindings() == {'items': []}
    assert api.bind_origin('demo', '1.0', SHA_A, 'pf') == {'error': 'permission_denied'}
    assert api.unbind_origin('demo') == {'error': 'permission_denied'}
    assert api.get_status() == {'recovery_required': False}
    assert api._host_get_status() == {'recovery_required': False}
    assert PimService(server, root=None)._host_bind_origin(
        'demo', '1.0', SHA_A, 'pf', admin=_admin()) == {'error': 'state_unavailable'}

    api._host_bind_origin('demo', '1.0', SHA_A, 'official', admin=_admin())
    conn = sqlite3.connect(str(database_path(root)))
    try:
        conn.execute("INSERT OR REPLACE INTO pim_meta(meta_key, meta_value) "
                     "VALUES('version:binding', '2')")
        conn.commit()
    finally:
        conn.close()
    assert api._host_list_bindings() == {'items': []}
    assert api._host_bind_origin('demo', '1.0', SHA_A, 'official', admin=_admin()) == {
        'error': 'state_version_unsupported'}
    assert api._host_unbind_origin('demo', admin=_admin()) == {
        'error': 'state_version_unsupported'}


class _ProviderHost:
    def __init__(self, tmp_path, external=None):
        self.data_folder = tmp_path / 'guguwebui'
        self.data_folder.mkdir(parents=True, exist_ok=True)
        self.external = external

    def get_data_folder(self):
        return str(self.data_folder)

    def get_plugin_instance(self, plugin_id):
        return self.external if plugin_id == 'pim_helper' else None

    def get_plugin_metadata(self, plugin_id):
        return None

    def get_mcdr_config(self):
        return {'plugin_directories': []}

    def get_all_metadata(self):
        return {}

    def get_plugin_file_path(self, plugin_id):
        return None

    def get_disabled_plugin_list(self):
        return []

    def get_unloaded_plugin_list(self):
        return []


class _OldExternal:
    def get_api(self, major=2):
        return self

    def describe(self):
        return {'api_version': '2.0', 'instance_id': 'old', 'status': 'ready',
                'capabilities': ['list_installed']}

    def list_installed(self, offset=0, limit=None):
        return []


@pytest.mark.parametrize('provider', ['embedded', 'external'])
def test_binding_roundtrip_matches_for_both_providers(tmp_path, provider):
    host = _ProviderHost(tmp_path)
    root = tmp_path / 'config' / 'pim_helper' / 'v2'
    root.mkdir(parents=True)
    factory = lambda: PimService(host, root=root, repositories=FakeRepoStore())
    if provider == 'external':
        api = factory()
        host.external = SimpleNamespace(get_api=lambda major: api)
        gateway = create_gateway(host, embedded_factory=lambda: pytest.fail('unexpected embedded'))
    else:
        gateway = create_gateway(host, embedded_factory=factory)
    bound = gateway.bind_origin('demo', '1.0', SHA_A, 'pf', admin=_admin())
    assert bound['provider'] == provider
    assert bound['binding'] == {
        'plugin_id': 'demo', 'version': '1.0', 'sha256': SHA_A,
        'repo_id': 'pf', 'bound_at': bound['binding']['bound_at'], 'bound_by': 'admin',
    }
    listed = gateway.list_bindings()
    assert listed['provider'] == provider and listed['items'] == [bound['binding']]
    unbound = gateway.unbind_origin('demo', admin=_admin())
    assert unbound['provider'] == provider and unbound == {
        'plugin_id': 'demo', 'removed': 1, 'provider': provider,
        'generation': unbound['generation'],
    }
    assert gateway.list_bindings()['items'] == []
    assert gateway.get_status() == {
        'recovery_required': False, 'provider': provider,
        'generation': gateway.get_status()['generation'],
    }


def test_old_external_gateway_lacks_binding_and_status_capabilities(tmp_path):
    host = _ProviderHost(tmp_path, external=SimpleNamespace(get_api=lambda major: _OldExternal()))
    gateway = create_gateway(host, embedded_factory=lambda: pytest.fail('unexpected embedded'))
    for call in (
        lambda: gateway.bind_origin('demo', '1.0', SHA_A, 'pf', admin=_admin()),
        lambda: gateway.unbind_origin('demo', admin=_admin()),
        lambda: gateway.list_bindings(),
        lambda: gateway.get_status(),
    ):
        with pytest.raises(PimUnavailableError):
            call()


def test_task_projection_maps_engine_reasons_to_readable_chinese():
    expected = {
        'github_rate_limited': 'GitHub 请求过于频繁',
        'github_digest_missing': 'GitHub 发布文件缺少摘要',
        'github_asset_ambiguous': 'GitHub 发布文件不唯一',
        'replace_failed': '替换插件文件失败',
        'plan_stale': '插件状态已变化，请刷新后重试',
        'recovery_required': '存在待处理的人工恢复项',
        'writer_busy': 'PIM 写入者正忙，请稍后重试',
    }
    events = [
        {'seq': 1, 'stage': 'queued', 'code': 'queued', 'at': 1},
        {'seq': 2, 'stage': 'preparing', 'code': 'preparing', 'at': 2, 'progress': 20},
        {'seq': 3, 'stage': 'applying', 'code': 'item_failed', 'at': 3,
         'plugin_id': 'demo', 'progress': 50},
        {'seq': 4, 'stage': 'rolling_back', 'code': 'rolling_back', 'at': 4},
        {'seq': 5, 'stage': 'failed', 'code': 'failed', 'at': 5},
    ]
    for code, message in expected.items():
        stage = 'recovery_required' if code == 'recovery_required' else 'failed'
        task = {
            'task_id': 'task-' + 'a' * 32, 'plugin_id': 'demo', 'action': 'update',
            'stage': stage, 'progress': 100, 'started_at': 1, 'finished_at': 5,
            'updated_at': 5,
            'items': [{'plugin_id': 'demo', 'action': 'replace', 'status': 'failed',
                       'error': {'code': code}}],
            'warnings': [{'code': 'cleanup_failed'}],
            'error': {'code': code},
        }
        info = _project_task(task, events)
        assert info['status'] == 'failed'
        assert info['message'] == message
        assert info['all_messages'][0] == message
        assert '#1 排队中' in info['all_messages']
        assert '#2 准备中 20%' in info['all_messages']
        assert any('#3 插件处理失败 demo 50%' == line for line in info['all_messages'])
        assert '#4 回滚中' in info['all_messages']
        assert '#5 操作失败' in info['all_messages']
        assert any(line == f'插件 demo：{message}' for line in info['all_messages'])
        assert '警告：清理失败' in info['all_messages']
        assert info['error_messages'] == [code, f'demo: {code}']
        for line in info['all_messages']:
            assert code not in line
            assert 'http://' not in line and 'https://' not in line
            assert '/tmp' not in line and 'token' not in line

    for stage, status in (('queued', 'running'), ('preparing', 'running'),
                          ('applying', 'running'), ('verifying', 'running'),
                          ('rolling_back', 'running'), ('succeeded', 'completed'),
                          ('failed', 'failed'), ('blocked', 'failed'),
                          ('cancelled', 'failed'), ('rolled_back', 'failed'),
                          ('recovery_required', 'failed')):
        task = {
            'task_id': 'task-' + 'a' * 32, 'plugin_id': 'demo', 'action': 'install',
            'stage': stage, 'progress': 0, 'started_at': 1, 'finished_at': None,
            'updated_at': 1, 'items': [], 'warnings': [], 'error': None,
        }
        info = _project_task(task, [])
        assert info['status'] == status, stage
    failed_without_code = {
        'task_id': 'task-' + 'a' * 32, 'plugin_id': 'demo', 'action': 'install',
        'stage': 'failed', 'progress': 0, 'started_at': 1, 'finished_at': 1,
        'updated_at': 1, 'items': [], 'warnings': [], 'error': None,
    }
    assert _project_task(failed_without_code, [])['message'] == '操作失败'


def test_noop_update_with_version_stores_and_projects_version(tmp_path):
    root = tmp_path / 'config' / 'pim_helper' / 'v2'
    root.mkdir(parents=True)
    api = PimService(_server(tmp_path), root=root)
    result = api._host_noop_task(
        'update', 'demo', '插件 demo 已是版本 1.2.3', admin=_admin(), server_id='local')
    assert result['task']['version'] == '1.2.3'
    task_id = result['task']['task_id']
    stored = api._host_get_task(task_id, admin=_admin(), server_id='local')
    assert stored['task']['version'] == '1.2.3'
    assert _project_task(stored['task'], stored['events'])['message'] == '插件 demo 已是版本 1.2.3'

    latest = api._host_noop_task(
        'update', 'demo', '插件 demo 已是最新版本', admin=_admin(), server_id='local')
    assert latest['task']['version'] is None
    assert _project_task(latest['task'], [])['message'] == '插件 demo 已是最新版本'

    installed = api._host_noop_task(
        'install', 'demo', '插件 demo 已安装', admin=_admin(), server_id='local')
    assert installed['task']['version'] is None
    assert _project_task(installed['task'], [])['message'] == '插件 demo 已安装'

    malformed = api._host_noop_task(
        'update', 'demo', '插件 demo 已是版本 bad/version', admin=_admin(), server_id='local')
    assert malformed['task']['version'] is None
    assert _project_task(malformed['task'], [])['message'] == '插件 demo 已是最新版本'


def test_blocked_messages_avoid_duplicate_plugin_prefix():
    expected = {
        'not_installed': '插件 ghost 未安装',
        'not_loaded': '插件 ghost 当前未加载',
        'not_disabled': '插件 ghost 当前未禁用',
        'disabled_copy': '插件 ghost 副本处于禁用状态',
    }
    for code, message in expected.items():
        assert _blocked_message([{'code': code, 'plugin_id': 'ghost'}]) == message


def test_pim_status_route_includes_provider_versions_and_recovery(tmp_path, monkeypatch):
    gateway = FakeGateway()
    gateway.status_result = {'recovery_required': True}
    monkeypatch.setattr(plugin_service_module, 'load_plugin_info',
                        lambda server: ({'pim_helper': object()}, {}, [], []))
    bootstrap = SimpleNamespace(summary=lambda: {
        'provider': 'external', 'health': 'ready', 'reason_code': None,
        'external_version': '2.1.0', 'bundle_version': '2.2.0',
    })
    service = PluginService(_server(tmp_path), gateway=gateway, pim_bootstrap=bootstrap,
                            config_service=SimpleNamespace(get_config=_config))
    with TestClient(_app(service)) as client:
        response = client.get('/api/pim/status')
        assert response.status_code == 200, response.text
        data = response.json()['data']
        assert data['pim_status'] == 'installed'
        assert data['message'] == 'PIM插件已安装'
        assert data['provider'] == 'external'
        assert data['health'] == 'ready' and data['reason_code'] is None
        assert data['external_version'] == '2.1.0'
        assert data['bundle_version'] == '2.2.0'
        assert data['recovery_required'] is True

    gateway.raise_on = {'get_status'}
    with TestClient(_app(service)) as client:
        data = client.get('/api/pim/status').json()['data']
        assert data['provider'] == 'external'
        assert data['recovery_required'] is None

    gateway.raise_on = set()
    gateway.status_result = {'recovery_required': False}
    no_bootstrap = PluginService(_server(tmp_path), gateway=gateway,
                                 config_service=SimpleNamespace(get_config=_config))
    monkeypatch.setattr(plugin_service_module, 'load_plugin_info',
                        lambda server: ({}, {}, [], []))
    with TestClient(_app(no_bootstrap)) as client:
        data = client.get('/api/pim/status').json()['data']
        assert data['pim_status'] == 'not_installed'
        assert data['provider'] == 'embedded'
        assert data['external_version'] is None
        assert data['recovery_required'] is False


def test_update_status_cache_refresh_invalidation_and_pim_unavailable(tmp_path, monkeypatch):
    gateway = FakeGateway()
    gateway.search_results = {'official': {'items': [_search_row('demo')]}}
    gateway.versions_results = {
        ('official', 'demo'): {'items': [_version('2.0')]},
        (CUSTOM_ID, 'demo'): {'items': [_version('3.0')]},
    }
    gateway.installed_rows = [
        {'plugin_id': 'demo', 'version': '1.0', 'fingerprint': SHA_A,
         'repo_id': None, 'loaded': True},
    ]
    monkeypatch.setattr(plugin_service_module, 'get_plugins_info',
                        lambda server: [_plugin('demo')])
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    with TestClient(_app(service)) as client:
        first = client.get('/api/plugins/update-status')
        assert first.status_code == 200, first.text
        data = first.json()['data']
        assert data['cached'] is False and isinstance(data['checked_at'], int)
        assert data['items'] == [{
            'plugin_id': 'demo',
            'version_latest': '2.0',
            'repository': {'repo_id': 'official', 'is_official': True,
                           'name_key': 'official', 'name': None},
            'origin_status': 'inferred',
            'origin_label': 'MCDReforged',
            'origin_repo_id': 'official',
        }]
        calls = len(gateway.calls)
        second = client.get('/api/plugins/update-status')
        assert second.status_code == 200
        assert second.json()['data']['cached'] is True
        assert len(gateway.calls) == calls

        refreshed = client.get('/api/plugins/update-status', params={'refresh': 1})
        assert refreshed.status_code == 200
        assert refreshed.json()['data']['cached'] is False
        assert len(gateway.calls) > calls

        calls = len(gateway.calls)
        bound = client.post('/api/plugins/demo/repository', json={'repo_id': CUSTOM_ID})
        assert bound.status_code == 200, bound.text
        after_bind = client.get('/api/plugins/update-status')
        assert after_bind.status_code == 200
        after_data = after_bind.json()['data']
        assert after_data['cached'] is False
        assert len(gateway.calls) > calls
        item = after_data['items'][0]
        assert item['origin_status'] == 'bound'
        assert item['origin_repo_id'] == CUSTOM_ID
        assert item['repository'] == {
            'repo_id': CUSTOM_ID, 'is_official': False,
            'name_key': 'custom', 'name': 'Community',
        }
        assert item['version_latest'] == '3.0'

        for query in ('?foo=1', '?serverId=a&serverId=b', '?serverId=bad/value'):
            assert client.get('/api/plugins/update-status' + query).status_code == 422
        assert client.get('/api/plugins/update-status', params={'refresh': 'bad'}).status_code == 422

    gateway.raise_on.add('list_repositories')
    with TestClient(_app(service)) as client:
        failed = client.get('/api/plugins/update-status', params={'refresh': 1})
        assert failed.status_code == 503 and failed.json()['code'] == 'pim_unavailable'
