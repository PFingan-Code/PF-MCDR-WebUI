"""同一进程内不同包名的服务之间只交换普通值，不依赖彼此的 Python 类型。"""

import re
from collections.abc import Mapping

# Python API 协议主版本，独立于插件发行版本。
API_MAJOR = 2
CAPABILITIES = ("list_installed", "list_repositories", "search", "versions",
                "create_plan", "get_plan", "apply_plan", "noop_task",
                "get_task", "cancel_task", "list_history", "clear_history",
                "wait_task_events", "subscribe", "unsubscribe",
                "get_recovery", "resolve_recovery",
                "list_authorizations", "issue_authorization", "revoke_authorization",
                "get_protection", "add_protection", "remove_protection",
                "list_bindings", "bind_origin", "unbind_origin", "get_status")
QUERY_CAPABILITIES = ("list_repositories", "search", "versions")
PLAN_CAPABILITIES = ("create_plan", "get_plan", "apply_plan")
TASK_CAPABILITIES = ("get_task", "cancel_task", "list_history", "clear_history",
                     "wait_task_events")
EVENT_CAPABILITIES = ("wait_task_events", "subscribe", "unsubscribe")
RECOVERY_CAPABILITIES = ("get_recovery", "resolve_recovery")
POLICY_CAPABILITIES = ("list_authorizations", "issue_authorization", "revoke_authorization",
                       "get_protection", "add_protection", "remove_protection")
BINDING_CAPABILITIES = ("list_bindings", "bind_origin", "unbind_origin")
STATUS_CAPABILITIES = ("get_status",)
REPO_ID_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,47}")
PLUGIN_ID = "pim_helper"
PLUGIN_ID_PATTERN = re.compile(r"[a-z0-9_]{1,64}")  # 兼容旧版 MCDR 接受的数字开头 ID
PLAN_ID_PATTERN = re.compile(r"plan-[a-f0-9]{32}")
TASK_ID_PATTERN = re.compile(r"task-[a-f0-9]{32}")
TASK_TX_PATTERN = re.compile(r"tx-[a-f0-9]{32}")
ACCEPTANCE_ID_PATTERN = re.compile(r"acc-[a-f0-9]{32}")
CONFIRMATION_PATTERN = re.compile(r"[a-f0-9]{64}")
IDEMPOTENCY_PATTERN = re.compile(r"[A-Za-z0-9._:-]{1,128}")
VERSION_PATTERN = re.compile(r"[0-9A-Za-z.+_-]{1,128}")
SAFE_NAME_PATTERN = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
CONSTRAINT_PATTERN = re.compile(r"[a-zA-Z0-9.+_*=!<>~^ -]{0,512}")
METADATA = "mcdreforged.plugin.json"

PLAN_ACTIONS = ('install', 'update', 'uninstall', 'enable', 'disable', 'reload')
TASK_STATUSES = ('queued', 'preparing', 'applying', 'verifying', 'succeeded', 'blocked',
                 'cancelled', 'failed', 'rolling_back', 'rolled_back', 'recovery_required')
TASK_TERMINAL_STATUSES = ('succeeded', 'blocked', 'cancelled', 'failed', 'rolled_back',
                          'recovery_required')
TASK_ACTIVE_STATUSES = ('queued', 'preparing', 'applying', 'verifying', 'rolling_back')
TASK_ITEM_STATUSES = ('pending', 'running', 'succeeded', 'failed', 'skipped', 'rolled_back')
TASK_ITEM_ACTIONS = ('install', 'replace', 'downgrade', 'disable', 'enable', 'quarantine',
                     'reload', 'restart')
TASK_SNAPSHOT_FIELDS = ('task_id', 'plan_id', 'action', 'plugin_id', 'initiator', 'approver',
                        'executor', 'stage', 'progress', 'event_seq', 'started_at',
                        'finished_at', 'updated_at', 'items', 'warnings', 'error', 'recovery')
TASK_WARNING_CODES = frozenset({
    'cross_source', 'dependents_affected', 'source_unknown', 'cleanup_failed',
    'rollback_warning', 'recovery_warning',
})
TASK_ERROR_CODES = frozenset({
    'invalid_request', 'invalid_task', 'invalid_idempotency_key', 'plan_not_found',
    'plan_stale', 'plan_expired', 'plan_blocked', 'no_changes', 'plan_confirmation_mismatch',
    'plan_already_accepted', 'idempotency_conflict', 'permission_denied', 'admin_required',
    'cross_subject', 'cross_server', 'execution_not_implemented', 'state_unavailable',
    'state_version_unsupported', 'plan_store_limit', 'task_store_limit',
    'repository_config_invalid', 'repo_not_found', 'repo_not_installable',
    'plugin_not_found', 'version_not_found', 'source_unavailable', 'inventory_unavailable',
    'policy_invalid', 'invalid_plan', 'task_not_found', 'task_not_cancellable',
    'task_terminal', 'recovery_required', 'queue_limit', 'stale_executor', 'writer_busy',
    'artifact_not_found', 'artifact_too_large', 'artifact_mismatch', 'digest_missing',
    'download_failed', 'invalid_artifact', 'backup_failed', 'lock_failed', 'cancel_requested',
    'interrupted', 'unload_failed', 'load_failed', 'verify_failed', 'replace_failed',
    'disable_failed', 'enable_failed', 'quarantine_failed', 'rollback_failed',
    'state_changed', 'cleanup_failed', 'provenance_failed', 'internal_error', 'cancelled',
    'subscription_invalid', 'service_reloaded', 'wait_timeout',
    'recovery_not_found', 'recovery_not_required', 'recovery_confirmation_required',
    'recovery_confirmation_mismatch', 'recovery_action_not_allowed',
    'recovery_verification_failed',
    'authorization_invalid', 'authorization_conflict', 'authorization_not_found',
    'authorization_limit', 'protection_conflict', 'protection_not_found', 'protection_limit',
    'legacy_config_invalid', 'legacy_import_invalid', 'legacy_import_empty',
    'legacy_import_limit',
    'github_repo_invalid', 'github_version_invalid', 'github_repo_not_found',
    'github_release_not_found', 'github_release_ambiguous', 'github_asset_not_found',
    'github_asset_ambiguous', 'github_digest_missing', 'github_rate_limited',
    'github_unavailable', 'binding_invalid', 'binding_limit', 'binding_unavailable',
})
TASK_EVENT_CODES = frozenset({
    'queued', 'preparing', 'prepared', 'cancel_requested', 'cancelled', 'locked',
    'backup_done', 'applying', 'item_started', 'item_done', 'item_failed', 'applied',
    'verifying', 'verified', 'committing', 'succeeded', 'failed', 'rolling_back',
    'rolled_back', 'recovery_started', 'recovered', 'recovery_required', 'recovery_resolved',
    'warning',
})
PLAN_ERRORS = frozenset({
    'plan_not_found', 'plan_stale', 'plan_expired', 'plan_blocked', 'no_changes',
    'plan_confirmation_mismatch', 'plan_already_accepted', 'idempotency_conflict',
    'invalid_request', 'invalid_idempotency_key', 'permission_denied', 'admin_required',
    'cross_subject', 'cross_server', 'execution_not_implemented', 'state_unavailable',
    'state_version_unsupported', 'plan_store_limit', 'task_store_limit',
    'repository_config_invalid', 'repo_not_found', 'repo_not_installable',
    'plugin_not_found', 'version_not_found', 'source_unavailable', 'inventory_unavailable',
    'policy_invalid', 'invalid_plan', 'recovery_required', 'queue_limit', 'stale_executor',
    'writer_busy', 'digest_missing', 'github_repo_invalid', 'github_version_invalid',
    'github_repo_not_found', 'github_release_not_found', 'github_release_ambiguous',
    'github_asset_not_found', 'github_asset_ambiguous', 'github_digest_missing',
    'github_rate_limited', 'github_unavailable',
})
TASK_ERRORS = PLAN_ERRORS | TASK_ERROR_CODES
BLOCK_CODES = frozenset({
    'constraint_conflict', 'missing_dependency', 'dependency_cycle', 'budget_exhausted',
    'environment_unsatisfied', 'invalid_constraint', 'invalid_metadata', 'protected_object',
    'unsafe_copy', 'duplicate_copies', 'disabled_copy', 'copy_exists', 'not_installed',
    'reverse_dependencies', 'no_plugin_directory', 'no_candidates', 'not_disabled',
    'not_loaded', 'digest_missing', 'github_repo_invalid', 'github_version_invalid',
    'github_repo_not_found', 'github_release_not_found', 'github_release_ambiguous',
    'github_asset_not_found', 'github_asset_ambiguous', 'github_digest_missing',
    'github_rate_limited', 'github_unavailable',
})
WARNING_CODES = frozenset({'cross_source', 'dependents_affected', 'source_unknown'})
DIFF_FIELDS = frozenset({
    'version', 'loaded', 'enabled', 'directory_index', 'format', 'metadata_status',
    'duplicate', 'fingerprint', 'repo_id', 'dependencies', 'policy', 'inventory', 'instance',
    'provider', 'generation',
})


def validate_description(raw) -> str:
    """只接受显式声明身份、能力、协议及就绪状态的服务。"""
    if not isinstance(raw, Mapping):
        raise ValueError("Missing service description")
    version = str(raw.get("api_version", "")).split(".")
    if version[0] != str(API_MAJOR) or not all(part.isdigit() for part in version):
        raise ValueError("Unsupported PIM API")
    instance_id = raw.get("instance_id")
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ValueError("Missing instance identity")
    capabilities = raw.get("capabilities")
    if not isinstance(capabilities, (list, tuple)) or 'list_installed' not in capabilities:
        raise ValueError("Missing capabilities")
    if raw.get("status") != "ready":
        raise ValueError("Service not ready")
    return instance_id


def inventory_row(plugin_id, version, *, loaded: bool, enabled: bool, directory_index=None,
                  plugin_format="unknown", metadata_status="ok", duplicate=False,
                  fingerprint=None, dependencies=None, repo_id=None) -> dict:
    """白名单投影。旧版外部服务缺少扩展字段时，保留未知归属。"""
    if metadata_status == "ok":
        if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
            raise ValueError("Invalid plugin ID")
    elif metadata_status not in ("dynamic", "invalid") or plugin_id is not None or loaded:
        raise ValueError("Invalid metadata status")
    if directory_index is not None and (type(directory_index) is not int or directory_index < 0):
        raise ValueError("Invalid directory index")
    if plugin_format not in ("archive", "directory", "solo", "unknown"):
        raise ValueError("Invalid plugin format")
    if fingerprint is not None and not re.fullmatch('[a-f0-9]{64}', fingerprint):
        raise ValueError('Invalid fingerprint')
    if repo_id is not None and not REPO_ID_PATTERN.fullmatch(repo_id):
        raise ValueError('Invalid origin')
    if dependencies is not None:
        if (not isinstance(dependencies, Mapping) or len(dependencies) > 256 or any(
            not isinstance(key, str) or not PLUGIN_ID_PATTERN.fullmatch(key) or not isinstance(value, str)
            or not re.fullmatch(r'[a-zA-Z0-9.+_*=!<>~^ -]{0,512}', value)
            for key, value in dependencies.items()
        )):
            dependencies = None
        else:
            dependencies = dict(dependencies)
    return {
        'fingerprint': fingerprint,
        'dependencies': dependencies,
        'repo_id': repo_id,
        "plugin_id": plugin_id,
        "version": str(version) if version is not None else None,
        "loaded": loaded,
        "enabled": enabled,
        "source": "mcdr",
        "directory_index": directory_index,
        "format": plugin_format,
        "metadata_status": metadata_status,
        "duplicate": duplicate is True,
    }


def normalize_inventory(raw, offset: int, limit: int | None) -> dict:
    if isinstance(raw, list):
        raw = {"items": raw, "total": offset + len(raw)}
    if not isinstance(raw, Mapping) or not isinstance(raw.get("items"), list):
        raise ValueError("Invalid inventory")
    if limit is not None and len(raw["items"]) > limit:
        raise ValueError("Invalid page size")
    rows = []
    for item in raw["items"]:
        rows.append(inventory_row(
            item.get("plugin_id", item.get("id")), item.get("version"),
            loaded=item.get("loaded") is True, enabled=item.get("enabled", True) is True,
            directory_index=item.get("directory_index"), plugin_format=item.get("format", "unknown"),
            metadata_status=item.get("metadata_status", "ok"), duplicate=item.get("duplicate", False),
            fingerprint=item.get('fingerprint'), dependencies=item.get('dependencies'), repo_id=item.get('repo_id'),
        ))
    total = raw["total"]
    if type(total) is not int or total < 0 or (rows and total < offset + len(rows)):
        raise ValueError("Invalid inventory count")
    return {"items": rows, "total": total, "offset": offset, "limit": limit}


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError('invalid_count')
    return value


def _version(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9A-Za-z.+_-]{1,128}', value):
        raise ValueError('invalid_version')
    return value


def _catalogue_text(value, limit=256):
    if not isinstance(value, str):
        return ''
    return ''.join(char for char in value if char.isprintable() or char in '\n\r\t')[:limit]


def _catalogue_description(value):
    if isinstance(value, str):
        return _catalogue_text(value, 4000)
    if isinstance(value, Mapping):
        result = {}
        for key, item in list(value.items())[:16]:
            if isinstance(key, str) and isinstance(item, str):
                result[_catalogue_text(key, 32)] = _catalogue_text(item, 4000)
        return result
    return ''


def _catalogue_search_meta(item):
    latest = item.get('latest_version')
    version = item.get('version')
    if not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version):
        version = _version(latest) if latest is not None else ''
    authors = []
    raw_authors = item.get('authors')
    if isinstance(raw_authors, list):
        for author in raw_authors[:64]:
            if isinstance(author, Mapping):
                name = _catalogue_text(author.get('name'), 128).strip()
                if name:
                    authors.append({'name': name, 'link': _catalogue_text(author.get('link'), 512)})
    labels = []
    raw_labels = item.get('labels')
    if isinstance(raw_labels, list):
        for label in raw_labels[:32]:
            if isinstance(label, str) and label.strip():
                text = _catalogue_text(label.strip(), 64)
                if text and text not in labels:
                    labels.append(text)
    dependencies = {}
    raw_dependencies = item.get('dependencies')
    if isinstance(raw_dependencies, Mapping):
        for dep, constraint in list(raw_dependencies.items())[:256]:
            if (isinstance(dep, str) and PLUGIN_ID_PATTERN.fullmatch(dep)
                    and isinstance(constraint, str) and len(constraint) <= 512):
                dependencies[dep] = constraint
    downloads = item.get('downloads')
    last_update = item.get('last_update_time')
    return {
        'name': _catalogue_text(item.get('name'), 128).strip() or item['plugin_id'],
        'version': version,
        'description': _catalogue_description(item.get('description')),
        'authors': authors,
        'labels': labels,
        'repository_url': _catalogue_text(item.get('repository_url'), 2048),
        'license': _catalogue_text(item.get('license'), 128) or '未知',
        'license_url': _catalogue_text(item.get('license_url'), 512),
        'downloads': downloads if type(downloads) is int and downloads >= 0 else 0,
        'readme_url': _catalogue_text(item.get('readme_url'), 2048),
        'last_update_time': last_update if type(last_update) is int and last_update >= 0 else None,
        'dependencies': dependencies,
    }


def normalize_catalogue(raw, method, params):
    """不把外部实现的配置、资源 URL 或异常消息转发给浏览器。"""
    if 'error' in raw:
        if raw['error'] not in ('repo_not_found', 'plugin_not_found', 'version_not_found',
                                'source_unavailable', 'repository_config_invalid'):
            raise ValueError('unknown_error')
        return {'error': raw['error']}
    items = raw['items']
    rows = []
    if not isinstance(items, list) or len(items) > params.get('limit', 16):
        raise ValueError('invalid_page')
    if method == 'list_repositories':
        for item in items:
            name = item['name']
            if (not REPO_ID_PATTERN.fullmatch(item['repo_id']) or not isinstance(name, str)
                    or not 1 <= len(name) <= 64 or not name.isprintable() or '://' in name):
                raise ValueError('invalid_repository')
            rows.append({'repo_id': item['repo_id'], 'name': name, 'priority': _count(item['priority']),
                         'allow_install': item['allow_install'] is True})
        return {'items': rows}
    total = _count(raw['total'])
    if (raw['repo_id'] != params['repo_id'] or type(raw['stale']) is not bool
            or (items and total < params['offset'] + len(items))):
        raise ValueError('invalid_page')
    for item in items:
        pid = item['plugin_id']
        if not PLUGIN_ID_PATTERN.fullmatch(pid):
            raise ValueError('invalid_plugin_id')
        if method == 'search':
            latest = item['latest_version']
            row = {'plugin_id': pid, 'latest_version': _version(latest) if latest is not None else None,
                   'version_count': _count(item['version_count'])}
            row.update(_catalogue_search_meta(item))
            rows.append(row)
        else:
            if pid != params['plugin_id'] or (params['version'] and item['version'] != params['version']):
                raise ValueError('candidate_mismatch')
            row = {'plugin_id': pid, 'version': _version(item['version']),
                   'prerelease': item['prerelease'] is not False, 'compatible': item['compatible'] is True,
                   'has_digest': item['has_digest'] is True,
                   'digest_resolvable': item.get('digest_resolvable') is True,
                   'size': _count(item['size']) if item['size'] is not None else None}
            tag = item.get('tag_name')
            row['tag_name'] = tag if isinstance(tag, str) and 1 <= len(tag) <= 128 and tag.isprintable() else row['version']
            released = item.get('released_at')
            row['released_at'] = released if type(released) is int and released >= 0 else None
            row['download_url'] = _catalogue_text(item.get('download_url'), 2048)
            count = item.get('download_count')
            row['download_count'] = count if type(count) is int and count >= 0 else 0
            row['description'] = _catalogue_text(item.get('description'), 4000)
            rows.append(row)
    return {'items': rows, 'total': total, 'offset': params['offset'], 'limit': params['limit'],
            'repo_id': params['repo_id'], 'stale': raw['stale'], 'fetched_at': _count(raw['fetched_at'])}


def _safe_text(value, limit=128):
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.isprintable():
        raise ValueError('invalid_text')
    if '/' in value or '\\' in value or '://' in value:
        raise ValueError('invalid_text')
    return value


def _optional_text(value, limit=128):
    return None if value is None else _safe_text(value, limit)


def _safe_hash(value):
    if not isinstance(value, str) or not CONFIRMATION_PATTERN.fullmatch(value):
        raise ValueError('invalid_digest')
    return value


def _optional_hash(value):
    return None if value is None else _safe_hash(value)


def _safe_plugin_id(value):
    if not isinstance(value, str) or not PLUGIN_ID_PATTERN.fullmatch(value):
        raise ValueError('invalid_plugin_id')
    return value


def _optional_plugin_id(value):
    return None if value is None else _safe_plugin_id(value)


def _plugin_list(value, limit=128):
    if not isinstance(value, list) or len(value) > limit:
        raise ValueError('invalid_plugin_list')
    return [_safe_plugin_id(item) for item in value]


def _safe_subject(value, allow_none=False):
    if value is None and allow_none:
        return None
    if not isinstance(value, Mapping):
        raise ValueError('invalid_subject')
    kind = value.get('kind')
    if kind == 'web_admin':
        if set(value) != {'kind', 'username'}:
            raise ValueError('invalid_subject')
        username = value['username']
        if not isinstance(username, str) or not 1 <= len(username) <= 128 or not username.isprintable():
            raise ValueError('invalid_subject')
        return {'kind': 'web_admin', 'username': username}
    if kind == 'plugin':
        if set(value) != {'kind', 'plugin_id'}:
            raise ValueError('invalid_subject')
        return {'kind': 'plugin', 'plugin_id': _safe_plugin_id(value['plugin_id'])}
    raise ValueError('invalid_subject')


def _constraint(value):
    if not isinstance(value, str) or not CONSTRAINT_PATTERN.fullmatch(value):
        raise ValueError('invalid_constraint')
    return value


def _normalize_blocked(raw):
    if not isinstance(raw, list) or len(raw) > 64:
        raise ValueError('invalid_blocked')
    result = []
    for item in raw:
        if not isinstance(item, Mapping) or item.get('code') not in BLOCK_CODES:
            raise ValueError('invalid_blocked')
        entry = {'code': item['code']}
        if 'plugin_id' in item:
            entry['plugin_id'] = _optional_plugin_id(item['plugin_id'])
        if 'required_by' in item:
            required_by = item['required_by']
            entry['required_by'] = None if required_by is None else (
                'request' if required_by == 'request' else _safe_plugin_id(required_by))
        if 'dependency' in item:
            dependency = item['dependency']
            if dependency is not None and dependency not in ('python', 'mcdreforged'):
                dependency = _safe_plugin_id(dependency)
            entry['dependency'] = dependency
        if 'constraint' in item:
            entry['constraint'] = _constraint(item['constraint'])
        if 'actual' in item:
            entry['actual'] = None if item['actual'] is None else _version(item['actual'])
        if 'budget' in item:
            if item['budget'] not in ('candidates', 'nodes', 'depth', 'time'):
                raise ValueError('invalid_budget')
            entry['budget'] = item['budget']
        if 'chain' in item:
            entry['chain'] = _plugin_list(item['chain'], 64)
        if 'plugin_ids' in item:
            entry['plugin_ids'] = _plugin_list(item['plugin_ids'])
        if 'constraints' in item:
            rows = item['constraints']
            if not isinstance(rows, list) or len(rows) > 32:
                raise ValueError('invalid_constraints')
            projected = []
            for row in rows:
                if not isinstance(row, Mapping):
                    raise ValueError('invalid_constraints')
                required_by = row.get('required_by')
                if required_by != 'request':
                    required_by = _safe_plugin_id(required_by)
                projected.append({'required_by': required_by,
                                  'constraint': _constraint(row.get('constraint', '')),
                                  'installed': row.get('installed') is True})
            entry['constraints'] = projected
        result.append(entry)
    return result


def _normalize_warnings(raw):
    if not isinstance(raw, list) or len(raw) > 64:
        raise ValueError('invalid_warnings')
    result = []
    for item in raw:
        if not isinstance(item, Mapping) or item.get('code') not in WARNING_CODES:
            raise ValueError('invalid_warnings')
        entry = {'code': item['code']}
        if 'plugin_id' in item:
            entry['plugin_id'] = _optional_plugin_id(item['plugin_id'])
        if 'repo_id' in item:
            repo_id = item['repo_id']
            if repo_id is not None and (not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id)):
                raise ValueError('invalid_origin')
            entry['repo_id'] = repo_id
        if 'plugin_ids' in item:
            entry['plugin_ids'] = _plugin_list(item['plugin_ids'])
        result.append(entry)
    return result


def _diff_value(value):
    if value is None or type(value) in (bool, int):
        return value
    if isinstance(value, str):
        if len(value) > 256 or not value.isprintable() or '/' in value or '\\' in value:
            raise ValueError('invalid_diff')
        return value
    raise ValueError('invalid_diff')


def _normalize_diff(raw):
    if not isinstance(raw, list) or len(raw) > 64:
        raise ValueError('invalid_diff')
    result = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_diff')
        field = item.get('field')
        if field not in DIFF_FIELDS:
            raise ValueError('invalid_diff')
        entry = {'field': field}
        if 'plugin_id' in item:
            entry['plugin_id'] = _optional_plugin_id(item['plugin_id'])
        if 'before' in item:
            entry['before'] = _diff_value(item['before'])
        if 'after' in item:
            entry['after'] = _diff_value(item['after'])
        result.append(entry)
    return result


def _normalize_acceptance(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_acceptance')
    required = {'acceptance_id', 'plan_id', 'confirmation', 'idempotency_key', 'status',
                'execution', 'initiator', 'approver', 'accepted_at'}
    if not required <= set(raw):
        raise ValueError('invalid_acceptance')
    if (not isinstance(raw['acceptance_id'], str)
            or not ACCEPTANCE_ID_PATTERN.fullmatch(raw['acceptance_id'])
            or not isinstance(raw['plan_id'], str) or not PLAN_ID_PATTERN.fullmatch(raw['plan_id'])
            or not isinstance(raw['confirmation'], str) or not CONFIRMATION_PATTERN.fullmatch(raw['confirmation'])
            or not isinstance(raw['idempotency_key'], str)
            or not IDEMPOTENCY_PATTERN.fullmatch(raw['idempotency_key'])
            or raw['status'] != 'accepted'
            or type(raw['accepted_at']) is not int or raw['accepted_at'] < 0):
        raise ValueError('invalid_acceptance')
    execution = raw['execution']
    if not isinstance(execution, Mapping) or set(execution) != {'status', 'task_id'}:
        raise ValueError('invalid_acceptance')
    status, task_id = execution.get('status'), execution.get('task_id')
    if status == 'not_implemented':
        if task_id is not None:
            raise ValueError('invalid_acceptance')
        projected_execution = {'status': 'not_implemented', 'task_id': None}
    elif status in TASK_STATUSES:
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            raise ValueError('invalid_acceptance')
        projected_execution = {'status': status, 'task_id': task_id}
    else:
        raise ValueError('invalid_acceptance')
    approver = _safe_subject(raw['approver'])
    if approver['kind'] != 'web_admin':
        raise ValueError('invalid_acceptance')
    return {
        'acceptance_id': raw['acceptance_id'], 'plan_id': raw['plan_id'],
        'confirmation': raw['confirmation'], 'idempotency_key': raw['idempotency_key'],
        'status': 'accepted', 'execution': projected_execution,
        'initiator': _safe_subject(raw['initiator']), 'approver': approver,
        'accepted_at': raw['accepted_at'],
    }


def _normalize_plan_request(raw, action, plugin_id):
    if not isinstance(raw, Mapping) or set(raw) - {
        'action', 'plugin_id', 'repo_id', 'version', 'link_dependents', 'confirm_disabled'
    }:
        raise ValueError('invalid_request')
    if raw.get('action', 'install') != action or raw.get('plugin_id') != plugin_id:
        raise ValueError('invalid_request')
    result = {'action': action, 'plugin_id': plugin_id}
    if 'repo_id' in raw:
        repo_id = raw['repo_id']
        if repo_id is not None and (not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id)):
            raise ValueError('invalid_origin')
        result['repo_id'] = repo_id
    if 'version' in raw:
        version = raw['version']
        result['version'] = None if version is None else _version(version)
    if 'link_dependents' in raw:
        if raw['link_dependents'] not in ('none', 'disable'):
            raise ValueError('invalid_request')
        result['link_dependents'] = raw['link_dependents']
    if 'confirm_disabled' in raw:
        if type(raw['confirm_disabled']) is not bool:
            raise ValueError('invalid_request')
        result['confirm_disabled'] = raw['confirm_disabled']
    return result


def _normalize_pinned(raw):
    if not isinstance(raw, list) or len(raw) > 128:
        raise ValueError('invalid_pinned')
    result = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_pinned')
        action = item.get('action')
        if action not in ('keep', 'install', 'update', 'downgrade', 'uninstall', 'enable', 'disable', 'reload'):
            raise ValueError('invalid_pinned')
        entry = {
            'plugin_id': _safe_plugin_id(item.get('plugin_id')),
            'action': action,
            'installed_version': None if item.get('installed_version') is None else _version(item['installed_version']),
            'version': None if item.get('version') is None else _version(item['version']),
            'repo_id': item.get('repo_id'),
            'sha256': _optional_hash(item.get('sha256')),
            'size': None if item.get('size') is None else _count(item['size']),
            'fingerprint': _optional_hash(item.get('fingerprint')),
        }
        if entry['repo_id'] is not None and (not isinstance(entry['repo_id'], str)
                                             or not REPO_ID_PATTERN.fullmatch(entry['repo_id'])):
            raise ValueError('invalid_origin')
        result.append(entry)
    return result


def _normalize_file_actions(raw):
    if not isinstance(raw, list) or len(raw) > 128:
        raise ValueError('invalid_file_actions')
    result = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_file_actions')
        action = item.get('action')
        if action not in ('install', 'replace', 'downgrade', 'disable', 'enable', 'quarantine', 'reload'):
            raise ValueError('invalid_file_actions')
        repo_id = item.get('repo_id')
        if repo_id is not None and (not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id)):
            raise ValueError('invalid_origin')
        directory_index = item.get('directory_index')
        if directory_index is not None and (type(directory_index) is not int or directory_index < 0):
            raise ValueError('invalid_file_actions')
        fmt = item.get('format')
        if fmt is not None and fmt not in ('solo', 'archive', 'directory', 'unknown'):
            raise ValueError('invalid_file_actions')
        reason = item.get('reason')
        if reason not in ('target', 'dependency', 'dependent'):
            raise ValueError('invalid_file_actions')
        if type(item.get('loaded')) is not bool or type(item.get('enabled')) is not bool:
            raise ValueError('invalid_file_actions')
        result.append({
            'plugin_id': _safe_plugin_id(item.get('plugin_id')),
            'action': action,
            'from_version': None if item.get('from_version') is None else _version(item['from_version']),
            'to_version': None if item.get('to_version') is None else _version(item['to_version']),
            'repo_id': repo_id,
            'sha256': _optional_hash(item.get('sha256')),
            'size': None if item.get('size') is None else _count(item['size']),
            'directory_index': directory_index,
            'format': fmt,
            'fingerprint': _optional_hash(item.get('fingerprint')),
            'loaded': item['loaded'], 'enabled': item['enabled'], 'reason': reason,
        })
    return result


def _normalize_cleanup(raw):
    if not isinstance(raw, list) or len(raw) > 128:
        raise ValueError('invalid_cleanup')
    result = []
    for item in raw:
        if not isinstance(item, Mapping) or item.get('action') not in ('quarantine', 'quarantine_old'):
            raise ValueError('invalid_cleanup')
        directory_index = item.get('directory_index')
        if directory_index is not None and (type(directory_index) is not int or directory_index < 0):
            raise ValueError('invalid_cleanup')
        result.append({
            'action': item['action'],
            'plugin_id': _safe_plugin_id(item.get('plugin_id')),
            'version': None if item.get('version') is None else _version(item['version']),
            'fingerprint': _optional_hash(item.get('fingerprint')),
            'directory_index': directory_index,
        })
    return result


def _normalize_downtime(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_downtime')
    affected = _count(raw.get('affected_count'))
    stop_raw = raw.get('stop')
    start_raw = raw.get('start')
    if not isinstance(stop_raw, list) or not isinstance(start_raw, list) \
            or len(stop_raw) > 128 or len(start_raw) > 128:
        raise ValueError('invalid_downtime')
    stop = []
    for item in stop_raw:
        if (not isinstance(item, Mapping) or type(item.get('loaded')) is not bool
                or type(item.get('enabled')) is not bool or type(item.get('restart')) is not bool
                or item.get('reason') not in ('target', 'dependency', 'dependent')):
            raise ValueError('invalid_downtime')
        stop.append({
            'plugin_id': _safe_plugin_id(item.get('plugin_id')),
            'version': None if item.get('version') is None else _version(item['version']),
            'loaded': item['loaded'], 'enabled': item['enabled'],
            'reason': item['reason'], 'restart': item['restart'],
        })
    start = []
    for item in start_raw:
        if (not isinstance(item, Mapping) or type(item.get('loaded')) is not bool
                or type(item.get('enabled')) is not bool
                or item.get('reason') not in ('target', 'dependency', 'dependent')):
            raise ValueError('invalid_downtime')
        start.append({
            'plugin_id': _safe_plugin_id(item.get('plugin_id')),
            'version': None if item.get('version') is None else _version(item['version']),
            'loaded': item['loaded'], 'enabled': item['enabled'], 'reason': item['reason'],
        })
    return {'affected_count': affected, 'stop': stop, 'start': start}


def _normalize_reverse_impact(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_reverse_impact')
    unknown = _count(raw.get('unknown_copies'))
    rows = raw.get('dependents')
    if not isinstance(rows, list) or len(rows) > 512:
        raise ValueError('invalid_reverse_impact')
    dependents = []
    for item in rows:
        if (not isinstance(item, Mapping) or type(item.get('loaded')) is not bool
                or type(item.get('enabled')) is not bool
                or type(item.get('distance')) is not int or item['distance'] < 0):
            raise ValueError('invalid_reverse_impact')
        directory_index = item.get('directory_index')
        if directory_index is not None and (type(directory_index) is not int or directory_index < 0):
            raise ValueError('invalid_reverse_impact')
        dependents.append({
            'plugin_id': _safe_plugin_id(item.get('plugin_id')),
            'version': None if item.get('version') is None else _version(item['version']),
            'loaded': item['loaded'], 'enabled': item['enabled'],
            'directory_index': directory_index, 'distance': item['distance'],
            'chain': _plugin_list(item.get('chain', []), 64),
        })
    return {'dependents': dependents, 'unknown_copies': unknown}


def _normalize_environment(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_environment')
    actual_raw = raw.get('actual')
    if not isinstance(actual_raw, Mapping) or len(actual_raw) > 2:
        raise ValueError('invalid_environment')
    actual = {}
    for key, value in actual_raw.items():
        if key not in ('python', 'mcdreforged'):
            raise ValueError('invalid_environment')
        actual[key] = _version(value)
    requirements_raw = raw.get('requirements')
    if not isinstance(requirements_raw, list) or len(requirements_raw) > 128:
        raise ValueError('invalid_environment')
    requirements = []
    for item in requirements_raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_environment')
        dependency = item.get('dependency')
        if dependency not in ('python', 'mcdreforged'):
            raise ValueError('invalid_environment')
        requirements.append({
            'dependency': dependency,
            'constraint': _constraint(item.get('constraint', '')),
            'required_by': _safe_plugin_id(item.get('required_by')),
            'actual': None if item.get('actual') is None else _version(item['actual']),
        })
    if type(raw.get('satisfied')) is not bool:
        raise ValueError('invalid_environment')
    return {'actual': actual, 'requirements': requirements, 'satisfied': raw['satisfied']}


def _normalize_inventory(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_inventory')
    digest = _safe_hash(raw.get('digest'))
    rows_raw = raw.get('watched')
    if not isinstance(rows_raw, list) or len(rows_raw) > 512:
        raise ValueError('invalid_inventory')
    watched = []
    for item in rows_raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_inventory')
        row = inventory_row(
            item.get('plugin_id'), item.get('version'),
            loaded=item.get('loaded') is True, enabled=item.get('enabled', True) is True,
            directory_index=item.get('directory_index'), plugin_format=item.get('format', 'unknown'),
            metadata_status=item.get('metadata_status', 'ok'), duplicate=item.get('duplicate', False),
            fingerprint=item.get('fingerprint'), dependencies=item.get('dependencies'),
            repo_id=item.get('repo_id'),
        )
        watched.append({field: row[field] for field in (
            'plugin_id', 'version', 'loaded', 'enabled', 'directory_index', 'format',
            'metadata_status', 'duplicate', 'fingerprint', 'repo_id', 'dependencies')})
    return {'digest': digest, 'watched': watched}


def _normalize_policy(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_policy')
    digest = _safe_hash(raw.get('digest'))
    protected = _plugin_list(raw.get('protected', []), 256)
    repos_raw = raw.get('repositories')
    if not isinstance(repos_raw, list) or len(repos_raw) > 32:
        raise ValueError('invalid_policy')
    repos = []
    for item in repos_raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_policy')
        repo_id = item.get('repo_id')
        if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id) \
                or type(item.get('allow_install')) is not bool:
            raise ValueError('invalid_policy')
        repos.append({'repo_id': repo_id, 'allow_install': item['allow_install']})
    return {'digest': digest, 'protected': protected, 'repositories': repos}


def _normalize_plan(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_plan')
    plan_id = raw.get('plan_id')
    if not isinstance(plan_id, str) or not PLAN_ID_PATTERN.fullmatch(plan_id):
        raise ValueError('invalid_plan')
    status = raw.get('status')
    if status not in ('blocked', 'no_changes', 'pending', 'approved'):
        raise ValueError('invalid_plan')
    action = raw.get('action')
    if action not in PLAN_ACTIONS:
        raise ValueError('invalid_plan')
    plugin_id = _safe_plugin_id(raw.get('plugin_id'))
    repo_id = raw.get('repo_id')
    if repo_id is not None and (not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id)):
        raise ValueError('invalid_origin')
    version = None if raw.get('version') is None else _version(raw['version'])
    request = _normalize_plan_request(raw.get('request'), action, plugin_id)
    created_at = _count(raw.get('created_at'))
    expires_at = _count(raw.get('expires_at'))
    if expires_at < created_at:
        raise ValueError('invalid_plan')
    confirmation = _safe_hash(raw.get('confirmation'))
    initiator = _safe_subject(raw.get('initiator'))
    approver = _safe_subject(raw.get('approver'), allow_none=True)
    if approver is not None and approver['kind'] != 'web_admin':
        raise ValueError('invalid_subject')
    approval_raw = raw.get('approval')
    if not isinstance(approval_raw, Mapping):
        raise ValueError('invalid_plan')
    if (approval_raw.get('required') is not True
            or approval_raw.get('status') not in ('pending', 'approved')):
        raise ValueError('invalid_plan')
    approval_approver = _safe_subject(approval_raw.get('approver'), allow_none=True)
    if approval_approver is not None and approval_approver['kind'] != 'web_admin':
        raise ValueError('invalid_subject')
    approved_at = approval_raw.get('approved_at')
    if approved_at is not None and (type(approved_at) is not int or approved_at < 0):
        raise ValueError('invalid_plan')
    approval = {'required': True, 'status': approval_raw['status'],
                'approver': approval_approver, 'approved_at': approved_at}
    instance_raw = raw.get('instance')
    if not isinstance(instance_raw, Mapping):
        raise ValueError('invalid_plan')
    instance_id = instance_raw.get('instance_id')
    server_id = instance_raw.get('server_id')
    if (not isinstance(instance_id, str) or not SAFE_NAME_PATTERN.fullmatch(instance_id)
            or not isinstance(server_id, str) or not SAFE_NAME_PATTERN.fullmatch(server_id)
            or type(instance_raw.get('generation')) is not int or instance_raw['generation'] < 0
            or instance_raw.get('provider') not in (None, 'embedded', 'external')):
        raise ValueError('invalid_plan')
    instance = {'instance_id': instance_id, 'generation': instance_raw['generation'],
                'provider': instance_raw.get('provider'), 'server_id': server_id}
    inventory = _normalize_inventory(raw.get('inventory'))
    policy = _normalize_policy(raw.get('policy'))
    pinned = _normalize_pinned(raw.get('pinned'))
    dependency_order = _plugin_list(raw.get('dependency_order'))
    file_actions = _normalize_file_actions(raw.get('file_actions'))
    cleanup_actions = _normalize_cleanup(raw.get('cleanup_actions'))
    downtime = _normalize_downtime(raw.get('downtime_scope'))
    reverse_impact = _normalize_reverse_impact(raw.get('reverse_impact'))
    environment = _normalize_environment(raw.get('environment'))
    blocked = _normalize_blocked(raw.get('blocked'))
    warnings = _normalize_warnings(raw.get('warnings'))
    if type(raw.get('changed')) is not bool:
        raise ValueError('invalid_plan')
    acceptance_id = raw.get('acceptance_id')
    if acceptance_id is not None and (not isinstance(acceptance_id, str)
                                      or not ACCEPTANCE_ID_PATTERN.fullmatch(acceptance_id)):
        raise ValueError('invalid_plan')
    return {
        'plan_id': plan_id, 'status': status, 'action': action, 'plugin_id': plugin_id,
        'repo_id': repo_id, 'version': version, 'request': request,
        'created_at': created_at, 'expires_at': expires_at, 'confirmation': confirmation,
        'initiator': initiator, 'approver': approver, 'approval': approval,
        'instance': instance, 'inventory': inventory, 'policy': policy,
        'pinned': pinned, 'dependency_order': dependency_order,
        'file_actions': file_actions, 'cleanup_actions': cleanup_actions,
        'downtime_scope': downtime, 'reverse_impact': reverse_impact,
        'environment': environment, 'blocked': blocked, 'warnings': warnings,
        'changed': raw['changed'], 'acceptance_id': acceptance_id,
    }


def normalize_plan_result(raw, method, params):
    """对计划/审批结果做白名单投影；错误文本、地址与路径不透传浏览器。"""
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_plan_result')
    if 'error' in raw:
        code = raw['error']
        if not isinstance(code, str) or code not in PLAN_ERRORS:
            raise ValueError('unknown_error')
        result = {'error': code}
        if code == 'plan_stale':
            result['diff'] = _normalize_diff(raw.get('diff'))
        elif code == 'execution_not_implemented':
            result['acceptance'] = _normalize_acceptance(raw.get('acceptance'))
        elif code == 'plan_blocked':
            result['blocked'] = _normalize_blocked(raw.get('blocked', []))
        return result
    if method == 'apply_plan' and 'acceptance' in raw:
        acceptance = _normalize_acceptance(raw['acceptance'])
        if params.get('plan_id') != acceptance['plan_id']:
            raise ValueError('plan_mismatch')
        task = normalize_task_snapshot(raw.get('task'))
        if task['plan_id'] != acceptance['plan_id']:
            raise ValueError('task_mismatch')
        return {'acceptance': acceptance, 'task': task}
    plan = _normalize_plan(raw)
    if method in ('get_plan', 'apply_plan') and params.get('plan_id') != plan['plan_id']:
        raise ValueError('plan_mismatch')
    return plan


def _normalize_task_error(raw):
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or raw.get('code') not in TASK_ERROR_CODES:
        raise ValueError('invalid_task_error')
    result = {'code': raw['code']}
    if 'stage' in raw:
        if raw['stage'] not in TASK_STATUSES:
            raise ValueError('invalid_task_error')
        result['stage'] = raw['stage']
    if 'plugin_id' in raw:
        result['plugin_id'] = _optional_plugin_id(raw['plugin_id'])
    if 'item_index' in raw:
        index = raw['item_index']
        if index is not None and (type(index) is not int or index < 0):
            raise ValueError('invalid_task_error')
        result['item_index'] = index
    return result


def _normalize_task_item(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_task_item')
    action = raw.get('action')
    status = raw.get('status')
    if action not in TASK_ITEM_ACTIONS or status not in TASK_ITEM_STATUSES:
        raise ValueError('invalid_task_item')
    repo_id = raw.get('repo_id')
    if repo_id is not None and (not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id)):
        raise ValueError('invalid_origin')
    return {
        'plugin_id': _safe_plugin_id(raw.get('plugin_id')),
        'action': action,
        'status': status,
        'from_version': None if raw.get('from_version') is None else _version(raw['from_version']),
        'to_version': None if raw.get('to_version') is None else _version(raw['to_version']),
        'repo_id': repo_id,
        'sha256': _optional_hash(raw.get('sha256')),
        'error': _normalize_task_error(raw.get('error')),
    }


def _normalize_task_warnings(raw):
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 64:
        raise ValueError('invalid_task_warnings')
    result = []
    for item in raw:
        if not isinstance(item, Mapping) or item.get('code') not in TASK_WARNING_CODES:
            raise ValueError('invalid_task_warnings')
        entry = {'code': item['code']}
        if 'plugin_id' in item:
            entry['plugin_id'] = _optional_plugin_id(item['plugin_id'])
        if 'plugin_ids' in item:
            entry['plugin_ids'] = _plugin_list(item['plugin_ids'])
        if 'repo_id' in item:
            repo_id = item['repo_id']
            if repo_id is not None and (not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id)):
                raise ValueError('invalid_origin')
            entry['repo_id'] = repo_id
        result.append(entry)
    return result


def normalize_task_snapshot(raw):
    """任务快照白名单投影；只包含结构化的阶段、逐项结果、警告与错误码。"""
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_task')
    missing = set(TASK_SNAPSHOT_FIELDS) - set(raw)
    if missing:
        raise ValueError('invalid_task')
    task_id = raw.get('task_id')
    plan_id = raw.get('plan_id')
    if (not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id)
            or not isinstance(plan_id, str) or not PLAN_ID_PATTERN.fullmatch(plan_id)):
        raise ValueError('invalid_task')
    action = raw.get('action')
    if action not in PLAN_ACTIONS:
        raise ValueError('invalid_task')
    plugin_id = _safe_plugin_id(raw.get('plugin_id'))
    version = raw.get('version')
    if version is not None and (not isinstance(version, str)
                                or not VERSION_PATTERN.fullmatch(version)):
        raise ValueError('invalid_task')
    initiator = _safe_subject(raw.get('initiator'))
    approver = _safe_subject(raw.get('approver'))
    if approver['kind'] != 'web_admin':
        raise ValueError('invalid_task')
    executor = raw.get('executor')
    if not isinstance(executor, Mapping) or set(executor) != {'provider', 'instance_id', 'generation', 'server_id'}:
        raise ValueError('invalid_task')
    if (executor.get('provider') not in (None, 'embedded', 'external')
            or not isinstance(executor.get('instance_id'), str)
            or not SAFE_NAME_PATTERN.fullmatch(executor['instance_id'])
            or type(executor.get('generation')) is not int or executor['generation'] < 0
            or not isinstance(executor.get('server_id'), str)
            or not SAFE_NAME_PATTERN.fullmatch(executor['server_id'])):
        raise ValueError('invalid_task')
    stage = raw.get('stage')
    if stage not in TASK_STATUSES:
        raise ValueError('invalid_task')
    progress = raw.get('progress')
    if progress is not None and (type(progress) is not int or not 0 <= progress <= 100):
        raise ValueError('invalid_task')
    event_seq = raw.get('event_seq')
    started_at = raw.get('started_at')
    finished_at = raw.get('finished_at')
    updated_at = raw.get('updated_at')
    if (type(event_seq) is not int or event_seq < 0
            or type(started_at) is not int or started_at < 0
            or type(updated_at) is not int or updated_at < started_at
            or (finished_at is not None and (type(finished_at) is not int or finished_at < started_at))):
        raise ValueError('invalid_task')
    items_raw = raw.get('items')
    if not isinstance(items_raw, list) or len(items_raw) > 256:
        raise ValueError('invalid_task')
    items = [_normalize_task_item(item) for item in items_raw]
    warnings = _normalize_task_warnings(raw.get('warnings'))
    error = _normalize_task_error(raw.get('error'))
    recovery = raw.get('recovery')
    if not isinstance(recovery, Mapping) or set(recovery) - {'state', 'transaction_id', 'code'}:
        raise ValueError('invalid_task')
    if (recovery.get('state') not in ('none', 'pending', 'completed', 'failed', 'resolved')):
        raise ValueError('invalid_task')
    transaction_id = recovery.get('transaction_id')
    if transaction_id is not None and (not isinstance(transaction_id, str)
                                       or not TASK_TX_PATTERN.fullmatch(transaction_id)):
        raise ValueError('invalid_task')
    recovery_code = recovery.get('code')
    if recovery_code is not None and recovery_code not in TASK_ERROR_CODES:
        raise ValueError('invalid_task')
    return {
        'task_id': task_id, 'plan_id': plan_id, 'action': action, 'plugin_id': plugin_id,
        'version': version,
        'initiator': initiator, 'approver': approver,
        'executor': {'provider': executor.get('provider'),
                     'instance_id': executor['instance_id'],
                     'generation': executor['generation'],
                     'server_id': executor['server_id']},
        'stage': stage, 'progress': progress, 'event_seq': event_seq,
        'started_at': started_at, 'finished_at': finished_at, 'updated_at': updated_at,
        'items': items, 'warnings': warnings, 'error': error,
        'recovery': {'state': recovery['state'], 'transaction_id': transaction_id,
                     'code': recovery_code},
    }


def normalize_task_events(raw):
    if not isinstance(raw, list) or len(raw) > 512:
        raise ValueError('invalid_task_events')
    result = []
    last = 0
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_task_events')
        seq = item.get('seq')
        at = item.get('at')
        stage = item.get('stage')
        code = item.get('code')
        if (type(seq) is not int or seq <= last or type(at) is not int or at < 0
                or stage not in TASK_STATUSES or code not in TASK_EVENT_CODES):
            raise ValueError('invalid_task_events')
        entry = {'seq': seq, 'at': at, 'stage': stage, 'code': code}
        if 'plugin_id' in item:
            entry['plugin_id'] = _optional_plugin_id(item['plugin_id'])
        if 'item_index' in item:
            index = item['item_index']
            if index is not None and (type(index) is not int or index < 0):
                raise ValueError('invalid_task_events')
            entry['item_index'] = index
        if 'progress' in item:
            progress = item['progress']
            if progress is not None and (type(progress) is not int or not 0 <= progress <= 100):
                raise ValueError('invalid_task_events')
            entry['progress'] = progress
        result.append(entry)
        last = seq
    return result


def normalize_task_result(raw, method, params):
    """任务查询/取消/历史结果的白名单投影。"""
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_task_result')
    if 'error' in raw:
        code = raw['error']
        if not isinstance(code, str) or code not in TASK_ERRORS:
            raise ValueError('unknown_error')
        return {'error': code}
    if method in ('get_task', 'wait_task_events'):
        task = normalize_task_snapshot(raw.get('task'))
        if params.get('task_id') != task['task_id']:
            raise ValueError('task_mismatch')
        events = normalize_task_events(raw.get('events', []))
        after_seq = raw.get('after_seq', 0)
        if type(after_seq) is not int or after_seq < 0:
            raise ValueError('invalid_task_result')
        result = {'task': task, 'events': events, 'after_seq': after_seq}
        if method == 'wait_task_events':
            state = raw.get('state')
            if state not in ('events', 'terminal', 'timeout'):
                raise ValueError('invalid_task_result')
            result['state'] = state
        return result
    if method == 'cancel_task':
        task = normalize_task_snapshot(raw.get('task'))
        if params.get('task_id') != task['task_id']:
            raise ValueError('task_mismatch')
        return {'task': task}
    if method == 'noop_task':
        return {'task': normalize_task_snapshot(raw.get('task'))}
    if method == 'list_history':
        items = raw.get('items')
        total = raw.get('total')
        offset = raw.get('offset')
        limit = raw.get('limit')
        if (not isinstance(items, list) or len(items) > 200
                or type(total) is not int or total < 0
                or type(offset) is not int or offset < 0
                or type(limit) is not int or not 1 <= limit <= 200
                or len(items) > limit or (items and total < offset + len(items))):
            raise ValueError('invalid_task_result')
        return {'items': [normalize_task_snapshot(item) for item in items],
                'total': total, 'offset': offset, 'limit': limit}
    if method == 'clear_history':
        cleared = raw.get('cleared')
        remaining = raw.get('remaining')
        if (type(cleared) is not int or cleared < 0
                or type(remaining) is not int or remaining < 0):
            raise ValueError('invalid_task_result')
        return {'cleared': cleared, 'remaining': remaining}
    raise ValueError('invalid_task_result')


RECOVERY_ACTIONS = ('mark_resolved', 'cleanup_only', 'cancel_unchanged')
RECOVERY_CLASSIFICATIONS = ('uncertain', 'partial_change', 'unchanged_cancellable',
                            'committed_cleanup', 'no_transaction')
RECOVERY_ENTRY_STATUSES = ('pending', 'applying', 'done', 'failed', 'rolled_back',
                           'compensated', 'uncertain')
RECOVERY_FILE_STATES = ('before', 'after', 'uncertain')
RECOVERY_RUNTIME_STATUSES = ('pending', 'stopping', 'stopped', 'starting', 'started', 'failed',
                             'compensated')
RECOVERY_INSTRUCTION_CODES = ('stop_server_check_files', 'verify_plugin_files',
                              'compare_fingerprints', 'backup_available_for_restore',
                              'do_not_assume_success', 'safe_to_cancel_unchanged',
                              'cleanup_only_after_verify', 'mark_resolved_after_check')
POLICY_PERMISSIONS = ('propose',)
RELATIVE_LOCATION_PATTERN = re.compile(r'[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){1,8}')


def _safe_relative_location(value):
    if value is None:
        return None
    if (not isinstance(value, str) or not RELATIVE_LOCATION_PATTERN.fullmatch(value)
            or '..' in value.split('/')):
        raise ValueError('invalid_recovery')
    return value


def _normalize_recovery_evidence(raw):
    if raw is None:
        return None
    if not isinstance(raw, Mapping) or set(raw) != {'present', 'matches', 'location'}:
        raise ValueError('invalid_recovery')
    if type(raw.get('present')) is not bool or type(raw.get('matches')) is not bool:
        raise ValueError('invalid_recovery')
    return {'present': raw['present'], 'matches': raw['matches'],
            'location': _safe_relative_location(raw.get('location'))}


def _normalize_recovery_entry(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_recovery')
    index = raw.get('index')
    if type(index) is not int or not 0 <= index <= 100000:
        raise ValueError('invalid_recovery')
    action = raw.get('action')
    if action not in ('install', 'replace', 'downgrade', 'disable', 'enable', 'quarantine', 'reload'):
        raise ValueError('invalid_recovery')
    status = raw.get('status')
    if status not in RECOVERY_ENTRY_STATUSES:
        raise ValueError('invalid_recovery')
    file_state = raw.get('file_state')
    if file_state not in RECOVERY_FILE_STATES:
        raise ValueError('invalid_recovery')
    directory_index = raw.get('directory_index')
    if directory_index is not None and (type(directory_index) is not int or directory_index < 0):
        raise ValueError('invalid_recovery')
    filename = raw.get('filename')
    if filename is not None and (not isinstance(filename, str) or not 1 <= len(filename) <= 128
                                 or not filename.isprintable() or '/' in filename or '\\' in filename):
        raise ValueError('invalid_recovery')
    return {
        'index': index, 'plugin_id': _safe_plugin_id(raw.get('plugin_id')),
        'action': action, 'status': status, 'filename': filename,
        'directory_index': directory_index,
        'from_version': None if raw.get('from_version') is None else _version(raw['from_version']),
        'to_version': None if raw.get('to_version') is None else _version(raw['to_version']),
        'file_state': file_state,
        'before_fingerprint': _optional_hash(raw.get('before_fingerprint')),
        'after_fingerprint': _optional_hash(raw.get('after_fingerprint')),
        'current_fingerprint': _optional_hash(raw.get('current_fingerprint')),
        'backup': _normalize_recovery_evidence(raw.get('backup')),
        'quarantine': _normalize_recovery_evidence(raw.get('quarantine')),
    }


def _normalize_recovery_runtime(raw):
    if not isinstance(raw, list) or len(raw) > 256:
        raise ValueError('invalid_recovery')
    result = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_recovery')
        phase = item.get('phase')
        status = item.get('status')
        error = item.get('error')
        if phase not in ('stop', 'start') or status not in RECOVERY_RUNTIME_STATUSES:
            raise ValueError('invalid_recovery')
        if error is not None and (not isinstance(error, str) or error not in TASK_ERROR_CODES):
            raise ValueError('invalid_recovery')
        result.append({
            'plugin_id': _safe_plugin_id(item.get('plugin_id')), 'phase': phase, 'status': status,
            'version': None if item.get('version') is None else _version(item['version']),
            'error': error,
        })
    return result


def _normalize_recovery_uncertain(raw):
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > 256:
        raise ValueError('invalid_recovery')
    result = []
    for item in raw:
        if not isinstance(item, Mapping):
            raise ValueError('invalid_recovery')
        reason = item.get('reason')
        if reason not in ('file_state', 'backup_mismatch', 'quarantine_mismatch', 'runtime'):
            raise ValueError('invalid_recovery')
        index = item.get('index')
        if index is not None and (type(index) is not int or not 0 <= index <= 100000):
            raise ValueError('invalid_recovery')
        entry = {'plugin_id': _safe_plugin_id(item.get('plugin_id')), 'reason': reason}
        if index is not None:
            entry['index'] = index
        result.append(entry)
    return result


def _normalize_recovery_summary(raw):
    if not isinstance(raw, Mapping) or set(raw) != {'count', 'matched', 'missing', 'locations'}:
        raise ValueError('invalid_recovery')
    locations = raw.get('locations')
    if not isinstance(locations, list) or len(locations) > 128:
        raise ValueError('invalid_recovery')
    return {
        'count': _count(raw.get('count')), 'matched': _count(raw.get('matched')),
        'missing': _count(raw.get('missing')),
        'locations': [_safe_relative_location(item) for item in locations],
    }


def _normalize_recovery_item(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_recovery')
    required = {'recovery_id', 'kind', 'task_id', 'transaction_id', 'classification', 'action',
                'plugin_id', 'stage', 'error', 'recovery', 'created_at', 'updated_at', 'entries',
                'runtime', 'uncertain_items', 'backup_summary', 'quarantine_summary',
                'staging_present', 'actions', 'instructions', 'confirmation'}
    if not required <= set(raw):
        raise ValueError('invalid_recovery')
    recovery_id = raw.get('recovery_id')
    if (not isinstance(recovery_id, str)
            or not re.fullmatch(r'(?:task|tx)-[a-f0-9]{32}', recovery_id)):
        raise ValueError('invalid_recovery')
    kind = raw.get('kind')
    if kind not in ('task', 'transaction'):
        raise ValueError('invalid_recovery')
    task_id = raw.get('task_id')
    if task_id is not None and (not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id)):
        raise ValueError('invalid_recovery')
    transaction_id = raw.get('transaction_id')
    if transaction_id is not None and (not isinstance(transaction_id, str)
                                       or not TASK_TX_PATTERN.fullmatch(transaction_id)):
        raise ValueError('invalid_recovery')
    if kind == 'task' and task_id is None:
        raise ValueError('invalid_recovery')
    classification = raw.get('classification')
    if classification not in RECOVERY_CLASSIFICATIONS:
        raise ValueError('invalid_recovery')
    action = raw.get('action')
    if action is not None and action not in PLAN_ACTIONS:
        raise ValueError('invalid_recovery')
    plugin_id = raw.get('plugin_id')
    if plugin_id is not None:
        plugin_id = _safe_plugin_id(plugin_id)
    stage = raw.get('stage')
    if stage is not None and stage not in TASK_STATUSES:
        raise ValueError('invalid_recovery')
    error = _normalize_task_error(raw.get('error'))
    recovery_raw = raw.get('recovery')
    if recovery_raw is None:
        recovery = None
    else:
        if not isinstance(recovery_raw, Mapping) or set(recovery_raw) != {'state', 'transaction_id', 'code'}:
            raise ValueError('invalid_recovery')
        if recovery_raw.get('state') not in ('none', 'pending', 'completed', 'failed', 'resolved'):
            raise ValueError('invalid_recovery')
        rtx = recovery_raw.get('transaction_id')
        if rtx is not None and (not isinstance(rtx, str) or not TASK_TX_PATTERN.fullmatch(rtx)):
            raise ValueError('invalid_recovery')
        rcode = recovery_raw.get('code')
        if rcode is not None and rcode not in TASK_ERROR_CODES:
            raise ValueError('invalid_recovery')
        recovery = {'state': recovery_raw['state'], 'transaction_id': rtx, 'code': rcode}
    created_at = _count(raw.get('created_at'))
    updated_at = _count(raw.get('updated_at'))
    entries_raw = raw.get('entries')
    if not isinstance(entries_raw, list) or len(entries_raw) > 128:
        raise ValueError('invalid_recovery')
    runtime = _normalize_recovery_runtime(raw.get('runtime'))
    uncertain = _normalize_recovery_uncertain(raw.get('uncertain_items'))
    backup_summary = _normalize_recovery_summary(raw.get('backup_summary'))
    quarantine_summary = _normalize_recovery_summary(raw.get('quarantine_summary'))
    if type(raw.get('staging_present')) is not bool:
        raise ValueError('invalid_recovery')
    actions_raw = raw.get('actions')
    if not isinstance(actions_raw, list) or len(actions_raw) > 4:
        raise ValueError('invalid_recovery')
    actions = []
    for name in actions_raw:
        if name not in RECOVERY_ACTIONS or name in actions:
            raise ValueError('invalid_recovery')
        actions.append(name)
    instructions_raw = raw.get('instructions')
    if not isinstance(instructions_raw, list) or len(instructions_raw) > 16:
        raise ValueError('invalid_recovery')
    instructions = []
    for code in instructions_raw:
        if code not in RECOVERY_INSTRUCTION_CODES or code in instructions:
            raise ValueError('invalid_recovery')
        instructions.append(code)
    confirmation = _safe_hash(raw.get('confirmation'))
    return {
        'recovery_id': recovery_id, 'kind': kind, 'task_id': task_id,
        'transaction_id': transaction_id, 'classification': classification, 'action': action,
        'plugin_id': plugin_id, 'stage': stage, 'error': error, 'recovery': recovery,
        'created_at': created_at, 'updated_at': updated_at,
        'entries': [_normalize_recovery_entry(item) for item in entries_raw],
        'runtime': runtime, 'uncertain_items': uncertain,
        'backup_summary': backup_summary, 'quarantine_summary': quarantine_summary,
        'staging_present': raw['staging_present'], 'actions': actions,
        'instructions': instructions, 'confirmation': confirmation,
    }


def normalize_recovery_result(raw, method, params):
    """恢复诊断与处理结果的白名单投影；不返回绝对路径或任意文本。"""
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_recovery_result')
    if 'error' in raw:
        code = raw['error']
        if not isinstance(code, str) or code not in TASK_ERRORS:
            raise ValueError('unknown_error')
        return {'error': code}
    if method == 'get_recovery':
        required = raw.get('required')
        hidden = raw.get('hidden', 0)
        items = raw.get('items')
        instructions = raw.get('instructions')
        if type(required) is not bool or type(hidden) is not int or hidden < 0:
            raise ValueError('invalid_recovery_result')
        if not isinstance(items, list) or len(items) > 256:
            raise ValueError('invalid_recovery_result')
        if not isinstance(instructions, list) or len(instructions) > 16:
            raise ValueError('invalid_recovery_result')
        projected = [_normalize_recovery_item(item) for item in items]
        if len({item['recovery_id'] for item in projected}) != len(projected):
            raise ValueError('invalid_recovery_result')
        codes = []
        for code in instructions:
            if code not in RECOVERY_INSTRUCTION_CODES:
                raise ValueError('invalid_recovery_result')
            if code not in codes:
                codes.append(code)
        return {'required': required, 'items': projected, 'hidden': hidden,
                'instructions': codes}
    if method == 'resolve_recovery':
        recovery_id = raw.get('recovery_id')
        if (not isinstance(recovery_id, str)
                or not re.fullmatch(r'(?:task|tx)-[a-f0-9]{32}', recovery_id)):
            raise ValueError('invalid_recovery_result')
        action = raw.get('action')
        if action not in RECOVERY_ACTIONS or raw.get('resolved') is not True:
            raise ValueError('invalid_recovery_result')
        task = raw.get('task')
        if task is not None:
            task = normalize_task_snapshot(task)
        transaction_id = raw.get('transaction_id')
        if transaction_id is not None and (not isinstance(transaction_id, str)
                                           or not TASK_TX_PATTERN.fullmatch(transaction_id)):
            raise ValueError('invalid_recovery_result')
        if type(raw.get('required')) is not bool:
            raise ValueError('invalid_recovery_result')
        return {'recovery_id': recovery_id, 'action': action, 'resolved': True, 'task': task,
                'transaction_id': transaction_id, 'required': raw['required']}
    raise ValueError('invalid_recovery_result')


def _normalize_authorization(raw):
    if not isinstance(raw, Mapping) or set(raw) != {'plugin_id', 'permissions'}:
        raise ValueError('invalid_authorization')
    permissions = raw.get('permissions')
    if not isinstance(permissions, list) or len(permissions) > 8:
        raise ValueError('invalid_authorization')
    projected = []
    for permission in permissions:
        if permission not in POLICY_PERMISSIONS:
            raise ValueError('invalid_authorization')
        if permission not in projected:
            projected.append(permission)
    return {'plugin_id': _safe_plugin_id(raw.get('plugin_id')), 'permissions': projected}


def _normalize_authorization_list(raw):
    items = raw.get('items')
    if not isinstance(items, list) or len(items) > 64:
        raise ValueError('invalid_authorization')
    rows = [_normalize_authorization(item) for item in items]
    if len({row['plugin_id'] for row in rows}) != len(rows):
        raise ValueError('invalid_authorization')
    return rows


def normalize_policy_result(raw, method, params):
    """第三方授权与保护项管理结果的白名单投影；不回传令牌摘要。"""
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_policy_result')
    if 'error' in raw:
        code = raw['error']
        if not isinstance(code, str) or code not in TASK_ERRORS:
            raise ValueError('unknown_error')
        return {'error': code}
    if method == 'list_authorizations':
        return {'items': _normalize_authorization_list(raw)}
    if method == 'issue_authorization':
        authorization = _normalize_authorization(raw.get('authorization'))
        if params.get('plugin_id') != authorization['plugin_id']:
            raise ValueError('authorization_mismatch')
        token = raw.get('token')
        if (not isinstance(token, str) or not 16 <= len(token) <= 256
                or not re.fullmatch(r'[A-Za-z0-9_-]+', token)):
            raise ValueError('invalid_authorization')
        return {'items': _normalize_authorization_list(raw), 'authorization': authorization,
                'token': token}
    if method == 'revoke_authorization':
        plugin_id = _safe_plugin_id(raw.get('plugin_id'))
        if params.get('plugin_id') != plugin_id or raw.get('revoked') is not True:
            raise ValueError('invalid_policy_result')
        return {'items': _normalize_authorization_list(raw), 'plugin_id': plugin_id,
                'revoked': True}
    if method in ('get_protection', 'add_protection', 'remove_protection'):
        items = raw.get('items')
        defaults = raw.get('defaults')
        environment = raw.get('environment')
        for rows in (items, defaults, environment):
            if not isinstance(rows, list) or len(rows) > 256:
                raise ValueError('invalid_protection')
        projected = {
            'items': [_safe_plugin_id(item) for item in items],
            'defaults': [_safe_plugin_id(item) for item in defaults],
            'environment': [_safe_plugin_id(item) for item in environment],
        }
        if method == 'add_protection':
            added = _safe_plugin_id(raw.get('added'))
            if params.get('plugin_id') != added or added not in projected['items']:
                raise ValueError('invalid_protection')
            projected['added'] = added
        if method == 'remove_protection':
            removed = _safe_plugin_id(raw.get('removed'))
            if params.get('plugin_id') != removed or removed in projected['items']:
                raise ValueError('invalid_protection')
            projected['removed'] = removed
        return projected
    raise ValueError('invalid_policy_result')


def _normalize_binding(raw):
    if (not isinstance(raw, Mapping)
            or set(raw) != {'plugin_id', 'version', 'sha256', 'repo_id', 'bound_at', 'bound_by'}):
        raise ValueError('invalid_binding')
    plugin_id = _safe_plugin_id(raw.get('plugin_id'))
    version = _version(raw.get('version'))
    sha256 = _safe_hash(raw.get('sha256'))
    repo_id = raw.get('repo_id')
    if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id):
        raise ValueError('invalid_origin')
    bound_at = raw.get('bound_at')
    if type(bound_at) is not int or bound_at < 0:
        raise ValueError('invalid_binding')
    bound_by = raw.get('bound_by')
    if (not isinstance(bound_by, str) or not 1 <= len(bound_by) <= 128
            or not bound_by.isprintable()):
        raise ValueError('invalid_binding')
    return {'plugin_id': plugin_id, 'version': version, 'sha256': sha256,
            'repo_id': repo_id, 'bound_at': bound_at, 'bound_by': bound_by}


def _normalize_binding_list(raw):
    items = raw.get('items')
    if not isinstance(items, list) or len(items) > 4096:
        raise ValueError('invalid_binding')
    rows = [_normalize_binding(item) for item in items]
    keys = {(row['plugin_id'], row['version'], row['sha256']) for row in rows}
    if len(keys) != len(rows):
        raise ValueError('invalid_binding')
    return rows


def normalize_binding_result(raw, method, params):
    """管理员来源绑定结果的白名单投影。"""
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_binding_result')
    if 'error' in raw:
        code = raw['error']
        if not isinstance(code, str) or code not in (TASK_ERRORS | BLOCK_CODES):
            raise ValueError('unknown_error')
        return {'error': code}
    if method == 'list_bindings':
        return {'items': _normalize_binding_list(raw)}
    if method == 'bind_origin':
        binding = _normalize_binding(raw.get('binding'))
        for field in ('plugin_id', 'version', 'sha256', 'repo_id'):
            if params.get(field) != binding[field]:
                raise ValueError('binding_mismatch')
        return {'binding': binding}
    if method == 'unbind_origin':
        plugin_id = _safe_plugin_id(raw.get('plugin_id'))
        removed = raw.get('removed')
        if params.get('plugin_id') != plugin_id or type(removed) is not int or removed < 0:
            raise ValueError('invalid_binding_result')
        return {'plugin_id': plugin_id, 'removed': removed}
    raise ValueError('invalid_binding_result')


def normalize_status_result(raw):
    if not isinstance(raw, Mapping):
        raise ValueError('invalid_status_result')
    if 'error' in raw:
        code = raw['error']
        if not isinstance(code, str) or code not in TASK_ERRORS:
            raise ValueError('unknown_error')
        return {'error': code}
    if set(raw) != {'recovery_required'} or type(raw.get('recovery_required')) is not bool:
        raise ValueError('invalid_status_result')
    return {'recovery_required': raw['recovery_required']}
