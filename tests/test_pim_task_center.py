"""任务中心与恢复接口：结构化任务投影、列表/取消/事件长轮询、恢复处理、校验与审计。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from guguwebui.PIM import PimConnectionError
from guguwebui.constant import MCDR_OFFICIAL_CATALOGUE_URL
from guguwebui.dependencies.auth import (
    get_current_admin, get_current_user, get_current_user_or_chat_session,
)
from guguwebui.routers import pim_router as pim_router_module
from guguwebui.routers.pim_router import router as pim_router
from guguwebui.services.plugin_service import PluginService, _project_task
from guguwebui.structures import BusinessException
from guguwebui.web_server import business_exception_handler, request_validation_handler

TASK_ID = 'task-' + 'a' * 32
PLAN_ID = 'plan-' + 'b' * 32
CONFIRMATION = 'c' * 64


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


def _config():
    return {
        'super_admin_account': 'admin',
        'disable_other_admin': True,
        'mcdr_plugins_url': MCDR_OFFICIAL_CATALOGUE_URL,
        'repositories': [],
    }


def _app(service):
    app = FastAPI()
    app.add_exception_handler(BusinessException, business_exception_handler)
    app.add_exception_handler(RequestValidationError, request_validation_handler)
    app.state.config_service = SimpleNamespace(get_config=_config)
    app.state.plugin_service = service
    app.include_router(pim_router, prefix='/api')
    app.dependency_overrides[get_current_user] = lambda: {'username': 'admin'}
    app.dependency_overrides[get_current_admin] = lambda: {'username': 'admin'}
    app.dependency_overrides[get_current_user_or_chat_session] = lambda: {'username': 'admin'}
    return app


def _task(task_id=TASK_ID, stage='applying', plugin_id='demo', action='update', **extra):
    task = {
        'task_id': task_id,
        'plan_id': PLAN_ID,
        'action': action,
        'plugin_id': plugin_id,
        'version': '2.0',
        'initiator': {'kind': 'web_admin', 'username': 'admin'},
        'approver': {'kind': 'web_admin', 'username': 'admin'},
        'executor': {'provider': 'embedded', 'instance_id': 'inst-1',
                     'generation': 1, 'server_id': 'local'},
        'stage': stage,
        'progress': 50,
        'event_seq': 2,
        'started_at': 1000,
        'finished_at': None,
        'updated_at': 1002,
        'items': [{
            'plugin_id': 'demo', 'action': 'replace', 'status': 'running',
            'from_version': '1.0', 'to_version': '2.0', 'repo_id': 'official',
            'sha256': 'd' * 64, 'error': None,
        }],
        'warnings': [{'code': 'cleanup_failed'}],
        'error': None,
        'recovery': {'state': 'none', 'transaction_id': None, 'code': None},
    }
    task.update(extra)
    return task


def _events():
    return [
        {'seq': 1, 'at': 1000, 'stage': 'preparing', 'code': 'preparing', 'progress': 10},
        {'seq': 2, 'at': 1001, 'stage': 'applying', 'code': 'item_started',
         'plugin_id': 'demo', 'item_index': 0, 'progress': 50},
    ]


def _recovery_item():
    return {
        'recovery_id': TASK_ID,
        'kind': 'task',
        'task_id': TASK_ID,
        'transaction_id': 'tx-' + 'e' * 32,
        'classification': 'uncertain',
        'action': 'update',
        'plugin_id': 'demo',
        'stage': 'recovery_required',
        'error': {'code': 'recovery_required', 'stage': 'recovery_required',
                  'plugin_id': 'demo'},
        'recovery': {'state': 'failed', 'transaction_id': 'tx-' + 'e' * 32,
                     'code': 'rollback_failed'},
        'created_at': 1000,
        'updated_at': 1002,
        'entries': [],
        'runtime': [],
        'uncertain_items': [{'plugin_id': 'demo', 'reason': 'file_state', 'index': 0}],
        'backup_summary': {'count': 1, 'matched': 1, 'missing': 0,
                           'locations': ['pim_helper/v2/backups/tx']},
        'quarantine_summary': {'count': 0, 'matched': 0, 'missing': 0, 'locations': []},
        'staging_present': True,
        'actions': ['mark_resolved', 'cleanup_only', 'cancel_unchanged'],
        'instructions': ['stop_server_check_files', 'verify_plugin_files'],
        'confirmation': CONFIRMATION,
    }


class FakeGateway:
    def __init__(self):
        self.calls = []
        self.history = [_task(stage='failed', error={'code': 'download_failed', 'plugin_id': 'demo'})]
        self.active_by_stage = {
            'queued': [_task('task-' + '1' * 32, stage='queued', started_at=1000)],
            'preparing': [],
            'applying': [_task(TASK_ID, stage='applying', started_at=1001)],
            'verifying': [],
            'rolling_back': [],
        }
        self.history_result = None
        self.task_result = None
        self.cancel_result = {'task': _task(stage='cancelled')}
        self.clear_result = {'cleared': 2, 'remaining': 1}
        self.events_result = {
            'task': _task(stage='succeeded', progress=100, event_seq=3,
                          finished_at=1003, updated_at=1003),
            'events': [{'seq': 3, 'at': 1003, 'stage': 'succeeded',
                        'code': 'succeeded', 'progress': 100}],
            'after_seq': 2,
            'state': 'terminal',
        }
        self.recovery = {
            'required': True,
            'items': [_recovery_item()],
            'hidden': 0,
            'instructions': ['stop_server_check_files', 'verify_plugin_files'],
        }
        self.resolve_result = {
            'recovery_id': TASK_ID,
            'action': 'mark_resolved',
            'resolved': True,
            'task': _task(stage='failed', error={'code': 'recovery_required'},
                          recovery={'state': 'resolved',
                                    'transaction_id': 'tx-' + 'e' * 32, 'code': None}),
            'transaction_id': 'tx-' + 'e' * 32,
            'required': False,
        }
        self.raise_on = set()
        self.error_on = {}

    def _maybe_raise(self, name):
        if name in self.raise_on:
            raise PimConnectionError('当前 PIM 不支持该能力，请检查外部插件版本')
        if name in self.error_on:
            return dict(self.error_on[name])
        return None

    def list_history(self, *, admin, server_id='local', offset=0, limit=50,
                     stage=None, plugin_id=None):
        self.calls.append(('list_history', {
            'admin': admin, 'server_id': server_id, 'offset': offset,
            'limit': limit, 'stage': stage, 'plugin_id': plugin_id,
        }))
        error = self._maybe_raise('list_history')
        if error is not None:
            return error
        if self.history_result is not None:
            return dict(self.history_result)
        if stage is not None and offset == 0 and limit == 200:
            rows = list(self.active_by_stage.get(stage, []))
        else:
            rows = list(self.history)
        if plugin_id is not None:
            rows = [row for row in rows if row.get('plugin_id') == plugin_id]
        if stage is not None and not (offset == 0 and limit == 200):
            rows = [row for row in rows if row.get('stage') == stage]
        return {'items': rows[offset:offset + limit], 'total': len(rows),
                'offset': offset, 'limit': limit}

    def get_task(self, task_id, *, after_seq=0, limit=50, admin, server_id='local'):
        self.calls.append(('get_task', {
            'task_id': task_id, 'after_seq': after_seq, 'limit': limit,
            'admin': admin, 'server_id': server_id,
        }))
        error = self._maybe_raise('get_task')
        if error is not None:
            return error
        if self.task_result is not None:
            return dict(self.task_result)
        return {'task': _task(), 'events': _events(), 'after_seq': after_seq}

    def cancel_task(self, task_id, *, admin, server_id='local'):
        self.calls.append(('cancel_task', {
            'task_id': task_id, 'admin': admin, 'server_id': server_id,
        }))
        error = self._maybe_raise('cancel_task')
        if error is not None:
            return error
        return dict(self.cancel_result)

    def clear_history(self, *, admin, server_id='local'):
        self.calls.append(('clear_history', {
            'admin': admin, 'server_id': server_id,
        }))
        error = self._maybe_raise('clear_history')
        if error is not None:
            return error
        return dict(self.clear_result)

    def wait_task_events(self, task_id, *, after_seq=0, limit=50, wait=10.0,
                         admin, server_id='local'):
        self.calls.append(('wait_task_events', {
            'task_id': task_id, 'after_seq': after_seq, 'limit': limit,
            'wait': wait, 'admin': admin, 'server_id': server_id,
        }))
        error = self._maybe_raise('wait_task_events')
        if error is not None:
            return error
        return dict(self.events_result)

    def get_recovery(self, *, admin, server_id='local'):
        self.calls.append(('get_recovery', {'admin': admin, 'server_id': server_id}))
        error = self._maybe_raise('get_recovery')
        if error is not None:
            return error
        return dict(self.recovery)

    def resolve_recovery(self, recovery_id, action, confirmation, idempotency_key, *,
                         admin, server_id='local'):
        self.calls.append(('resolve_recovery', {
            'recovery_id': recovery_id, 'action': action,
            'confirmation': confirmation, 'idempotency_key': idempotency_key,
            'admin': admin, 'server_id': server_id,
        }))
        error = self._maybe_raise('resolve_recovery')
        if error is not None:
            return error
        return dict(self.resolve_result)


def test_task_projection_keeps_legacy_fields_and_exposes_pim_structure():
    task = _task(stage='failed', progress=100, finished_at=1003, updated_at=1003,
                 error={'code': 'download_failed', 'stage': 'preparing',
                        'plugin_id': 'demo'},
                 items=[{
                     'plugin_id': 'demo', 'action': 'replace', 'status': 'failed',
                     'from_version': '1.0', 'to_version': '2.0', 'repo_id': 'official',
                     'sha256': 'd' * 64,
                     'error': {'code': 'download_failed', 'stage': 'preparing',
                               'plugin_id': 'demo', 'item_index': 0},
                 }],
                 warnings=[{'code': 'dependents_affected',
                            'plugin_ids': ['dep'], 'repo_id': 'official'},
                           {'code': 'cleanup_failed'}],
                 recovery={'state': 'failed', 'transaction_id': 'tx-' + 'e' * 32,
                           'code': 'rollback_failed'})
    info = _project_task(task, _events())
    assert info['id'] == TASK_ID and info['plugin_id'] == 'demo'
    assert info['status'] == 'failed' and info['stage'] == 'failed'
    assert info['stage_label'] == '操作失败' and info['active'] is False
    assert info['message'] == '下载插件文件失败'
    assert info['all_messages'][0] == '下载插件文件失败'
    assert info['all_messages'][1] == '#1 准备中 10%'
    assert info['all_messages'][2] == '#2 开始处理插件 demo 50%'
    assert info['error_messages'] == ['download_failed', 'demo: download_failed']
    assert info['plan_id'] == PLAN_ID and info['version'] == '2.0'
    assert info['initiator'] == {'kind': 'web_admin', 'username': 'admin'}
    assert info['approver'] == {'kind': 'web_admin', 'username': 'admin'}
    assert info['executor']['provider'] == 'embedded'
    assert info['error'] == {
        'code': 'download_failed', 'message': '下载插件文件失败',
        'stage': 'preparing', 'plugin_id': 'demo',
    }
    assert info['items'][0]['error'] == {
        'code': 'download_failed', 'message': '下载插件文件失败',
        'stage': 'preparing', 'plugin_id': 'demo', 'item_index': 0,
    }
    assert info['warnings'][0] == {
        'code': 'dependents_affected', 'message': '受影响的其他插件',
        'plugin_ids': ['dep'], 'repo_id': 'official',
    }
    assert info['warnings'][1]['message'] == '清理失败'
    assert info['recovery'] == {
        'state': 'failed', 'transaction_id': 'tx-' + 'e' * 32,
        'code': 'rollback_failed', 'message': '回滚插件变更失败',
    }
    assert [event['seq'] for event in info['events']] == [1, 2]
    assert info['events'][1] == {
        'seq': 2, 'at': 1001, 'stage': 'applying', 'stage_label': '应用中',
        'code': 'item_started', 'label': '开始处理插件',
        'message': '#2 开始处理插件 demo 50%', 'plugin_id': 'demo',
        'item_index': 0, 'progress': 50,
    }
    for line in info['all_messages']:
        assert 'http://' not in line and 'https://' not in line
        assert 'token' not in line and '/tmp' not in line

    no_events = _project_task(task, _events(), include_events=False)
    assert no_events['events'] == []
    assert no_events['items'] == info['items']
    assert no_events['error'] == info['error']
    assert no_events['recovery'] == info['recovery']


def test_task_list_cancel_events_routes_and_audit(tmp_path, monkeypatch):
    records = []
    monkeypatch.setattr(pim_router_module, 'record_operation',
                        lambda admin, **kwargs: records.append((admin, kwargs)))
    gateway = FakeGateway()
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    app = _app(service)
    with TestClient(app) as client:
        listed = client.get('/api/pim/tasks', params={'limit': 10, 'offset': 0})
        assert listed.status_code == 200, listed.text
        data = listed.json()['data']
        assert data['total'] == 1 and data['active'] is False
        assert data['items'][0]['id'] == TASK_ID
        assert data['items'][0]['events'] == []
        assert data['items'][0]['items'][0]['plugin_id'] == 'demo'
        assert data['items'][0]['error'] == {
            'code': 'download_failed', 'message': '下载插件文件失败',
            'plugin_id': 'demo',
        }
        call = [item for item in gateway.calls if item[0] == 'list_history'][-1][1]
        assert call == {
            'admin': {'username': 'admin', 'admin': True}, 'server_id': 'local',
            'offset': 0, 'limit': 10, 'stage': None, 'plugin_id': None,
        }

        active = client.get('/api/pim/tasks', params={'active': 1, 'limit': 50})
        assert active.status_code == 200, active.text
        active_items = active.json()['data']['items']
        assert [item['id'] for item in active_items] == [
            TASK_ID, 'task-' + '1' * 32]
        assert all(item['active'] is True for item in active_items)
        assert active.json()['data']['active'] is True
        active_calls = [item[1] for item in gateway.calls
                        if item[0] == 'list_history'][-5:]
        assert [call['stage'] for call in active_calls] == [
            'queued', 'preparing', 'applying', 'verifying', 'rolling_back']
        assert all(call['limit'] == 200 and call['offset'] == 0 for call in active_calls)

        filtered = client.get('/api/pim/tasks',
                              params={'plugin_id': 'demo', 'stage': 'failed'})
        assert filtered.status_code == 200
        call = [item for item in gateway.calls if item[0] == 'list_history'][-1][1]
        assert call['plugin_id'] == 'demo' and call['stage'] == 'failed'

        detail = client.get('/api/pim/tasks/' + TASK_ID)
        assert detail.status_code == 200, detail.text
        detail_info = detail.json()['data']['task_info']
        assert detail_info['active'] is True
        assert [event['seq'] for event in detail_info['events']] == [1, 2]

        events = client.get('/api/pim/tasks/' + TASK_ID + '/events',
                            params={'after_seq': 2, 'limit': 10, 'wait': 1.5})
        assert events.status_code == 200, events.text
        event_data = events.json()['data']
        assert event_data['state'] == 'terminal'
        assert event_data['after_seq'] == 2 and event_data['event_seq'] == 3
        assert event_data['task_info']['stage'] == 'succeeded'
        assert event_data['task_info']['all_messages'] == [
            '操作完成', '#3 操作完成 100%', '警告：清理失败']
        assert event_data['events'] == [{
            'seq': 3, 'at': 1003, 'stage': 'succeeded', 'stage_label': '操作完成',
            'code': 'succeeded', 'label': '操作完成', 'message': '#3 操作完成 100%',
            'progress': 100,
        }]
        event_call = [item for item in gateway.calls if item[0] == 'wait_task_events'][-1][1]
        assert event_call['after_seq'] == 2 and event_call['limit'] == 10
        assert event_call['wait'] == 1.5

        cancelled = client.post('/api/pim/tasks/' + TASK_ID + '/cancel', json={})
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()['data']['task_info']['stage'] == 'cancelled'
        assert cancelled.json()['message'] == '已提交取消请求'
        assert records[-1][1]['operation_type'] == 'pim.cancel_task'
        assert records[-1][1]['detail']['result'] == 'succeeded'
        assert records[-1][1]['detail']['task_id'] == TASK_ID
        assert records[-1][1]['detail']['plugin_id'] == 'demo'
        cancel_call = [item for item in gateway.calls if item[0] == 'cancel_task'][-1][1]
        assert cancel_call['task_id'] == TASK_ID
        assert cancel_call['admin'] == {'username': 'admin', 'admin': True}

        cleared = client.delete('/api/pim/tasks')
        assert cleared.status_code == 200, cleared.text
        clear_body = cleared.json()
        assert clear_body['message'] == '已清除历史任务记录'
        assert clear_body['data'] == {'cleared': 2, 'remaining': 1}
        clear_call = [item for item in gateway.calls if item[0] == 'clear_history'][-1][1]
        assert clear_call == {'admin': {'username': 'admin', 'admin': True},
                              'server_id': 'local'}
        assert records[-1][1]['operation_type'] == 'pim.clear_tasks'
        assert records[-1][1]['detail'] == {
            'server_id': 'local', 'result': 'succeeded',
            'cleared': 2, 'remaining': 1,
        }

        # 未知/重复/非法查询参数与非法 body。
        for path, params in (
            ('/api/pim/tasks', {'foo': 1}),
            ('/api/pim/tasks', {'limit': 0}),
            ('/api/pim/tasks', {'limit': 201}),
            ('/api/pim/tasks', {'offset': -1}),
            ('/api/pim/tasks', {'stage': 'nope'}),
            ('/api/pim/tasks', {'plugin_id': 'bad/id'}),
            ('/api/pim/tasks/' + TASK_ID + '/events', {'foo': 1}),
            ('/api/pim/tasks/' + TASK_ID + '/events', {'wait': 11}),
            ('/api/pim/tasks/' + TASK_ID + '/events', {'limit': 0}),
            ('/api/pim/tasks/' + TASK_ID + '/events', {'after_seq': -1}),
        ):
            response = client.get(path, params=params)
            assert response.status_code == 422, (path, params, response.text)
        for path in ('/api/pim/tasks',
                     '/api/pim/tasks/' + TASK_ID + '/events',
                     '/api/pim/recovery'):
            for query in ('?serverId=a&serverId=b', '?serverId=bad/value'):
                assert client.get(path + query).status_code == 422, (path, query)
        for query in ('?foo=1', '?serverId=a&serverId=b', '?serverId=bad/value'):
            assert client.post('/api/pim/tasks/' + TASK_ID + '/cancel' + query,
                               json={}).status_code == 422
            assert client.delete('/api/pim/tasks' + query).status_code == 422
        assert client.post('/api/pim/tasks/' + TASK_ID + '/cancel',
                           json={'force': True}).status_code == 422
        assert client.post('/api/pim/tasks/' + TASK_ID + '/cancel',
                           json=[]).status_code == 422

        # 权限：任务列表/事件需要登录，取消需要管理员。
        app.dependency_overrides.clear()
        assert client.get('/api/pim/tasks').status_code == 401
        assert client.get('/api/pim/tasks/' + TASK_ID + '/events').status_code == 401
        assert client.post('/api/pim/tasks/' + TASK_ID + '/cancel', json={}).status_code == 401
        assert client.delete('/api/pim/tasks').status_code == 401
        app.dependency_overrides[get_current_user] = lambda: {'username': 'reader'}
        assert client.get('/api/pim/tasks').status_code == 200
        assert client.get('/api/pim/tasks/' + TASK_ID + '/events').status_code == 200
        assert client.post('/api/pim/tasks/' + TASK_ID + '/cancel', json={}).status_code == 403
        assert client.delete('/api/pim/tasks').status_code == 403


def test_task_routes_map_pim_errors_and_unavailable(tmp_path, monkeypatch):
    records = []
    monkeypatch.setattr(pim_router_module, 'record_operation',
                        lambda admin, **kwargs: records.append((admin, kwargs)))
    gateway = FakeGateway()
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    app = _app(service)
    with TestClient(app) as client:
        for code, status in (('task_not_found', 404), ('task_terminal', 409),
                             ('task_not_cancellable', 409), ('cross_server', 403),
                             ('permission_denied', 403), ('invalid_request', 422)):
            gateway.error_on['cancel_task'] = {'error': code}
            response = client.post('/api/pim/tasks/' + TASK_ID + '/cancel', json={})
            assert response.status_code == status, (code, response.text)
            assert response.json()['code'] == code
            assert records[-1][1]['detail']['result'] == 'failed'
            assert records[-1][1]['detail']['code'] == code
        gateway.error_on.clear()

        gateway.error_on['list_history'] = {'error': 'task_not_found'}
        response = client.get('/api/pim/tasks')
        assert response.status_code == 404 and response.json()['code'] == 'task_not_found'
        gateway.error_on.clear()

        gateway.error_on['wait_task_events'] = {'error': 'service_reloaded'}
        response = client.get('/api/pim/tasks/' + TASK_ID + '/events')
        assert response.status_code == 500 and response.json()['code'] == 'service_reloaded'
        gateway.error_on.clear()

        for code, status in (('invalid_request', 422), ('state_unavailable', 503),
                             ('service_reloaded', 500), ('permission_denied', 403)):
            gateway.error_on['clear_history'] = {'error': code}
            response = client.delete('/api/pim/tasks')
            assert response.status_code == status, (code, response.text)
            assert response.json()['code'] == code
            assert records[-1][1]['operation_type'] == 'pim.clear_tasks'
            assert records[-1][1]['detail']['result'] == 'failed'
            assert records[-1][1]['detail']['code'] == code
        gateway.error_on.clear()

    gateway.raise_on = {'list_history', 'cancel_task', 'wait_task_events', 'clear_history'}
    with TestClient(app) as client:
        for method, path, body in (
            ('get', '/api/pim/tasks', None),
            ('post', '/api/pim/tasks/' + TASK_ID + '/cancel', {}),
            ('get', '/api/pim/tasks/' + TASK_ID + '/events', None),
            ('delete', '/api/pim/tasks', None),
        ):
            response = getattr(client, method)(path, json=body) if body is not None \
                else getattr(client, method)(path)
            assert response.status_code == 503, response.text
            assert response.json()['code'] == 'pim_unavailable'


def test_recovery_routes_validate_resolve_and_audit(tmp_path, monkeypatch):
    records = []
    monkeypatch.setattr(pim_router_module, 'record_operation',
                        lambda admin, **kwargs: records.append((admin, kwargs)))
    gateway = FakeGateway()
    service = PluginService(_server(tmp_path), gateway=gateway,
                            config_service=SimpleNamespace(get_config=_config))
    app = _app(service)
    with TestClient(app) as client:
        snapshot = client.get('/api/pim/recovery')
        assert snapshot.status_code == 200, snapshot.text
        data = snapshot.json()['data']
        assert data['required'] is True and data['hidden'] == 0
        assert data['items'][0]['recovery_id'] == TASK_ID
        assert data['items'][0]['confirmation'] == CONFIRMATION
        call = [item for item in gateway.calls if item[0] == 'get_recovery'][-1][1]
        assert call == {'admin': {'username': 'admin', 'admin': True},
                        'server_id': 'local'}

        resolved = client.post(
            '/api/pim/recovery/' + TASK_ID + '/resolve',
            json={'action': 'mark_resolved', 'confirmation': CONFIRMATION})
        assert resolved.status_code == 200, resolved.text
        body = resolved.json()
        assert body['message'] == '恢复项已处理'
        assert body['data']['recovery_id'] == TASK_ID
        assert body['data']['resolved'] is True and body['data']['required'] is False
        assert body['data']['task_info']['recovery']['state'] == 'resolved'
        resolve_call = [item for item in gateway.calls
                        if item[0] == 'resolve_recovery'][-1][1]
        assert resolve_call['recovery_id'] == TASK_ID
        assert resolve_call['action'] == 'mark_resolved'
        assert resolve_call['confirmation'] == CONFIRMATION
        assert resolve_call['idempotency_key'].startswith('webui-')
        assert len(resolve_call['idempotency_key']) <= 128
        assert resolve_call['admin'] == {'username': 'admin', 'admin': True}
        assert records[-1][1]['operation_type'] == 'pim.recovery_resolve'
        assert records[-1][1]['detail']['result'] == 'succeeded'
        assert records[-1][1]['detail']['action'] == 'mark_resolved'
        assert records[-1][1]['detail']['task_id'] == TASK_ID
        assert CONFIRMATION not in str(records[-1][1]['detail'])

        provided = client.post(
            '/api/pim/recovery/' + TASK_ID + '/resolve',
            json={'action': 'cleanup_only', 'confirmation': CONFIRMATION,
                  'idempotency_key': 'webui-key-1'})
        assert provided.status_code == 200, provided.text
        resolve_call = [item for item in gateway.calls
                        if item[0] == 'resolve_recovery'][-1][1]
        assert resolve_call['idempotency_key'] == 'webui-key-1'
        assert resolve_call['action'] == 'cleanup_only'

        for payload in (
            {}, {'action': 'mark_resolved'}, {'confirmation': CONFIRMATION},
            {'action': 'bad', 'confirmation': CONFIRMATION},
            {'action': 'mark_resolved', 'confirmation': 'c' * 63},
            {'action': 'mark_resolved', 'confirmation': 'C' * 64},
            {'action': 'mark_resolved', 'confirmation': CONFIRMATION, 'x': 1},
            {'action': 'mark_resolved', 'confirmation': CONFIRMATION,
             'idempotency_key': 'bad/key'},
            {'action': 'mark_resolved', 'confirmation': CONFIRMATION,
             'idempotency_key': 1},
        ):
            response = client.post('/api/pim/recovery/' + TASK_ID + '/resolve',
                                   json=payload)
            assert response.status_code == 422, (payload, response.text)
        for query in ('?foo=1', '?serverId=a&serverId=b', '?serverId=bad/value'):
            assert client.get('/api/pim/recovery' + query).status_code == 422
            assert client.post('/api/pim/recovery/' + TASK_ID + '/resolve' + query,
                               json={'action': 'mark_resolved',
                                     'confirmation': CONFIRMATION}).status_code == 422

        for code, status in (('recovery_not_found', 404),
                             ('recovery_confirmation_mismatch', 409),
                             ('recovery_action_not_allowed', 400),
                             ('recovery_not_required', 409),
                             ('recovery_verification_failed', 400),
                             ('cross_server', 403)):
            gateway.error_on['resolve_recovery'] = {'error': code}
            response = client.post(
                '/api/pim/recovery/' + TASK_ID + '/resolve',
                json={'action': 'mark_resolved', 'confirmation': CONFIRMATION})
            assert response.status_code == status, (code, response.text)
            assert response.json()['code'] == code
            assert records[-1][1]['detail']['result'] == 'failed'
            assert records[-1][1]['detail']['code'] == code
        gateway.error_on.clear()

        # 非管理员/未登录不可访问恢复接口。
        app.dependency_overrides.clear()
        assert client.get('/api/pim/recovery').status_code == 401
        app.dependency_overrides[get_current_user] = lambda: {'username': 'reader'}
        assert client.get('/api/pim/recovery').status_code == 403
        assert client.post('/api/pim/recovery/' + TASK_ID + '/resolve',
                           json={'action': 'mark_resolved',
                                 'confirmation': CONFIRMATION}).status_code == 403
        app.dependency_overrides[get_current_user] = lambda: {'username': 'admin'}
        app.dependency_overrides[get_current_admin] = lambda: {'username': 'admin'}

    gateway.raise_on = {'get_recovery', 'resolve_recovery'}
    with TestClient(app) as client:
        assert client.get('/api/pim/recovery').status_code == 503
        response = client.post(
            '/api/pim/recovery/' + TASK_ID + '/resolve',
            json={'action': 'mark_resolved', 'confirmation': CONFIRMATION})
        assert response.status_code == 503 and response.json()['code'] == 'pim_unavailable'
