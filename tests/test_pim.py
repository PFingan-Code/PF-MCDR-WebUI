"""PIM 契约：外部优先、内置惰性及 WebUI 只读网关。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event

import pytest
from guguwebui.PIM.pim_helper.connections import (
    PimConnectionManager,
    PimUnavailableError,
    StaleConnectionError,
)
from guguwebui.PIM.pim_helper.gateway import PimGateway


@dataclass
class FakeExternalApi:
    instance_id: str = "external-one"
    api_version: str = "2.0"
    status: str = "ready"

    def get_api(self, major=2):
        assert major == 2
        return self

    def describe(self):
        return {
            "api_version": self.api_version,
            "instance_id": self.instance_id,
            "capabilities": ["list_installed"],
            "status": self.status,
        }

    def list_installed(self, offset=0, limit=None):
        items = [{"id": "external_plugin", "version": "1.2.3", "loaded": True}]
        return items[offset:] if limit is None else items[offset : offset + limit]


class FakeServer:
    def __init__(self, external=None):
        self.external = external
        self.disabled = []
        self.unloaded = []
        self.get_instance_calls = 0

    def get_plugin_instance(self, plugin_id):
        self.get_instance_calls += 1
        assert plugin_id == "pim_helper"
        return self.external

    def get_disabled_plugin_list(self):
        return list(self.disabled)

    def get_unloaded_plugin_list(self):
        return list(self.unloaded)

    def get_all_metadata(self):
        return {"loaded_plugin": {"version": "3.0.0"}}

    def get_plugin_metadata(self, plugin_id):
        return None

    def get_plugin_file_path(self, plugin_id):
        return f"plugins/{plugin_id}.mcdr"


class FakeEmbedded:
    def __init__(self):
        self.calls = []

    def describe(self):
        return {
            "api_version": "2.0",
            "instance_id": "embedded",
            "capabilities": ["list_installed"],
            "status": "ready",
        }

    def list_installed(self, offset=0, limit=None):
        self.calls.append((offset, limit))
        return [{"id": "embedded_plugin", "version": "0.1.0"}]


def make_manager(server, factory):
    return PimConnectionManager(server, factory)


def test_external_is_selected_without_creating_embedded():
    server = FakeServer(FakeExternalApi())
    created = []

    manager = make_manager(server, lambda: created.append(True) or FakeEmbedded())
    assert manager.state.mode == "external"
    assert manager.state.active_provider == "external"
    assert created == []

    gateway = PimGateway(manager)
    result = gateway.list_installed()
    assert result["provider"] == "external"
    assert result["items"][0]["plugin_id"] == "external_plugin"
    assert gateway.status()['capabilities'] == ['list_installed']
    with pytest.raises(PimUnavailableError):
        gateway.search('official')
    assert created == []


def test_missing_external_uses_one_lazy_embedded_instance():
    server = FakeServer(None)
    created = []

    def factory():
        created.append(True)
        return FakeEmbedded()

    manager = make_manager(server, factory)
    assert manager.state.mode == "embedded"
    assert manager.state.active_provider == "embedded"
    assert created == []

    gateway = PimGateway(manager)
    status = gateway.status()
    assert status["active_provider"] == "embedded"
    assert created == []  # status is read-only and does not force service creation

    first = gateway.list_installed()
    second = gateway.list_installed()
    assert first["items"][0]["plugin_id"] == "embedded_plugin"
    assert second["items"][0]["plugin_id"] == "embedded_plugin"
    assert len(created) == 1


def test_disabled_external_is_not_auto_loaded_and_embedded_remains_available():
    server = FakeServer(None)
    server.disabled = ["plugins/pim_helper.mcdr.disabled"]
    manager = make_manager(server, FakeEmbedded)

    assert manager.state.mode == "embedded"
    assert manager.state.external_installation["state"] == "disabled"
    assert manager.state.external_installation["installed"] is True
    assert server.get_instance_calls == 1


def test_incompatible_loaded_external_is_read_only_and_does_not_double_write():
    server = FakeServer(FakeExternalApi(api_version="1.0"))
    created = []
    manager = make_manager(server, lambda: created.append(True) or FakeEmbedded())

    assert manager.state.mode == "external"
    assert manager.state.active_provider is None
    assert manager.state.health == "read_only"
    assert manager.state.reason_code == "external_incompatible"
    with pytest.raises(PimUnavailableError):
        manager.acquire()
    assert created == []


def test_late_load_and_unload_switch_generation_and_invalidate_old_handle():
    server = FakeServer(None)
    embedded = FakeEmbedded()
    manager = make_manager(server, lambda: embedded)
    old_handle = manager.acquire()
    old_generation = old_handle.generation
    assert old_handle.provider == "embedded"

    server.external = FakeExternalApi()
    manager.notify_event("pim_helper", "loaded")
    assert manager.state.mode == "external"
    assert manager.state.generation != old_generation
    with pytest.raises(StaleConnectionError):
        old_handle.list_installed()

    server.external = None
    manager.notify_event("pim_helper", "unloaded")
    assert manager.state.mode == "embedded"
    assert manager.acquire().provider == "embedded"
    assert embedded.calls == []  # stale handle was rejected before calling the service


def test_switch_to_external_and_close_invalidate_embedded_service():
    class InvalidatingEmbedded(FakeEmbedded):
        def __init__(self):
            super().__init__()
            self.invalidated = 0

        def _invalidate(self):
            self.invalidated += 1

    server = FakeServer(None)
    created = []

    def factory():
        service = InvalidatingEmbedded()
        created.append(service)
        return service

    manager = make_manager(server, factory)
    handle = manager.acquire()
    assert len(created) == 1 and created[0].invalidated == 0

    server.external = FakeExternalApi()
    manager.notify_event('pim_helper', 'loaded')
    assert manager.state.mode == 'external'
    assert created[0].invalidated == 1
    with pytest.raises(StaleConnectionError):
        handle.list_installed()
    assert manager.acquire().provider == 'external'
    assert len(created) == 1

    server.external = None
    manager.notify_event('pim_helper', 'unloaded')
    assert manager.state.mode == 'embedded'
    assert manager.acquire().provider == 'embedded'
    assert len(created) == 2 and created[1] is not created[0]
    assert created[1].invalidated == 0
    manager.close()
    assert created[1].invalidated == 1


def test_duplicate_events_do_not_advance_generation_or_create_again():
    server = FakeServer(None)
    created = []
    manager = make_manager(server, lambda: created.append(True) or FakeEmbedded())
    first_generation = manager.state.generation
    manager.notify_event("some_other_plugin", "loaded")
    manager.notify_event("some_other_plugin", "loaded")
    assert manager.state.generation == first_generation
    manager.acquire()
    manager.notify_event("some_other_plugin", "unloaded")
    assert len(created) == 1


def test_close_does_not_wait_for_handshake_or_publish_its_result():
    server = FakeServer()
    manager = make_manager(server, FakeEmbedded)
    handle = manager.acquire()
    entered, release = Event(), Event()

    class SlowExternal(FakeExternalApi):
        def describe(self):
            entered.set()
            assert release.wait(5)
            return super().describe()

    server.external = SlowExternal()
    with ThreadPoolExecutor(max_workers=2) as pool:
        probe = pool.submit(manager.refresh)
        try:
            assert entered.wait(2)
            pool.submit(manager.close).result(timeout=1)
            with pytest.raises(StaleConnectionError):
                handle.list_installed()
        finally:
            release.set()
        with pytest.raises(StaleConnectionError):
            probe.result(timeout=2)
    assert manager.state.generation == handle.generation
    assert server.external.describe()['status'] == 'ready'


def test_events_during_discovery_merge_and_discard_outdated_probe():
    server = FakeServer()
    created = []
    manager = make_manager(server, lambda: created.append(True) or FakeEmbedded())
    generation = manager.state.generation
    entered, release = Event(), Event()

    class SlowExternal(FakeExternalApi):
        def describe(self):
            entered.set()
            assert release.wait(5)
            return super().describe()

    server.external = SlowExternal()
    with ThreadPoolExecutor(max_workers=2) as pool:
        probe = pool.submit(manager.refresh)
        try:
            assert entered.wait(2)
            server.external = None
            for event in ('unloaded', 'loaded', 'unloaded'):
                pool.submit(manager.notify_event, 'pim_helper', event).result(timeout=1)
        finally:
            release.set()
        state = probe.result(timeout=2)
    assert state.active_provider == 'embedded' and state.generation == generation
    assert server.get_instance_calls == 3  # 初始、作废的探测、合并后的复查
    assert created == []


def test_timed_out_external_is_not_retried_in_parallel_or_used_as_ready():
    release, finished = Event(), Event()
    calls = []

    class SlowExternal(FakeExternalApi):
        def describe(self):
            calls.append('describe')
            try:
                release.wait(3)
                return super().describe()
            finally:
                finished.set()

    server = FakeServer(SlowExternal())
    try:
        manager = PimConnectionManager(server, lambda: pytest.fail('unexpected fallback'), timeout=0.1)
        assert manager.state.reason_code == 'external_timeout'
        assert manager.state.active_provider is None
        with pytest.raises(PimUnavailableError):
            manager.acquire()
        assert calls == ['describe'] and not finished.is_set()
    finally:
        release.set()
    assert finished.wait(2)
    assert manager.state.active_provider is None
    server.external = FakeExternalApi(instance_id='new')
    assert manager.refresh().active_provider == 'external'


def test_external_inventory_has_a_deadline_and_is_not_replayed():
    release = Event()
    calls = []

    class SlowExternal(FakeExternalApi):
        def list_installed(self, offset=0, limit=None):
            calls.append('inventory')
            release.wait(3)
            return []

    manager = PimConnectionManager(FakeServer(SlowExternal()), FakeEmbedded, timeout=0.1)
    try:
        with pytest.raises(PimUnavailableError):
            manager.acquire().list_installed()
        assert calls == ['inventory']
    finally:
        release.set()


