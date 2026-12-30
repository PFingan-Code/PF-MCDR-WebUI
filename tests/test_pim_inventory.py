"""M3 清单：同一份离线现场分别经内置及外部连接读取。"""

import hashlib
import json
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from guguwebui.PIM import PimService, create_gateway
from guguwebui.PIM.pim_helper.contract import METADATA


@pytest.mark.parametrize('provider', ['embedded', 'external'])
def test_inventory_preserves_all_copies_and_unknowns(tmp_path, provider):
    first, second = tmp_path / 'one', tmp_path / 'two'
    first.mkdir()
    second.mkdir()
    loaded = first / 'demo.mcdr'
    loaded.touch()
    solo = second / 'renamed.py.disabled'
    marker = tmp_path / 'executed'
    solo.write_text("PLUGIN_METADATA: dict = {'id': 'demo', 'version': '2.0.0'}\n"
                    f"open({str(marker)!r}, 'w').close()\n", encoding='utf8')
    dynamic = first / 'dynamic.py'
    dynamic.write_text("PLUGIN_METADATA = {'id': 'other', **settings}", encoding='utf8')
    broken = second / 'broken.mcdr'
    broken.write_bytes(b'not an archive')
    directory = first / 'dev'
    directory.mkdir()
    (directory / METADATA).write_text('{"id":"dir_plugin","version":"1.2.3"}', encoding='utf8')
    archive = second / 'archived.pyz.disabled'
    with ZipFile(archive, 'w') as z:
        z.writestr('archive/', b'')
        z.writestr(METADATA, '{"id":"archive","version":"4.0.0"}')
        z.writestr('archive/__init__.py', b'# plugin\n')
    server = SimpleNamespace(
        get_mcdr_config=lambda: {'plugin_directories': [str(first), str(second)]},
        get_plugin_instance=lambda pid: external if provider == 'external' else None,
        get_plugin_metadata=lambda pid: None,
        get_plugin_file_path=lambda pid: str(loaded) if pid == 'demo' else None,
        get_all_metadata=lambda: {'demo': {'version': '1.0.0'}},
        get_disabled_plugin_list=lambda: [solo, archive],
        get_unloaded_plugin_list=lambda: [dynamic, broken, directory],
    )
    service = PimService(server)
    external = SimpleNamespace(get_api=lambda major: service)
    gateway = create_gateway(server)
    page = gateway.list_installed()
    assert page['provider'] == provider and page['total'] == 6
    rows = page['items']
    assert rows == service.list_installed()['items']
    assert not marker.exists() and 'renamed' not in json.dumps(rows) and str(tmp_path) not in str(rows)
    copies = [r for r in rows if r['plugin_id'] == 'demo']
    assert [(r['directory_index'], r['version'], r['loaded'], r['enabled'], r['format']) for r in copies] == [
        (0, '1.0.0', True, True, 'archive'), (1, '2.0.0', False, False, 'solo')]
    assert all(r['duplicate'] for r in copies)
    assert gateway.list_installed(offset=rows.index(copies[0]), limit=1)['items'] == copies[:1]
    assert {r['metadata_status'] for r in rows if r['plugin_id'] is None} == {'dynamic', 'invalid'}
    assert {r['plugin_id']: r['format'] for r in rows if r['plugin_id'] in ('archive', 'dir_plugin')} == {
        'archive': 'archive', 'dir_plugin': 'directory'}
    assert gateway.state.external_installation['state'] == ('loaded' if provider == 'external' else 'unknown')


@pytest.mark.parametrize('src', [
    "PLUGIN_METADATA = {'id':'demo', **extra}",
    "PLUGIN_METADATA = {'id':'demo', 'id': other}",
    "PLUGIN_METADATA = {'id':'demo'}\nPLUGIN_METADATA.update(extra)",
    "PLUGIN_METADATA = {'id':'demo'}\nPLUGIN_METADATA['id'] = other",
    "PLUGIN_METADATA = {'id':'demo'}\nPLUGIN_METADATA = get_meta()",
    "if flag:\n    PLUGIN_METADATA = {'id':'demo'}",
])
def test_dynamic_identity_never_permits_bootstrap(tmp_path, src):
    solo = tmp_path / 'other.py.disabled'
    solo.write_text(src, encoding='utf8')
    server = SimpleNamespace(get_plugin_instance=lambda pid: None, get_plugin_metadata=lambda pid: None,
                             get_unloaded_plugin_list=lambda: [], get_disabled_plugin_list=lambda: [solo],
                             get_all_metadata=lambda: {}, get_mcdr_config=lambda: {'plugin_directories': [tmp_path]})
    gateway = create_gateway(server)
    assert gateway.state.external_installation['installed'] is None
    row, = gateway.list_installed()['items']
    assert row['plugin_id'] is None and row['metadata_status'] == 'dynamic'


@pytest.mark.parametrize('provider', ['embedded', 'external'])
def test_unreported_copies_dependencies_and_file_fingerprints(tmp_path, provider):
    directory = tmp_path / 'plugins'
    directory.mkdir()
    loaded = directory / 'installed.py'
    loaded.write_bytes(b'not executed')
    solo = directory / 'unreported.py.disabled'
    solo.write_bytes(b"PLUGIN_METADATA={'id':'demo','version':'1','dependencies':{'lib':'>=1'}}\nraise AssertionError()")
    dynamic = directory / 'dynamic.py'
    dynamic.write_text("PLUGIN_METADATA={'id':'unknown','version':'1','dependencies':get_deps()}", encoding='utf8')
    (directory / 'ignored.txt').touch()
    dev = directory / 'dev'
    dev.mkdir()
    (dev / METADATA).write_text('{"id":"dev","version":"1"}', encoding='utf8')
    server = SimpleNamespace(
        get_mcdr_config=lambda: {'plugin_directories': [str(directory), str(directory)]},
        get_plugin_instance=lambda pid: entry if provider == 'external' else None,
        get_plugin_metadata=lambda pid: None, get_plugin_file_path=lambda pid: loaded,
        get_all_metadata=lambda: {'demo': {'version': '1', 'dependencies': {'python': '>=3.10'}}},
        get_disabled_plugin_list=lambda: [], get_unloaded_plugin_list=lambda: [],
    )
    api = PimService(server)
    entry = SimpleNamespace(get_api=lambda major: api)
    gateway = create_gateway(server)
    rows = gateway.list_installed()['items']
    assert rows == api.list_installed()['items'] and len(rows) == 4
    first, second, folder, unknown = rows
    assert first['duplicate'] and second['duplicate'] and not second['enabled']
    assert first['dependencies'] == {'python': '>=3.10'} and second['dependencies'] == {'lib': '>=1'}
    assert unknown['dependencies'] is None and folder['dependencies'] == {}
    assert folder['fingerprint'] is None and all(row['repo_id'] is None for row in rows)
    assert second['fingerprint'] == hashlib.sha256(solo.read_bytes()).hexdigest()
    solo.write_bytes(solo.read_bytes() + b'\n')
    assert gateway.list_installed()['items'][1]['fingerprint'] != second['fingerprint']
    assert str(tmp_path) not in str(rows)
