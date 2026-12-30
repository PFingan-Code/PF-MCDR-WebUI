"""安装来源记录：只有指纹匹配才显示来源，不按同名同版本推断（SQLite 存储）。"""

import hashlib
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from guguwebui.PIM import PimService, create_gateway
from guguwebui.PIM.pim_helper import provenance as provenance_module
from guguwebui.PIM.pim_helper.provenance import ProvenanceStore
from guguwebui.PIM.pim_helper.state_db import PimStateError, database_path


SHA = hashlib.sha256(b'plugin').hexdigest()


def store(tmp_path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    return ProvenanceStore(tmp_path / 'state')


def read_records(root):
    conn = sqlite3.connect(str(database_path(root)))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            'SELECT plugin_id, version, sha256, repo_id, recorded_at FROM pim_provenance'
        ).fetchall()
    finally:
        conn.close()
    return {f"{row['plugin_id']}\x00{row['version']}\x00{row['sha256']}":
            {'repo_id': row['repo_id'], 'recorded_at': row['recorded_at']} for row in rows}


def execute_sql(root, statement, parameters=()):
    conn = sqlite3.connect(str(database_path(root)))
    try:
        conn.execute(statement, parameters)
        conn.commit()
    finally:
        conn.close()


def test_only_exact_content_matches_get_a_source(tmp_path):
    root = tmp_path / 'state'
    source = store(tmp_path)
    assert source.source_of('demo', '1.0', SHA) is None
    source.record('demo', '1.0', SHA, 'official', recorded_at=10)
    assert source.source_of('demo', '1.0', SHA) == 'official'
    assert source.source_of('demo', '1.0', 'a' * 64) is None  # 内容变了
    assert source.source_of('demo', '1.1', SHA) is None  # 版本变了
    assert source.source_of('other', '1.0', SHA) is None
    assert source.source_of('demo', '1.0', None) is None
    assert read_records(root)[f'demo\x001.0\0{SHA}'] == {'repo_id': 'official', 'recorded_at': 10}
    assert not (root / 'provenance.json').exists()


def test_old_records_survive_and_newer_records_replace(tmp_path):
    root = tmp_path / 'state'
    source = store(tmp_path)
    source.record('demo', '1.0', SHA, 'pf', recorded_at=10)
    source.record('demo', '1.0', SHA, 'official', recorded_at=20)  # 同一内容重新记录
    source.record('demo', '2.0', 'b' * 64, 'pf', recorded_at=15)
    assert source.source_of('demo', '1.0', SHA) == 'official'
    assert source.source_of('demo', '2.0', 'b' * 64) == 'pf'
    # 重新读取的实例看到同一结果，说明已落盘而非只在内存。
    assert store(tmp_path).source_of('demo', '2.0', 'b' * 64) == 'pf'


def test_record_eviction_keeps_most_recent(tmp_path, monkeypatch):
    monkeypatch.setattr(provenance_module, '_MAX_RECORDS', 3)
    source = store(tmp_path)
    for index in range(5):
        source.record('demo', f'1.{index}', 'c' * 63 + str(index), 'official', recorded_at=index)
    records = read_records(tmp_path / 'state')
    assert len(records) == 3
    assert source.source_of('demo', '1.4', 'c' * 63 + '4') == 'official'
    assert source.source_of('demo', '1.0', 'c' * 63 + '0') is None


def test_unknown_higher_version_is_read_only_and_rejects_writes(tmp_path):
    root = tmp_path / 'state'
    source = store(tmp_path)
    source.record('demo', '1.0', SHA, 'official', recorded_at=1)
    execute_sql(root, "INSERT OR REPLACE INTO pim_meta(meta_key, meta_value) "
                      "VALUES('version:provenance', '2')")
    assert store(tmp_path).source_of('demo', '1.0', SHA) is None
    with pytest.raises(ValueError) as error:
        source.record('demo', '2.0', 'b' * 64, 'pf', recorded_at=2)
    assert str(error.value) == 'state_version_unsupported'
    assert read_records(root)[f'demo\x001.0\0{SHA}'] == {'repo_id': 'official', 'recorded_at': 1}


def test_corrupt_database_or_row_reads_as_unknown_without_raising(tmp_path):
    root = tmp_path / 'state'
    source = store(tmp_path)
    source.record('demo', '1.0', SHA, 'official', recorded_at=1)
    execute_sql(root, "UPDATE pim_provenance SET repo_id='bad/repo' WHERE plugin_id='demo'")
    assert source.source_of('demo', '1.0', SHA) is None

    corrupt_root = tmp_path / 'corrupt' / 'state'
    corrupt_root.mkdir(parents=True)
    db_path = database_path(corrupt_root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    db_path.write_bytes(b'not a sqlite database')
    assert ProvenanceStore(corrupt_root).source_of('demo', '1.0', SHA) is None
    with pytest.raises(OSError) as error:
        ProvenanceStore(corrupt_root).record('demo', '1.0', SHA, 'official', recorded_at=1)
    assert str(error.value) == 'state_unavailable'
    assert db_path.read_bytes() == b'not a sqlite database'


def test_linked_database_is_rejected_without_following(tmp_path):
    root = tmp_path / 'state'
    root.mkdir()
    db_path = database_path(root)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    real = tmp_path / 'real.sqlite3'
    real.write_bytes(b'')
    try:
        os.symlink(real, db_path)
    except (OSError, NotImplementedError):
        pytest.skip('symlink unavailable')
    assert store(tmp_path).source_of('demo', '1.0', SHA) is None
    with pytest.raises(OSError) as error:
        store(tmp_path).record('demo', '1.0', SHA, 'official', recorded_at=1)
    assert str(error.value) == 'state_unavailable'


def test_invalid_record_arguments_are_rejected(tmp_path):
    source = store(tmp_path)
    for args in [('demo', '1.0', SHA.upper(), 'official'), ('bad id', '1.0', SHA, 'official'),
                 ('demo', '1.0', SHA, 'bad/repo'), ('demo', '1.0', 'a' * 63, 'official')]:
        with pytest.raises(ValueError):
            source.record(*args, recorded_at=1)
    with pytest.raises(ValueError):
        source.record('demo', '1.0', SHA, 'official', recorded_at=-1)
    assert not (tmp_path / 'state' / 'provenance.json').exists()
    assert not database_path(tmp_path / 'state').exists()


def test_failed_write_keeps_previous_records(tmp_path, monkeypatch):
    root = tmp_path / 'state'
    source = store(tmp_path)
    source.record('demo', '1.0', SHA, 'official', recorded_at=1)
    monkeypatch.setattr(provenance_module, '_MAX_BYTES', 1)
    with pytest.raises(ValueError) as error:
        source.record('demo', '2.0', 'b' * 64, 'pf', recorded_at=2)
    assert str(error.value) == 'provenance_limit'
    assert source.source_of('demo', '1.0', SHA) == 'official'
    assert source.source_of('demo', '2.0', 'b' * 64) is None
    assert len(read_records(root)) == 1


def test_database_failure_maps_to_state_unavailable(tmp_path, monkeypatch):
    root = tmp_path / 'state'
    source = store(tmp_path)
    source.record('demo', '1.0', SHA, 'official', recorded_at=1)

    def fail(*args, **kwargs):
        raise PimStateError('state_unavailable')

    monkeypatch.setattr(provenance_module.PimDatabase, 'run_write', fail)
    with pytest.raises(OSError) as error:
        source.record('demo', '2.0', 'b' * 64, 'pf', recorded_at=2)
    assert str(error.value) == 'state_unavailable'
    assert source.source_of('demo', '1.0', SHA) == 'official'


def test_concurrent_records_are_not_lost(tmp_path):
    state = tmp_path / 'state'
    state.mkdir()
    stores = [ProvenanceStore(state) for _ in range(4)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda pair: pair[0].record('demo', pair[1], SHA, 'pf', recorded_at=pair[2]),
                      [(stores[i % 4], f'1.{i}', i) for i in range(16)]))
    records = read_records(state)
    assert len(records) == 16


@pytest.mark.parametrize('provider', ['embedded', 'external'])
def test_inventory_reports_source_only_for_untouched_files(tmp_path, provider):
    plugins = tmp_path / 'plugins'
    plugins.mkdir()
    content = b'PLUGIN_METADATA={"id":"demo","version":"1.0"}'
    managed = plugins / 'demo.py.disabled'
    managed.write_bytes(content)
    edited = plugins / 'other.py.disabled'
    edited.write_bytes(b'PLUGIN_METADATA={"id":"other","version":"1.0"}')
    fingerprint = hashlib.sha256(content).hexdigest()
    state = tmp_path / 'pim_helper' / 'v2'
    state.mkdir(parents=True)
    source = ProvenanceStore(state)
    source.record('demo', '1.0', fingerprint, 'official', recorded_at=1)
    source.record('other', '1.0', hashlib.sha256(edited.read_bytes()).hexdigest(), 'pf', recorded_at=1)
    assert database_path(state) == tmp_path / 'guguwebui' / 'guguwebui.sqlite3'
    server = SimpleNamespace(
        get_data_folder=lambda: str(tmp_path / 'guguwebui'),
        get_mcdr_config=lambda: {'plugin_directories': [str(plugins)]},
        get_plugin_instance=lambda pid: entry if provider == 'external' else None,
        get_plugin_metadata=lambda pid: None, get_plugin_file_path=lambda pid: None,
        get_all_metadata=lambda: {}, get_disabled_plugin_list=lambda: [], get_unloaded_plugin_list=lambda: [],
    )
    api = PimService(server, root=state)
    entry = SimpleNamespace(get_api=lambda major: api)
    rows = {row['plugin_id']: row for row in create_gateway(server).list_installed()['items'] if row['plugin_id']}
    assert api.list_installed()['items'] == create_gateway(server).list_installed()['items']
    assert rows['demo']['repo_id'] == 'official'
    assert rows['other']['repo_id'] == 'pf'
    edited.write_bytes(edited.read_bytes() + b' ')
    rows = {row['plugin_id']: row for row in create_gateway(server).list_installed()['items'] if row['plugin_id']}
    assert rows['other']['repo_id'] is None and rows['other']['fingerprint'] is not None


def test_service_without_state_root_never_claims_a_source(tmp_path):
    plugins = tmp_path / 'plugins'
    plugins.mkdir()
    (plugins / 'demo.py.disabled').write_text('PLUGIN_METADATA={"id":"demo","version":"1.0"}', encoding='utf8')
    server = SimpleNamespace(
        get_mcdr_config=lambda: {'plugin_directories': [str(plugins)]},
        get_plugin_instance=lambda pid: None, get_plugin_metadata=lambda pid: None,
        get_plugin_file_path=lambda pid: None, get_all_metadata=lambda: {},
        get_disabled_plugin_list=lambda: [], get_unloaded_plugin_list=lambda: [],
    )
    row, = PimService(server).list_installed()['items']
    assert row['repo_id'] is None
