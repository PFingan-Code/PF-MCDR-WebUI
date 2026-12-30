"""计划与审批的纯领域实现：预览构建、复核差异、保护策略与状态持久化。"""

import copy
import hashlib
import json
import re
import secrets
import sqlite3
import threading
import time
from collections.abc import Mapping
from pathlib import Path
from uuid import uuid4

from mcdreforged.api.all import Version, VersionRequirement

from .contract import (IDEMPOTENCY_PATTERN, PLUGIN_ID_PATTERN, PLAN_ID_PATTERN,
                       REPO_ID_PATTERN, TASK_ID_PATTERN, TASK_STATUSES)
from .inventory import is_link
from .solver import ENV_DEPENDENCIES, solve
from .state_db import (PimDatabase, PimStateError, bump_revision, domain_version,
                       ensure_domain_version, get_revision, is_read_only)

PLAN_TTL = 600
PLAN_STORE_VERSION = 1
ACTIONS = ('install', 'update', 'uninstall', 'enable', 'disable', 'reload')
DEFAULT_PROTECTED = frozenset({'guguwebui', 'pim_helper'})
ENV_PROTECTED = frozenset(ENV_DEPENDENCIES)
_VERSION = re.compile(r'[0-9A-Za-z.+_-]{1,128}')
_SHA256 = re.compile(r'[a-f0-9]{64}')
_SAFE_NAME = re.compile(r'[A-Za-z0-9_.:-]{1,128}')
_BLOCK_CODES = frozenset({
    'constraint_conflict', 'missing_dependency', 'dependency_cycle', 'budget_exhausted',
    'environment_unsatisfied', 'invalid_constraint', 'invalid_metadata', 'protected_object',
    'unsafe_copy', 'duplicate_copies', 'disabled_copy', 'copy_exists', 'not_installed',
    'reverse_dependencies', 'no_plugin_directory', 'no_candidates', 'not_disabled',
    'not_loaded', 'digest_missing', 'github_repo_invalid', 'github_version_invalid',
    'github_repo_not_found', 'github_release_not_found', 'github_release_ambiguous',
    'github_asset_not_found', 'github_asset_ambiguous', 'github_digest_missing',
    'github_rate_limited', 'github_unavailable',
})
_WARNING_CODES = frozenset({'cross_source', 'dependents_affected', 'source_unknown'})
_ROW_FIELDS = ('plugin_id', 'version', 'loaded', 'enabled', 'directory_index', 'format',
               'metadata_status', 'duplicate', 'fingerprint', 'repo_id', 'dependencies')
_REQUIRED_PLAN_KEYS = frozenset({
    'plan_id', 'status', 'action', 'plugin_id', 'repo_id', 'version', 'request',
    'created_at', 'expires_at', 'confirmation', 'initiator', 'approver', 'approval',
    'instance', 'inventory', 'policy', 'pinned', 'dependency_order', 'file_actions',
    'cleanup_actions', 'downtime_scope', 'reverse_impact', 'environment', 'blocked',
    'warnings', 'changed', 'acceptance_id',
})


class PlanError(ValueError):
    def __init__(self, code, **extra):
        self.code = code
        self.extra = extra
        super().__init__(code)


class PlanStoreError(ValueError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def _unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError('ambiguous_fields')
    return result


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=True)


def _sha256(value):
    if isinstance(value, str):
        value = value.encode('utf8')
    return hashlib.sha256(value).hexdigest()


def _row_view(row):
    deps = row.get('dependencies')
    if isinstance(deps, Mapping):
        deps = {str(key): str(value) for key, value in sorted(deps.items())}
    else:
        deps = None
    return {
        'plugin_id': row.get('plugin_id'), 'version': row.get('version'),
        'loaded': row.get('loaded') is True, 'enabled': row.get('enabled', True) is True,
        'directory_index': row.get('directory_index'), 'format': row.get('format', 'unknown'),
        'metadata_status': row.get('metadata_status', 'ok'), 'duplicate': row.get('duplicate') is True,
        'fingerprint': row.get('fingerprint'), 'repo_id': row.get('repo_id'), 'dependencies': deps,
    }


def _sorted_views(rows):
    views = [_row_view(row) for row in rows if isinstance(row, Mapping)]
    views.sort(key=lambda item: _canonical(item))
    return views


def inventory_digest(rows):
    return _sha256(_canonical(_sorted_views(rows)))


def policy_snapshot(protected, repositories):
    protected_list = sorted({str(item) for item in protected})
    repos = []
    for item in repositories or ():
        if not isinstance(item, Mapping):
            continue
        repo_id = item.get('repo_id')
        if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id):
            continue
        repos.append({'repo_id': repo_id, 'allow_install': item.get('allow_install') is True})
    repos.sort(key=lambda item: item['repo_id'])
    body = {'protected': protected_list, 'repositories': repos}
    return {**body, 'digest': _sha256(_canonical(body))}


def _ensure_directory(path):
    path = Path(path)
    if not path.is_absolute() or path.resolve() != path:
        raise ValueError('unsafe_directory')
    if not path.parent.is_dir():
        if path.parent == path:
            raise ValueError('unsafe_directory')
        _ensure_directory(path.parent)
    path.mkdir(mode=0o700, exist_ok=True)
    if is_link(path) or not path.is_dir():
        raise ValueError('unsafe_directory')


POLICY_VERSION = 1
AUTHORIZATION_LIMIT = 64
PROTECTION_LIMIT = 256
POLICY_PERMISSIONS = ('propose',)
_TOKEN_PATTERN = re.compile(r'[A-Za-z0-9_-]{16,256}')


def _policy_db(root):
    try:
        return PimDatabase(Path(root))
    except PimStateError:
        raise PlanError('state_unavailable') from None


def _policy_read_only(conn):
    return is_read_only(conn, 'policy', POLICY_VERSION)


def _protected_conn(conn):
    if _policy_read_only(conn):
        raise PlanError('policy_invalid')
    rows = conn.execute('SELECT plugin_id FROM pim_protection ORDER BY rowid').fetchall()
    if len(rows) > PROTECTION_LIMIT:
        raise PlanError('policy_invalid')
    result = set()
    for row in rows:
        item = row['plugin_id']
        if not isinstance(item, str) or not PLUGIN_ID_PATTERN.fullmatch(item):
            raise PlanError('policy_invalid')
        result.add(item)
    return result


def load_protected(root):
    if root is None:
        return set()
    db = _policy_db(root)
    try:
        with db.read() as conn:
            return _protected_conn(conn)
    except PlanError:
        raise
    except (PimStateError, sqlite3.Error, OSError, ValueError, TypeError):
        raise PlanError('policy_invalid') from None


def _authorizations_conn(conn):
    if _policy_read_only(conn):
        raise PlanError('policy_invalid')
    rows = conn.execute(
        'SELECT plugin_id, token_sha256, permissions_json FROM pim_authorizations '
        'ORDER BY rowid').fetchall()
    if len(rows) > AUTHORIZATION_LIMIT:
        raise PlanError('policy_invalid')
    entries = []
    for row in rows:
        try:
            permissions = json.loads(row['permissions_json'], object_pairs_hook=_unique_object)
        except (TypeError, ValueError, UnicodeDecodeError):
            raise PlanError('policy_invalid') from None
        plugin_id = row['plugin_id']
        token_sha256 = row['token_sha256']
        if (not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id)
                or not isinstance(token_sha256, str) or not _SHA256.fullmatch(token_sha256)
                or not isinstance(permissions, list)
                or any(perm not in ('propose',) for perm in permissions)):
            raise PlanError('policy_invalid')
        entries.append({'plugin_id': plugin_id, 'token_sha256': token_sha256,
                        'permissions': list(permissions)})
    return entries


def _authorizations(root):
    if root is None:
        return []
    db = _policy_db(root)
    try:
        with db.read() as conn:
            return _authorizations_conn(conn)
    except PlanError:
        raise
    except (PimStateError, sqlite3.Error, OSError, ValueError, TypeError, UnicodeDecodeError):
        raise PlanError('policy_invalid') from None


def has_proposal_permission(root, plugin_id):
    """权限撤销后重新检查：只确认该插件仍有提案授权，不保存也不比对 token。"""
    if root is None or not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        return False
    try:
        entries = _authorizations(root)
    except PlanError:
        return False
    return any(entry['plugin_id'] == plugin_id and 'propose' in entry['permissions'] for entry in entries)


def validate_proposal_grant(root, grant):
    if not isinstance(grant, Mapping) or set(grant) != {'plugin_id', 'token'}:
        return None
    plugin_id = grant.get('plugin_id')
    token = grant.get('token')
    if (not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id)
            or not isinstance(token, str) or not 8 <= len(token) <= 256 or not token.isprintable()):
        return None
    digest = _sha256(token)
    for entry in _authorizations(root):
        if (entry['plugin_id'] == plugin_id and 'propose' in entry['permissions']
                and entry['token_sha256'] == digest):
            return plugin_id
    return None


def _policy_summary(entries):
    return [{'plugin_id': entry['plugin_id'], 'permissions': list(entry['permissions'])}
            for entry in entries]


def _load_authorizations_conn(conn):
    entries = _authorizations_conn(conn)
    seen = set()
    for entry in entries:
        if entry['plugin_id'] in seen:
            raise PlanError('policy_invalid')
        seen.add(entry['plugin_id'])
    return entries


def _load_authorizations_raw(root):
    if root is None:
        raise PlanError('state_unavailable')
    db = _policy_db(root)
    try:
        with db.read() as conn:
            return _load_authorizations_conn(conn)
    except PlanError:
        raise
    except (PimStateError, sqlite3.Error, OSError, ValueError, TypeError, UnicodeDecodeError):
        raise PlanError('policy_invalid') from None


def _validate_plugin_id(plugin_id, code):
    if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        raise PlanError(code)
    return plugin_id


def _normalize_permissions(permissions):
    if permissions is None:
        return ['propose']
    if not isinstance(permissions, (list, tuple)) or not permissions or len(permissions) > 8:
        raise PlanError('authorization_invalid')
    result = []
    for permission in permissions:
        if permission not in POLICY_PERMISSIONS or permission in result:
            raise PlanError('authorization_invalid')
        result.append(permission)
    return result


def list_authorizations(root):
    if root is None:
        raise PlanError('state_unavailable')
    return {'items': _policy_summary(_load_authorizations_raw(root))}


def issue_authorization(root, plugin_id, permissions=None, *, token=None):
    if root is None:
        raise PlanError('state_unavailable')
    plugin_id = _validate_plugin_id(plugin_id, 'authorization_invalid')
    normalized_permissions = _normalize_permissions(permissions)
    if token is None:
        token = secrets.token_urlsafe(32)
    if not isinstance(token, str) or not _TOKEN_PATTERN.fullmatch(token):
        raise PlanError('authorization_invalid')
    digest = _sha256(token)
    root = Path(root)
    try:
        _ensure_directory(root)
        db = _policy_db(root)

        def action(conn):
            entries = _load_authorizations_conn(conn)
            if any(entry['plugin_id'] == plugin_id for entry in entries):
                raise PlanError('authorization_conflict')
            if len(entries) >= AUTHORIZATION_LIMIT:
                raise PlanError('authorization_limit')
            entry = {'plugin_id': plugin_id, 'token_sha256': digest,
                     'permissions': normalized_permissions}
            conn.execute(
                'INSERT INTO pim_authorizations(plugin_id, token_sha256, permissions_json) '
                'VALUES(?, ?, ?)',
                (plugin_id, digest, json.dumps(normalized_permissions, ensure_ascii=True)))
            entries.append(entry)
            ensure_domain_version(conn, 'policy', POLICY_VERSION)
            bump_revision(conn, 'policy')
            return entries

        entries = db.run_write(action)
    except PlanError:
        raise
    except (PimStateError, sqlite3.Error, OSError, ValueError):
        raise PlanError('state_unavailable') from None
    return {'items': _policy_summary(entries),
            'authorization': {'plugin_id': plugin_id, 'permissions': normalized_permissions},
            'token': token}


def revoke_authorization(root, plugin_id):
    if root is None:
        raise PlanError('state_unavailable')
    plugin_id = _validate_plugin_id(plugin_id, 'authorization_invalid')
    root = Path(root)
    try:
        _ensure_directory(root)
        db = _policy_db(root)

        def action(conn):
            entries = _load_authorizations_conn(conn)
            kept = [entry for entry in entries if entry['plugin_id'] != plugin_id]
            if len(kept) == len(entries):
                raise PlanError('authorization_not_found')
            conn.execute('DELETE FROM pim_authorizations WHERE plugin_id=?', (plugin_id,))
            ensure_domain_version(conn, 'policy', POLICY_VERSION)
            bump_revision(conn, 'policy')
            return kept

        kept = db.run_write(action)
    except PlanError:
        raise
    except (PimStateError, sqlite3.Error, OSError, ValueError):
        raise PlanError('state_unavailable') from None
    return {'items': _policy_summary(kept), 'plugin_id': plugin_id, 'revoked': True}


def get_protection(root):
    if root is None:
        raise PlanError('state_unavailable')
    return {'items': sorted(load_protected(root)),
            'defaults': sorted(DEFAULT_PROTECTED), 'environment': sorted(ENV_PROTECTED)}


def add_protection(root, plugin_id):
    if root is None:
        raise PlanError('state_unavailable')
    plugin_id = _validate_plugin_id(plugin_id, 'protection_conflict')
    if plugin_id in DEFAULT_PROTECTED or plugin_id in ENV_PROTECTED:
        raise PlanError('protection_conflict')
    root = Path(root)
    try:
        _ensure_directory(root)
        db = _policy_db(root)

        def action(conn):
            items = _protected_conn(conn)
            if plugin_id in items:
                raise PlanError('protection_conflict')
            if len(items) >= PROTECTION_LIMIT:
                raise PlanError('protection_limit')
            items.add(plugin_id)
            conn.execute('INSERT INTO pim_protection(plugin_id) VALUES(?)', (plugin_id,))
            ensure_domain_version(conn, 'policy', POLICY_VERSION)
            bump_revision(conn, 'policy')
            return items

        items = db.run_write(action)
    except PlanError:
        raise
    except (PimStateError, sqlite3.Error, OSError, ValueError):
        raise PlanError('state_unavailable') from None
    return {'items': sorted(items), 'defaults': sorted(DEFAULT_PROTECTED),
            'environment': sorted(ENV_PROTECTED), 'added': plugin_id}


def remove_protection(root, plugin_id):
    if root is None:
        raise PlanError('state_unavailable')
    plugin_id = _validate_plugin_id(plugin_id, 'protection_conflict')
    root = Path(root)
    try:
        _ensure_directory(root)
        db = _policy_db(root)

        def action(conn):
            items = _protected_conn(conn)
            if plugin_id not in items:
                raise PlanError('protection_not_found')
            items.remove(plugin_id)
            conn.execute('DELETE FROM pim_protection WHERE plugin_id=?', (plugin_id,))
            ensure_domain_version(conn, 'policy', POLICY_VERSION)
            bump_revision(conn, 'policy')
            return items

        items = db.run_write(action)
    except PlanError:
        raise
    except (PimStateError, sqlite3.Error, OSError, ValueError):
        raise PlanError('state_unavailable') from None
    return {'items': sorted(items), 'defaults': sorted(DEFAULT_PROTECTED),
            'environment': sorted(ENV_PROTECTED), 'removed': plugin_id}


def has_proposal_grant(root, plugin_id, token_digest):
    if root is None or not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        return False
    if not isinstance(token_digest, str) or not _SHA256.fullmatch(token_digest):
        return False
    try:
        entries = _authorizations(root)
    except PlanError:
        return False
    return any(entry['plugin_id'] == plugin_id and 'propose' in entry['permissions']
               and entry['token_sha256'] == token_digest for entry in entries)


def _subject(value, *, kind=None):
    if not isinstance(value, Mapping):
        raise PlanError('invalid_request')
    subject_kind = value.get('kind')
    if kind is not None and subject_kind != kind:
        raise PlanError('invalid_request')
    if subject_kind == 'web_admin':
        username = value.get('username')
        if set(value) != {'kind', 'username'} or not isinstance(username, str) or not 1 <= len(username) <= 128 \
                or not username.isprintable():
            raise PlanError('invalid_request')
        return {'kind': 'web_admin', 'username': username}
    if subject_kind == 'plugin':
        plugin_id = value.get('plugin_id')
        if set(value) != {'kind', 'plugin_id'} or not isinstance(plugin_id, str) \
                or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
            raise PlanError('invalid_request')
        return {'kind': 'plugin', 'plugin_id': plugin_id}
    raise PlanError('invalid_request')


def _instance(value):
    if not isinstance(value, Mapping):
        raise PlanError('invalid_request')
    if set(value) != {'instance_id', 'generation', 'provider', 'server_id'}:
        raise PlanError('invalid_request')
    if (not isinstance(value['instance_id'], str) or not _SAFE_NAME.fullmatch(value['instance_id'])
            or type(value['generation']) is not int or value['generation'] < 0
            or value['provider'] not in (None, 'embedded', 'external')
            or not isinstance(value['server_id'], str) or not _SAFE_NAME.fullmatch(value['server_id'])):
        raise PlanError('invalid_request')
    return dict(value)


def _normalize_request(request):
    if not isinstance(request, Mapping):
        raise PlanError('invalid_request')
    allowed = {'action', 'plugin_id', 'repo_id', 'version', 'link_dependents', 'confirm_disabled'}
    if set(request) - allowed:
        raise PlanError('invalid_request')
    action = request.get('action', 'install')
    plugin_id = request.get('plugin_id')
    if action not in ACTIONS or not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.fullmatch(plugin_id):
        raise PlanError('invalid_request')
    normalized = {'action': action, 'plugin_id': plugin_id}
    repo_id = request.get('repo_id')
    version = request.get('version')
    link_dependents = request.get('link_dependents', 'none')
    confirm_disabled = request.get('confirm_disabled', False)
    if type(confirm_disabled) is not bool:
        raise PlanError('invalid_request')
    if action in ('install', 'update'):
        if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id):
            raise PlanError('invalid_request')
        if version is not None and (not isinstance(version, str) or not _VERSION.fullmatch(version)):
            raise PlanError('invalid_request')
        if request.get('link_dependents') is not None:
            raise PlanError('invalid_request')
        normalized.update({'repo_id': repo_id, 'version': version, 'confirm_disabled': confirm_disabled})
    else:
        if repo_id is not None or version is not None:
            raise PlanError('invalid_request')
        if action == 'uninstall':
            if link_dependents not in ('none', 'disable'):
                raise PlanError('invalid_request')
            normalized['link_dependents'] = link_dependents
        elif request.get('link_dependents') is not None:
            raise PlanError('invalid_request')
        normalized['confirm_disabled'] = confirm_disabled
    return normalized


normalize_request = _normalize_request


def _is_protected(plugin_id, protected):
    return isinstance(plugin_id, str) and (
        plugin_id.casefold() in {item.casefold() for item in protected} or plugin_id in ENV_PROTECTED)


def _safe_copy(row):
    return (isinstance(row, Mapping) and row.get('plugin_id') is not None
            and row.get('metadata_status', 'ok') == 'ok'
            and row.get('format') in ('solo', 'archive')
            and isinstance(row.get('directory_index'), int)
            and isinstance(row.get('fingerprint'), str) and _SHA256.fullmatch(row['fingerprint']))


def _latest_candidate(items, repo_id, *, version=None):
    best = None
    best_version = None
    for item in items or ():
        if not isinstance(item, Mapping) or item.get('repo_id') != repo_id:
            continue
        if version is not None and item.get('version') != version:
            continue
        if item.get('compatible') is False:
            continue
        if item.get('prerelease') is True and version is None:
            continue
        text = item.get('version')
        if not isinstance(text, str) or not _VERSION.fullmatch(text):
            continue
        try:
            parsed = Version(text, allow_wildcard=False)
        except ValueError:
            continue
        if best is None or parsed > best_version:
            best, best_version = item, parsed
    return best


def _reverse_impact(rows, roots):
    graph = {}
    by_id = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        pid = row.get('plugin_id')
        if not isinstance(pid, str) or not PLUGIN_ID_PATTERN.fullmatch(pid):
            continue
        by_id.setdefault(pid, []).append(row)
        if row.get('metadata_status', 'ok') != 'ok':
            continue
        deps = row.get('dependencies')
        if not isinstance(deps, Mapping):
            continue
        for dep in deps:
            if dep in ENV_DEPENDENCIES:
                continue
            graph.setdefault(dep, set()).add(pid)
    root_set = {root for root in roots if isinstance(root, str)}
    distances = {}
    chains = {}
    for root in sorted(root_set):
        queue = [(root, [root], 0)]
        seen = {root}
        while queue:
            current, chain, distance = queue.pop(0)
            for dependent in sorted(graph.get(current, ())):
                if dependent in root_set or dependent in seen:
                    continue
                seen.add(dependent)
                distances[dependent] = distance + 1
                chains[dependent] = chain + [dependent]
                queue.append((dependent, chain + [dependent], distance + 1))
    entries = []
    for pid in sorted(distances, key=lambda key: (distances[key], key)):
        for row in sorted(by_id.get(pid, ()), key=lambda item: (item.get('directory_index') is None,
                                                                item.get('directory_index', -1),
                                                                item.get('version') or '')):
            if row.get('metadata_status', 'ok') != 'ok':
                continue
            entries.append({
                'plugin_id': pid, 'version': row.get('version'),
                'loaded': row.get('loaded') is True, 'enabled': row.get('enabled', True) is True,
                'directory_index': row.get('directory_index'),
                'distance': distances[pid], 'chain': chains[pid],
            })
    unknown = sum(1 for row in rows if isinstance(row, Mapping)
                  and row.get('metadata_status', 'ok') != 'ok')
    return {'dependents': entries, 'unknown_copies': unknown}


def _watched_snapshot(rows, involved):
    watched = [row for row in rows if isinstance(row, Mapping) and row.get('plugin_id') in involved]
    return {'digest': inventory_digest(rows), 'watched': _sorted_views(watched)}


def _diff_value(values):
    if len(values) <= 1:
        value = values[0] if values else None
        if isinstance(value, Mapping):
            return _canonical(value)
        return value
    return _canonical(values)


def compute_stale_diff(plan, *, inventory_rows, protected, repositories):
    diffs = []
    current_policy = policy_snapshot(protected, repositories)
    if current_policy['digest'] != plan['policy']['digest']:
        diffs.append({'field': 'policy', 'before': plan['policy']['digest'],
                      'after': current_policy['digest']})
    old_digest = plan['inventory']['digest']
    new_digest = inventory_digest(inventory_rows)
    if old_digest != new_digest:
        old_rows = plan['inventory']['watched']
        watched_ids = {row.get('plugin_id') for row in old_rows if row.get('plugin_id')}
        for action in plan.get('file_actions', []):
            if isinstance(action, Mapping) and action.get('plugin_id'):
                watched_ids.add(action['plugin_id'])
        current_rows = _sorted_views([row for row in inventory_rows
                                      if isinstance(row, Mapping) and row.get('plugin_id') in watched_ids])
        old_watched = sorted(old_rows, key=_canonical)
        by_pid_before, by_pid_after = {}, {}
        for row in old_watched:
            by_pid_before.setdefault(row.get('plugin_id'), []).append(row)
        for row in current_rows:
            by_pid_after.setdefault(row.get('plugin_id'), []).append(row)
        found = False
        for pid in sorted(set(by_pid_before) | set(by_pid_after), key=lambda item: item or ''):
            before = by_pid_before.get(pid, [])
            after = by_pid_after.get(pid, [])
            if before == after:
                continue
            for field in ('version', 'loaded', 'enabled', 'directory_index', 'format',
                          'metadata_status', 'duplicate', 'fingerprint', 'repo_id', 'dependencies'):
                before_values = [row.get(field) for row in before]
                after_values = [row.get(field) for row in after]
                if before_values != after_values:
                    found = True
                    diffs.append({'plugin_id': pid, 'field': field,
                                  'before': _diff_value(before_values),
                                  'after': _diff_value(after_values)})
        if not found:
            diffs.append({'field': 'inventory', 'before': old_digest, 'after': new_digest})
    return diffs[:64]


def build_plan(request, *, inventory_rows, candidates=None, environment=None, protected=None,
               policy=None, instance=None, initiator=None, now=None, plan_id=None,
               ttl=PLAN_TTL, plugin_directory_count=1, solver_options=None):
    req = _normalize_request(request)
    initiator = _subject(initiator)
    instance = _instance(instance)
    if type(ttl) is not int or not 1 <= ttl <= 3600:
        raise PlanError('invalid_request')
    now = int(time.time()) if now is None else now
    if type(now) is not int or now < 0:
        raise PlanError('invalid_request')
    plan_id = plan_id or ('plan-' + uuid4().hex)
    if not isinstance(plan_id, str) or not PLAN_ID_PATTERN.fullmatch(plan_id):
        raise PlanError('invalid_request')
    if type(plugin_directory_count) is not int or plugin_directory_count < 0:
        raise PlanError('invalid_request')
    rows = [dict(row) for row in (inventory_rows or ()) if isinstance(row, Mapping)]
    env = {str(key): str(value) for key, value in (environment or {}).items()}
    protected_set = set(DEFAULT_PROTECTED)
    for item in protected or ():
        if not isinstance(item, str) or not PLUGIN_ID_PATTERN.fullmatch(item):
            raise PlanError('policy_invalid')
        protected_set.add(item)
    repos = []
    for item in (policy or {}).get('repositories', ()):
        if not isinstance(item, Mapping):
            continue
        repo_id = item.get('repo_id')
        if not isinstance(repo_id, str) or not REPO_ID_PATTERN.fullmatch(repo_id):
            continue
        repos.append({'repo_id': repo_id, 'allow_install': item.get('allow_install') is True})
    policy_data = policy_snapshot(protected_set, repos)
    action = req['action']
    target = req['plugin_id']
    blocked = []
    warnings = []
    file_actions = []
    cleanup_actions = []
    pinned = []
    dependency_order = []
    steps = []
    env_reqs = []
    env_satisfied = True
    downtime = {'affected_count': 0, 'stop': [], 'start': []}
    copies = [row for row in rows if row.get('plugin_id') == target]
    protected_target = _is_protected(target, protected_set)

    def block(code, **fields):
        reason = {'code': code}
        for key, value in fields.items():
            if value is not None:
                reason[key] = value
        blocked.append(reason)
        if code == 'environment_unsatisfied':
            required_by = fields.get('required_by') or fields.get('plugin_id')
            if isinstance(required_by, str) and PLUGIN_ID_PATTERN.fullmatch(required_by):
                env_reqs.append({'dependency': fields.get('dependency'), 'constraint': fields.get('constraint', ''),
                                 'required_by': required_by, 'actual': fields.get('actual')})

    def add_pinned(step):
        pinned.append({
            'plugin_id': step['plugin_id'], 'action': step['action'],
            'installed_version': step.get('from_version'), 'version': step.get('version'),
            'repo_id': step.get('repo_id'), 'sha256': step.get('sha256'),
            'size': step.get('size'), 'fingerprint': step.get('fingerprint'),
        })

    def file_action(plugin_id, action_name, *, from_version=None, to_version=None,
                    repo_id=None, sha256=None, size=None, directory_index=None,
                    fmt=None, fingerprint=None, loaded=False, enabled=True, reason='target'):
        return {
            'plugin_id': plugin_id, 'action': action_name, 'from_version': from_version,
            'to_version': to_version, 'repo_id': repo_id, 'sha256': sha256, 'size': size,
            'directory_index': directory_index, 'format': fmt, 'fingerprint': fingerprint,
            'loaded': bool(loaded), 'enabled': bool(enabled), 'reason': reason,
        }

    if protected_target:
        block('protected_object', plugin_id=target)

    if action in ('install', 'update') and not blocked:
        repo = next((item for item in policy_data['repositories'] if item['repo_id'] == req['repo_id']), None)
        if repo is None:
            raise PlanError('repo_not_found')
        if not repo['allow_install']:
            raise PlanError('repo_not_installable')
        if action == 'install':
            if copies:
                if len(copies) > 1:
                    block('duplicate_copies', plugin_id=target)
                else:
                    copy = copies[0]
                    if not _safe_copy(copy):
                        block('unsafe_copy', plugin_id=target)
                    elif copy.get('enabled') is not True:
                        block('disabled_copy', plugin_id=target)
                    else:
                        items = (candidates or {}).get(target, ()) if isinstance(candidates, Mapping) else ()
                        chosen = _latest_candidate(items, req['repo_id'], version=req.get('version'))
                        if (copy.get('loaded') is True and chosen is not None
                                and copy.get('version') == chosen.get('version')
                                and req.get('version') in (None, copy.get('version'))):
                            pass
                        elif req.get('version') is not None and copy.get('version') == req.get('version'):
                            pass
                        else:
                            block('copy_exists', plugin_id=target)
            else:
                if plugin_directory_count < 1:
                    block('no_plugin_directory', plugin_id=target)
                else:
                    result = solve(target, req.get('version'), candidates, rows, env, **(solver_options or {}))
                    if not result['ok']:
                        blocked.extend(result['blocked'])
                        if any(item.get('code') == 'environment_unsatisfied' for item in result['blocked']):
                            env_satisfied = False
                    else:
                        steps = result['steps']
                        env_reqs = result['environment']
        else:
            if not copies:
                block('not_installed', plugin_id=target)
            elif len(copies) > 1:
                block('duplicate_copies', plugin_id=target)
            else:
                copy = copies[0]
                if not _safe_copy(copy):
                    block('unsafe_copy', plugin_id=target)
                elif copy.get('enabled') is not True and not req.get('confirm_disabled'):
                    block('disabled_copy', plugin_id=target)
                else:
                    items = (candidates or {}).get(target, ()) if isinstance(candidates, Mapping) else ()
                    chosen = _latest_candidate(items, req['repo_id'], version=req.get('version'))
                    if chosen is None:
                        block('no_candidates', plugin_id=target)
                    else:
                        solver_rows = rows
                        if copy.get('enabled') is not True:
                            solver_rows = [dict(row, enabled=True) if row == copy else row for row in rows]
                        result = solve(target, chosen.get('version'), candidates, solver_rows, env,
                                       **(solver_options or {}))
                        if not result['ok']:
                            blocked.extend(result['blocked'])
                            if any(item.get('code') == 'environment_unsatisfied' for item in result['blocked']):
                                env_satisfied = False
                        else:
                            steps = result['steps']
                            env_reqs = result['environment']
        if steps and not blocked:
            if any(step['action'] != 'keep' and step['plugin_id'] == target
                   for step in steps):
                for step in steps:
                    pid = step['plugin_id']
                    if _is_protected(pid, protected_set):
                        if step['action'] != 'keep':
                            block('protected_object', plugin_id=pid)
                        continue
                    if step['action'] == 'keep':
                        continue
                    scopies = [row for row in rows if row.get('plugin_id') == pid]
                    if pid != target:
                        if scopies:
                            if len(scopies) > 1:
                                block('duplicate_copies', plugin_id=pid)
                                continue
                            copy = scopies[0]
                            if not _safe_copy(copy):
                                block('unsafe_copy', plugin_id=pid)
                                continue
                            if copy.get('enabled') is not True:
                                block('disabled_copy', plugin_id=pid)
                                continue
                        elif plugin_directory_count < 1:
                            block('no_plugin_directory', plugin_id=pid)
                            continue
                    row = scopies[0] if scopies else None
                    reason = 'target' if pid == target else 'dependency'
                    sha = step.get('sha256')
                    if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
                        block(step.get('resolution_error') or 'digest_missing', plugin_id=pid)
                        continue
                    if step['action'] == 'install':
                        action_name = 'install'
                        file_actions.append(file_action(
                            pid, action_name, to_version=step['version'], repo_id=step['repo_id'],
                            sha256=sha, size=step.get('size'), directory_index=0,
                            fmt=None, fingerprint=None, loaded=False, enabled=True, reason=reason))
                    else:
                        if row is None or not _safe_copy(row):
                            block('unsafe_copy', plugin_id=pid)
                            continue
                        action_name = 'replace' if step['action'] == 'update' else 'downgrade'
                        file_actions.append(file_action(
                            pid, action_name, from_version=step.get('from_version'),
                            to_version=step['version'], repo_id=step['repo_id'],
                            sha256=sha, size=step.get('size'),
                            directory_index=row.get('directory_index'), fmt=row.get('format'),
                            fingerprint=row.get('fingerprint'), loaded=row.get('loaded') is True,
                            enabled=row.get('enabled', True) is True, reason=reason))
                        cleanup_actions.append({
                            'action': 'quarantine_old', 'plugin_id': pid,
                            'version': step.get('from_version'), 'fingerprint': row.get('fingerprint'),
                            'directory_index': row.get('directory_index'),
                        })
                    if step.get('repo_id') != req['repo_id']:
                        warnings.append({'code': 'cross_source', 'plugin_id': pid,
                                         'repo_id': step.get('repo_id')})
                    elif row is not None and row.get('repo_id') not in (None, step.get('repo_id')):
                        warnings.append({'code': 'cross_source', 'plugin_id': pid,
                                         'repo_id': step.get('repo_id')})
                    add_pinned(step)
            else:
                # 求解结果全部为 keep：无变化。
                for step in steps:
                    add_pinned(step)
            dependency_order = [step['plugin_id'] for step in steps]

    elif action == 'uninstall' and not blocked:
        if not copies:
            block('not_installed', plugin_id=target)
        elif len(copies) > 1:
            block('duplicate_copies', plugin_id=target)
        else:
            copy = copies[0]
            if not _safe_copy(copy):
                block('unsafe_copy', plugin_id=target)
            else:
                impact = _reverse_impact(rows, [target])
                dependents = impact['dependents']
                dependent_ids = sorted({item['plugin_id'] for item in dependents})
                if dependents and req.get('link_dependents') != 'disable':
                    block('reverse_dependencies', plugin_id=target, plugin_ids=dependent_ids)
                else:
                    ordered = sorted(
                        {item['plugin_id']: item['distance'] for item in dependents}.items(),
                        key=lambda pair: (-pair[1], pair[0]),
                    )
                    for pid, _ in ordered:
                        if _is_protected(pid, protected_set):
                            block('protected_object', plugin_id=pid)
                            continue
                        pcopies = [row for row in rows if row.get('plugin_id') == pid]
                        active = [row for row in pcopies if row.get('enabled', True) is True]
                        if not active:
                            continue
                        if len(pcopies) > 1:
                            block('duplicate_copies', plugin_id=pid)
                            continue
                        row = pcopies[0]
                        if not _safe_copy(row):
                            block('unsafe_copy', plugin_id=pid)
                            continue
                        file_actions.append(file_action(
                            pid, 'disable', from_version=row.get('version'), to_version=None,
                            directory_index=row.get('directory_index'), fmt=row.get('format'),
                            fingerprint=row.get('fingerprint'), loaded=row.get('loaded') is True,
                            enabled=False, reason='dependent'))
                        add_pinned({'plugin_id': pid, 'action': 'disable', 'from_version': row.get('version'),
                                    'version': row.get('version'), 'repo_id': row.get('repo_id'),
                                    'sha256': None, 'size': None, 'fingerprint': row.get('fingerprint')})
                        dependency_order.append(pid)
                    file_actions.append(file_action(
                        target, 'quarantine', from_version=copy.get('version'), to_version=None,
                        directory_index=copy.get('directory_index'), fmt=copy.get('format'),
                        fingerprint=copy.get('fingerprint'), loaded=copy.get('loaded') is True,
                        enabled=copy.get('enabled', True) is True, reason='target'))
                    cleanup_actions.append({
                        'action': 'quarantine', 'plugin_id': target, 'version': copy.get('version'),
                        'fingerprint': copy.get('fingerprint'),
                        'directory_index': copy.get('directory_index'),
                    })
                    add_pinned({'plugin_id': target, 'action': 'uninstall',
                                'from_version': copy.get('version'), 'version': copy.get('version'),
                                'repo_id': copy.get('repo_id'), 'sha256': None, 'size': None,
                                'fingerprint': copy.get('fingerprint')})
                    dependency_order.append(target)

    elif action == 'disable' and not blocked:
        if not copies:
            block('not_installed', plugin_id=target)
        elif len(copies) > 1:
            block('duplicate_copies', plugin_id=target)
        else:
            copy = copies[0]
            if not _safe_copy(copy):
                block('unsafe_copy', plugin_id=target)
            elif copy.get('enabled') is True:
                impact = _reverse_impact(rows, [target])
                for item in impact['dependents']:
                    if item.get('enabled') is True and _is_protected(item['plugin_id'], protected_set):
                        block('protected_object', plugin_id=item['plugin_id'])
                if not blocked:
                    file_actions.append(file_action(
                        target, 'disable', from_version=copy.get('version'), to_version=None,
                        directory_index=copy.get('directory_index'), fmt=copy.get('format'),
                        fingerprint=copy.get('fingerprint'), loaded=copy.get('loaded') is True,
                        enabled=False, reason='target'))
                    add_pinned({'plugin_id': target, 'action': 'disable',
                                'from_version': copy.get('version'), 'version': copy.get('version'),
                                'repo_id': copy.get('repo_id'), 'sha256': None, 'size': None,
                                'fingerprint': copy.get('fingerprint')})
                    dependency_order = [target]
                    dependents = sorted({item['plugin_id'] for item in impact['dependents']
                                         if item.get('enabled') is True})
                    if dependents:
                        warnings.append({'code': 'dependents_affected', 'plugin_ids': dependents})

    elif action == 'enable' and not blocked:
        if not copies:
            block('not_installed', plugin_id=target)
        elif len(copies) > 1:
            block('duplicate_copies', plugin_id=target)
        else:
            copy = copies[0]
            if not _safe_copy(copy):
                block('unsafe_copy', plugin_id=target)
            elif copy.get('enabled') is True:
                pass
            else:
                deps = copy.get('dependencies')
                if not isinstance(deps, Mapping):
                    block('invalid_metadata', plugin_id=target)
                else:
                    for dep in sorted(deps):
                        constraint = deps[dep]
                        if dep in ENV_DEPENDENCIES:
                            try:
                                requirement = VersionRequirement(constraint)
                            except ValueError:
                                block('invalid_constraint', plugin_id=target, required_by=target,
                                      constraint=constraint)
                                continue
                            actual = env.get(dep)
                            ok = False
                            if actual is not None:
                                try:
                                    ok = requirement.accept(actual)
                                except ValueError:
                                    ok = False
                            if not ok:
                                env_satisfied = False
                                block('environment_unsatisfied', plugin_id=target, required_by=target,
                                      dependency=dep, constraint=constraint, actual=actual)
                            else:
                                env_reqs.append({'dependency': dep, 'constraint': constraint,
                                                 'required_by': target, 'actual': actual})
                            continue
                        dep_copies = [row for row in rows
                                      if row.get('plugin_id') == dep
                                      and row.get('metadata_status', 'ok') == 'ok'
                                      and row.get('enabled', True) is True
                                      and isinstance(row.get('version'), str)]
                        if not dep_copies:
                            block('missing_dependency', plugin_id=dep, required_by=target,
                                  chain=[target, dep])
                            continue
                        try:
                            requirement = VersionRequirement(constraint)
                        except ValueError:
                            block('invalid_constraint', plugin_id=target, required_by=target,
                                  constraint=constraint)
                            continue
                        satisfied = False
                        for dep_copy in dep_copies:
                            try:
                                if requirement.accept(Version(dep_copy['version'], allow_wildcard=False)):
                                    satisfied = True
                                    break
                            except ValueError:
                                continue
                        if not satisfied:
                            block('constraint_conflict', plugin_id=dep, chain=[target, dep],
                                  constraints=[{'required_by': target, 'constraint': constraint,
                                                'installed': False}])
                if not blocked:
                    file_actions.append(file_action(
                        target, 'enable', from_version=copy.get('version'),
                        to_version=copy.get('version'), directory_index=copy.get('directory_index'),
                        fmt=copy.get('format'), fingerprint=copy.get('fingerprint'),
                        loaded=copy.get('loaded') is True, enabled=True, reason='target'))
                    add_pinned({'plugin_id': target, 'action': 'enable',
                                'from_version': copy.get('version'), 'version': copy.get('version'),
                                'repo_id': copy.get('repo_id'), 'sha256': None, 'size': None,
                                'fingerprint': copy.get('fingerprint')})
                    dependency_order = [target]

    elif action == 'reload' and not blocked:
        if not copies:
            block('not_installed', plugin_id=target)
        elif len(copies) > 1:
            block('duplicate_copies', plugin_id=target)
        else:
            copy = copies[0]
            if not _safe_copy(copy):
                block('unsafe_copy', plugin_id=target)
            elif copy.get('enabled') is not True:
                block('disabled_copy', plugin_id=target)
            elif copy.get('loaded') is not True:
                block('not_loaded', plugin_id=target)
            else:
                file_actions.append(file_action(
                    target, 'reload', from_version=copy.get('version'),
                    to_version=copy.get('version'), directory_index=copy.get('directory_index'),
                    fmt=copy.get('format'), fingerprint=copy.get('fingerprint'),
                    loaded=True, enabled=True, reason='target'))
                add_pinned({'plugin_id': target, 'action': 'reload',
                            'from_version': copy.get('version'), 'version': copy.get('version'),
                            'repo_id': copy.get('repo_id'), 'sha256': None, 'size': None,
                            'fingerprint': copy.get('fingerprint')})
                dependency_order = [target]
                dependents = sorted({item['plugin_id'] for item in _reverse_impact(rows, [target])['dependents']
                                     if item.get('enabled') is True})
                if dependents:
                    warnings.append({'code': 'dependents_affected', 'plugin_ids': dependents})

    roots = [target]
    if steps:
        roots.extend(step['plugin_id'] for step in steps if step['action'] != 'keep')
    if action == 'uninstall':
        roots = [target]
    reverse_impact = _reverse_impact(rows, roots)
    if blocked:
        file_actions = []
        cleanup_actions = []
        pinned = []
        dependency_order = []
        reverse_impact = {'dependents': [], 'unknown_copies': reverse_impact['unknown_copies']}

    # 停机范围：依赖在前、依赖方在后；停止时反向。
    affected = set(roots)
    for item in reverse_impact['dependents']:
        affected.add(item['plugin_id'])
    for action_item in file_actions:
        affected.add(action_item['plugin_id'])
    by_id = {}
    for row in rows:
        pid = row.get('plugin_id')
        if isinstance(pid, str) and row.get('metadata_status', 'ok') == 'ok':
            by_id.setdefault(pid, []).append(row)
    step_by_id = {step['plugin_id']: step for step in steps}
    edges = {}
    for pid in affected:
        deps = set()
        step = step_by_id.get(pid)
        if step is not None:
            deps.update(key for key in (step.get('dependencies') or {})
                        if key not in ENV_DEPENDENCIES)
        else:
            for row in by_id.get(pid, ()):
                deps.update(key for key in (row.get('dependencies') or {})
                            if key not in ENV_DEPENDENCIES)
        edges[pid] = {dep for dep in deps if dep in affected}
    topo = []
    visited = set()

    def visit(pid):
        if pid in visited:
            return
        visited.add(pid)
        for dep in sorted(edges.get(pid, ())):
            visit(dep)
        topo.append(pid)

    for pid in sorted(affected):
        visit(pid)
    reverse_ids = {item['plugin_id'] for item in reverse_impact['dependents']}
    stop_ids = []
    start_ids = []
    if not blocked:
        if action == 'update' or action == 'install':
            for pid in topo:
                rows_for = by_id.get(pid, [])
                loaded_rows = [row for row in rows_for if row.get('loaded') is True]
                if pid in step_by_id and step_by_id[pid]['action'] != 'keep':
                    step = step_by_id[pid]
                    if step['action'] == 'install':
                        start_ids.append(pid)
                    else:
                        if loaded_rows:
                            stop_ids.append(pid)
                        if loaded_rows and loaded_rows[0].get('enabled', True) is True:
                            start_ids.append(pid)
                elif pid in reverse_ids:
                    if loaded_rows:
                        stop_ids.append(pid)
                        start_ids.append(pid)
                elif pid == target and loaded_rows:
                    stop_ids.append(pid)
                    start_ids.append(pid)
        elif action == 'enable':
            start_ids = [target]
        elif action == 'uninstall':
            for pid in reversed(topo):
                loaded_rows = [row for row in by_id.get(pid, []) if row.get('loaded') is True]
                if loaded_rows:
                    stop_ids.append(pid)
        elif action == 'disable':
            for pid in reversed(topo):
                loaded_rows = [row for row in by_id.get(pid, []) if row.get('loaded') is True]
                if loaded_rows:
                    stop_ids.append(pid)
        elif action == 'reload':
            for pid in topo:
                loaded_rows = [row for row in by_id.get(pid, []) if row.get('loaded') is True]
                if loaded_rows:
                    stop_ids.append(pid)
                    start_ids.append(pid)
    stop_order = []
    seen_stop = set()
    for pid in reversed(topo):
        if pid in stop_ids and pid not in seen_stop:
            seen_stop.add(pid)
            stop_order.append(pid)
    start_order = [pid for pid in topo if pid in set(start_ids)]
    restart_ids = set(start_order)
    stop_entries = []
    start_entries = []
    action_by_pid = {item['plugin_id']: item for item in file_actions}
    for pid in stop_order:
        rows_for = [row for row in by_id.get(pid, []) if row.get('loaded') is True]
        row = rows_for[0] if rows_for else {}
        reason = 'target' if pid == target else ('dependent' if pid in reverse_ids else 'dependency')
        stop_entries.append({
            'plugin_id': pid, 'version': row.get('version'), 'loaded': True,
            'enabled': row.get('enabled', True) is True, 'reason': reason,
            'restart': pid in restart_ids,
        })
    for pid in start_order:
        step = step_by_id.get(pid)
        action_item = action_by_pid.get(pid)
        rows_for = by_id.get(pid, [])
        row = rows_for[0] if rows_for else {}
        if step is not None and step['action'] != 'keep':
            version = step['version']
        elif action_item is not None:
            version = action_item.get('to_version') or action_item.get('from_version')
        else:
            version = row.get('version')
        reason = 'target' if pid == target else ('dependent' if pid in reverse_ids else 'dependency')
        start_entries.append({
            'plugin_id': pid, 'version': version, 'loaded': row.get('loaded') is True,
            'enabled': True, 'reason': reason,
        })
    downtime = {
        'affected_count': len(set(stop_order) | set(start_order)),
        'stop': stop_entries, 'start': start_entries,
    }

    involved = {target}
    involved.update(step['plugin_id'] for step in steps)
    involved.update(item['plugin_id'] for item in reverse_impact['dependents'])
    involved.update(item['plugin_id'] for item in file_actions)
    involved.update(item['plugin_id'] for item in cleanup_actions)
    inventory = _watched_snapshot(rows, involved)
    status = 'blocked' if blocked else ('no_changes' if not file_actions else 'pending')
    plan = {
        'plan_id': plan_id, 'status': status, 'action': action, 'plugin_id': target,
        'repo_id': req.get('repo_id'), 'version': req.get('version'), 'request': req,
        'created_at': now, 'expires_at': now + ttl,
        'initiator': initiator, 'approver': None,
        'approval': {'required': True, 'status': 'pending', 'approver': None, 'approved_at': None},
        'instance': instance, 'inventory': inventory, 'policy': policy_data,
        'pinned': pinned, 'dependency_order': dependency_order,
        'file_actions': file_actions, 'cleanup_actions': cleanup_actions,
        'downtime_scope': downtime, 'reverse_impact': reverse_impact,
        'environment': {'actual': env, 'requirements': env_reqs, 'satisfied': env_satisfied},
        'blocked': blocked, 'warnings': warnings, 'changed': bool(file_actions),
        'acceptance_id': None,
    }
    core = {key: plan[key] for key in (
        'plan_id', 'action', 'plugin_id', 'repo_id', 'version', 'created_at', 'expires_at',
        'initiator', 'instance', 'inventory', 'policy', 'pinned', 'dependency_order',
        'file_actions', 'cleanup_actions', 'downtime_scope', 'environment', 'blocked',
    )}
    plan['confirmation'] = _sha256(_canonical(core))
    return plan


def _valid_acceptance(value):
    if not isinstance(value, Mapping):
        return False
    required = {'acceptance_id', 'plan_id', 'confirmation', 'idempotency_key', 'status',
                'execution', 'initiator', 'approver', 'accepted_at'}
    if not required <= set(value):
        return False
    if (not isinstance(value['acceptance_id'], str) or not re.fullmatch(r'acc-[a-f0-9]{32}', value['acceptance_id'])
            or not isinstance(value['plan_id'], str) or not PLAN_ID_PATTERN.fullmatch(value['plan_id'])
            or not isinstance(value['confirmation'], str) or not _SHA256.fullmatch(value['confirmation'])
            or not isinstance(value['idempotency_key'], str)
            or not IDEMPOTENCY_PATTERN.fullmatch(value['idempotency_key'])
            or value['status'] != 'accepted'
            or not isinstance(value['execution'], Mapping)
            or set(value['execution']) != {'status', 'task_id'}
            or type(value['accepted_at']) is not int or value['accepted_at'] < 0):
        return False
    execution = value['execution']
    if execution.get('status') == 'not_implemented':
        if execution.get('task_id') is not None:
            return False
    elif execution.get('status') in TASK_STATUSES:
        task_id = execution.get('task_id')
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return False
    else:
        return False
    return True


def _valid_plan(key, value):
    if not isinstance(value, Mapping) or not isinstance(key, str) or not PLAN_ID_PATTERN.fullmatch(key):
        return False
    if value.get('plan_id') != key or not _REQUIRED_PLAN_KEYS <= set(value):
        return False
    if (value.get('status') not in ('blocked', 'no_changes', 'pending', 'approved')
            or value.get('action') not in ACTIONS
            or not isinstance(value.get('plugin_id'), str)
            or not PLUGIN_ID_PATTERN.fullmatch(value['plugin_id'])
            or type(value.get('created_at')) is not int or value['created_at'] < 0
            or type(value.get('expires_at')) is not int or value['expires_at'] < value['created_at']
            or not isinstance(value.get('confirmation'), str)
            or not _SHA256.fullmatch(value['confirmation'])):
        return False
    return True


class PlanStore:
    def __init__(self, root, *, clock=time.time, ttl=PLAN_TTL, max_plans=512,
                 max_idempotency=1024, max_bytes=4 << 20):
        root = Path(root)
        _ensure_directory(root)
        self.root = root
        self.clock = clock
        self.ttl = ttl
        self.max_plans = max_plans
        self.max_idempotency = max_idempotency
        self.max_bytes = max_bytes
        try:
            self.db = PimDatabase(root)
        except PimStateError:
            raise PlanStoreError('state_unavailable') from None
        self.path = self.db.db_path
        self._lock = threading.Lock()
        self._revision = None
        self._plans = {}
        self._idempotency = {}
        self._read_only = False
        self._unsupported = False
        with self._lock:
            self._load()

    def _load_conn(self, conn):
        version = domain_version(conn, 'plans')
        unsupported = version is None or version > PLAN_STORE_VERSION
        read_only = is_read_only(conn, 'plans', PLAN_STORE_VERSION)
        plans, idempotency = {}, {}
        valid = False
        try:
            plan_rows = conn.execute('SELECT plan_id, plan_json FROM pim_plans').fetchall()
            idem_rows = conn.execute(
                'SELECT idempotency_key, request_digest, acceptance_json '
                'FROM pim_idempotency').fetchall()
            valid = (len(plan_rows) <= self.max_plans
                     and len(idem_rows) <= self.max_idempotency)
            total = 0
            if valid:
                for row in plan_rows:
                    text = row['plan_json']
                    if not isinstance(text, str):
                        valid = False
                        break
                    total += len(text)
                    if total > self.max_bytes:
                        valid = False
                        break
                    value = json.loads(text, object_pairs_hook=_unique_object)
                    plan_id = row['plan_id']
                    if not _valid_plan(plan_id, value):
                        valid = False
                        break
                    plans[plan_id] = value
            if valid:
                for row in idem_rows:
                    text = row['acceptance_json']
                    if not isinstance(text, str):
                        valid = False
                        break
                    total += len(text)
                    if total > self.max_bytes:
                        valid = False
                        break
                    key = row['idempotency_key']
                    if not isinstance(key, str) or not IDEMPOTENCY_PATTERN.fullmatch(key):
                        valid = False
                        break
                    digest = row['request_digest']
                    if not isinstance(digest, str) or not _SHA256.fullmatch(digest):
                        valid = False
                        break
                    acceptance = json.loads(text, object_pairs_hook=_unique_object)
                    if not _valid_acceptance(acceptance):
                        valid = False
                        break
                    idempotency[key] = {'request_digest': digest, 'acceptance': acceptance}
        except (ValueError, TypeError, UnicodeDecodeError, sqlite3.Error):
            valid = False
        self._revision = get_revision(conn, 'plans')
        if unsupported:
            self._read_only = True
            self._unsupported = True
            if valid:
                self._plans, self._idempotency = plans, idempotency
            else:
                self._plans, self._idempotency = {}, {}
            return
        if not valid:
            self._plans, self._idempotency = {}, {}
            self._read_only = True
            self._unsupported = False
            return
        self._plans, self._idempotency = plans, idempotency
        self._read_only = read_only
        self._unsupported = read_only

    def _load(self):
        try:
            with self.db.read() as conn:
                self._load_conn(conn)
        except (PimStateError, sqlite3.Error, OSError):
            self._plans, self._idempotency = {}, {}
            self._read_only = True
            self._unsupported = False
            self._revision = None

    def _refresh(self):
        try:
            with self.db.read() as conn:
                revision = get_revision(conn, 'plans')
        except (PimStateError, sqlite3.Error, OSError):
            return
        if revision != self._revision:
            self._load()

    @property
    def read_only(self):
        with self._lock:
            self._refresh()
            return self._read_only

    def get_plan(self, plan_id):
        if not isinstance(plan_id, str) or not PLAN_ID_PATTERN.fullmatch(plan_id):
            return None
        with self._lock:
            self._refresh()
            plan = self._plans.get(plan_id)
            return copy.deepcopy(plan) if plan is not None else None

    def find_idempotency(self, key):
        if not isinstance(key, str) or not IDEMPOTENCY_PATTERN.fullmatch(key):
            return None
        with self._lock:
            self._refresh()
            entry = self._idempotency.get(key)
            return copy.deepcopy(entry) if entry is not None else None

    def acceptance_for_task(self, task_id):
        if not isinstance(task_id, str) or not TASK_ID_PATTERN.fullmatch(task_id):
            return None
        with self._lock:
            self._refresh()
            for entry in self._idempotency.values():
                acceptance = entry.get('acceptance') if isinstance(entry, Mapping) else None
                if isinstance(acceptance, Mapping) and acceptance.get('execution', {}).get('task_id') == task_id:
                    return copy.deepcopy(acceptance)
        return None

    def _mutate(self, mutator):
        with self._lock:
            def action(conn):
                self._load_conn(conn)
                if self._read_only:
                    raise PlanStoreError('state_version_unsupported' if self._unsupported
                                         else 'state_unavailable')
                return mutator(conn)

            try:
                return self.db.run_write(action)
            except PlanStoreError:
                raise
            except PimStateError:
                raise PlanStoreError('state_unavailable') from None
            except sqlite3.Error:
                raise PlanStoreError('state_unavailable') from None

    def save_plan(self, plan):
        if not isinstance(plan, Mapping) or not _valid_plan(plan.get('plan_id'), plan):
            raise PlanStoreError('invalid_plan')
        if not self.root.is_dir():
            raise PlanStoreError('state_unavailable')

        def mutate(conn):
            plans = dict(self._plans)
            plans[plan['plan_id']] = copy.deepcopy(dict(plan))
            if len(plans) > self.max_plans:
                ordered = sorted(plans.items(), key=lambda pair: pair[1].get('created_at', 0))
                for key, _ in ordered[:len(plans) - self.max_plans]:
                    del plans[key]
            self._write_conn(conn, plans, self._idempotency)

        return self._mutate(mutate)

    def finalize_acceptance(self, plan_id, confirmation, idempotency_key, request_digest,
                            approver, now, acceptance_id, execution):
        if (not isinstance(plan_id, str) or not PLAN_ID_PATTERN.fullmatch(plan_id)
                or not isinstance(confirmation, str) or not _SHA256.fullmatch(confirmation)
                or not isinstance(idempotency_key, str) or not IDEMPOTENCY_PATTERN.fullmatch(idempotency_key)
                or not isinstance(request_digest, str) or not _SHA256.fullmatch(request_digest)
                or type(now) is not int or now < 0):
            raise PlanStoreError('invalid_request')
        if not self.root.is_dir():
            raise PlanStoreError('state_unavailable')

        def mutate(conn):
            existing = self._idempotency.get(idempotency_key)
            if existing is not None:
                if existing['request_digest'] != request_digest:
                    return {'error': 'idempotency_conflict'}
                return {'acceptance': copy.deepcopy(existing['acceptance'])}
            plan = self._plans.get(plan_id)
            if plan is None:
                return {'error': 'plan_not_found'}
            if plan.get('acceptance_id') is not None or plan.get('approval', {}).get('status') == 'approved':
                return {'error': 'plan_already_accepted'}
            plans = dict(self._plans)
            updated = copy.deepcopy(plan)
            updated['status'] = 'approved'
            updated['approver'] = copy.deepcopy(approver)
            updated['approval'] = {'required': True, 'status': 'approved',
                                   'approver': copy.deepcopy(approver), 'approved_at': now}
            updated['acceptance_id'] = acceptance_id
            plans[plan_id] = updated
            acceptance = {
                'acceptance_id': acceptance_id, 'plan_id': plan_id,
                'confirmation': confirmation, 'idempotency_key': idempotency_key,
                'status': 'accepted', 'execution': copy.deepcopy(execution),
                'initiator': copy.deepcopy(plan['initiator']),
                'approver': copy.deepcopy(approver), 'accepted_at': now,
            }
            idempotency = dict(self._idempotency)
            idempotency[idempotency_key] = {'request_digest': request_digest,
                                            'acceptance': acceptance}
            if len(idempotency) > self.max_idempotency:
                ordered = sorted(idempotency.items(),
                                 key=lambda pair: pair[1]['acceptance'].get('accepted_at', 0))
                for key, _ in ordered[:len(idempotency) - self.max_idempotency]:
                    del idempotency[key]
            self._write_conn(conn, plans, idempotency)
            return {'acceptance': copy.deepcopy(acceptance)}

        return self._mutate(mutate)

    def _write_conn(self, conn, plans, idempotency):
        plan_encoded = {}
        total = 0
        for plan_id, plan in plans.items():
            encoded = json.dumps(plan, sort_keys=True, separators=(',', ':'), ensure_ascii=True)
            plan_encoded[plan_id] = encoded
            total += len(encoded)
        idem_encoded = {}
        for key, entry in idempotency.items():
            encoded = json.dumps(entry['acceptance'], sort_keys=True, separators=(',', ':'),
                                 ensure_ascii=True)
            idem_encoded[key] = encoded
            total += len(encoded)
        if total > self.max_bytes:
            raise PlanStoreError('plan_store_limit')
        old_plans, old_idem = self._plans, self._idempotency
        for plan_id, encoded in plan_encoded.items():
            old = old_plans.get(plan_id)
            if old is None or json.dumps(old, sort_keys=True, separators=(',', ':'),
                                         ensure_ascii=True) != encoded:
                conn.execute(
                    'INSERT INTO pim_plans(plan_id, plan_json, created_at) VALUES(?, ?, ?) '
                    'ON CONFLICT(plan_id) DO UPDATE SET plan_json=excluded.plan_json, '
                    'created_at=excluded.created_at',
                    (plan_id, encoded, plans[plan_id].get('created_at', 0)),
                )
        for plan_id in old_plans:
            if plan_id not in plans:
                conn.execute('DELETE FROM pim_plans WHERE plan_id=?', (plan_id,))
        for key, encoded in idem_encoded.items():
            entry = idempotency[key]
            old = old_idem.get(key)
            if (old is None or old.get('request_digest') != entry['request_digest']
                    or json.dumps(old.get('acceptance'), sort_keys=True, separators=(',', ':'),
                                  ensure_ascii=True) != encoded):
                conn.execute(
                    'INSERT INTO pim_idempotency(idempotency_key, request_digest, '
                    'acceptance_json, accepted_at) VALUES(?, ?, ?, ?) '
                    'ON CONFLICT(idempotency_key) DO UPDATE SET '
                    'request_digest=excluded.request_digest, '
                    'acceptance_json=excluded.acceptance_json, '
                    'accepted_at=excluded.accepted_at',
                    (key, entry['request_digest'], encoded,
                     entry['acceptance'].get('accepted_at', 0)),
                )
        for key in old_idem:
            if key not in idempotency:
                conn.execute('DELETE FROM pim_idempotency WHERE idempotency_key=?', (key,))
        ensure_domain_version(conn, 'plans', PLAN_STORE_VERSION)
        bump_revision(conn, 'plans')
        self._plans, self._idempotency = plans, idempotency
        self._read_only = False
        self._unsupported = False
        self._revision = get_revision(conn, 'plans')
