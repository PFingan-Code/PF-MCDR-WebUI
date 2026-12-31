"""WebUI 的 PIM 查询入口。"""

from .connections import ConnectionState, PimConnectionManager


class PimGateway:
    def __init__(self, manager: PimConnectionManager):
        self.manager = manager

    @property
    def state(self) -> ConnectionState:
        return self.manager.state

    def status(self) -> dict:
        return self.manager.refresh().as_dict()

    def notify_plugin_event(self, plugin_id: str, event: str | None = None) -> dict:
        return self.manager.notify_event(plugin_id, event).as_dict()

    def list_installed(self, offset: int = 0, limit: int | None = None) -> dict:
        handle = self.manager.acquire()
        page = handle.list_installed(offset=offset, limit=limit)
        return {**page, "provider": handle.provider, "generation": handle.generation}

    def _catalogue(self, method, **kwargs):
        handle = self.manager.acquire()
        result = handle.catalogue(method, **kwargs)
        return {**result, "provider": handle.provider, "generation": handle.generation}

    def list_repositories(self):
        return self._catalogue("list_repositories")

    def search(self, repo_id, q="", offset=0, limit=50):
        return self._catalogue("search", repo_id=repo_id, q=q, offset=offset, limit=limit)

    def versions(self, repo_id, plugin_id, version=None, offset=0, limit=50):
        return self._catalogue("versions", repo_id=repo_id, plugin_id=plugin_id,
                               version=version, offset=offset, limit=limit)

    @staticmethod
    def _admin_context(admin):
        username = admin.get('username') if isinstance(admin, dict) else None
        return {'username': username, 'admin': isinstance(username, str) and bool(username)}

    def create_plan(self, request, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.create_plan(request, admin=self._admin_context(admin),
                                    generation=handle.generation, server_id=server_id,
                                    provider=handle.provider)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def get_plan(self, plan_id):
        handle = self.manager.acquire()
        result = handle.get_plan(plan_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def apply_plan(self, plan_id, confirmation, idempotency_key, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.apply_plan(plan_id, confirmation, idempotency_key,
                                   admin=self._admin_context(admin),
                                   generation=handle.generation, server_id=server_id,
                                   provider=handle.provider)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def get_task(self, task_id, *, after_seq=0, limit=50, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.get_task(task_id, after_seq=after_seq, limit=limit,
                                 admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def cancel_task(self, task_id, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.cancel_task(task_id, admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def list_history(self, *, admin, server_id='local', offset=0, limit=50, stage=None, plugin_id=None):
        handle = self.manager.acquire()
        result = handle.list_history(admin=self._admin_context(admin), server_id=server_id,
                                     offset=offset, limit=limit, stage=stage, plugin_id=plugin_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def clear_history(self, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.clear_history(admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def wait_task_events(self, task_id, *, after_seq=0, limit=50, wait=10.0, admin,
                         server_id='local', stop_event=None):
        handle = self.manager.acquire()
        result = handle.wait_task_events(
            task_id, after_seq=after_seq, limit=limit, wait=wait,
            admin=self._admin_context(admin), server_id=server_id, stop_event=stop_event)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def get_recovery(self, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.get_recovery(
            admin=self._admin_context(admin), server_id=server_id,
            generation=handle.generation, provider=handle.provider)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def resolve_recovery(self, recovery_id, action, confirmation, idempotency_key, *, admin,
                         server_id='local'):
        handle = self.manager.acquire()
        result = handle.resolve_recovery(
            recovery_id, action, confirmation, idempotency_key,
            admin=self._admin_context(admin), server_id=server_id,
            generation=handle.generation, provider=handle.provider)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def list_authorizations(self, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.list_authorizations(admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def issue_authorization(self, plugin_id, permissions=None, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.issue_authorization(
            plugin_id, permissions, admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def revoke_authorization(self, plugin_id, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.revoke_authorization(
            plugin_id, admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def get_protection(self, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.get_protection(admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def add_protection(self, plugin_id, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.add_protection(
            plugin_id, admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def remove_protection(self, plugin_id, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.remove_protection(
            plugin_id, admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def list_bindings(self):
        handle = self.manager.acquire()
        result = handle.list_bindings()
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def bind_origin(self, plugin_id, version, sha256, repo_id, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.bind_origin(
            plugin_id, version, sha256, repo_id,
            admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def unbind_origin(self, plugin_id, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.unbind_origin(
            plugin_id, admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def get_status(self):
        handle = self.manager.acquire()
        result = handle.get_status()
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def noop_task(self, action, plugin_id, message, *, admin, server_id='local'):
        handle = self.manager.acquire()
        result = handle.noop_task(action, plugin_id, message,
                                  admin=self._admin_context(admin), server_id=server_id)
        return {**result, 'provider': handle.provider, 'generation': handle.generation}

    def close(self):
        self.manager.close()
