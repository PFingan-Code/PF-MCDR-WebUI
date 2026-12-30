"""PIM 内部状态 SQLite 存储：位置、事务、版本、并发、跨进程与共享库。"""

import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from guguwebui.PIM import PimService
from guguwebui.PIM.pim_helper import plans as plans_module
from guguwebui.PIM.pim_helper import provenance as provenance_module
from guguwebui.PIM.pim_helper import state_db
from guguwebui.PIM.pim_helper.plans import (PlanError, PlanStore, PlanStoreError,
                                            add_protection, get_protection,
                                            issue_authorization, list_authorizations,
                                            load_protected, remove_protection,
                                            revoke_authorization)
from guguwebui.PIM.pim_helper.provenance import ProvenanceStore
from guguwebui.PIM.pim_helper.repositories import RepositoryStore
from guguwebui.PIM.pim_helper.state_db import (PimDatabase, PimStateError, database_path)
from guguwebui.PIM.pim_helper.tasks import TaskStore, TaskStoreError, WriterState, snapshot_lock

SRC = Path(__file__).resolve().parents[1] / 'src'
SHA = 'a' * 64
TASK_ID = 'task-' + 'a' * 32
PLAN_ID = 'plan-' + 'b' * 32
TX_ID = 'tx-' + 'c' * 32
ENV = {'python': '3.14.7', 'mcdreforged': '2.15.7'}


class Clock:
    def __init__(self, value=1000):
        self.value = value

    def __call__(self):
        return self.value


def standard_root(tmp_path):
    config = tmp_path / 'config'
    root = config / 'pim_helper' / 'v2'
    root.mkdir(parents=True)
    return config, root


def sqlite_exec(db_path, statement, parameters=()):
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(statement, parameters)
        conn.commit()
    finally:
        conn.close()


def sqlite_value(db_path, statement, parameters=()):
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(statement, parameters).fetchone()
        return row[0] if row is not None else None
    finally:
        conn.close()


def seed_snapshot(task_id=TASK_ID, stage='queued'):
    return {
        'task_id': task_id, 'plan_id': PLAN_ID, 'action': 'install', 'plugin_id': 'demo',
        'initiator': {'kind': 'web_admin', 'username': 'admin'},
        'approver': {'kind': 'web_admin', 'username': 'admin'},
        'executor': {'provider': 'embedded', 'instance_id': 'instance', 'generation': 0,
                     'server_id': 'local'},
        'stage': stage, 'progress': 0, 'event_seq': 0, 'started_at': 1000,
        'finished_at': None, 'updated_at': 1000,
        'items': [{'plugin_id': 'demo', 'action': 'install', 'status': 'pending',
                   'from_version': None, 'to_version': '1.0', 'repo_id': 'official',
                   'sha256': None, 'error': None}],
        'warnings': [], 'error': None,
        'recovery': {'state': 'none', 'transaction_id': None, 'code': None},
    }


def seed_plan(plan_id=PLAN_ID, created_at=1000):
    return {
        'plan_id': plan_id, 'status': 'pending', 'action': 'install', 'plugin_id': 'demo',
        'repo_id': 'official', 'version': '1.0',
        'request': {'action': 'install', 'plugin_id': 'demo', 'repo_id': 'official'},
        'created_at': created_at, 'expires_at': created_at + 600, 'confirmation': SHA,
        'initiator': {'kind': 'web_admin', 'username': 'admin'},
        'approver': {'kind': 'web_admin', 'username': 'admin'},
        'approval': {'required': True, 'status': 'pending', 'approver': None, 'approved_at': None},
        'instance': {'instance_id': 'instance', 'generation': 0, 'provider': 'embedded',
                     'server_id': 'local'},
        'inventory': {'digest': SHA, 'rows': []}, 'policy': {'digest': SHA},
        'pinned': {}, 'dependency_order': [], 'file_actions': [], 'cleanup_actions': [],
        'downtime_scope': {'start': [], 'stop': []}, 'reverse_impact': [],
        'environment': {'satisfied': True}, 'blocked': [], 'warnings': [], 'changed': [],
        'acceptance_id': None,
    }


def test_database_path_is_shared_webui_database_and_wal(tmp_path):
    config, root = standard_root(tmp_path)
    db_path = database_path(root)
    assert db_path == config / 'guguwebui' / 'guguwebui.sqlite3'
    store = ProvenanceStore(root)
    store.record('demo', '1.0', SHA, 'official', recorded_at=1)
    assert db_path.is_file()
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute('PRAGMA journal_mode').fetchone()[0].lower() == 'wal'
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'pim_%'")}
    finally:
        conn.close()
    assert {'pim_meta', 'pim_provenance', 'pim_bindings', 'pim_plans', 'pim_idempotency',
            'pim_tasks', 'pim_task_events', 'pim_transactions', 'pim_writer', 'pim_protection',
            'pim_authorizations', 'pim_catalogue_cache', 'pim_github_cache'} <= tables
    # WebUI 现有表不受影响，且状态根下不再写 JSON 数据文件。
    assert not list(root.glob('*.json'))
    assert not list((config / 'guguwebui').glob('*.json'))


def test_database_location_does_not_depend_on_cwd(tmp_path, monkeypatch):
    config, root = standard_root(tmp_path)
    other = tmp_path / 'elsewhere'
    other.mkdir()
    monkeypatch.chdir(other)
    store = ProvenanceStore(root)
    store.record('demo', '1.0', SHA, 'official', recorded_at=1)
    assert database_path(root).is_file()
    assert not (other / 'config').exists()
    assert not list(other.iterdir())


def test_schema_upgrade_and_unknown_schema_is_read_only(tmp_path):
    config, root = standard_root(tmp_path)
    db_path = database_path(root)
    store = ProvenanceStore(root)
    store.record('demo', '1.0', SHA, 'official', recorded_at=1)

    sqlite_exec(db_path, "UPDATE pim_meta SET meta_value='0' WHERE meta_key='schema_version'")
    TaskStore(root).create_task(seed_snapshot())
    assert sqlite_value(db_path, "SELECT meta_value FROM pim_meta WHERE meta_key='schema_version'") == '1'
    assert TaskStore(root).get_task(TASK_ID)['task_id'] == TASK_ID

    sqlite_exec(db_path, "UPDATE pim_meta SET meta_value='2' WHERE meta_key='schema_version'")
    newer_tasks = TaskStore(root)
    assert newer_tasks.get_task(TASK_ID)['task_id'] == TASK_ID
    with pytest.raises(TaskStoreError) as error:
        newer_tasks.create_task(seed_snapshot('task-' + 'd' * 32))
    assert error.value.code == 'state_version_unsupported'
    plans = PlanStore(root)
    with pytest.raises(PlanStoreError) as error:
        plans.save_plan(seed_plan())
    assert error.value.code == 'state_version_unsupported'
    with pytest.raises(PlanError) as error:
        load_protected(root)
    assert error.value.code == 'policy_invalid'
    with pytest.raises(ValueError) as error:
        store.record('demo', '2.0', 'b' * 64, 'pf', recorded_at=2)
    assert str(error.value) == 'state_version_unsupported'


def test_write_transaction_is_atomic_and_rolled_back_on_error(tmp_path):
    config, root = standard_root(tmp_path)
    db = PimDatabase(root)

    def fail(conn):
        conn.execute(
            "INSERT INTO pim_protection(plugin_id) VALUES('temp_item')")
        raise RuntimeError('boom')

    with pytest.raises(RuntimeError):
        db.run_write(fail)
    assert get_protection(root)['items'] == []

    db.run_write(lambda conn: conn.execute(
        "INSERT INTO pim_protection(plugin_id) VALUES('kept_item')"))
    assert get_protection(root)['items'] == ['kept_item']


def test_busy_timeout_retries_and_timeout_maps_to_state_unavailable(tmp_path):
    config, root = standard_root(tmp_path)
    db_path = database_path(root)
    PimDatabase(root)
    conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
    try:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("INSERT INTO pim_protection(plugin_id) VALUES('locked_item')")

        def commit_later():
            time.sleep(0.25)
            conn.execute('COMMIT')

        thread = threading.Thread(target=commit_later)
        thread.start()
        try:
            result = []
            writer = threading.Thread(
                target=lambda: result.append(add_protection(root, 'waiting_item')))
            writer.start()
            writer.join(5)
            assert result and result[0]['items'] == ['locked_item', 'waiting_item']
        finally:
            thread.join(5)

        conn.execute('BEGIN IMMEDIATE')
        conn.execute("INSERT INTO pim_protection(plugin_id) VALUES('locked_again')")
        try:
            with pytest.raises(PimStateError) as error:
                PimDatabase(root, timeout=0.05).run_write(
                    lambda c: c.execute(
                        "INSERT INTO pim_protection(plugin_id) VALUES('never')"))
            assert error.value.code == 'state_unavailable'
        finally:
            conn.execute('ROLLBACK')
    finally:
        conn.close()
    assert get_protection(root)['items'] == ['locked_item', 'waiting_item']


def test_unwritable_or_missing_database_reports_explicit_error(tmp_path):
    config = tmp_path / 'config'
    root = config / 'pim_helper' / 'v2'
    root.mkdir(parents=True)
    (config / 'guguwebui').write_text('not a directory', encoding='utf8')
    with pytest.raises(TaskStoreError) as error:
        TaskStore(root)
    assert error.value.code == 'state_unavailable'
    with pytest.raises(PlanStoreError) as error:
        PlanStore(root)
    assert error.value.code == 'state_unavailable'
    with pytest.raises(TaskStoreError) as error:
        WriterState(root)
    assert error.value.code == 'state_unavailable'
    with pytest.raises(OSError) as error:
        ProvenanceStore(root).record('demo', '1.0', SHA, 'official', recorded_at=1)
    assert str(error.value) == 'state_unavailable'
    assert not list(root.glob('*.json'))
    assert not (root / 'provenance.json').exists()


def test_task_store_cross_connection_visibility_and_events(tmp_path):
    config, root = standard_root(tmp_path)
    writer = TaskStore(root, clock=Clock())
    reader = TaskStore(root, clock=Clock())
    writer.create_task(seed_snapshot(), event={'code': 'queued', 'at': 1000, 'stage': 'queued'})
    assert reader.get_task(TASK_ID)['stage'] == 'queued'
    assert [event['code'] for event in reader.get_events(TASK_ID)] == ['queued']
    writer.begin_preparing(TASK_ID, 'instance', 1001)
    assert reader.get_task(TASK_ID)['stage'] == 'preparing'
    assert [event['code'] for event in reader.get_events(TASK_ID, after_seq=1)] == ['preparing']
    result = {}
    thread = threading.Thread(
        target=lambda: result.setdefault(
            'value', reader.wait_events(TASK_ID, after_seq=2, timeout=2.0)))
    thread.start()
    time.sleep(0.15)
    writer.update_task(TASK_ID, lambda task: {'stage': 'preparing'}, now=1002,
                       event={'code': 'prepared', 'at': 1002, 'stage': 'preparing'})
    thread.join(3)
    assert result['value'][2] == 'events'
    assert result['value'][1][-1]['code'] == 'prepared'


def test_writer_generation_shared_across_instances_and_read_only_version(tmp_path):
    config, root = standard_root(tmp_path)
    first = WriterState(root, clock=Clock())
    second = WriterState(root, clock=Clock())
    assert first.claim('instance_a', 'embedded', 'local', 1000) == 1
    assert first.verify('instance_a', 1) is True
    assert second.claim('instance_b', 'external', 'local', 1001) == 2
    assert first.verify('instance_a', 1) is False
    assert second.verify('instance_b', 2) is True

    # 同一 writer.lock 仍跨实例互斥，并串行化快照读取。
    with first.file_lock(timeout=1.0):
        try:
            with second.file_lock(timeout=0.1):
                raise AssertionError('writer lock must be exclusive')
        except TaskStoreError as exc:
            assert exc.code == 'writer_busy'
    acquired = threading.Event()
    release = threading.Event()

    def contender():
        with snapshot_lock(root):
            acquired.set()
            release.wait(2)

    with snapshot_lock(root):
        thread = threading.Thread(target=contender)
        thread.start()
        time.sleep(0.15)
        assert not acquired.is_set()
    assert acquired.wait(2)
    release.set()
    thread.join(3)

    sqlite_exec(database_path(root),
                "INSERT OR REPLACE INTO pim_meta(meta_key, meta_value) VALUES('version:writer', '2')")
    assert WriterState(root).current() is None
    with pytest.raises(TaskStoreError) as error:
        WriterState(root).claim('instance_c', 'embedded', 'local', 1002)
    assert error.value.code == 'state_version_unsupported'


def test_corrupt_writer_row_is_read_only_and_not_overwritten(tmp_path):
    config, root = standard_root(tmp_path)
    first = WriterState(root, clock=Clock())
    assert first.claim('instance_a', 'embedded', 'local', 1000) == 1
    db_path = database_path(root)
    sqlite_exec(db_path, "UPDATE pim_writer SET generation='bad' WHERE writer_id=1")
    state = WriterState(root, clock=Clock())
    assert state.current() is None
    with pytest.raises(TaskStoreError) as error:
        state.claim('instance_b', 'embedded', 'local', 1001)
    assert error.value.code == 'state_unavailable'
    assert sqlite_value(db_path, "SELECT generation FROM pim_writer WHERE writer_id=1") == 'bad'


def test_writer_claims_are_serialized_across_threads(tmp_path):
    config, root = standard_root(tmp_path)
    results = []
    errors = []

    def claim(index):
        try:
            results.append(WriterState(root).claim(f'instance_{index}', 'embedded', 'local', 1000 + index))
        except Exception as exc:  # pragma: no cover - assertion aid
            errors.append(exc)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(claim, range(16)))
    assert not errors
    assert sorted(results) == list(range(1, 17))


def test_policy_limits_and_token_storage(tmp_path, monkeypatch):
    config, root = standard_root(tmp_path)
    monkeypatch.setattr(plans_module, 'AUTHORIZATION_LIMIT', 2)
    monkeypatch.setattr(plans_module, 'PROTECTION_LIMIT', 2)
    token = 'secret-token-123'
    issued = issue_authorization(root, 'helper_a', ['propose'], token=token)
    digest = hashlib.sha256(token.encode()).hexdigest()
    assert issued['items'] == [{'plugin_id': 'helper_a', 'permissions': ['propose']}]
    assert list_authorizations(root)['items'] == issued['items']
    db_path = database_path(root)
    assert sqlite_value(db_path, 'SELECT token_sha256 FROM pim_authorizations') == digest
    assert token.encode() not in db_path.read_bytes()
    with pytest.raises(PlanError) as error:
        issue_authorization(root, 'helper_a', ['propose'])
    assert error.value.code == 'authorization_conflict'
    issue_authorization(root, 'helper_b', ['propose'])
    with pytest.raises(PlanError) as error:
        issue_authorization(root, 'helper_c', ['propose'])
    assert error.value.code == 'authorization_limit'
    revoke_authorization(root, 'helper_a')
    with pytest.raises(PlanError) as error:
        revoke_authorization(root, 'helper_a')
    assert error.value.code == 'authorization_not_found'

    add_protection(root, 'demo')
    add_protection(root, 'other')
    with pytest.raises(PlanError) as error:
        add_protection(root, 'third')
    assert error.value.code == 'protection_limit'
    remove_protection(root, 'demo')
    with pytest.raises(PlanError) as error:
        remove_protection(root, 'demo')
    assert error.value.code == 'protection_not_found'
    assert not list(root.glob('*.json'))


def test_provenance_and_policy_survive_new_instances_and_reject_corruption(tmp_path):
    config, root = standard_root(tmp_path)
    db_path = database_path(root)
    ProvenanceStore(root).record('demo', '1.0', SHA, 'official', recorded_at=1)
    issue_authorization(root, 'helper_a', ['propose'], token='secret-token-123')
    add_protection(root, 'demo')
    assert ProvenanceStore(root).source_of('demo', '1.0', SHA) == 'official'
    assert list_authorizations(root)['items'] == [{'plugin_id': 'helper_a', 'permissions': ['propose']}]
    assert load_protected(root) == {'demo'}

    sqlite_exec(db_path, "UPDATE pim_authorizations SET permissions_json='{broken'")
    with pytest.raises(PlanError) as error:
        list_authorizations(root)
    assert error.value.code == 'policy_invalid'
    with pytest.raises(PlanError) as error:
        issue_authorization(root, 'helper_b', ['propose'])
    assert error.value.code == 'policy_invalid'
    assert sqlite_value(db_path, 'SELECT permissions_json FROM pim_authorizations') == '{broken'


def test_plan_finalize_acceptance_is_atomic_and_shared(tmp_path):
    config, root = standard_root(tmp_path)
    db_path = database_path(root)
    writer = PlanStore(root, clock=Clock())
    reader = PlanStore(root, clock=Clock())
    plan = seed_plan()
    writer.save_plan(plan)
    assert reader.get_plan(PLAN_ID)['plan_id'] == PLAN_ID
    acceptance_id = 'acc-' + 'd' * 32
    result = writer.finalize_acceptance(
        PLAN_ID, SHA, 'idem-key', SHA, {'kind': 'web_admin', 'username': 'admin'}, 1000,
        acceptance_id, {'status': 'queued', 'task_id': TASK_ID})
    assert result['acceptance']['acceptance_id'] == acceptance_id
    assert reader.get_plan(PLAN_ID)['status'] == 'approved'
    assert reader.find_idempotency('idem-key')['acceptance'] == result['acceptance']
    assert reader.acceptance_for_task(TASK_ID) == result['acceptance']
    assert sqlite_value(db_path, 'SELECT COUNT(*) FROM pim_plans') == 1
    assert sqlite_value(db_path, 'SELECT COUNT(*) FROM pim_idempotency') == 1

    # 损坏幂等记录后只读拒写并保留证据。
    sqlite_exec(db_path, "UPDATE pim_idempotency SET acceptance_json='{broken'")
    corrupted = PlanStore(root, clock=Clock())
    assert corrupted.get_plan(PLAN_ID) is None
    with pytest.raises(PlanStoreError) as error:
        corrupted.save_plan(seed_plan('plan-' + 'c' * 32))
    assert error.value.code == 'state_unavailable'
    assert sqlite_value(db_path, 'SELECT acceptance_json FROM pim_idempotency') == '{broken'


def test_github_cache_shared_across_resolver_instances(tmp_path):
    from guguwebui.PIM.pim_helper.github_releases import GitHubReleaseResolver
    body = json.dumps([{
        'tag_name': 'v1.0.0', 'draft': False, 'prerelease': False,
        'assets': [{'name': 'demo.mcdr', 'size': 10, 'digest': 'sha256:' + SHA}],
    }]).encode()
    calls = []

    def fetch(url, limit):
        calls.append(url)
        return body

    first = GitHubReleaseResolver(tmp_path / 'cache' / 'github', fetch=fetch, clock=Clock())
    expected = first.resolve('https://github.com/owner/repo', '1.0.0')
    assert len(calls) == 1
    second = GitHubReleaseResolver(tmp_path / 'cache' / 'github', fetch=fetch, clock=Clock())
    assert second.resolve('https://github.com/owner/repo', '1.0.0') == expected
    assert len(calls) == 1
    assert not list((tmp_path / 'cache' / 'github').glob('*.json'))


def test_catalogue_cache_shared_across_repository_stores(tmp_path):
    index = json.dumps([{'id': 'demo', 'version': '1.0', 'dependencies': {}}]).encode()
    calls = []

    def fetch(url, limit):
        calls.append(url)
        if url.endswith('plugins.json'):
            return b'[]'
        return index

    first = RepositoryStore(tmp_path / 'config' / 'pim_helper' / 'v2', ENV, fetch=fetch,
                            config_loader=lambda: {})
    first.search('official')
    assert len(calls) == 1
    second = RepositoryStore(tmp_path / 'config' / 'pim_helper' / 'v2', ENV, fetch=fetch,
                             config_loader=lambda: {})
    result = second.search('official')
    assert result['total'] == 1 and len(calls) == 1
    assert not list((tmp_path / 'config' / 'pim_helper' / 'v2' / 'cache').glob('*.idx'))


def test_cross_process_shared_state(tmp_path):
    config, root = standard_root(tmp_path)
    db_path = database_path(root)
    task_store = TaskStore(root, clock=Clock())
    task_store.create_task(seed_snapshot(), event={'code': 'queued', 'at': 1000, 'stage': 'queued'})
    ProvenanceStore(root).record('demo', '1.0', SHA, 'official', recorded_at=1)

    script = r'''
import sys
from pathlib import Path
src, root_arg = sys.argv[1], sys.argv[2]
sys.path.insert(0, src)
from guguwebui.PIM.pim_helper.tasks import TaskStore, WriterState
from guguwebui.PIM.pim_helper.provenance import ProvenanceStore
from guguwebui.PIM.pim_helper.plans import issue_authorization, add_protection
root = Path(root_arg)
store = TaskStore(root, clock=lambda: 2000)
task = store.get_task('task-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
assert task['stage'] == 'queued'
store.begin_preparing(task['task_id'], 'instance', 2001)
ProvenanceStore(root).record('demo', '2.0', 'b' * 64, 'pf', recorded_at=2)
issue_authorization(root, 'helper_child', ['propose'], token='child-token-1234')
add_protection(root, 'child_protected')
print(WriterState(root).claim('child_instance', 'external', 'local', 2002))
'''
    result = subprocess.run(
        [sys.executable, '-I', '-B', '-X', 'utf8', '-c', script, str(SRC), str(root)],
        capture_output=True, encoding='utf-8', timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == '1'

    assert TaskStore(root).get_task(TASK_ID)['stage'] == 'preparing'
    assert ProvenanceStore(root).source_of('demo', '2.0', 'b' * 64) == 'pf'
    assert ProvenanceStore(root).source_of('demo', '1.0', SHA) == 'official'
    assert list_authorizations(root)['items'] == [{'plugin_id': 'helper_child', 'permissions': ['propose']}]
    assert load_protected(root) == {'child_protected'}
    assert WriterState(root).current()['instance_id'] == 'child_instance'
    assert WriterState(root).claim('parent_instance', 'embedded', 'local', 3000) == 2

    # 两个子进程并发写同一来源记录，不丢数据。
    concurrent_script = r'''
import sys
from pathlib import Path
src, root_arg, start, count = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4])
sys.path.insert(0, src)
from guguwebui.PIM.pim_helper.provenance import ProvenanceStore
root = Path(root_arg)
store = ProvenanceStore(root)
for index in range(start, start + count):
    store.record('worker', f'1.{index}', f'{index:064x}', 'official', recorded_at=index)
'''
    processes = [
        subprocess.Popen(
            [sys.executable, '-I', '-B', '-X', 'utf8', '-c', concurrent_script,
             str(SRC), str(root), str(offset), '8'],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding='utf-8')
        for offset in (0, 8)
    ]
    for process in processes:
        stdout, stderr = process.communicate(timeout=60)
        assert process.returncode == 0, stdout + stderr
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute("SELECT COUNT(*) FROM pim_provenance WHERE plugin_id='worker'").fetchone()[0]
    finally:
        conn.close()
    assert rows == 16
    for index in range(16):
        assert ProvenanceStore(root).source_of('worker', f'1.{index}', f'{index:064x}') == 'official'


def test_embedded_and_external_services_share_database(tmp_path):
    config, root = standard_root(tmp_path)
    plugins = tmp_path / 'plugins'
    plugins.mkdir()
    index = json.dumps([{
        'id': 'demo', 'version': '1.0', 'dependencies': {},
        'asset': {'name': 'demo.mcdr', 'size': 1, 'hash_sha256': SHA,
                  'browser_download_url': 'https://example.invalid/demo.mcdr'},
    }]).encode()

    def fetch(url, limit):
        return index if url.endswith('everything_slim.json.xz') else b'[]'

    def server():
        return SimpleNamespace(
            get_data_folder=lambda: str(config / 'guguwebui'),
            get_mcdr_config=lambda: {'plugin_directories': [str(plugins)]},
            get_plugin_instance=lambda pid: None,
            get_plugin_metadata=lambda pid: None,
            get_plugin_file_path=lambda pid: None,
            get_all_metadata=lambda: {}, get_disabled_plugin_list=lambda: [],
            get_unloaded_plugin_list=lambda: [],
        )

    embedded = PimService(server(), root=root,
                          repositories=RepositoryStore(root, ENV, fetch=fetch,
                                                      config_loader=lambda: {}))
    external = PimService(server(), root=root,
                          repositories=RepositoryStore(root, ENV, fetch=fetch,
                                                      config_loader=lambda: {}))
    admin = {'username': 'admin', 'admin': True}
    issued = embedded._host_issue_authorization('helper_x', ['propose'], admin)
    assert external._host_list_authorizations(admin)['items'] == [
        {'plugin_id': 'helper_x', 'permissions': ['propose']}]
    assert external._host_add_protection('guarded', admin)['items'] == ['guarded']
    plan = embedded._host_create_plan(
        {'action': 'install', 'plugin_id': 'demo', 'repo_id': 'official'}, admin,
        provider='embedded')
    assert plan['status'] == 'pending'
    fetched = external._host_get_plan(plan['plan_id'])
    assert fetched['plan_id'] == plan['plan_id']
    embedded._ensure_engine()
    external._ensure_engine()
    assert embedded._writer_generation == 1 and external._writer_generation == 2
    assert embedded._writer.verify(embedded._instance_id, 1) is False
    assert external._writer.verify(external._instance_id, 2) is True
    assert database_path(root) == config / 'guguwebui' / 'guguwebui.sqlite3'
    embedded._invalidate()
    external._invalidate()
