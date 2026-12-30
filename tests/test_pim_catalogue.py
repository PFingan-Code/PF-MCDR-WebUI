"""M3 离线候选、来源与缓存；不连真实仓库。"""

import json
import lzma

import pytest

from guguwebui.PIM.pim_helper.catalogue import CatalogueCache, CatalogueError


def catalogue(index=1, latest='2.0.0'):
    releases = [{
        'tag_name': 'v' + version, 'prerelease': 'beta' in version,
        'meta': {'id': 'demo', 'version': version, 'dependencies': {'lib': constraint}},
        'asset': {'name': 'demo.mcdr', 'size': 123, 'hash_sha256': 'a' * 64,
                  'browser_download_url': 'https://example.invalid/demo.mcdr'},
    } for version, constraint in [('1.0.0', '<2'), ('2.0.0', '>=2'), ('3.0.0-beta', '>=3')]]
    release = {'id': 'demo', 'releases': releases}
    if index is not None:
        release['latest_version_index'] = index
    if latest is not None:
        release['latest_version'] = latest
    return json.dumps({'plugins': {'demo': {'release': release}}}).encode()


def test_source_bound_selection_and_xz():
    cache = CatalogueCache()
    cache.replace('official', lzma.compress(catalogue()))
    cache.replace('custom', b'[{"id":"demo","version":"9.1.0"}]')
    latest = cache.select('official', 'demo')
    assert latest.repo_id == 'official' and latest.version == '2.0.0' and latest.tag == 'v2.0.0'
    assert latest.sha256 == 'a' * 64 and latest.size == 123 and latest.asset_name == 'demo.mcdr'
    assert dict(latest.dependencies) == {'lib': '>=2'}
    assert dict(cache.select('official', 'demo', '1.0.0').dependencies) == {'lib': '<2'}
    assert cache.select('official', 'demo', '3.0.0-beta').prerelease
    assert cache.select('custom', 'demo').version == '9.1.0'
    assert cache.select('custom', 'demo', '1.0.0') is None
    assert cache.select('custom', 'absent') is None
    with pytest.raises(CatalogueError, match='source_unavailable'):
        cache.select('unknown', 'demo')


def test_missing_latest_uses_mcdr_version_order_without_prereleases():
    cache = CatalogueCache()
    cache.replace('official', catalogue(None, None))
    assert cache.select('official', 'demo').version == '2.0.0'
    cache.replace('official', b'[{"id":"demo","version":"1.10"},{"id":"demo","version":"1.9"}]')
    assert cache.select('official', 'demo').version == '1.10'
    cache.replace('official', catalogue(2, '3.0.0-beta'))
    assert cache.select('official', 'demo').version == '2.0.0'


@pytest.mark.parametrize('invalid', [catalogue(0), catalogue(99), catalogue(-1), catalogue(True),
    catalogue(None, 'missing'), b'{', b'{}', b'[{"id":"demo","version":"invalid"}]',
    lzma.compress(catalogue())[:-3], lzma.compress(catalogue()) + b'other',
    catalogue().replace(b'"size": 123', b'"size": -1'), catalogue().replace(b'a' * 64, b'bad')])
def test_corrupt_catalogue_cannot_replace_good_cache(invalid):
    cache = CatalogueCache()
    cache.replace('pf', catalogue())
    with pytest.raises(CatalogueError):
        cache.replace('pf', invalid)
    assert cache.select('pf', 'demo').version == '2.0.0'


def test_catalogue_resource_limits():
    cache = CatalogueCache(max_input=512, max_output=1024, max_releases=1)
    for invalid in [b' ' * 513, lzma.compress(b' ' * 1025), b'[{"id":"a","version":"1"},{"id":"b","version":"1"}]']:
        with pytest.raises(CatalogueError, match='limit'):
            cache.replace('test', invalid)
    cache.replace('test', b'[]')
    assert cache.select('test', 'demo') is None


def test_duplicate_version_is_excluded_without_breaking_the_whole_source():
    payload = json.dumps({'plugins': {'demo': {'release': {
        'latest_version': '2.0', 'latest_version_index': 0, 'releases': [
            {'meta': {'id': 'demo', 'version': '2.0'}},
            {'meta': {'id': 'demo', 'version': '1.0'}, 'asset': {'hash_sha256': 'a' * 64}},
            {'meta': {'id': 'demo', 'version': '1.0'}, 'asset': {'hash_sha256': 'b' * 64}},
        ]}}}}).encode()
    cache = CatalogueCache()
    cache.replace('official', payload)
    assert cache.select('official', 'demo').version == '2.0'
    assert cache.select('official', 'demo', '1.0') is None
    assert cache.select('official', 'demo', '2.0').version == '2.0'

    ambiguous_latest = json.dumps({'plugins': {'demo': {'release': {
        'latest_version': '1.0', 'releases': [
            {'meta': {'id': 'demo', 'version': '1.0'}, 'asset': {'hash_sha256': 'a' * 64}},
            {'meta': {'id': 'demo', 'version': '1.0'}, 'asset': {'hash_sha256': 'b' * 64}},
            {'meta': {'id': 'demo', 'version': '0.9'}},
        ]}}}}).encode()
    cache.replace('official', ambiguous_latest)
    assert cache.select('official', 'demo').version == '0.9'
    assert cache.select('official', 'demo', '1.0') is None
