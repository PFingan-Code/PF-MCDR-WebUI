"""外部插件 !!pim 只读命令：注册生命周期、权限、分页、脱敏与语言回退。"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path
from string import Formatter
from types import SimpleNamespace

import pytest

from guguwebui.PIM import PimService
from guguwebui.PIM.pim_helper import commands, locales
from guguwebui.PIM.pim_helper.repositories import RepositoryStore
from guguwebui.constant import MCDR_OFFICIAL_CATALOGUE_URL, PF_PLUGIN_CATALOGUE_URL

SRC = Path(__file__).resolve().parents[1] / "src"
CUSTOM = 'https://catalogue.example/index.json'
ENV = {'mcdreforged': '2.15.7', 'python': '3.11'}

_ROWS = [
    {"id": "demo", "version": "1.0", "dependencies": {"python": ">=3.10"}},
    {"id": "demo", "version": "2.0", "dependencies": {"mcdreforged": ">=2.3"},
     "asset": {"hash_sha256": "a" * 64, "size": 123}},
    {"id": "demo", "version": "2.1-beta"},
    {"id": "other", "version": "1.0"},
]
_ROWS += [{"id": f"demo{i:02d}", "version": "1.0"} for i in range(1, 12)]
_ROWS += [{"id": "many", "version": f"{i}.0"} for i in range(1, 26)]
INDEX = json.dumps(_ROWS).encode()


class FakeServer:
    def __init__(self, tmp_path, language='zh_cn'):
        self.language = language
        self.plugin_dir = tmp_path / 'plugins'
        self.plugin_dir.mkdir(exist_ok=True)
        self.loaded = self.plugin_dir / 'demo.mcdr'
        self.loaded.write_bytes(b'')
        self.disabled_files = []
        for index in range(11):
            path = self.plugin_dir / f'extra{index:02d}.py.disabled'
            path.write_text(
                "PLUGIN_METADATA = {'id': 'extra%02d', 'version': '1.0.%d', "
                "'dependencies': {'python': '>=3.10'}}\n" % (index, index),
                encoding='utf8')
            self.disabled_files.append(path)
        self.commands = []
        self.help_messages = []
        self.register_calls = 0

    def register_command(self, node):
        self.register_calls += 1
        self.commands.append(node)

    def register_help_message(self, prefix, message, permission=0):
        self.help_messages.append((prefix, message, permission))

    def get_mcdr_language(self):
        return self.language

    def get_mcdr_config(self):
        return {'plugin_directories': [str(self.plugin_dir)]}

    def get_all_metadata(self):
        return {'demo': {'version': '1.0.0', 'dependencies': {'python': '>=3.10'}}}

    def get_plugin_file_path(self, plugin_id):
        return str(self.loaded) if plugin_id == 'demo' else None

    def get_disabled_plugin_list(self):
        return list(self.disabled_files)

    def get_unloaded_plugin_list(self):
        return []

    def get_plugin_metadata(self, plugin_id):
        if plugin_id == 'pim_helper':
            return SimpleNamespace(version='2.0.0')
        if plugin_id == 'mcdreforged':
            return SimpleNamespace(version='2.15.7')
        return None

    def get_plugin_instance(self, plugin_id):
        return None


class Source:
    def __init__(self, level=4, language='zh_cn'):
        self.level = level
        self.language = language
        self.replies = []

    def get_permission_level(self):
        return self.level

    def has_permission(self, level):
        return self.level >= level

    def get_preference(self):
        return SimpleNamespace(language=self.language)

    def reply(self, message, **kwargs):
        self.replies.append(str(message))

    def get_server(self):
        return None


def write_webui_config(tmp_path, repositories=None, official=MCDR_OFFICIAL_CATALOGUE_URL):
    path = tmp_path / 'guguwebui' / 'config.json'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        'mcdr_plugins_url': official,
        'repositories': repositories or [],
    }), encoding='utf8')
    return path


def make_env(tmp_path):
    server = FakeServer(tmp_path)
    root = tmp_path / 'state'
    config_path = write_webui_config(tmp_path, [
        {'name': 'Community', 'url': CUSTOM},
    ])
    calls = []

    def fetch(url, limit):
        calls.append(url)
        if url in (CUSTOM, MCDR_OFFICIAL_CATALOGUE_URL):
            return INDEX
        if url == PF_PLUGIN_CATALOGUE_URL:
            return b'[]'
        raise AssertionError('unexpected network')

    def loader():
        from guguwebui.PIM.pim_helper.repositories import read_webui_config
        return read_webui_config(config_path)

    store = RepositoryStore(root, ENV, fetch=fetch, clock=lambda: 1000, config_loader=loader)
    service = PimService(server, root=root, repositories=store)
    return server, store, service, calls


def run(service, arguments, *, server, level=4, language='zh_cn'):
    source = Source(level=level, language=language)
    commands.run_command(source, arguments, service_getter=lambda: service, server=server)
    return source.replies[-1] if source.replies else ''


def test_import_and_service_creation_do_not_register_commands(tmp_path):
    server = FakeServer(tmp_path)
    before_threads = {thread.name for thread in __import__('threading').enumerate()
                      if thread.name.startswith('PIM-')}
    importlib.import_module('guguwebui.PIM.pim_helper')
    importlib.import_module('guguwebui.PIM.pim_helper.commands')
    importlib.import_module('guguwebui.PIM.pim_helper.locales')
    service = PimService(server, repositories=None)
    assert service.describe()['status'] == 'ready'
    assert server.commands == [] and server.help_messages == []
    assert server.register_calls == 0
    after_threads = {thread.name for thread in __import__('threading').enumerate()
                     if thread.name.startswith('PIM-')}
    assert after_threads == before_threads


@pytest.fixture
def external_module():
    package_root = str(SRC / 'guguwebui' / 'PIM')
    saved = {name: module for name, module in sys.modules.items()
             if name == 'pim_helper' or name.startswith('pim_helper.')}
    for name in list(saved):
        sys.modules.pop(name, None)
    sys.path.insert(0, package_root)
    try:
        module = importlib.import_module('pim_helper')
        yield module
    finally:
        sys.path.remove(package_root)
        for name in list(sys.modules):
            if name == 'pim_helper' or name.startswith('pim_helper.'):
                sys.modules.pop(name, None)
        sys.modules.update(saved)


def test_external_on_load_registers_once_and_unload_clears_state(tmp_path, external_module):
    from guguwebui.PIM import pim_helper as builtin

    server = FakeServer(tmp_path)
    assert external_module is not builtin
    assert server.commands == []
    external_module.on_load(server, None)
    assert server.register_calls == 1 and len(server.commands) == 1
    root = server.commands[0]
    assert set(root.literals) == {'!!pim'}
    child_literals = {literal for child in root.get_children()
                      for literal in getattr(child, 'literals', [])}
    assert {'help', 'status', 'local', 'search', 'versions'} <= child_literals
    assert len(server.help_messages) == 1
    assert server.help_messages[0][0] == '!!pim' and server.help_messages[0][2] == 0
    old = external_module.get_api()
    assert old.describe()['status'] == 'ready'
    external_module.on_load(server, None)
    assert server.register_calls == 1
    with pytest.raises(RuntimeError):
        old.describe()
    assert external_module.get_api() is not old
    external_module.on_unload(server)
    assert external_module._service is None
    with pytest.raises(RuntimeError):
        external_module.get_api()
    assert builtin._service is None
    with pytest.raises(RuntimeError):
        builtin.get_api()


def test_help_and_language_fallback(tmp_path):
    server, store, service, calls = make_env(tmp_path)
    help_zh = run(service, 'help', server=server, level=0)
    help_en = run(service, 'help', server=server, level=0, language='en_us')
    assert '!!pim status' in help_zh and '权限等级 2' in help_zh and '权限等级 4' in help_zh
    assert '!!pim status' in help_en and 'permission level 2' in help_en and 'permission level 4' in help_en
    assert help_zh != help_en
    assert run(service, '', server=server, level=0) == help_zh
    source = Source(level=0, language='fr_fr')
    server.language = 'en_us'
    commands.run_command(source, 'help', service_getter=lambda: service, server=server)
    assert 'read-only commands' in source.replies[-1]
    server.language = 'zh_cn'
    assert '只读命令' in run(service, 'help', server=server, level=0, language='unknown')
    assert calls == []


def test_status_summary_has_no_paths_urls_or_network(tmp_path):
    server, store, service, calls = make_env(tmp_path)
    text = run(service, 'status', server=server)
    assert '服务状态：就绪' in text and 'API 版本：2' in text and '插件版本：2.0.0' in text
    assert '仓库数量：3' in text
    assert 'official（MCDReforged，可安装）' in text
    assert 'pf（PF，可安装）' in text and 'Community，可安装）' in text
    assert 'https' not in text and str(tmp_path) not in text and 'C:\\' not in text
    assert calls == []
    write_webui_config(tmp_path, [
        {'name': 'Community', 'url': CUSTOM},
        {'name': 'Managed', 'url': 'https://managed.example/secret-token'},
    ])
    after = run(service, 'status', server=server)
    assert '仓库数量：4' in after and 'Managed，可安装）' in after
    assert 'secret-token' not in after and 'https' not in after
    assert all('url' not in item for item in service.list_repositories()['items'])


def test_local_pagination_fields_permissions_and_redaction(tmp_path):
    server, store, service, calls = make_env(tmp_path)
    first = run(service, 'local', server=server, level=2)
    lines = first.splitlines()
    assert '第 1/2 页，共 12 条，每页 10 条' in lines[0] and len(lines) == 11
    assert 'demo @ 1.0.0' in first and '启用:是' in first and '加载:是' in first
    assert '格式:archive' in first and '来源:-' in first and '依赖:python >=3.10' in first
    assert 'extra00' in first and '启用:否' in first and '格式:solo' in first
    assert str(tmp_path) not in first and '.mcdr' not in first and '.py' not in first
    second = run(service, 'local 2', server=server, level=2)
    assert '第 2/2 页，共 12 条' in second and len(second.splitlines()) == 3
    assert 'extra10' in second
    out = run(service, 'local 3', server=server, level=2)
    assert '第 3 页超出范围' in out and '共 2 页' in out
    assert '页码无效' in run(service, 'local abc', server=server, level=2)
    assert '页码无效' in run(service, 'local 0', server=server, level=2)
    assert '用法：!!pim local' in run(service, 'local 1 2', server=server, level=2)
    assert 'enabled:yes' in run(service, 'local', server=server, level=2, language='en_us')
    denied = run(service, 'local', server=server, level=1)
    assert '权限不足' in denied and '权限等级 2' in denied and '当前：1' in denied
    denied_en = run(service, 'local', server=server, level=0, language='en_us')
    assert 'Permission denied' in denied_en and 'level 2' in denied_en
    assert calls == []


def test_search_pagination_errors_and_input_rejection(tmp_path):
    server, store, service, calls = make_env(tmp_path)
    page1 = run(service, 'search official demo', server=server)
    lines = page1.splitlines()
    assert '仓库 official 的插件目录（第 1/2 页，共 12 条，每页 10 条）' in lines[0]
    assert len(lines) == 11 and 'demo @ 2.0（版本数：3）' in page1
    assert 'https' not in page1 and str(tmp_path) not in page1 and 'a' * 64 not in page1
    page2 = run(service, 'search official demo 2', server=server)
    assert '第 2/2 页，共 12 条' in page2 and 'demo10' in page2 and 'demo11' in page2
    assert 'demo @' not in page2.splitlines()[1]
    all_plugins = run(service, 'search official', server=server)
    assert '共 14 条' in all_plugins
    assert 'many @ 25.0' in run(service, 'search official many', server=server)
    empty = run(service, 'search official nomatch', server=server)
    assert '共 0 条' in empty and '没有匹配的插件' in empty
    out_of_range = run(service, 'search official demo 3', server=server)
    assert '第 3 页超出范围' in out_of_range
    calls_before = len(calls)
    for bad in ('search unknown', 'search https://evil.example/x', 'search ../plugins',
                'search C:\\plugins', 'search official demo 0', 'search official demo abc'):
        output = run(service, bad, server=server)
        assert output and 'Traceback' not in output
        assert 'evil' not in output and 'C:\\' not in output and '../plugins' not in output
    assert '仓库未登记' in run(service, 'search unknown', server=server)
    assert '只接受已登记的仓库 ID' in run(service, 'search https://evil.example/x', server=server)
    assert '页码无效' in run(service, 'search official demo abc', server=server)
    assert '查询参数无效' in run(service, 'search official ' + 'a' * 65, server=server)
    assert '用法：!!pim search' in run(service, 'search', server=server)
    assert '用法：!!pim search' in run(service, 'search official demo 1 extra', server=server)
    assert len(calls) == calls_before
    stale_store = RepositoryStore(tmp_path / 'state', ENV, fetch=lambda *_: (_ for _ in ()).throw(OSError('secret https://x')),
                                  clock=lambda: 999999)
    stale_service = PimService(server, repositories=stale_store)
    stale = run(stale_service, 'search official demo', server=server)
    assert '使用过期缓存' in stale and 'secret' not in stale and 'https' not in stale


def test_versions_list_exact_and_errors(tmp_path):
    server, store, service, calls = make_env(tmp_path)
    listing = run(service, 'versions official demo', server=server)
    lines = listing.splitlines()
    assert '共 3 个' in lines[0] and len(lines) == 4
    assert '2.1-beta' in listing and '2.0' in listing and '1.0' in listing
    assert '预发布:是' in listing and '兼容:是' in listing and '摘要:是' in listing
    assert 'https' not in listing and str(tmp_path) not in listing
    exact = run(service, 'versions official demo 2.0', server=server)
    assert '筛选版本 2.0' in exact and len(exact.splitlines()) == 2 and '2.0 |' in exact
    many = run(service, 'versions official many', server=server)
    assert '共 25 个' in many and '仅显示前 20 个版本' in many
    assert len(many.splitlines()) == 22
    assert '没有版本 9.9' in run(service, 'versions official demo 9.9', server=server)
    assert '仓库未登记' in run(service, 'versions unknown demo', server=server)
    assert '未找到插件' in run(service, 'versions official missing', server=server)
    assert 'plugin_id 无效' in run(service, 'versions official Bad-ID', server=server)
    assert 'version 无效' in run(service, 'versions official demo ../x', server=server)
    assert '用法：!!pim versions' in run(service, 'versions official', server=server)
    assert '用法：!!pim versions' in run(service, 'versions official demo 1 2', server=server)


def test_permissions_future_commands_and_no_internal_details(tmp_path):
    server, store, service, calls = make_env(tmp_path)
    for text in ('status', 'local', 'search official demo', 'versions official demo'):
        denied = run(service, text, server=server, level=1)
        assert '权限不足' in denied and '权限等级 2' in denied
    assert '权限不足' in run(service, 'status', server=server, level=None)
    assert '权限等级 4' in run(service, 'plan', server=server, level=2)
    assert '尚未提供' in run(service, 'plan', server=server, level=4)
    assert '尚未提供' in run(service, 'recover', server=server, level=4)
    assert '未知子命令' in run(service, 'bogus', server=server, level=2)

    class Broken:
        def describe(self):
            return {'status': 'ready', 'api_version': 2}

        def list_repositories(self):
            return {'items': []}

        def list_installed(self, offset=0, limit=None):
            raise OSError('secret C:\\private https://token')

        def search(self, *args, **kwargs):
            return {'error': 'secret_code'}

        def versions(self, *args, **kwargs):
            raise ValueError('secret_value')

    for text in ('local', 'search official demo', 'versions official demo'):
        output = run(Broken(), text, server=server)
        assert 'secret' not in output and 'token' not in output and 'C:\\' not in output
        assert 'Traceback' not in output and output
    source = Source(level=4)
    commands.run_command(source, 'status', service_getter=lambda: (_ for _ in ()).throw(
        RuntimeError('PIM service has been unloaded')), server=server)
    assert '未就绪或已卸载' in source.replies[-1] and 'RuntimeError' not in source.replies[-1]


def test_locale_resources_are_aligned_and_complete():
    assert set(locales.MESSAGES) == set(locales.LANGUAGES)
    zh, en = locales.MESSAGES['zh_cn'], locales.MESSAGES['en_us']
    assert set(zh) == set(en)
    assert all(isinstance(value, str) and value.strip() for value in (*zh.values(), *en.values()))

    def fields(template):
        return {name for _, name, _, _ in Formatter().parse(template) if name}

    for key in zh:
        assert fields(zh[key]) == fields(en[key]), key
    assert locales.normalize_language('ZH-cn') == 'zh_cn'
    assert locales.normalize_language('en_US') == 'en_us'
    assert locales.normalize_language('fr') is None
    assert locales.text('fr', 'help') == zh['help']
