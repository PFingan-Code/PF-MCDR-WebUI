"""M4 纯版本求解：不读写现场，只用普通值验证约束、顺序与预算。"""

import pytest

from guguwebui.PIM.pim_helper.solver import solve

ENV = {'python': '3.14.7', 'mcdreforged': '2.15.7'}
SHA = 'a' * 64


def cand(plugin_id, version, deps=None, *, repo_id='official', prerelease=False, compatible=True,
         sha256=SHA, size=10):
    return {'repo_id': repo_id, 'plugin_id': plugin_id, 'version': version,
            'dependencies': dict(deps or {}), 'prerelease': prerelease,
            'compatible': compatible, 'sha256': sha256, 'size': size}


def installed(plugin_id, version, deps=None, *, loaded=True, enabled=True, fingerprint='b' * 64):
    return {'plugin_id': plugin_id, 'version': version, 'loaded': loaded, 'enabled': enabled,
            'metadata_status': 'ok', 'format': 'solo', 'directory_index': 0,
            'fingerprint': fingerprint, 'repo_id': None, 'duplicate': False,
            'dependencies': dict(deps or {})}


def test_transitive_diamond_order_and_installed_reverse_constraints():
    candidates = {
        'app': [cand('app', '1.0', {'lib': '>=1'})],
        'lib': [cand('lib', '2.0', {'base': '>=2'}), cand('lib', '1.2', {'base': '>=2'})],
        'base': [cand('base', '2.1'), cand('base', '1.0')],
    }
    result = solve('app', None, candidates, [], ENV)
    assert result['ok'] and result['order'] == ['base', 'lib', 'app']
    assert [(s['plugin_id'], s['version']) for s in result['steps']] == [
        ('base', '2.1'), ('lib', '2.0'), ('app', '1.0')]
    assert all(s['action'] == 'install' for s in result['steps'])

    reverse = [installed('other', '1.0', {'lib': '<2'})]
    result = solve('app', None, candidates, reverse, ENV)
    assert result['ok'] and result['order'] == ['base', 'lib', 'app']
    assert next(s for s in result['steps'] if s['plugin_id'] == 'lib')['version'] == '1.2'
    assert all(s['action'] == 'install' for s in result['steps'] if s['plugin_id'] != 'other')


def test_prefers_existing_satisfying_versions_and_explicit_target_version():
    candidates = {
        'app': [cand('app', '1.0', {'base': '>=2'})],
        'base': [cand('base', '3.0'), cand('base', '2.0')],
    }
    existing = [installed('base', '2.0')]
    result = solve('app', None, candidates, existing, ENV)
    assert result['ok']
    base = next(s for s in result['steps'] if s['plugin_id'] == 'base')
    assert base['action'] == 'keep' and base['version'] == '2.0'
    assert next(s for s in result['steps'] if s['plugin_id'] == 'app')['action'] == 'install'
    assert result['order'] == ['base', 'app']

    updated = solve('app', '1.0', candidates, existing + [installed('app', '0.9', {'base': '>=2'})], ENV)
    assert updated['ok']
    app = next(s for s in updated['steps'] if s['plugin_id'] == 'app')
    assert app['action'] == 'update' and app['from_version'] == '0.9' and app['version'] == '1.0'


def test_conflict_points_to_constraints_instead_of_latest():
    candidates = {
        'alpha': [cand('alpha', '1.0', {'beta': '<2'})],
        'beta': [cand('beta', '2.0'), cand('beta', '1.5')],
    }
    reverse = [installed('gamma', '1.0', {'beta': '>=2'})]
    result = solve('alpha', None, candidates, reverse, ENV)
    assert not result['ok'] and result['steps'] == []
    reason, = result['blocked']
    assert reason['code'] == 'constraint_conflict' and reason['plugin_id'] == 'beta'
    pairs = {(item['required_by'], item['constraint'], item['installed']) for item in reason['constraints']}
    assert ('alpha', '<2', False) in pairs and ('gamma', '>=2', True) in pairs
    assert reason['chain'] == ['alpha', 'beta']

    diamond = {
        'app': [cand('app', '1.0', {'left': '', 'right': ''})],
        'left': [cand('left', '1.0', {'base': '<2'})],
        'right': [cand('right', '1.0', {'base': '>=2'})],
        'base': [cand('base', '2.0'), cand('base', '1.5')],
    }
    result = solve('app', None, diamond, [], ENV)
    reason, = result['blocked']
    assert reason['code'] == 'constraint_conflict' and reason['plugin_id'] == 'base'
    pairs = {(item['required_by'], item['constraint']) for item in reason['constraints']}
    assert {('left', '<2'), ('right', '>=2')} <= pairs


def test_cycle_missing_and_invalid_constraint_are_explained():
    cycle = {
        'x': [cand('x', '1.0', {'y': ''})],
        'y': [cand('y', '1.0', {'x': ''})],
    }
    result = solve('x', None, cycle, [], ENV)
    reason, = result['blocked']
    assert reason['code'] == 'dependency_cycle'
    assert reason['chain'][0] == reason['chain'][-1] and {'x', 'y'} <= set(reason['chain'])

    missing = solve('app', None, {'app': [cand('app', '1.0', {'ghost': ''})]}, [], ENV)
    reason, = missing['blocked']
    assert reason['code'] == 'missing_dependency' and reason['plugin_id'] == 'ghost'
    assert reason['chain'] == ['app', 'ghost']

    invalid = solve('app', None, {'app': [cand('app', '1.0', {'lib': '>=bad'})]}, [], ENV)
    reason, = invalid['blocked']
    assert reason['code'] == 'invalid_constraint'
    assert reason['constraint'] == '>=bad'


def test_environment_requirements_are_checked_and_reported():
    candidates = {'app': [cand('app', '1.0', {'mcdreforged': '>=99'})]}
    result = solve('app', None, candidates, [], ENV)
    reason, = result['blocked']
    assert reason['code'] == 'environment_unsatisfied'
    assert reason['dependency'] == 'mcdreforged' and reason['required_by'] == 'app'
    assert reason['constraint'] == '>=99' and reason['actual'] == '2.15.7'

    ok_candidates = {'app': [cand('app', '1.0', {'mcdreforged': '>=2.3', 'python': '>=3.10'})]}
    ok = solve('app', None, ok_candidates, [], ENV)
    assert ok['ok']
    assert {(item['dependency'], item['required_by']) for item in ok['environment']} == {
        ('mcdreforged', 'app'), ('python', 'app')}


def test_budgets_stop_solver_with_structured_reason():
    two = {
        'app': [cand('app', '1.0', {'ghost': ''}), cand('app', '0.9')],
    }
    result = solve('app', None, two, [], ENV, max_candidates=1)
    reason, = result['blocked']
    assert reason['code'] == 'budget_exhausted' and reason['budget'] == 'candidates'

    chain = {'app': [cand('app', '1.0', {'dep': ''})], 'dep': [cand('dep', '1.0')]}
    result = solve('app', None, chain, [], ENV, max_nodes=1)
    reason, = result['blocked']
    assert reason['code'] == 'budget_exhausted' and reason['budget'] == 'nodes'

    deep = {
        'a': [cand('a', '1.0', {'b': ''})],
        'b': [cand('b', '1.0', {'c': ''})],
        'c': [cand('c', '1.0', {'d': ''})],
        'd': [cand('d', '1.0')],
    }
    result = solve('a', None, deep, [], ENV, max_depth=1)
    reason, = result['blocked']
    assert reason['code'] == 'budget_exhausted' and reason['budget'] == 'depth'

    ticks = iter([0, 1, 2, 3])
    result = solve('a', None, deep, [], ENV, time_budget=0, clock=lambda: next(ticks))
    reason, = result['blocked']
    assert reason['code'] == 'budget_exhausted' and reason['budget'] == 'time'


def test_prerelease_compatibility_and_exact_target_version():
    candidates = {
        'app': [cand('app', '2.0-beta', prerelease=True), cand('app', '1.0'),
                cand('app', '9.0', compatible=False)],
    }
    result = solve('app', None, candidates, [], ENV)
    assert result['ok'] and result['steps'][0]['version'] == '1.0'
    pinned = solve('app', '2.0-beta', candidates, [], ENV)
    assert pinned['ok'] and pinned['steps'][0]['version'] == '2.0-beta'

    only_bad = solve('app', None, {'app': [cand('app', '9.0', compatible=False)]}, [], ENV)
    assert not only_bad['ok'] and only_bad['blocked'][0]['code'] == 'constraint_conflict'


@pytest.mark.parametrize('bad', ['Bad-ID', '', 'a/b'])
def test_invalid_target_is_rejected(bad):
    with pytest.raises(ValueError):
        solve(bad, None, {}, [], ENV)
