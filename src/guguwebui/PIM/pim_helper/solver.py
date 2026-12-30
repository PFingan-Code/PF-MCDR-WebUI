"""纯版本求解：只交换普通值，不读写文件系统，不依赖 WebUI。"""

import time
from collections.abc import Mapping

from mcdreforged.api.all import Version, VersionRequirement

from .contract import PLUGIN_ID_PATTERN

ENV_DEPENDENCIES = ('python', 'mcdreforged')


class _Budget(Exception):
    def __init__(self, budget, plugin_id=None, chain=None):
        self.budget = budget
        self.plugin_id = plugin_id
        self.chain = list(chain or [])
        super().__init__(budget)


class _Failure(Exception):
    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason.get('code', 'failure'))


def _version(text):
    if not isinstance(text, str) or not text:
        raise ValueError('invalid_version')
    return Version(text, allow_wildcard=False)


def _requirement(text):
    if not isinstance(text, str) or len(text) > 512:
        raise ValueError('invalid_constraint')
    return VersionRequirement(text)


def _accepts(text, version):
    return _requirement(text).accept(version)


def _candidate_list(pid, candidates):
    if callable(candidates):
        items = candidates(pid)
    elif isinstance(candidates, Mapping):
        items = candidates.get(pid, ())
    else:
        items = ()
    return [dict(item) for item in (items or ()) if isinstance(item, Mapping)]


def _installed_rows(installed):
    rows = []
    for raw in installed or ():
        if not isinstance(raw, Mapping):
            continue
        pid = raw.get('plugin_id')
        version = raw.get('version')
        if (not isinstance(pid, str) or not PLUGIN_ID_PATTERN.fullmatch(pid)
                or raw.get('metadata_status', 'ok') != 'ok'
                or not isinstance(version, str) or not version):
            continue
        rows.append(dict(raw))
    return rows


def _active_installed(rows):
    active = {}
    for row in rows:
        if row.get('enabled') is not True:
            continue
        pid = row['plugin_id']
        current = active.get(pid)
        if current is None:
            active[pid] = row
        elif row.get('loaded') is True and current.get('loaded') is not True:
            active[pid] = row
    return active


def _parse_deps(deps):
    if not isinstance(deps, Mapping):
        return {}
    result = {}
    for key, value in deps.items():
        if isinstance(key, str) and isinstance(value, str):
            result[key] = value
    return result


def _constraint_reason(pid, constraints, chain=None, pin=None):
    rows = []
    seen = set()
    if pin is not None:
        rows.append({'required_by': 'request', 'constraint': '==' + pin, 'installed': False})
        seen.add(('request', '==' + pin, False))
    for item in constraints:
        key = (item['required_by'], item['constraint'], bool(item.get('installed')))
        if key in seen:
            continue
        seen.add(key)
        rows.append({'required_by': item['required_by'], 'constraint': item['constraint'],
                     'installed': bool(item.get('installed'))})
    return {'code': 'constraint_conflict', 'plugin_id': pid, 'constraints': rows,
            'chain': list(chain or [pid])}


def _cycle_path(edges, start, goal):
    stack = [(start, [start])]
    seen = set()
    while stack:
        node, path = stack.pop()
        if node == goal:
            return path
        if node in seen:
            continue
        seen.add(node)
        for nxt in sorted(edges.get(node, ())):
            if nxt not in seen:
                stack.append((nxt, path + [nxt]))
    return None


def solve(target_id, target_version=None, candidates=None, installed=None, environment=None, *,
          max_candidates=200, max_nodes=500, max_depth=32, time_budget=1.0,
          clock=time.monotonic, allow_prerelease=False) -> dict:
    if not isinstance(target_id, str) or not PLUGIN_ID_PATTERN.fullmatch(target_id):
        raise ValueError('invalid_plugin_id')
    if target_version is not None:
        _version(target_version)
    if (type(max_candidates) is not int or max_candidates < 0
            or type(max_nodes) is not int or max_nodes < 0
            or type(max_depth) is not int or max_depth < 0
            or (time_budget is not None and time_budget < 0)):
        raise ValueError('invalid_budget')
    env = {str(k): str(v) for k, v in (environment or {}).items()}
    rows = _installed_rows(installed)
    active = _active_installed(rows)

    installed_constraints = {}
    for row in rows:
        deps = row.get('dependencies')
        if not isinstance(deps, Mapping):
            continue
        for dep, constraint in sorted(deps.items()):
            if dep in ENV_DEPENDENCIES:
                continue
            if not isinstance(dep, str) or not PLUGIN_ID_PATTERN.fullmatch(dep):
                continue
            if not isinstance(constraint, str):
                constraint = ''
            installed_constraints.setdefault(dep, []).append({
                'required_by': row['plugin_id'], 'constraint': constraint,
                'installed': True, 'chain': [row['plugin_id'], dep],
            })

    start_time = clock()
    counters = {'candidates': 0, 'nodes': 0}
    failures = []

    def check_time(chain=None):
        if time_budget is not None and clock() - start_time > time_budget:
            raise _Budget('time', chain=chain)

    def check_env(pid, deps, env_reqs, chain):
        for dep in ENV_DEPENDENCIES:
            if dep not in deps:
                continue
            constraint = deps[dep]
            try:
                requirement = _requirement(constraint)
            except ValueError:
                raise _Failure({'code': 'invalid_constraint', 'plugin_id': pid,
                                'required_by': pid, 'constraint': constraint,
                                'chain': list(chain)})
            actual = env.get(dep)
            ok = False
            if actual is not None:
                try:
                    ok = requirement.accept(actual)
                except ValueError:
                    ok = False
            if not ok:
                raise _Failure({'code': 'environment_unsatisfied', 'plugin_id': pid,
                                'required_by': pid, 'dependency': dep, 'constraint': constraint,
                                'actual': actual, 'chain': list(chain)})
            env_reqs.append({'dependency': dep, 'constraint': constraint, 'required_by': pid,
                             'actual': actual})

    def combined(pid, reqs, changed):
        items = []
        for req in reqs:
            if req['dep'] != pid:
                continue
            items.append({'required_by': req['required_by'], 'constraint': req['constraint'],
                          'installed': False, 'chain': req.get('chain', [pid])})
        for item in installed_constraints.get(pid, ()):
            if item['required_by'] in changed:
                continue
            items.append(dict(item))
        seen = set()
        result = []
        for item in items:
            key = (item['required_by'], item['constraint'])
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
        return result

    def chain_for(pid, constraints, fallback):
        for item in constraints:
            chain = item.get('chain')
            if chain and chain[-1] == pid and not item.get('installed'):
                return list(chain)
        for item in constraints:
            chain = item.get('chain')
            if chain:
                return list(chain)
        return list(fallback)

    def validate_assigned(assigned, reqs, changed, pin):
        for pid in sorted(assigned):
            choice = assigned[pid]
            try:
                version = _version(choice['version'])
            except ValueError:
                return {'code': 'constraint_conflict', 'plugin_id': pid,
                        'constraints': [], 'chain': [pid]}
            constraints = combined(pid, reqs, changed)
            for item in constraints:
                try:
                    ok = _accepts(item['constraint'], version)
                except ValueError:
                    return {'code': 'invalid_constraint', 'plugin_id': pid,
                            'required_by': item['required_by'], 'constraint': item['constraint'],
                            'chain': list(item.get('chain', [pid]))}
                if not ok:
                    return _constraint_reason(pid, constraints, chain_for(pid, constraints, [pid]),
                                              pin if pid == target_id else None)
        return None

    def search(assigned, edges, reqs, env_reqs, changed, depths):
        check_time()
        pending = []
        seen = set()
        for req in reqs:
            pid = req['dep']
            if pid in assigned or pid in seen:
                continue
            seen.add(pid)
            pending.append(pid)
        if not pending:
            return assigned, edges, reqs, env_reqs

        pid = pending[0]
        pid_reqs = [req for req in reqs if req['dep'] == pid]
        chain = chain_for(pid, combined(pid, reqs, changed), [pid])
        depth = min(req.get('depth', 0) for req in pid_reqs)
        if depth > max_depth:
            raise _Budget('depth', plugin_id=pid, chain=chain)

        constraints = combined(pid, reqs, changed)
        parsed_constraints = []
        for item in constraints:
            try:
                parsed_constraints.append((item, _requirement(item['constraint'])))
            except ValueError:
                raise _Failure({'code': 'invalid_constraint', 'plugin_id': pid,
                                'required_by': item['required_by'], 'constraint': item['constraint'],
                                'chain': list(item.get('chain', [pid]))})

        active_row = active.get(pid)
        options = []
        if active_row is not None:
            keep_version = active_row['version']
            keep_ok = True
            if pid == target_id and target_version is not None and keep_version != target_version:
                keep_ok = False
            if keep_ok:
                try:
                    parsed = _version(keep_version)
                    for _, requirement in parsed_constraints:
                        if not requirement.accept(parsed):
                            keep_ok = False
                            break
                except ValueError:
                    keep_ok = False
            if keep_ok:
                options.append(('keep', active_row, active_row))

        candidate_items = _candidate_list(pid, candidates)
        eligible = []
        for item in candidate_items:
            version = item.get('version')
            if not isinstance(version, str):
                continue
            if item.get('compatible') is False:
                continue
            prerelease = item.get('prerelease') is True
            if prerelease and not allow_prerelease and not (
                pid == target_id and target_version is not None and version == target_version
            ):
                continue
            if pid == target_id and target_version is not None and version != target_version:
                continue
            try:
                parsed = _version(version)
            except ValueError:
                continue
            if all(requirement.accept(parsed) for _, requirement in parsed_constraints):
                eligible.append((parsed, item))
        eligible.sort(key=lambda pair: pair[0], reverse=True)
        for _, item in eligible:
            options.append(('candidate', item, active_row))

        if not options:
            check_time(chain)
            if active_row is None and not candidate_items:
                reason = {'code': 'missing_dependency', 'plugin_id': pid,
                          'required_by': pid_reqs[0].get('required_by', 'request'), 'chain': chain}
            else:
                reason = _constraint_reason(pid, constraints, chain,
                                            target_version if pid == target_id else None)
            failures.append(reason)
            return None

        for kind, option, row in options:
            check_time(chain)
            counters['nodes'] += 1
            if counters['nodes'] > max_nodes:
                raise _Budget('nodes', plugin_id=pid, chain=chain)
            if kind == 'candidate':
                counters['candidates'] += 1
                if counters['candidates'] > max_candidates:
                    raise _Budget('candidates', plugin_id=pid, chain=chain)
            new_assigned = dict(assigned)
            new_edges = {key: set(value) for key, value in edges.items()}
            new_reqs = [dict(req) for req in reqs]
            new_env = list(env_reqs)
            new_changed = set(changed)
            try:
                if kind == 'keep':
                    deps = _parse_deps(option.get('dependencies'))
                    new_assigned[pid] = {'kind': 'keep', 'version': option['version'], 'row': option}
                    new_edges.setdefault(pid, set())
                    check_env(pid, deps, new_env, chain)
                    new_dep_keys = []
                    for dep in sorted(deps):
                        if dep in ENV_DEPENDENCIES:
                            continue
                        if not isinstance(dep, str) or not PLUGIN_ID_PATTERN.fullmatch(dep):
                            raise _Failure({'code': 'invalid_constraint', 'plugin_id': pid,
                                            'required_by': pid, 'constraint': str(dep),
                                            'chain': chain})
                        new_dep_keys.append(dep)
                        new_reqs.append({
                            'dep': dep, 'constraint': deps[dep], 'required_by': pid,
                            'origin': 'keep:' + pid, 'installed': False,
                            'chain': chain + [dep], 'depth': depth + 1,
                        })
                else:
                    deps = _parse_deps(option.get('dependencies'))
                    new_assigned[pid] = {'kind': 'candidate', 'version': option['version'],
                                         'candidate': option, 'installed': row}
                    new_changed.add(pid)
                    new_edges[pid] = set()
                    new_dep_keys = []
                    for dep in sorted(deps):
                        if dep in ENV_DEPENDENCIES:
                            continue
                        if not isinstance(dep, str) or not PLUGIN_ID_PATTERN.fullmatch(dep):
                            raise _Failure({'code': 'invalid_constraint', 'plugin_id': pid,
                                            'required_by': pid, 'constraint': str(dep),
                                            'chain': chain})
                        new_dep_keys.append(dep)
                        new_edges[pid].add(dep)
                        new_reqs.append({
                            'dep': dep, 'constraint': deps[dep], 'required_by': pid,
                            'origin': 'candidate:' + pid, 'installed': False,
                            'chain': chain + [dep], 'depth': depth + 1,
                        })
                    for dep in new_dep_keys:
                        if dep == pid:
                            raise _Failure({'code': 'dependency_cycle', 'plugin_id': pid,
                                            'chain': [pid, pid]})
                        path = _cycle_path(new_edges, dep, pid)
                        if path is not None:
                            raise _Failure({'code': 'dependency_cycle', 'plugin_id': pid,
                                            'chain': [pid] + path})
                    check_env(pid, deps, new_env, chain)
                    if depth + 1 > max_depth and new_dep_keys:
                        raise _Budget('depth', plugin_id=pid, chain=chain + [new_dep_keys[0]])
                invalid = validate_assigned(new_assigned, new_reqs, new_changed,
                                            target_version)
                if invalid is not None:
                    failures.append(invalid)
                    continue
                new_depths = dict(depths)
                for dep in new_dep_keys:
                    new_depths[dep] = min(new_depths.get(dep, depth + 1), depth + 1)
                result = search(new_assigned, new_edges, new_reqs, new_env, new_changed, new_depths)
                if result is not None:
                    return result
            except _Failure as failure:
                failures.append(failure.reason)

    base_reqs = [{'dep': target_id, 'constraint': '', 'required_by': 'request',
                  'origin': 'request', 'installed': False, 'chain': [target_id], 'depth': 0}]
    try:
        result = search({}, {}, base_reqs, [], set(), {})
    except _Budget as budget:
        return {'ok': False, 'steps': [], 'order': [], 'environment': [],
                'blocked': [{'code': 'budget_exhausted', 'budget': budget.budget,
                             'plugin_id': budget.plugin_id, 'chain': budget.chain}]}
    if result is None:
        reason = failures[-1] if failures else {'code': 'missing_dependency', 'plugin_id': target_id,
                                                 'required_by': 'request', 'chain': [target_id]}
        return {'ok': False, 'steps': [], 'order': [], 'environment': [], 'blocked': [reason]}

    assigned, edges, reqs, env_reqs = result
    order = []
    visited = set()

    def visit(pid):
        if pid in visited or pid not in assigned:
            return
        visited.add(pid)
        choice = assigned[pid]
        if choice['kind'] == 'keep':
            deps = _parse_deps(choice['row'].get('dependencies'))
        else:
            deps = _parse_deps(choice['candidate'].get('dependencies'))
        for dep in sorted(deps):
            if dep in assigned:
                visit(dep)
        order.append(pid)

    visit(target_id)
    steps = []
    for pid in order:
        choice = assigned[pid]
        if choice['kind'] == 'keep':
            row = choice['row']
            deps = _parse_deps(row.get('dependencies'))
            steps.append({
                'plugin_id': pid, 'action': 'keep', 'from_version': row['version'],
                'version': row['version'], 'repo_id': row.get('repo_id'),
                'sha256': None, 'size': None, 'resolution_error': None,
                'fingerprint': row.get('fingerprint'), 'dependencies': deps,
            })
        else:
            candidate = choice['candidate']
            row = choice['installed']
            deps = _parse_deps(candidate.get('dependencies'))
            installed_version = row.get('version') if row else None
            if installed_version is None:
                action = 'install'
            else:
                try:
                    action = ('update' if _version(choice['version']) > _version(installed_version)
                              else 'downgrade' if _version(choice['version']) < _version(installed_version)
                              else 'update')
                except ValueError:
                    action = 'update'
            steps.append({
                'plugin_id': pid, 'action': action, 'from_version': installed_version,
                'version': choice['version'], 'repo_id': candidate.get('repo_id'),
                'sha256': candidate.get('sha256'), 'size': candidate.get('size'),
                'resolution_error': candidate.get('resolution_error'),
                'fingerprint': row.get('fingerprint') if row else None,
                'dependencies': deps,
            })
    return {'ok': True, 'steps': steps, 'order': order, 'environment': env_reqs, 'blocked': []}
