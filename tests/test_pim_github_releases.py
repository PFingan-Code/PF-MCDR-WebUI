"""GitHub Release 解析与缓存：全部离线夹具，不访问真实 GitHub。"""

import json
import sqlite3

import pytest

from guguwebui.PIM.pim_helper.github_releases import (
    GitHubReleaseError,
    GitHubReleaseResolver,
    is_github_repository_url,
    parse_repository_url,
    parse_releases,
)
from guguwebui.PIM.pim_helper.repositories import RepositoryStore
from guguwebui.PIM.pim_helper.state_db import database_path
from guguwebui.PIM.pim_helper.transport import ResponseStatusError
from guguwebui.constant import MCDR_OFFICIAL_CATALOGUE_URL, PF_PLUGIN_CATALOGUE_URL

ENV = {'mcdreforged': '2.15.7', 'python': '3.14.7'}
REPO_URL = 'https://github.com/PFingan-Code/pf_demo'
API_URL = 'https://api.github.com/repos/PFingan-Code/pf_demo/releases?per_page=100'
SHA = 'a' * 64


class Clock:
    def __init__(self, value=1000):
        self.value = value

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += seconds


def release(tag='v1.2.0', assets=None, *, draft=False, prerelease=False):
    return {'tag_name': tag, 'draft': draft, 'prerelease': prerelease,
            'assets': list(assets or [])}


def asset(name='pf_demo-v1.2.0.mcdr', size=123, digest='sha256:' + SHA):
    row = {'name': name, 'size': size,
           'browser_download_url': 'https://github.com/PFingan-Code/pf_demo/releases/download/v1.2.0/' + name}
    if digest is not None:
        row['digest'] = digest
    return row


def payload(*releases):
    return json.dumps(list(releases)).encode()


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


def make_resolver(tmp_path, responses, clock=None, **kwargs):
    calls = []
    queue = list(responses)

    def fetch(url, limit):
        calls.append(url)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, BaseException):
            raise item
        return item

    resolver = GitHubReleaseResolver(tmp_path / 'cache' / 'github', fetch=fetch,
                                     clock=clock or Clock(), **kwargs)
    return resolver, calls


@pytest.mark.parametrize('url', [
    'https://github.com/owner/repo', 'https://github.com/PFingan-Code/PF-GUGUBot',
    'https://github.com/a/b.c-d_e',
])
def test_repository_url_accepts_only_github_owner_repo(url):
    assert is_github_repository_url(url) is True
    assert len(parse_repository_url(url)) == 2


@pytest.mark.parametrize('url', [
    'http://github.com/owner/repo', 'https://github.com/owner/repo/',
    'https://github.com/owner/repo/releases', 'https://github.com/owner/repo?x=1',
    'https://github.com/owner', 'https://github.com/owner/repo#x',
    'https://user@github.com/owner/repo', 'https://github.com/owner/..',
    'https://gitlab.com/owner/repo', 'https://github.com/owner/repo.git/extra',
    'https://github.com//repo', 'not a url', None, 123,
])
def test_repository_url_rejects_everything_else(url):
    assert is_github_repository_url(url) is False
    with pytest.raises(GitHubReleaseError) as info:
        parse_repository_url(url)
    assert info.value.code == 'github_repo_invalid'


def test_resolver_matches_tag_selects_single_package_asset_and_caches(tmp_path):
    clock = Clock()
    body = payload(
        release('v1.1.0', [asset('old.mcdr')]),
        release('v1.2.0', [asset('README.md', 10, None), asset('pf_demo-v1.2.0.mcdr', 321)]),
        release('v1.2.0', [asset('draft.mcdr')], draft=True),
    )
    resolver, calls = make_resolver(tmp_path, [body], clock)
    result = resolver.resolve(REPO_URL, '1.2.0')
    assert result == {
        'owner': 'PFingan-Code', 'repo': 'pf_demo', 'version': '1.2.0', 'tag': 'v1.2.0',
        'asset_name': 'pf_demo-v1.2.0.mcdr', 'sha256': SHA, 'size': 321,
        'download_url': 'https://github.com/PFingan-Code/pf_demo/releases/download/v1.2.0/pf_demo-v1.2.0.mcdr',
    }
    assert calls == [API_URL]
    assert sqlite_count(tmp_path, 'pim_github_cache') == 1
    assert not list((tmp_path / 'cache' / 'github').glob('*.json'))
    assert resolver.resolve(REPO_URL, '1.2.0') == result
    assert calls == [API_URL]
    clock.advance(6 * 3600)
    assert resolver.resolve(REPO_URL, '1.2.0') == result
    assert calls == [API_URL, API_URL]


def test_resolver_accepts_exact_tag_without_v_prefix():
    result = parse_releases(payload(release('1.2.0', [asset()])), 'owner', 'repo', '1.2.0')
    assert result['tag'] == '1.2.0'
    assert result['download_url'] == 'https://github.com/owner/repo/releases/download/1.2.0/pf_demo-v1.2.0.mcdr'


@pytest.mark.parametrize('releases,code', [
    ([release('v9.9.9', [asset()])], 'github_release_not_found'),
    ([], 'github_release_not_found'),
    ([release('v1.2.0', [asset()]), release('1.2.0', [asset()])], 'github_release_ambiguous'),
    ([release('v1.2.0', [])], 'github_asset_not_found'),
    ([release('v1.2.0', [asset('notes.txt', 10, None)])], 'github_asset_not_found'),
    ([release('v1.2.0', [asset('a.mcdr'), asset('b.zip')])], 'github_asset_ambiguous'),
    ([release('v1.2.0', [asset(digest=None)])], 'github_digest_missing'),
    ([release('v1.2.0', [asset(digest='md5:abc')])], 'github_digest_missing'),
    ([release('v1.2.0', [asset(size=-1)])], 'github_unavailable'),
    ([release('v1.2.0', [asset(size='big')])], 'github_unavailable'),
    ([release('v1.2.0', [asset(name='bad/name.mcdr')])], 'github_asset_not_found'),
])
def test_release_matching_is_explicit_and_never_guesses(releases, code):
    with pytest.raises(GitHubReleaseError) as info:
        parse_releases(payload(*releases), 'owner', 'repo', '1.2.0')
    assert info.value.code == code


def test_invalid_api_payload_maps_to_unavailable():
    for bad in (b'{', b'{}', b'[1]', b'x' * (2 << 20) + b' '):
        with pytest.raises(GitHubReleaseError) as info:
            parse_releases(bad, 'owner', 'repo', '1.2.0')
        assert info.value.code == 'github_unavailable'


def test_negative_cache_avoids_repeated_requests_and_expires(tmp_path):
    clock = Clock()
    body = payload(release('v9.9.9', [asset()]))
    resolver, calls = make_resolver(tmp_path, [body], clock)
    with pytest.raises(GitHubReleaseError) as info:
        resolver.resolve(REPO_URL, '1.2.0')
    assert info.value.code == 'github_release_not_found'
    with pytest.raises(GitHubReleaseError) as info:
        resolver.resolve(REPO_URL, '1.2.0')
    assert info.value.code == 'github_release_not_found'
    assert calls == [API_URL]
    clock.advance(601)
    with pytest.raises(GitHubReleaseError):
        resolver.resolve(REPO_URL, '1.2.0')
    assert calls == [API_URL, API_URL]


@pytest.mark.parametrize('status', [403, 429])
def test_rate_limit_is_structured_cached_and_uses_stale_positive(tmp_path, status):
    clock = Clock()
    body = payload(release('v1.2.0', [asset()]))
    resolver, calls = make_resolver(
        tmp_path, [body, ResponseStatusError(status, {'x-ratelimit-remaining': '0'})], clock)
    first = resolver.resolve(REPO_URL, '1.2.0')
    clock.advance(6 * 3600)
    assert resolver.resolve(REPO_URL, '1.2.0') == first
    assert calls == [API_URL, API_URL]

    # 无旧缓存时返回结构化限流错误并短时负缓存。
    fresh_dir = tmp_path / 'fresh'
    limited, limited_calls = make_resolver(
        fresh_dir, [ResponseStatusError(status, {'x-ratelimit-remaining': '0'})], clock)
    with pytest.raises(GitHubReleaseError) as info:
        limited.resolve(REPO_URL, '1.2.0')
    assert info.value.code == 'github_rate_limited'
    with pytest.raises(GitHubReleaseError) as info:
        limited.resolve(REPO_URL, '1.2.0')
    assert info.value.code == 'github_rate_limited'
    assert limited_calls == [API_URL]
    clock.advance(301)
    with pytest.raises(GitHubReleaseError):
        limited.resolve(REPO_URL, '1.2.0')
    assert limited_calls == [API_URL, API_URL]


def test_timeout_and_server_errors_use_stale_cache_but_definitive_errors_do_not(tmp_path):
    clock = Clock()
    body = payload(release('v1.2.0', [asset()]))
    resolver, calls = make_resolver(tmp_path, [body, TimeoutError('slow')], clock)
    first = resolver.resolve(REPO_URL, '1.2.0')
    clock.advance(6 * 3600)
    assert resolver.resolve(REPO_URL, '1.2.0') == first

    clock.advance(6 * 3600)
    resolver2, calls2 = make_resolver(
        tmp_path / 'other', [body, ResponseStatusError(500)], clock)
    resolver2.resolve(REPO_URL, '1.2.0')
    clock.advance(6 * 3600)
    assert resolver2.resolve(REPO_URL, '1.2.0')['sha256'] == SHA
    assert calls2 == [API_URL, API_URL]

    # 明确的“找不到/多附件”不返回过期旧结果。
    definitive_dir = tmp_path / 'definitive'
    definitive, _ = make_resolver(
        definitive_dir, [body, payload(release('v9.9.9', [asset()]))], clock)
    definitive.resolve(REPO_URL, '1.2.0')
    clock.advance(6 * 3600)
    with pytest.raises(GitHubReleaseError) as info:
        definitive.resolve(REPO_URL, '1.2.0')
    assert info.value.code == 'github_release_not_found'


def test_corrupt_or_tampered_cache_is_ignored_and_rebuilt(tmp_path):
    clock = Clock()
    body = payload(release('v1.2.0', [asset()]))
    resolver, calls = make_resolver(tmp_path, [body], clock)
    expected = resolver.resolve(REPO_URL, '1.2.0')
    key = 'pfingan-code/pf_demo@1.2.0'
    sqlite_exec(tmp_path, "UPDATE pim_github_cache SET result_json='{' WHERE cache_key=?", (key,))
    assert resolver.resolve(REPO_URL, '1.2.0') == expected
    assert calls == [API_URL, API_URL]
    entry = json.loads(sqlite_value(
        tmp_path, 'SELECT result_json FROM pim_github_cache WHERE cache_key=?', (key,)))
    entry['download_url'] = 'https://evil.example/file'
    sqlite_exec(tmp_path, 'UPDATE pim_github_cache SET result_json=? WHERE cache_key=?',
                (json.dumps(entry), key))
    assert resolver.resolve(REPO_URL, '1.2.0') == expected
    assert calls == [API_URL, API_URL, API_URL]


def test_cache_entries_are_bounded_and_keyed_case_insensitively(tmp_path):
    clock = Clock()
    bodies = {
        'https://api.github.com/repos/Owner/A/releases?per_page=100': payload(release('v1.0.0', [asset('a.mcdr')])),
        'https://api.github.com/repos/Owner/B/releases?per_page=100': payload(release('v1.0.0', [asset('b.mcdr')])),
    }
    calls = []

    def fetch(url, limit):
        calls.append(url)
        return bodies[url]

    resolver = GitHubReleaseResolver(tmp_path / 'cache' / 'github', fetch=fetch, clock=clock, max_entries=1)
    resolver.resolve('https://github.com/Owner/A', '1.0.0')
    resolver.resolve('https://github.com/Owner/B', '1.0.0')
    assert sqlite_count(tmp_path, 'pim_github_cache') == 1
    assert sqlite_value(tmp_path, 'SELECT cache_key FROM pim_github_cache') == 'owner/b@1.0.0'
    assert not list((tmp_path / 'cache' / 'github').glob('*.json'))
    resolver.resolve('https://github.com/OWNER/B', '1.0.0')
    assert calls == [
        'https://api.github.com/repos/Owner/A/releases?per_page=100',
        'https://api.github.com/repos/Owner/B/releases?per_page=100',
    ]


def test_pf_catalogue_projection_marks_resolvable_without_network(tmp_path):
    pf_rows = [
        {'id': 'pf_demo', 'name': 'PF Demo', 'version': '1.2.0', 'latest_version': '1.2.0',
         'dependencies': {}, 'repository_url': REPO_URL},
        {'id': 'plain_demo', 'name': 'Plain Demo', 'version': '1.0.0', 'latest_version': '1.0.0',
         'dependencies': {}, 'repository_url': 'https://gitlab.com/owner/repo'},
        {'id': 'no_repo', 'name': 'No Repo', 'version': '1.0.0', 'latest_version': '1.0.0',
         'dependencies': {}},
    ]
    pf_payload = json.dumps(pf_rows).encode()
    calls = []

    def fetch(url, limit):
        calls.append(url)
        if url == PF_PLUGIN_CATALOGUE_URL:
            return pf_payload
        if url == MCDR_OFFICIAL_CATALOGUE_URL:
            return b'[]'
        raise AssertionError(url)

    def github_fetch(url, limit):
        raise AssertionError('read-only catalogue projection must not call GitHub')

    store = RepositoryStore(tmp_path, ENV, fetch=fetch, github_fetch=github_fetch)
    repos = store.list_repositories()['items']
    assert [(row['repo_id'], row['allow_install']) for row in repos] == [
        ('official', True), ('pf', True)]
    search = store.search('pf', 'demo')
    assert {item['plugin_id'] for item in search['items']} == {'pf_demo', 'plain_demo'}
    versions = store.versions('pf', 'pf_demo')['items']
    assert versions == [{'plugin_id': 'pf_demo', 'version': '1.2.0', 'prerelease': False,
                         'compatible': True, 'has_digest': False, 'digest_resolvable': True,
                         'size': None, 'tag_name': '1.2.0', 'released_at': None,
                         'download_url': '', 'download_count': 0, 'description': ''}]
    assert store.versions('pf', 'plain_demo')['items'][0]['digest_resolvable'] is False
    assert store.versions('pf', 'no_repo')['items'][0]['digest_resolvable'] is False
    candidates = store.candidates('pf', 'pf_demo')['items']
    assert candidates[0]['sha256'] is None and candidates[0]['repository_url'] == REPO_URL
    assert calls == [PF_PLUGIN_CATALOGUE_URL]
