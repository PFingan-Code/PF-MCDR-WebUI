import asyncio
import json
import threading
import time
from pathlib import Path
from uuid import uuid4

from guguwebui.constant import STATIC_PATH
from guguwebui.PIM import PimConnectionError
from guguwebui.PIM.pim_helper.contract import (
    PLUGIN_ID_PATTERN,
    TASK_ACTIVE_STATUSES,
    TASK_STATUSES,
    VERSION_PATTERN,
)
from guguwebui.structures import BusinessException
from guguwebui.utils.mc_util import get_plugins_info, load_plugin_info

_ERROR_MESSAGES = {
    'plugin_not_found': '仓库未收录此插件',
    'version_not_found': '仓库中未找到指定版本',
    'repo_not_found': '仓库源不存在或未配置',
    'repo_not_installable': '该仓库不支持安装插件',
    'source_unavailable': '仓库源暂时不可用',
    'repository_config_invalid': '请检查 WebUI 仓库配置',
    'inventory_unavailable': '无法读取本地插件清单',
    'protected_object': '该插件受保护，不能执行此操作',
    'no_changes': '没有需要执行的变更',
    'not_installed': '插件未安装',
    'not_loaded': '插件当前未加载',
    'not_disabled': '插件当前未禁用',
    'disabled_copy': '插件副本处于禁用状态',
    'duplicate_copies': '发现多个插件副本',
    'unsafe_copy': '插件副本不安全',
    'copy_exists': '插件已存在',
    'no_candidates': '仓库中没有可用版本',
    'no_plugin_directory': '未配置插件目录',
    'missing_dependency': '缺少插件依赖',
    'constraint_conflict': '插件版本约束冲突',
    'dependency_cycle': '插件依赖存在循环',
    'environment_unsatisfied': '运行环境不满足插件要求',
    'invalid_constraint': '插件版本约束无效',
    'invalid_metadata': '插件元数据无效',
    'reverse_dependencies': '插件仍被其他插件依赖',
    'digest_missing': '缺少插件文件摘要',
    'download_failed': '下载插件文件失败',
    'invalid_artifact': '插件文件校验失败',
    'artifact_not_found': '未找到插件文件',
    'artifact_too_large': '插件文件超出大小限制',
    'artifact_mismatch': '插件文件摘要不匹配',
    'github_repo_invalid': 'GitHub 仓库地址无效',
    'github_version_invalid': 'GitHub 版本无效',
    'github_repo_not_found': '未找到 GitHub 仓库',
    'github_release_not_found': '未找到 GitHub Release',
    'github_release_ambiguous': 'GitHub Release 不唯一',
    'github_asset_not_found': '未找到 GitHub 发布文件',
    'github_asset_ambiguous': 'GitHub 发布文件不唯一',
    'github_digest_missing': 'GitHub 发布文件缺少摘要',
    'github_rate_limited': 'GitHub 请求过于频繁',
    'github_unavailable': 'GitHub 暂时不可用',
    'backup_failed': '备份插件文件失败',
    'lock_failed': '锁定插件目录失败',
    'verify_failed': '验证插件状态失败',
    'replace_failed': '替换插件文件失败',
    'disable_failed': '禁用插件失败',
    'enable_failed': '启用插件失败',
    'quarantine_failed': '移除插件文件失败',
    'rollback_failed': '回滚插件变更失败',
    'state_changed': '插件状态已变化，请刷新后重试',
    'cleanup_failed': '清理插件文件失败',
    'provenance_failed': '记录插件来源失败',
    'unload_failed': '卸载插件失败',
    'load_failed': '加载插件失败',
    'internal_error': 'PIM 内部错误',
    'cancelled': '任务已取消',
    'interrupted': '任务被中断',
    'cancel_requested': '任务正在取消',
    'recovery_required': '存在待处理的人工恢复项',
    'queue_limit': '任务队列已满，请稍后重试',
    'writer_busy': 'PIM 写入者正忙，请稍后重试',
    'stale_executor': '执行器状态已过期，请重试',
    'plan_not_found': '变更计划不存在或已过期',
    'plan_stale': '插件状态已变化，请刷新后重试',
    'plan_expired': '变更计划已过期，请重试',
    'plan_blocked': '变更计划被阻止',
    'plan_confirmation_mismatch': '变更计划确认信息不匹配，请重试',
    'plan_already_accepted': '变更计划已被提交',
    'idempotency_conflict': '请求重复且内容不一致',
    'permission_denied': '权限不足',
    'admin_required': '需要管理员权限',
    'cross_subject': '不能操作其他管理员的请求',
    'cross_server': '不能跨服操作',
    'state_unavailable': 'PIM 状态目录不可用',
    'invalid_request': '请求参数无效',
    'execution_not_implemented': '当前 PIM 不支持执行变更',
    'task_not_found': '任务不存在',
    'task_terminal': '任务已处于终态',
    'task_not_cancellable': '任务不可取消',
    'authorization_conflict': '插件调用授权已存在',
    'authorization_invalid': '插件调用授权无效',
    'authorization_limit': '插件调用授权数量已达上限',
    'authorization_not_found': '插件调用授权不存在',
    'binding_invalid': '来源绑定参数无效',
    'binding_limit': '来源绑定数量已达上限',
    'binding_unavailable': '无法获取插件文件指纹，不能绑定来源',
    'invalid_idempotency_key': '幂等键无效',
    'invalid_plan': '变更计划无效',
    'invalid_task': '任务数据无效',
    'legacy_config_invalid': '旧仓库配置无效',
    'legacy_import_empty': '没有可导入的旧仓库配置',
    'legacy_import_invalid': '旧仓库配置导入参数无效',
    'legacy_import_limit': '旧仓库配置条目过多',
    'plan_store_limit': '变更计划数量已达上限',
    'policy_invalid': '授权或保护项配置无效',
    'protection_conflict': '保护项已存在',
    'protection_limit': '保护项数量已达上限',
    'protection_not_found': '保护项不存在',
    'recovery_action_not_allowed': '不允许的恢复操作',
    'recovery_confirmation_mismatch': '恢复确认信息不匹配，请重试',
    'recovery_confirmation_required': '需要管理员确认恢复操作',
    'recovery_not_found': '恢复项不存在',
    'recovery_not_required': '当前没有待处理的恢复项',
    'recovery_verification_failed': '恢复后验证失败',
    'service_reloaded': 'PIM 服务已重载，请重新查询',
    'state_version_unsupported': 'PIM 状态版本过高，已只读保护',
    'subscription_invalid': '任务订阅已失效',
    'task_store_limit': '任务记录数量已达上限',
    'wait_timeout': '等待任务事件超时',
    'budget_exhausted': '插件依赖求解超出预算',
}

_EVENT_MESSAGES = {
    'queued': '排队中',
    'preparing': '准备中',
    'prepared': '准备完成',
    'cancel_requested': '已请求取消',
    'cancelled': '已取消',
    'locked': '已取得写入锁',
    'backup_done': '备份完成',
    'applying': '应用中',
    'item_started': '开始处理插件',
    'item_done': '插件处理完成',
    'item_failed': '插件处理失败',
    'applied': '应用完成',
    'verifying': '验证中',
    'verified': '验证完成',
    'committing': '提交中',
    'succeeded': '操作完成',
    'failed': '操作失败',
    'rolling_back': '回滚中',
    'rolled_back': '已回滚',
    'recovery_started': '开始恢复',
    'recovered': '已恢复',
    'recovery_required': '需要人工恢复',
    'recovery_resolved': '恢复项已处理',
    'warning': '警告',
}

_WARNING_MESSAGES = {
    'cross_source': '来源与当前来源不同',
    'dependents_affected': '受影响的其他插件',
    'source_unknown': '插件来源未知',
    'cleanup_failed': '清理失败',
    'rollback_warning': '回滚警告',
    'recovery_warning': '恢复警告',
}

_STAGE_MESSAGES = {
    'queued': '排队中',
    'preparing': '准备中',
    'applying': '应用中',
    'verifying': '验证中',
    'rolling_back': '回滚中',
    'blocked': '已阻止',
    'cancelled': '已取消',
    'rolled_back': '已回滚',
    'recovery_required': '需要人工恢复',
    'failed': '操作失败',
    'succeeded': '操作完成',
}


def _error_message(code):
    return _ERROR_MESSAGES.get(code, f'PIM 操作失败: {code}')


def _blocked_message(blocked):
    if isinstance(blocked, list) and blocked:
        item = blocked[0] if isinstance(blocked[0], dict) else {}
    elif isinstance(blocked, dict):
        item = blocked
    else:
        item = {}
    if not item:
        return '变更计划被阻止'
    code = item.get('code') or 'plan_blocked'
    plugin_id = item.get('plugin_id')
    if code == 'protected_object' and plugin_id:
        return f'插件 {plugin_id} 受保护，不能执行此操作'
    if code in ('not_installed', 'not_loaded', 'not_disabled', 'disabled_copy') and plugin_id:
        return f'插件 {plugin_id} {_error_message(code).removeprefix("插件")}'
    return _error_message(code)


def _task_stage_status(stage):
    if stage == 'succeeded':
        return 'completed'
    if stage in TASK_ACTIVE_STATUSES:
        return 'running'
    return 'failed'


def _event_message(event):
    code = event.get('code')
    stage = event.get('stage')
    label = (_EVENT_MESSAGES.get(code) or _STAGE_MESSAGES.get(stage)
             or _STAGE_MESSAGES.get(code))
    if not label:
        label = _error_message(code) if code else '处理中'
    parts = [f"#{event.get('seq')}", label]
    if event.get('plugin_id'):
        parts.append(str(event['plugin_id']))
    if event.get('progress') is not None:
        parts.append(f"{event['progress']}%")
    return ' '.join(parts)


def _project_error(error):
    if not isinstance(error, dict) or not error.get('code'):
        return None
    code = error.get('code')
    result = {'code': code, 'message': _error_message(code)}
    for key in ('stage', 'plugin_id', 'item_index'):
        if key in error:
            result[key] = error.get(key)
    return result


def _project_item(item):
    if not isinstance(item, dict):
        return item
    return {
        'plugin_id': item.get('plugin_id'),
        'action': item.get('action'),
        'status': item.get('status'),
        'from_version': item.get('from_version'),
        'to_version': item.get('to_version'),
        'repo_id': item.get('repo_id'),
        'sha256': item.get('sha256'),
        'error': _project_error(item.get('error')),
    }


def _project_warning(warning):
    if not isinstance(warning, dict):
        return warning
    code = warning.get('code')
    result = {'code': code, 'message': _WARNING_MESSAGES.get(code, '操作警告')}
    for key in ('plugin_id', 'plugin_ids', 'repo_id'):
        if key in warning:
            result[key] = warning.get(key)
    return result


def _project_event(event):
    code = event.get('code')
    stage = event.get('stage')
    label = (_EVENT_MESSAGES.get(code) or _STAGE_MESSAGES.get(stage)
             or _STAGE_MESSAGES.get(code))
    if not label:
        label = _error_message(code) if code else '处理中'
    result = {
        'seq': event.get('seq'),
        'at': event.get('at'),
        'stage': stage,
        'stage_label': _STAGE_MESSAGES.get(stage, stage or ''),
        'code': code,
        'label': label,
        'message': _event_message(event),
    }
    if event.get('plugin_id') is not None:
        result['plugin_id'] = event.get('plugin_id')
    if event.get('item_index') is not None:
        result['item_index'] = event.get('item_index')
    if event.get('progress') is not None:
        result['progress'] = event.get('progress')
    return result


def _project_task(task, events, include_events=True):
    stage = task.get('stage')
    status = _task_stage_status(stage)
    error = task.get('error') or {}
    error_code = error.get('code') if isinstance(error, dict) else None
    is_noop = (status == 'completed' and not (task.get('items') or [])
               and task.get('action') in ('install', 'update'))
    if error_code:
        message = _error_message(error_code)
    elif is_noop:
        plugin_id = task.get('plugin_id')
        version = task.get('version')
        if task.get('action') == 'update':
            if isinstance(version, str) and VERSION_PATTERN.fullmatch(version):
                message = f'插件 {plugin_id} 已是版本 {version}'
            else:
                message = f'插件 {plugin_id} 已是最新版本'
        else:
            message = f'插件 {plugin_id} 已安装'
    elif status == 'completed':
        message = '操作完成'
    else:
        message = _STAGE_MESSAGES.get(stage, _error_message(stage or 'internal_error'))
    messages = [message]
    for event in events or []:
        if isinstance(event, dict):
            messages.append(_event_message(event))
    error_messages = []
    if error_code:
        error_messages.append(str(error_code))
    for item in task.get('items') or []:
        item_error = item.get('error') or {}
        if isinstance(item_error, dict) and item_error.get('code'):
            error_messages.append(f"{item.get('plugin_id')}: {item_error['code']}")
            line = _error_message(item_error['code'])
            if item.get('plugin_id'):
                line = f"插件 {item['plugin_id']}：{line}"
            messages.append(line)
    for warning in task.get('warnings') or []:
        if isinstance(warning, dict) and warning.get('code'):
            messages.append(f"警告：{_WARNING_MESSAGES.get(warning['code'], '操作警告')}")
    recovery_raw = task.get('recovery') if isinstance(task.get('recovery'), dict) else {}
    recovery_code = recovery_raw.get('code')
    projected_events = []
    if include_events:
        projected_events = [_project_event(event) for event in events or []
                            if isinstance(event, dict)]
    return {
        'id': task.get('task_id'),
        'plugin_id': task.get('plugin_id'),
        'action': task.get('action'),
        'status': status,
        'stage': stage,
        'stage_label': _STAGE_MESSAGES.get(stage, stage or ''),
        'active': stage in TASK_ACTIVE_STATUSES,
        'progress': task.get('progress') if isinstance(task.get('progress'), int) else 0,
        'message': message,
        'start_time': task.get('started_at'),
        'end_time': task.get('finished_at'),
        'access_time': task.get('updated_at'),
        'all_messages': messages,
        'error_messages': error_messages,
        'plan_id': task.get('plan_id'),
        'version': task.get('version'),
        'event_seq': task.get('event_seq'),
        'started_at': task.get('started_at'),
        'finished_at': task.get('finished_at'),
        'updated_at': task.get('updated_at'),
        'initiator': task.get('initiator'),
        'approver': task.get('approver'),
        'executor': task.get('executor'),
        'items': [_project_item(item) for item in task.get('items') or []],
        'warnings': [_project_warning(item) for item in task.get('warnings') or []],
        'error': _project_error(error),
        'recovery': {
            'state': recovery_raw.get('state') or 'none',
            'transaction_id': recovery_raw.get('transaction_id'),
            'code': recovery_code,
            'message': _error_message(recovery_code) if recovery_code else None,
        },
        'events': projected_events,
    }


def _task_error_exception(code):
    status_map = {
        'task_not_found': 404,
        'recovery_not_found': 404,
        'plugin_not_found': 404,
        'permission_denied': 403,
        'admin_required': 403,
        'cross_subject': 403,
        'cross_server': 403,
        'task_terminal': 409,
        'task_not_cancellable': 409,
        'recovery_not_required': 409,
        'recovery_confirmation_mismatch': 409,
        'idempotency_conflict': 409,
        'stale_executor': 409,
        'recovery_action_not_allowed': 400,
        'recovery_confirmation_required': 400,
        'recovery_verification_failed': 400,
        'invalid_request': 422,
        'invalid_idempotency_key': 422,
        'state_unavailable': 503,
        'state_version_unsupported': 503,
        'pim_unavailable': 503,
        'writer_busy': 503,
    }
    return BusinessException(
        _error_message(code), status_map.get(code, 500), code=code)


class PluginService:
    def __init__(
        self, server, pim_helper=None, plugin_installer=None, config_service=None,
        gateway=None, pim_bootstrap=None,
    ):
        self.server = server
        self.pim_helper = pim_helper
        self.plugin_installer = plugin_installer
        self.config_service = config_service
        self.gateway = gateway
        self.pim_bootstrap = pim_bootstrap
        self._update_cache = None
        self._update_cache_at = 0.0
        self._update_lock = threading.Lock()
        self._update_cache_ttl = 45.0

    @staticmethod
    def _admin_context(admin):
        if isinstance(admin, dict) and admin.get('username'):
            return {'username': admin['username'], 'admin': True}
        return {'username': 'system', 'admin': True}

    def get_local_plugins_info(self):
        loaded_metadata, unloaded_metadata, unloaded_plugins, disabled_plugins = (
            load_plugin_info(self.server)
        )
        return loaded_metadata, unloaded_metadata, unloaded_plugins, disabled_plugins

    def get_plugins_list(self):
        return get_plugins_info(self.server)

    def _invalidate_update_cache(self):
        self._update_cache = None
        self._update_cache_at = 0.0

    def _pim_gateway(self, status=503):
        if self.gateway is None:
            raise BusinessException('PIM 尚未初始化', status, code='pim_unavailable')
        return self.gateway

    def _repository_entries(self):
        from guguwebui.PIM.pim_helper.repositories import repository_entries
        try:
            if self.config_service is not None:
                config = self.config_service.get_config() or {}
            else:
                from guguwebui.PIM.pim_helper.repositories import read_webui_config, webui_config_path
                config = read_webui_config(webui_config_path(self.server))
            return repository_entries(config)
        except ValueError as exc:
            raise BusinessException('请检查 WebUI 仓库配置', 503,
                                    code='repository_config_invalid') from exc
        except Exception as exc:
            raise BusinessException('请检查 WebUI 仓库配置', 503,
                                    code='repository_config_invalid') from exc

    @staticmethod
    def _repo_id_for_url(entries, repo_url):
        if repo_url is None or not str(repo_url).strip():
            return None
        url = str(repo_url).strip()
        for entry in entries:
            if entry.get('url') == url:
                return entry['repo_id']
        raise BusinessException('该仓库地址未在配置中，请检查仓库设置', 404, code='repo_not_found')

    @staticmethod
    def _select_repo_id(entries, repo_id=None, repo_url=None):
        if repo_id is not None and repo_url is not None:
            raise BusinessException('请只提供 repo_id 或 repo_url 之一', 422, code='invalid_query')
        if repo_id is not None:
            value = str(repo_id).strip()
            if not value:
                return None
            for entry in entries:
                if entry.get('repo_id') == value:
                    return entry['repo_id']
            raise BusinessException('仓库源不存在或未配置', 404, code='repo_not_found')
        return PluginService._repo_id_for_url(entries, repo_url)

    def _search_all(self, gateway, repo_id, q=''):
        rows = []
        offset = 0
        while True:
            page = gateway.search(repo_id, q=q, offset=offset, limit=500)
            if 'error' in page:
                return page
            items = page.get('items') or []
            rows.extend(items)
            offset += len(items)
            if not items or offset >= page.get('total', 0):
                break
        return {'items': rows, 'total': len(rows)}

    def _versions_all(self, gateway, repo_id, plugin_id, version=None):
        rows = []
        offset = 0
        while True:
            page = gateway.versions(repo_id, plugin_id, version=version, offset=offset, limit=500)
            if 'error' in page:
                return page
            items = page.get('items') or []
            rows.extend(items)
            offset += len(items)
            if not items or offset >= page.get('total', 0):
                break
        return {'items': rows, 'total': len(rows)}

    @staticmethod
    def _version_key(version):
        try:
            from mcdreforged.api.all import Version
            return (0, Version(version, allow_wildcard=False))
        except Exception:
            import re
            parts = [int(part) if part.isdigit() else part
                     for part in re.split(r'[._+-]', str(version)) if part]
            return (1, tuple((0, part) if isinstance(part, int) else (1, part)
                             for part in parts))

    @staticmethod
    def _pick_latest_version(rows):
        candidates = []
        for row in rows or []:
            if not isinstance(row, dict):
                continue
            version = row.get('version')
            if not isinstance(version, str) or not version:
                continue
            if row.get('prerelease') is True or row.get('compatible') is False:
                continue
            candidates.append(version)
        if not candidates:
            return None
        return max(candidates, key=PluginService._version_key)

    @staticmethod
    def _repo_info(entry):
        return {
            'repo_id': entry['repo_id'],
            'url': entry['url'],
            'is_official': bool(entry.get('is_official')),
            'name_key': (
                'official' if entry.get('is_official')
                else ('loose_repo' if entry.get('is_loose') else 'custom')
            ),
            'name': None if (entry.get('is_official') or entry.get('is_loose'))
            else entry.get('name'),
        }

    def _inventory_rows(self, gateway):
        try:
            page = gateway.list_installed(offset=0, limit=None)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        except Exception:
            return []
        if not isinstance(page, dict) or 'error' in page:
            return []
        return [row for row in page.get('items') or [] if isinstance(row, dict)]

    @staticmethod
    def _binding_rows(gateway):
        loader = getattr(gateway, 'list_bindings', None)
        if not callable(loader):
            return []
        try:
            data = loader()
        except Exception:
            return []
        if not isinstance(data, dict) or 'error' in data:
            return []
        return [row for row in data.get('items') or [] if isinstance(row, dict)]

    @staticmethod
    def _origin_from_records(plugin_id, rows, bindings, entry_by_id):
        local_rows = [row for row in rows if row.get('plugin_id') == plugin_id]
        for row in local_rows:
            repo_id = row.get('repo_id')
            if isinstance(repo_id, str) and repo_id in entry_by_id:
                return repo_id, 'verified', entry_by_id[repo_id]
        for row in local_rows:
            version = row.get('version')
            sha256 = row.get('fingerprint')
            if not isinstance(version, str) or not isinstance(sha256, str):
                continue
            for binding in bindings:
                if (binding.get('plugin_id') == plugin_id
                        and binding.get('version') == version
                        and binding.get('sha256') == sha256
                        and binding.get('repo_id') in entry_by_id):
                    repo_id = binding['repo_id']
                    return repo_id, 'bound', entry_by_id[repo_id]
        return None, None, None

    def _infer_repos_batch(self, gateway, entries):
        mapping = {}
        for entry in entries:
            repo_id = entry['repo_id']
            try:
                page = self._search_all(gateway, repo_id, q='')
            except PimConnectionError as exc:
                raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
            except Exception:
                continue
            if not isinstance(page, dict) or 'error' in page:
                continue
            for row in page.get('items') or []:
                plugin_id = row.get('plugin_id') if isinstance(row, dict) else None
                if plugin_id and plugin_id not in mapping:
                    mapping[plugin_id] = entry
        return mapping

    @staticmethod
    def _public_repo_info(entry):
        info = PluginService._repo_info(entry)
        info.pop('url', None)
        return info

    def _build_update_status(self, plugins):
        gateway = self._pim_gateway()
        entries = self._repository_entries()
        items = []
        if not entries:
            for plugin in plugins:
                plugin_id = plugin.get('id')
                if isinstance(plugin_id, str) and plugin_id:
                    items.append({
                        'plugin_id': plugin_id,
                        'version_latest': plugin.get('version'),
                        'repository': None,
                        'origin_status': 'unknown',
                        'origin_label': None,
                        'origin_repo_id': None,
                    })
            return items
        entry_by_id = {entry['repo_id']: entry for entry in entries}
        allow_install = {}
        try:
            repositories = gateway.list_repositories()
            if isinstance(repositories, dict) and 'error' not in repositories:
                for item in repositories.get('items') or []:
                    if isinstance(item, dict) and item.get('repo_id'):
                        allow_install[item['repo_id']] = item.get('allow_install') is True
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        except Exception:
            allow_install = {}
        if not allow_install:
            allow_install = {entry['repo_id']: bool(entry.get('allow_install', True))
                             for entry in entries}
        rows = self._inventory_rows(gateway)
        bindings = self._binding_rows(gateway)
        inferred = None
        versions_cache = {}
        for plugin in plugins:
            plugin_id = plugin.get('id')
            if not isinstance(plugin_id, str) or not plugin_id:
                continue
            item = {
                'plugin_id': plugin_id,
                'version_latest': plugin.get('version'),
                'repository': None,
                'origin_status': 'unknown',
                'origin_label': None,
                'origin_repo_id': None,
            }
            repo_id, origin_status, entry = self._origin_from_records(
                plugin_id, rows, bindings, entry_by_id)
            if entry is None:
                if inferred is None:
                    inferred = self._infer_repos_batch(gateway, entries)
                entry = inferred.get(plugin_id)
                if entry is not None:
                    repo_id = entry['repo_id']
                    origin_status = 'inferred'
            if entry is not None:
                item['repository'] = self._public_repo_info(entry)
                item['origin_status'] = origin_status or 'inferred'
                item['origin_label'] = (
                    entry.get('display_name') or entry.get('name') or entry['repo_id']
                )
                item['origin_repo_id'] = entry['repo_id']
                installable = allow_install.get(
                    repo_id, bool(entry.get('allow_install', True)))
                if installable:
                    key = (repo_id, plugin_id)
                    if key not in versions_cache:
                        try:
                            page = self._versions_all(gateway, repo_id, plugin_id)
                        except PimConnectionError as exc:
                            raise BusinessException(
                                str(exc), 503, code='pim_unavailable') from exc
                        except Exception:
                            page = {'error': 'source_unavailable'}
                        if not isinstance(page, dict) or 'error' in page:
                            versions_cache[key] = None
                        else:
                            versions_cache[key] = self._pick_latest_version(
                                page.get('items') or [])
                    latest = versions_cache[key]
                    if latest:
                        item['version_latest'] = latest
            items.append(item)
        return items

    def get_update_status(self, force=False):
        with self._update_lock:
            now = time.time()
            if (not force and self._update_cache is not None
                    and now - self._update_cache_at < self._update_cache_ttl):
                return {**self._update_cache, 'cached': True}
            plugins = self.get_plugins_list()
            items = self._build_update_status(plugins)
            result = {'items': items, 'checked_at': int(now)}
            self._update_cache = result
            self._update_cache_at = now
            return {**result, 'cached': False}

    @staticmethod
    def _map_online_row(row):
        latest = row.get('latest_version') or row.get('version') or ''
        repository_url = row.get('repository_url') or ''
        return {
            'id': row.get('plugin_id'),
            'name': row.get('name') or row.get('plugin_id'),
            'version': latest,
            'latest_version': latest,
            'description': row.get('description') or '',
            'authors': row.get('authors') or [],
            'dependencies': row.get('dependencies') or {},
            'labels': row.get('labels') or [],
            'repository_url': repository_url,
            'link': repository_url,
            'license': row.get('license') or '未知',
            'license_url': row.get('license_url') or '',
            'downloads': row.get('downloads') or 0,
            'readme_url': row.get('readme_url') or '',
            'last_update_time': row.get('last_update_time'),
        }

    def _get_online_plugins(self, repo_url=None, repo_id=None):
        gateway = self._pim_gateway()
        entries = self._repository_entries()
        selected_repo_id = self._select_repo_id(entries, repo_id=repo_id, repo_url=repo_url)
        if selected_repo_id is not None:
            repo_ids = [selected_repo_id]
        else:
            repo_ids = [entry['repo_id'] for entry in entries]
        result = []
        for rid in repo_ids:
            try:
                page = self._search_all(gateway, rid, q='')
            except PimConnectionError as exc:
                raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
            if 'error' in page:
                error = page['error']
                if error == 'repository_config_invalid':
                    raise BusinessException('请检查 WebUI 仓库配置', 503,
                                            code='repository_config_invalid')
                if error == 'repo_not_found':
                    if selected_repo_id is not None:
                        raise BusinessException('仓库源不存在或未配置', 404, code='repo_not_found')
                    continue
                if error == 'source_unavailable':
                    continue
                if selected_repo_id is not None:
                    raise BusinessException(_error_message(error), 503, code=error)
                continue
            for row in page.get('items') or []:
                result.append(self._map_online_row(row))
        return result

    async def get_online_plugins(self, repo_url=None, repo_id=None):
        return await asyncio.to_thread(self._get_online_plugins, repo_url, repo_id)

    def _infer_repo_single(self, gateway, entries, plugin_id):
        for entry in entries:
            rid = entry['repo_id']
            try:
                page = self._search_all(gateway, rid, q=plugin_id)
            except PimConnectionError as exc:
                raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
            if not isinstance(page, dict):
                continue
            if 'error' in page:
                if page['error'] == 'repository_config_invalid':
                    raise BusinessException('请检查 WebUI 仓库配置', 503,
                                            code='repository_config_invalid')
                continue
            if any(isinstance(row, dict) and row.get('plugin_id') == plugin_id
                   for row in page.get('items') or []):
                return entry
        return None

    def get_plugin_repository(self, plugin_id, repo_id=None, repo_url=None):
        gateway = self._pim_gateway()
        entries = self._repository_entries()
        selected_repo_id = self._select_repo_id(entries, repo_id=repo_id, repo_url=repo_url)
        entry_by_id = {entry['repo_id']: entry for entry in entries}
        rows = self._inventory_rows(gateway)
        bindings = self._binding_rows(gateway)
        _, origin_status, entry = self._origin_from_records(
            plugin_id, rows, bindings, entry_by_id)
        if selected_repo_id is not None and entry is not None and entry['repo_id'] != selected_repo_id:
            entry = None
        if entry is None:
            candidates = ([entry_by_id[selected_repo_id]]
                          if selected_repo_id in entry_by_id else entries)
            entry = self._infer_repo_single(gateway, candidates, plugin_id)
            if entry is not None:
                origin_status = 'inferred'
        if entry is None:
            return {
                'status': 'success',
                'repository': None,
                'origin_status': 'unknown',
                'origin_label': None,
                'origin_repo_id': None,
            }
        return {
            'status': 'success',
            'repository': self._repo_info(entry),
            'origin_status': origin_status,
            'origin_label': (
                entry.get('display_name') or entry.get('name') or entry['repo_id']
            ),
            'origin_repo_id': entry['repo_id'],
        }

    @staticmethod
    def _binding_error(data, default_status=500):
        code = data.get('error') if isinstance(data, dict) else None
        code = code if isinstance(code, str) and code else 'pim_binding_failed'
        status_map = {
            'permission_denied': 403, 'admin_required': 403,
            'cross_subject': 403, 'cross_server': 403,
            'repo_not_found': 404, 'plugin_not_found': 404,
            'protected_object': 400, 'duplicate_copies': 409,
            'binding_limit': 409, 'plan_blocked': 409,
            'invalid_request': 422, 'binding_invalid': 422,
            'state_unavailable': 503, 'state_version_unsupported': 503,
            'pim_unavailable': 503, 'writer_busy': 503,
        }
        return BusinessException(
            _error_message(code), status_map.get(code, default_status), code=code)

    def _find_local_plugin_row(self, gateway, plugin_id):
        rows = [row for row in self._inventory_rows(gateway)
                if row.get('plugin_id') == plugin_id]
        if not rows:
            raise BusinessException(
                f'未找到已安装插件: {plugin_id}', 404, code='plugin_not_found')
        if len(rows) > 1:
            loaded = [row for row in rows if row.get('loaded') is True]
            if len(loaded) == 1:
                rows = loaded
            elif len({(row.get('version'), row.get('fingerprint')) for row in rows}) > 1:
                raise BusinessException(
                    '发现多个插件副本，无法确定绑定对象', 409, code='duplicate_copies')
        row = rows[0]
        if not isinstance(row.get('fingerprint'), str) or not isinstance(row.get('version'), str):
            raise BusinessException(
                _error_message('binding_unavailable'), 400, code='binding_unavailable')
        return row

    @staticmethod
    def _resolve_binding_source(entries, repo_id=None, repo_url=None, name=None):
        if repo_id is not None:
            value = str(repo_id).strip()
            for entry in entries:
                if entry.get('repo_id') == value:
                    return entry
            raise BusinessException('仓库源不存在或未配置', 404, code='repo_not_found')
        if repo_url is not None:
            url = str(repo_url).strip()
            for entry in entries:
                if entry.get('url') == url:
                    return entry
            raise BusinessException('该仓库地址未在配置中，请检查仓库设置', 404,
                                    code='repo_not_found')
        raw = str(name).strip() if isinstance(name, str) else ''
        folded = raw.casefold()
        for entry in entries:
            candidates = {entry.get('repo_id'), entry.get('name'), entry.get('display_name')}
            if entry.get('is_official'):
                candidates.add('official')
            if entry.get('is_loose'):
                candidates.update({'loose_repo', 'pf'})
            for candidate in candidates:
                if isinstance(candidate, str) and candidate.strip():
                    text = candidate.strip()
                    if text == raw or (folded and text.casefold() == folded):
                        return entry
        raise BusinessException('该仓库名称未在配置中，请检查仓库设置', 404,
                                code='repo_not_found')

    def bind_plugin_repository(self, plugin_id, repo_id=None, repo_url=None, name=None,
                               admin=None, server_id='local'):
        gateway = self._pim_gateway()
        entries = self._repository_entries()
        entry = self._resolve_binding_source(
            entries, repo_id=repo_id, repo_url=repo_url, name=name)
        row = self._find_local_plugin_row(gateway, plugin_id)
        try:
            data = gateway.bind_origin(
                plugin_id, row['version'], row['fingerprint'], entry['repo_id'],
                admin=self._admin_context(admin), server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if not isinstance(data, dict):
            raise BusinessException('来源绑定失败', 500, code='pim_binding_failed')
        if 'error' in data:
            raise self._binding_error(data)
        self._invalidate_update_cache()
        return {
            'repository': self._repo_info(entry),
            'origin_status': 'bound',
            'origin_label': (
                entry.get('display_name') or entry.get('name') or entry['repo_id']
            ),
            'origin_repo_id': entry['repo_id'],
            'binding': data.get('binding'),
        }

    def unbind_plugin_repository(self, plugin_id, admin=None, server_id='local'):
        gateway = self._pim_gateway()
        try:
            data = gateway.unbind_origin(
                plugin_id, admin=self._admin_context(admin), server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if not isinstance(data, dict):
            raise BusinessException('解除来源绑定失败', 500, code='pim_binding_failed')
        if 'error' in data:
            raise self._binding_error(data)
        self._invalidate_update_cache()
        return {'plugin_id': plugin_id, 'removed': data.get('removed', 0)}

    def _find_plugin_repo(self, gateway, entries, plugin_id, version=None):
        fallback = None
        unavailable = False
        for entry in entries:
            rid = entry['repo_id']
            try:
                page = self._search_all(gateway, rid, q=plugin_id)
            except PimConnectionError as exc:
                raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
            if 'error' in page:
                if page['error'] == 'repository_config_invalid':
                    raise BusinessException('请检查 WebUI 仓库配置', 503,
                                            code='repository_config_invalid')
                if page['error'] == 'source_unavailable':
                    unavailable = True
                continue
            if not any(row.get('plugin_id') == plugin_id for row in page.get('items') or []):
                continue
            if fallback is None:
                fallback = rid
            if version is None:
                return rid, False
            try:
                vpage = self._versions_all(gateway, rid, plugin_id)
            except PimConnectionError as exc:
                raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
            if 'error' in vpage:
                if vpage['error'] == 'source_unavailable':
                    unavailable = True
                continue
            if any(row.get('version') == version for row in vpage.get('items') or []):
                return rid, False
        return fallback, unavailable

    @staticmethod
    def _map_version_row(row):
        version = row.get('version')
        return {
            'version': version,
            'tag_name': row.get('tag_name') or version,
            'prerelease': bool(row.get('prerelease')),
            'released_at': row.get('released_at'),
            'download_url': row.get('download_url'),
            'download_count': row.get('download_count') or 0,
            'size': row.get('size'),
            'description': row.get('description') or '',
        }

    def get_plugin_versions(self, plugin_id, repo_url=None, repo_id=None):
        gateway = self._pim_gateway()
        entries = self._repository_entries()
        selected_repo_id = self._select_repo_id(entries, repo_id=repo_id, repo_url=repo_url)
        if selected_repo_id is None:
            selected_repo_id, _ = self._find_plugin_repo(gateway, entries, plugin_id)
            if selected_repo_id is None:
                return []
        try:
            page = self._versions_all(gateway, selected_repo_id, plugin_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if 'error' in page:
            error = page['error']
            if error == 'repository_config_invalid':
                raise BusinessException('请检查 WebUI 仓库配置', 503,
                                        code='repository_config_invalid')
            if error == 'repo_not_found':
                raise BusinessException('仓库源不存在或未配置', 404, code='repo_not_found')
            if error in ('plugin_not_found', 'version_not_found', 'source_unavailable'):
                return []
            raise BusinessException(_error_message(error), 503, code=error)
        return [self._map_version_row(row) for row in page.get('items') or []]

    @staticmethod
    def _installed_ids(gateway):
        try:
            page = gateway.list_installed(offset=0, limit=None)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        return {
            row.get('plugin_id')
            for row in page.get('items') or []
            if isinstance(row, dict) and row.get('plugin_id')
        }

    @staticmethod
    def _plan_error_message(data):
        if 'error' in data:
            return _error_message(data['error'])
        return _blocked_message(data.get('blocked') or [])

    def _noop_task(self, action, plugin_id, message, admin, server_id):
        gateway = self._pim_gateway()
        try:
            data = gateway.noop_task(action, plugin_id, message, admin=admin, server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if 'error' in data:
            raise BusinessException(_error_message(data['error']), 500,
                                    code='pim_task_create_failed')
        task = data.get('task') or {}
        task_id = task.get('task_id')
        if not task_id:
            raise BusinessException('无法创建任务', 500, code='pim_task_create_failed')
        return task_id

    def _create_plan(self, request, admin, server_id):
        gateway = self._pim_gateway()
        try:
            data = gateway.create_plan(request, admin=admin, server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if 'error' in data:
            raise BusinessException(self._plan_error_message(data), 500,
                                    code='pim_task_create_failed')
        return data

    def _apply_plan(self, plan, admin, server_id):
        gateway = self._pim_gateway()
        try:
            data = gateway.apply_plan(
                plan['plan_id'], plan['confirmation'], 'legacy-' + uuid4().hex,
                admin=admin, server_id=server_id,
            )
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if 'error' in data:
            if data['error'] == 'no_changes':
                return None
            raise BusinessException(self._plan_error_message(data), 500,
                                    code='pim_task_create_failed')
        task = data.get('task') or {}
        task_id = task.get('task_id')
        if not task_id:
            raise BusinessException('无法创建任务', 500, code='pim_task_create_failed')
        return task_id

    def _run_plan_task(self, request, admin, server_id, noop_message):
        plan = self._create_plan(request, admin, server_id)
        if plan.get('status') == 'blocked':
            raise BusinessException(self._plan_error_message(plan), 500,
                                    code='pim_task_create_failed')
        if plan.get('status') == 'no_changes':
            return self._noop_task(
                plan['action'], plan['plugin_id'], noop_message, admin, server_id)
        task_id = self._apply_plan(plan, admin, server_id)
        if task_id is None:
            return self._noop_task(
                plan['action'], plan['plugin_id'], noop_message, admin, server_id)
        return task_id

    def _install_plugin(self, plugin_id, version, repo_url, admin, server_id, repo_id=None):
        gateway = self._pim_gateway()
        self._invalidate_update_cache()
        try:
            entries = self._repository_entries()
            selected_repo_id = self._select_repo_id(
                entries, repo_id=repo_id, repo_url=repo_url)
            if selected_repo_id is None:
                selected_repo_id, unavailable = self._find_plugin_repo(
                    gateway, entries, plugin_id, version=version)
                if selected_repo_id is None:
                    code = 'source_unavailable' if unavailable else 'plugin_not_found'
                    raise BusinessException(_error_message(code), 500,
                                            code='pim_task_create_failed')
            repo_id = selected_repo_id
            installed = self._installed_ids(gateway)
            action = 'update' if plugin_id in installed else 'install'
            request = {
                'action': action,
                'plugin_id': plugin_id,
                'repo_id': repo_id,
                'confirm_disabled': True,
            }
            if version is not None:
                request['version'] = version
            if version is not None:
                noop_message = f'插件 {plugin_id} 已是版本 {version}'
            elif action == 'update':
                noop_message = f'插件 {plugin_id} 已是最新版本'
            else:
                noop_message = f'插件 {plugin_id} 已安装'
            return self._run_plan_task(request, admin, server_id, noop_message)
        except BusinessException:
            raise
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc

    async def install_plugin(self, plugin_id, version=None, repo_url=None, admin=None,
                             server_id='local', repo_id=None):
        return await asyncio.to_thread(
            self._install_plugin, plugin_id, version, repo_url,
            self._admin_context(admin), server_id, repo_id,
        )

    def _uninstall_plugin(self, plugin_id, admin, server_id):
        self._invalidate_update_cache()
        request = {
            'action': 'uninstall',
            'plugin_id': plugin_id,
            'link_dependents': 'disable',
        }
        try:
            plan = self._create_plan(request, admin, server_id)
            if plan.get('status') == 'blocked':
                raise BusinessException(self._plan_error_message(plan), 500,
                                        code='pim_task_create_failed')
            if plan.get('status') == 'no_changes':
                raise BusinessException(f'插件 {plugin_id} 未安装', 500,
                                        code='pim_task_create_failed')
            task_id = self._apply_plan(plan, admin, server_id)
            if task_id is None:
                raise BusinessException(f'插件 {plugin_id} 未安装', 500,
                                        code='pim_task_create_failed')
            return task_id
        except BusinessException:
            raise
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc

    async def uninstall_plugin(self, plugin_id, admin=None, server_id='local'):
        return await asyncio.to_thread(
            self._uninstall_plugin, plugin_id, self._admin_context(admin), server_id)

    def _wait_task(self, task_id, admin, server_id, timeout=20.0):
        gateway = self._pim_gateway()
        deadline = time.monotonic() + timeout
        while True:
            try:
                data = gateway.get_task(
                    task_id, after_seq=0, limit=200, admin=admin, server_id=server_id)
            except PimConnectionError as exc:
                raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
            if 'error' in data:
                raise BusinessException(_error_message(data['error']), 500,
                                        code='pim_task_create_failed')
            task = data.get('task') or {}
            if task.get('stage') not in TASK_ACTIVE_STATUSES:
                return task
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.1)

    def _sync_plan_action(self, action, plugin_id, admin, server_id, success_message,
                          failure_prefix, no_changes_error=None):
        try:
            request = {'action': action, 'plugin_id': plugin_id}
            plan = self._create_plan(request, admin, server_id)
            if plan.get('status') == 'blocked':
                return {'status': 'error', 'message': self._plan_error_message(plan)}
            if plan.get('status') == 'no_changes':
                if no_changes_error:
                    return {'status': 'error', 'message': no_changes_error}
                return {'status': 'success', 'message': success_message}
            task_id = self._apply_plan(plan, admin, server_id)
            if task_id is None:
                if no_changes_error:
                    return {'status': 'error', 'message': no_changes_error}
                return {'status': 'success', 'message': success_message}
            task = self._wait_task(task_id, admin, server_id)
            if task is None:
                return {'status': 'error', 'message': '操作超时，请稍后查看插件状态'}
            if task.get('stage') == 'succeeded':
                return {'status': 'success', 'message': success_message}
            error = task.get('error') or {}
            code = error.get('code') if isinstance(error, dict) else None
            message = _error_message(code) if code else _STAGE_MESSAGES.get(
                task.get('stage'), '操作失败')
            return {'status': 'error', 'message': f'{failure_prefix}: {message}'}
        except BusinessException as exc:
            return {'status': 'error', 'message': str(exc)}
        except PimConnectionError as exc:
            return {'status': 'error', 'message': str(exc)}
        except Exception as exc:
            return {'status': 'error', 'message': f'{failure_prefix}: {exc}'}

    def toggle_plugin(self, plugin_id, status, admin=None, server_id='local'):
        self._invalidate_update_cache()
        server = self.server
        try:
            is_loaded = server.get_plugin_instance(plugin_id) is not None
        except Exception:
            is_loaded = False
        admin = self._admin_context(admin)
        if status:
            if is_loaded:
                return {'status': 'success', 'message': f'插件 {plugin_id} 已处于加载状态'}
            try:
                plan = self._create_plan(
                    {'action': 'enable', 'plugin_id': plugin_id}, admin, server_id)
            except BusinessException as exc:
                return {'status': 'error', 'message': str(exc)}
            except PimConnectionError as exc:
                return {'status': 'error', 'message': str(exc)}
            if plan.get('status') == 'blocked':
                return {'status': 'error', 'message': self._plan_error_message(plan)}
            if plan.get('status') == 'no_changes':
                _, unloaded_metadata, _, _ = load_plugin_info(server)
                info = unloaded_metadata.get(plugin_id)
                plugin_path = info.get('path') if isinstance(info, dict) else None
                if not plugin_path:
                    return {
                        'status': 'error',
                        'message': f'未找到插件 {plugin_id} 的本地文件，无法启用',
                    }
                try:
                    ok = server.load_plugin(plugin_path)
                except Exception as exc:
                    return {'status': 'error',
                            'message': f'启用插件 {plugin_id} 失败: {exc}'}
                if ok:
                    return {'status': 'success', 'message': f'插件 {plugin_id} 已加载'}
                return {
                    'status': 'error',
                    'message': f'插件 {plugin_id} 启用失败，请查看 MCDR 控制台日志',
                }
            try:
                task_id = self._apply_plan(plan, admin, server_id)
                if task_id is None:
                    return {'status': 'success', 'message': f'插件 {plugin_id} 已启用'}
                task = self._wait_task(task_id, admin, server_id)
            except PimConnectionError as exc:
                return {'status': 'error', 'message': str(exc)}
            except BusinessException as exc:
                return {'status': 'error', 'message': str(exc)}
            if task is None:
                return {'status': 'error', 'message': '操作超时，请稍后查看插件状态'}
            if task.get('stage') == 'succeeded':
                return {'status': 'success', 'message': f'插件 {plugin_id} 已启用'}
            error = task.get('error') or {}
            code = error.get('code') if isinstance(error, dict) else None
            message = _error_message(code) if code else _STAGE_MESSAGES.get(
                task.get('stage'), '操作失败')
            return {'status': 'error', 'message': f'启用插件 {plugin_id} 失败: {message}'}
        if not is_loaded:
            return {'status': 'error', 'message': f'插件 {plugin_id} 当前未加载，无需禁用'}
        return self._sync_plan_action(
            'disable', plugin_id, admin, server_id,
            f'插件 {plugin_id} 已禁用', f'禁用插件 {plugin_id} 失败',
            no_changes_error=f'插件 {plugin_id} 当前未加载，无需禁用',
        )

    def reload_plugin(self, plugin_id, admin=None, server_id='local'):
        self._invalidate_update_cache()
        return self._sync_plan_action(
            'reload', plugin_id, self._admin_context(admin), server_id,
            f'插件 {plugin_id} 已重载', f'重载插件 {plugin_id} 失败',
            no_changes_error=f'插件 {plugin_id} 重载失败（插件可能未加载）',
        )

    def get_task_status(self, task_id=None, plugin_id=None, admin=None, server_id='local'):
        gateway = self._pim_gateway()
        admin = self._admin_context(admin)
        if task_id:
            try:
                data = gateway.get_task(
                    task_id, after_seq=0, limit=200, admin=admin, server_id=server_id)
            except PimConnectionError as exc:
                raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
            if 'error' in data:
                code = data['error']
                if code == 'task_not_found':
                    return None
                status = 403 if code in ('permission_denied', 'cross_subject', 'cross_server') else (
                    422 if code == 'invalid_request' else 500)
                raise BusinessException(_error_message(code), status, code=code)
            return _project_task(data['task'], data.get('events') or [])
        try:
            data = gateway.list_history(
                admin=admin, server_id=server_id, offset=0, limit=200, plugin_id=plugin_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if 'error' in data:
            raise BusinessException(_error_message(data['error']), 500,
                                    code=data['error'])
        tasks = {}
        for task in data.get('items') or []:
            info = _project_task(task, [], include_events=False)
            tasks[info['id']] = info
        return tasks

    def _history_page(self, gateway, admin, server_id, **kwargs):
        try:
            data = gateway.list_history(admin=admin, server_id=server_id, **kwargs)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if not isinstance(data, dict):
            raise BusinessException('PIM 返回了无效的任务列表', 500, code='internal_error')
        if 'error' in data:
            raise _task_error_exception(data['error'])
        return data

    def list_tasks(self, admin=None, server_id='local', limit=50, offset=0,
                   plugin_id=None, stage=None, active=False):
        gateway = self._pim_gateway()
        admin = self._admin_context(admin)
        if (type(limit) is not int or not 1 <= limit <= 200
                or type(offset) is not int or offset < 0):
            raise BusinessException('请求参数无效', 422, code='validation_error')
        if stage is not None and stage not in TASK_STATUSES:
            raise BusinessException('阶段参数无效', 422, code='validation_error')
        if plugin_id is not None and (
                not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id)):
            raise BusinessException('插件 ID 无效', 422, code='validation_error')
        if active:
            stages = [stage] if stage is not None else list(TASK_ACTIVE_STATUSES)
            if stage is not None and stage not in TASK_ACTIVE_STATUSES:
                stages = []
            rows = []
            for current in stages:
                data = self._history_page(
                    gateway, admin, server_id, offset=0, limit=200,
                    stage=current, plugin_id=plugin_id)
                rows.extend(item for item in data.get('items') or []
                            if isinstance(item, dict))
            rows.sort(key=lambda item: (item.get('started_at') or 0,
                                        item.get('task_id') or ''), reverse=True)
            total = len(rows)
            page = rows[offset:offset + limit]
        else:
            data = self._history_page(
                gateway, admin, server_id, offset=offset, limit=limit,
                stage=stage, plugin_id=plugin_id)
            page = [item for item in data.get('items') or [] if isinstance(item, dict)]
            total = data.get('total', len(page))
            if type(total) is not int:
                total = len(page)
        return {
            'items': [_project_task(task, [], include_events=False) for task in page],
            'total': total,
            'offset': offset,
            'limit': limit,
            'active': bool(active),
        }

    def clear_task_history(self, admin=None, server_id='local'):
        gateway = self._pim_gateway()
        admin = self._admin_context(admin)
        try:
            data = gateway.clear_history(admin=admin, server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if not isinstance(data, dict):
            raise BusinessException('PIM 返回了无效的清除结果', 500, code='internal_error')
        if 'error' in data:
            raise _task_error_exception(data['error'])
        cleared = data.get('cleared')
        remaining = data.get('remaining')
        if type(cleared) is not int or cleared < 0 or type(remaining) is not int or remaining < 0:
            raise BusinessException('PIM 返回了无效的清除结果', 500, code='internal_error')
        return {'cleared': cleared, 'remaining': remaining}

    def cancel_task(self, task_id, admin=None, server_id='local'):
        gateway = self._pim_gateway()
        admin = self._admin_context(admin)
        try:
            data = gateway.cancel_task(task_id, admin=admin, server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if not isinstance(data, dict):
            raise BusinessException('PIM 返回了无效的任务', 500, code='internal_error')
        if 'error' in data:
            raise _task_error_exception(data['error'])
        task = data.get('task')
        if not isinstance(task, dict):
            raise BusinessException('PIM 返回了无效的任务', 500, code='internal_error')
        return _project_task(task, [], include_events=False)

    def get_task_events(self, task_id, admin=None, server_id='local',
                        after_seq=0, limit=200, wait=0.0):
        gateway = self._pim_gateway()
        admin = self._admin_context(admin)
        if (type(after_seq) is not int or after_seq < 0
                or type(limit) is not int or not 1 <= limit <= 200):
            raise BusinessException('请求参数无效', 422, code='validation_error')
        if not isinstance(wait, (int, float)) or not 0 <= float(wait) <= 25:
            raise BusinessException('请求参数无效', 422, code='validation_error')
        try:
            data = gateway.wait_task_events(
                task_id, after_seq=after_seq, limit=limit, wait=float(wait),
                admin=admin, server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if not isinstance(data, dict):
            raise BusinessException('PIM 返回了无效的任务事件', 500, code='internal_error')
        if 'error' in data:
            raise _task_error_exception(data['error'])
        task = data.get('task') if isinstance(data.get('task'), dict) else {}
        events = data.get('events') if isinstance(data.get('events'), list) else []
        event_dicts = [event for event in events if isinstance(event, dict)]
        return {
            'task_info': _project_task(task, event_dicts, include_events=False),
            'events': [_project_event(event) for event in event_dicts],
            'state': data.get('state') or 'timeout',
            'after_seq': after_seq,
            'event_seq': task.get('event_seq'),
        }

    def get_recovery(self, admin=None, server_id='local'):
        gateway = self._pim_gateway()
        admin = self._admin_context(admin)
        try:
            data = gateway.get_recovery(admin=admin, server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if not isinstance(data, dict):
            raise BusinessException('PIM 返回了无效的恢复信息', 500, code='internal_error')
        if 'error' in data:
            raise _task_error_exception(data['error'])
        return data

    def resolve_recovery(self, recovery_id, action, confirmation,
                         idempotency_key=None, admin=None, server_id='local'):
        gateway = self._pim_gateway()
        admin = self._admin_context(admin)
        if not isinstance(idempotency_key, str) or not idempotency_key:
            idempotency_key = 'webui-' + uuid4().hex
        try:
            data = gateway.resolve_recovery(
                recovery_id, action, confirmation, idempotency_key,
                admin=admin, server_id=server_id)
        except PimConnectionError as exc:
            raise BusinessException(str(exc), 503, code='pim_unavailable') from exc
        if not isinstance(data, dict):
            raise BusinessException('PIM 返回了无效的恢复结果', 500, code='internal_error')
        if 'error' in data:
            raise _task_error_exception(data['error'])
        task = data.get('task')
        result = {key: data.get(key) for key in
                  ('recovery_id', 'action', 'resolved', 'transaction_id', 'required')}
        result['task_info'] = (
            _project_task(task, [], include_events=False)
            if isinstance(task, dict) else None
        )
        return result

    def get_languages(self):
        """获取支持的语言列表"""
        try:
            lang_dir = Path(STATIC_PATH) / "lang"
            if not lang_dir.exists():
                return []

            default_names = {
                "zh-CN": "中文",
                "zh-TW": "繁體中文",
                "en-US": "English",
                "ja-JP": "日本語",
                "ko-KR": "한국어",
                "ru-RU": "Русский",
                "fr-FR": "Français",
                "de-DE": "Deutsch",
                "es-ES": "Español",
                "pt-BR": "Português (Brasil)",
                "vi-VN": "Tiếng Việt",
                "tr-TR": "Türkçe",
                "ar-SA": "العربية",
                "it-IT": "Italiano",
                "pl-PL": "Polski",
                "uk-UA": "Українська",
                "id-ID": "Bahasa Indonesia",
                "th-TH": "ไทย",
                "hi-IN": "हिन्दी",
            }

            langs = []
            for file in sorted(lang_dir.glob("*.json")):
                code = file.stem
                name = default_names.get(code, code)
                try:
                    with open(file, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        meta = data.get("meta") or {}
                        if isinstance(meta, dict) and meta.get("name"):
                            name = meta.get("name").strip()
                except Exception:
                    pass
                langs.append({"code": code, "name": name})
            return langs
        except Exception as e:
            self.server.logger.error(f"获取语言列表失败: {e}")
            return []

    def check_pim_status(self, admin=None, server_id='local'):
        """检查 PIM 插件的安装状态，并补充当前提供方、版本与恢复状态。"""
        loaded_metadata, unloaded_metadata, _, _ = self.get_local_plugins_info()
        installed = "pim_helper" in loaded_metadata or "pim_helper" in unloaded_metadata
        result = {
            "status": "success",
            "pim_status": "installed" if installed else "not_installed",
            "message": "PIM插件已安装" if installed else "PIM插件未安装",
            "provider": None,
            "health": None,
            "reason_code": None,
            "external_version": None,
            "bundle_version": None,
            "recovery_required": None,
        }
        summary = None
        if self.pim_bootstrap is not None and hasattr(self.pim_bootstrap, 'summary'):
            try:
                summary = self.pim_bootstrap.summary()
            except Exception:
                summary = None
        if not isinstance(summary, dict):
            summary = {}
            if self.gateway is not None:
                try:
                    state = self.gateway.status()
                except Exception:
                    state = None
                if isinstance(state, dict):
                    summary = {
                        'provider': state.get('active_provider'),
                        'health': state.get('health'),
                        'reason_code': state.get('reason_code'),
                    }
        for key in ('provider', 'health', 'reason_code', 'external_version', 'bundle_version'):
            if key in summary:
                result[key] = summary.get(key)
        if self.gateway is not None and summary.get('provider') is not None:
            try:
                status = self.gateway.get_status()
            except Exception:
                status = None
            if (isinstance(status, dict) and 'error' not in status
                    and isinstance(status.get('recovery_required'), bool)):
                result['recovery_required'] = status['recovery_required']
        return result

    def _install_pim_plugin(self):
        loaded_metadata, unloaded_metadata, _, _ = self.get_local_plugins_info()
        if "pim_helper" in loaded_metadata or "pim_helper" in unloaded_metadata:
            return {"status": "success", "message": "PIM插件已安装"}
        if self.pim_bootstrap is None:
            return {"status": "error", "message": "PIM 尚未初始化"}
        try:
            state = self.pim_bootstrap.install()
        except BusinessException as exc:
            return {
                "status": "error",
                "message": str(exc),
                "code": exc.code,
                "status_code": exc.status_code,
                "data": exc.data,
            }
        except PimConnectionError as exc:
            return {
                "status": "error",
                "message": str(exc),
                "code": "pim_unavailable",
                "status_code": 503,
            }
        return {
            "status": "success",
            "message": "PIM插件已成功安装并加载",
            "task_id": state.get("task_id") if isinstance(state, dict) else None,
        }

    async def install_pim_plugin_action(self, admin=None):
        """将PIM作为独立插件安装"""
        return await asyncio.to_thread(self._install_pim_plugin)

    def self_update(self):
        """执行 WebUI 自身更新"""
        command = "!!MCDR plugin install -U -y guguwebui"
        self.server.logger.info(f"执行自更新命令: {command}")
        self.server.execute_command(command)
        return {
            "message": "已发送更新指令到 MCDR，插件将自动重启并完成更新",
        }
