"""仓库来源沿用旧版 config.json：顺序、去重、即时重载与缓存隔离。"""

import hashlib
import json
import lzma
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from guguwebui.PIM import PimService
from guguwebui.PIM.pim_helper import repositories as repositories_module
from guguwebui.PIM.pim_helper.repositories import (
    Repository,
    RepositoryStore,
    read_webui_config,
    repository_entries,
    webui_config_path,
)
from guguwebui.PIM.pim_helper.state_db import PimStateError, database_path
from guguwebui.constant import MCDR_OFFICIAL_CATALOGUE_URL, PF_PLUGIN_CATALOGUE_URL

CUSTOM = 'https://catalogue.example/index.json'
CUSTOM_ID = 'custom-' + hashlib.sha256(CUSTOM.encode()).hexdigest()[:12]
INDEX = lzma.compress(json.dumps({'plugins': {
    'demo': {'release': {'latest_version_index': 1, 'latest_version': '2.0', 'releases': [
        {'meta': {'id': 'demo', 'version': '1.0', 'dependencies': {'python': '>=3.10', 'lib': ''}}},
        {'meta': {'id': 'demo', 'version': '2.0', 'dependencies': {'mcdreforged': '>=2.15'}},
         'asset': {'browser_download_url': 'https://asset.example/hidden', 'hash_sha256': 'a' * 64}},
        {'meta': {'id': 'demo', 'version': '3.0', 'dependencies': {'python': '>=99'}}},
        {'meta': {'id': 'demo', 'version': '4.0-beta'}},
    ]}},
    'empty': {'release': {'releases': []}}, 'absent': {'meta': {'id': 'absent'}},
}}).encode())
ENV = {'mcdreforged': '2.15.7', 'python': '3.11'}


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


def write_config(path, repositories=None, official=MCDR_OFFICIAL_CATALOGUE_URL):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        'mcdr_plugins_url': official,
        'repositories': repositories or [],
    }), encoding='utf8')
    return path


def offline(*args):
    raise OSError('internal details must not escape')


def test_repository_entries_follow_old_config_order_and_dedupe():
    entries = repository_entries({})
    assert [e['repo_id'] for e in entries] == ['official', 'pf']
    assert [e['display_name'] for e in entries] == ['MCDReforged', 'PF']
    assert all(e['allow_install'] is True for e in entries)

    entries = repository_entries({
        'mcdr_plugins_url': MCDR_OFFICIAL_CATALOGUE_URL,
        'repositories': [
            {'name': 'Community', 'url': CUSTOM},
            {'name': 'Official again', 'url': MCDR_OFFICIAL_CATALOGUE_URL},
            {'name': 'PF again', 'url': PF_PLUGIN_CATALOGUE_URL},
            {'name': 'Duplicate', 'url': CUSTOM},
            {'name': 'Bad', 'url': 'http://example.org/index.json'},
            {'name': 'No url'},
            'not-a-dict',
        ],
    })
    assert [e['repo_id'] for e in entries] == ['official', 'pf', CUSTOM_ID]
    assert entries[2]['name'] == 'Community' and entries[2]['display_name'] == 'Community'
    assert entries[2]['url'] == CUSTOM and entries[2]['allow_install'] is True
    assert entries[2]['is_official'] is False and entries[2]['is_loose'] is False


def test_store_reads_config_and_reloads_changes(tmp_path):
    config_path = write_config(tmp_path / 'guguwebui' / 'config.json', [
        {'name': 'Community', 'url': CUSTOM},
    ])
    calls = []

    def fetch(url, limit):
        calls.append(url)
        return {
            CUSTOM: b'[{"id":"demo","version":"9"}]',
            MCDR_OFFICIAL_CATALOGUE_URL: INDEX,
            PF_PLUGIN_CATALOGUE_URL: b'[]',
        }[url]

    def loader():
        return read_webui_config(config_path)

    store = RepositoryStore(tmp_path / 'state', ENV, fetch=fetch, config_loader=loader)
    repos = store.list_repositories()['items']
    assert [r['repo_id'] for r in repos] == ['official', 'pf', CUSTOM_ID]
    assert all(r['allow_install'] is True for r in repos)
    assert 'https' not in str(repos) and not calls
    assert store.search('unknown')['error'] == 'repo_not_found' and not calls
    assert store.search('pf')['total'] == 0
    assert store.search(CUSTOM_ID)['items'][0]['latest_version'] == '9'
    assert store.search('official', 'DEMO')['items'][0]['latest_version'] == '2.0'
    assert store.search('official', 'nothing')['total'] == 0
    assert store.versions('pf', 'demo')['error'] == 'plugin_not_found'
    assert store.versions('official', 'absent')['items'] == []
    assert store.versions('official', 'empty')['items'] == []
    assert store.versions(CUSTOM_ID, 'demo', '2.0')['error'] == 'version_not_found'
    assert len(calls) == 3
    cache_dir = tmp_path / 'state' / 'cache'
    assert sqlite_count(tmp_path / 'state', 'pim_catalogue_cache') == 3
    assert not list(cache_dir.glob('*.idx'))
    old_entry = next(e for e in repository_entries(read_webui_config(config_path))
                     if e['repo_id'] == CUSTOM_ID)
    old_key = Repository(old_entry['repo_id'], old_entry['display_name'],
                         old_entry['url'], old_entry['allow_install']).key.hex()

    write_config(config_path, [{'name': 'Community', 'url': 'https://other.example/index'}])
    assert [r['repo_id'] for r in store.list_repositories()['items']][:2] == ['official', 'pf']
    assert sqlite_value(tmp_path / 'state',
                        'SELECT COUNT(*) FROM pim_catalogue_cache WHERE cache_key=?',
                        (old_key,)) == 0
    assert not (cache_dir / (old_key + '.idx')).exists()
    assert not (cache_dir / (old_key + '.lock')).exists()
    changed = RepositoryStore(tmp_path / 'state', ENV, fetch=offline,
                              config_loader=lambda: read_webui_config(config_path))
    new_id = repository_entries(read_webui_config(config_path))[-1]['repo_id']
    assert changed.search(new_id)['error'] == 'source_unavailable'


@pytest.mark.parametrize('content', ['{broken', '[]', '"text"', ''])
def test_invalid_webui_config_is_rejected(tmp_path, content):
    path = tmp_path / 'config.json'
    path.write_text(content, encoding='utf8')
    with pytest.raises(ValueError) as error:
        read_webui_config(path)
    assert str(error.value) == 'repository_config_invalid'
    with pytest.raises(ValueError):
        RepositoryStore(tmp_path / 'state', ENV,
                        fetch=lambda *_: pytest.fail('unexpected network'),
                        config_loader=lambda: read_webui_config(path))


def test_service_reads_config_from_server_data_folder(tmp_path):
    data = tmp_path / 'guguwebui'
    write_config(data / 'config.json', [{'name': 'Community', 'url': CUSTOM}])
    server = SimpleNamespace(
        get_data_folder=lambda: str(data),
        get_plugin_instance=lambda plugin_id: None,
        get_disabled_plugin_list=lambda: [],
        get_unloaded_plugin_list=lambda: [],
    )
    assert webui_config_path(server) == data / 'config.json'
    service = PimService(server, root=tmp_path / 'pim_helper' / 'v2')
    repos = service.list_repositories()
    assert [r['repo_id'] for r in repos['items']] == ['official', 'pf', CUSTOM_ID]
    assert 'https' not in str(repos)

    write_config(data / 'config.json', [{'name': 'Managed', 'url': 'https://managed.example/index'}])
    repos = service.list_repositories()
    assert len(repos['items']) == 3
    assert repos['items'][-1]['name'] == 'Managed'

    (data / 'config.json').write_text('{broken', encoding='utf8')
    assert service.list_repositories() == {'error': 'repository_config_invalid'}


def test_last_good_cache_survives_restart_expiry_and_corruption(tmp_path):
    now = [1000]
    calls = []

    def make(fetch):
        return RepositoryStore(tmp_path, ENV, fetch=fetch, clock=lambda: now[0], ttl=60)

    def fetch(*args):
        calls.append(1)
        return INDEX if len(calls) == 1 else b'{'

    initial = make(fetch).search('official')
    assert not initial['stale'] and initial['fetched_at'] == 1000
    assert make(fetch).search('official') == initial and len(calls) == 1
    now[0] += 61
    store = make(fetch)
    for _ in range(3):
        assert store.search('official') == {**initial, 'stale': True}
    assert len(calls) == 2
    assert make(offline).search('official') == {**initial, 'stale': True}
    assert not list((tmp_path / 'cache').glob('*.idx'))
    sqlite_exec(tmp_path, 'UPDATE pim_catalogue_cache SET payload=zeroblob(length(payload))')
    assert make(offline).search('official') == {'error': 'source_unavailable'}
    assert make(lambda *_: b'[]').search('official')['total'] == 0
    assert not make(offline).search('official')['stale']


def test_read_only_catalogue_cache_is_not_deleted_on_source_change(tmp_path):
    config_path = write_config(tmp_path / 'guguwebui' / 'config.json', [
        {'name': 'Community', 'url': CUSTOM},
    ])

    def fetch(url, limit):
        return {
            CUSTOM: b'[]',
            MCDR_OFFICIAL_CATALOGUE_URL: INDEX,
            PF_PLUGIN_CATALOGUE_URL: b'[]',
        }[url]

    state = tmp_path / 'state'
    store = RepositoryStore(state, ENV, fetch=fetch,
                            config_loader=lambda: read_webui_config(config_path))
    assert store.search(CUSTOM_ID)['total'] == 0
    entry = next(e for e in repository_entries(read_webui_config(config_path))
                 if e['repo_id'] == CUSTOM_ID)
    old_key = Repository(entry['repo_id'], entry['display_name'],
                         entry['url'], entry['allow_install']).key.hex()
    assert sqlite_count(state, 'pim_catalogue_cache') == 1
    sqlite_exec(state, "INSERT OR REPLACE INTO pim_meta(meta_key, meta_value) "
                      "VALUES('version:catalogue', '2')")
    before_revision = sqlite_value(
        state, "SELECT meta_value FROM pim_meta WHERE meta_key='revision:catalogue'")
    write_config(config_path, [{'name': 'Community', 'url': 'https://other.example/index'}])
    assert [r['repo_id'] for r in store.list_repositories()['items']][:2] == ['official', 'pf']
    assert sqlite_value(state,
                        'SELECT COUNT(*) FROM pim_catalogue_cache WHERE cache_key=?',
                        (old_key,)) == 1
    assert sqlite_value(
        state, "SELECT meta_value FROM pim_meta WHERE meta_key='revision:catalogue'") == before_revision


@pytest.mark.parametrize('column,value', [('payload', "'not-a-blob'"),
                                          ('repo_key', "'not-a-blob'")])
def test_tampered_cache_column_type_is_corrupt_and_refetched(tmp_path, column, value):
    now = [1000]
    first = RepositoryStore(tmp_path, ENV, fetch=lambda *_: INDEX, clock=lambda: now[0])
    assert first.search('official')['total'] == 3
    sqlite_exec(tmp_path, f'UPDATE pim_catalogue_cache SET {column}={value}')
    calls = []

    def fetch(*args):
        calls.append(1)
        return b'[]'

    repaired = RepositoryStore(tmp_path, ENV, fetch=fetch, clock=lambda: now[0])
    assert repaired.search('official')['total'] == 0
    assert len(calls) == 1
    assert RepositoryStore(tmp_path, ENV, fetch=offline,
                           clock=lambda: now[0]).search('official')['total'] == 0


def test_cache_write_failure_preserves_previous_data(tmp_path, monkeypatch):
    first = RepositoryStore(tmp_path, ENV, fetch=lambda *_: INDEX,
                            clock=lambda: 1000).search('official')

    def fail_write(*args, **kwargs):
        raise PimStateError('state_unavailable')

    monkeypatch.setattr('guguwebui.PIM.pim_helper.state_db.PimDatabase.run_write', fail_write)
    second = RepositoryStore(tmp_path, ENV, fetch=lambda *_: b'[]',
                             clock=lambda: 5000).search('official')
    assert second == {**first, 'stale': True}
    assert {p.suffix for p in (tmp_path / 'cache').iterdir()} <= {'.lock'}
    monkeypatch.undo()
    assert RepositoryStore(tmp_path, ENV, fetch=offline, clock=lambda: 1001).search('official') == first


def test_two_instances_share_one_refresh_and_recheck_disk(tmp_path):
    entered, release = Event(), Event()
    calls = []

    def fetch(url, limit):
        calls.append(url)
        entered.set()
        assert release.wait(4)
        return INDEX

    first, second = [RepositoryStore(tmp_path, ENV, fetch=fetch) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        job = pool.submit(first.search, 'official')
        try:
            assert entered.wait(2)
            other = pool.submit(second.search, 'official')
        finally:
            release.set()
        assert job.result() == other.result()
    assert len(calls) == 1


def test_same_source_refresh_coalesces_without_blocking_other_sources(tmp_path):
    started, release = Event(), Event()
    calls = []

    def fetch(url, limit):
        calls.append(url)
        if url == MCDR_OFFICIAL_CATALOGUE_URL:
            started.set()
            assert release.wait(4)
        return INDEX

    store = RepositoryStore(tmp_path, ENV, fetch=fetch)
    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = [pool.submit(store.search, 'official') for _ in range(8)]
        try:
            assert started.wait(2)
            assert pool.submit(store.search, 'pf').result(timeout=2)['items']
        finally:
            release.set()
        assert all(job.result() == jobs[0].result() for job in jobs)
    assert calls == [MCDR_OFFICIAL_CATALOGUE_URL, PF_PLUGIN_CATALOGUE_URL]


def test_legacy_import_and_repository_crud_are_removed(tmp_path):
    for name in ('RepositoryConfigError', 'admin_repositories', 'create_repository',
                 'update_repository', 'delete_repository', 'registration_stamp'):
        assert not hasattr(repositories_module, name)
    assert not (tmp_path / 'repositories.json').exists()
    server = SimpleNamespace(get_data_folder=lambda: str(tmp_path / 'guguwebui'))
    service = PimService(server, root=tmp_path / 'state')
    for name in ('preview_legacy_import', 'apply_legacy_import',
                 'admin_list_repositories', 'create_repository'):
        assert not hasattr(service, name)
    assert 'noop_task' in service.describe()['capabilities']
    assert 'legacy_import' not in ' '.join(service.describe()['capabilities'])
    assert not (repositories_module.Path(__file__).resolve().parents[1] / 'src' /
                'guguwebui' / 'PIM' / 'pim_helper' / 'legacy.py').exists()
