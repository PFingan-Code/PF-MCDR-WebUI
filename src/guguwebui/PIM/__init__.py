"""WebUI 装配入口；本文件不进入外部插件包。"""

from .pim_helper.connections import (
    ConnectionHandle,
    ConnectionState,
    PimConnectionError,
    PimConnectionManager,
    PimUnavailableError,
    StaleConnectionError,
)
from .pim_helper.gateway import PimGateway
from .pim_helper.service import PimService, state_root


def create_gateway(server, embedded_factory=None) -> PimGateway:
    if embedded_factory is None:
        root = state_root(server)
        embedded_factory = lambda: PimService(server, root=root)
    return PimGateway(PimConnectionManager(server, embedded_factory))


__all__ = [
    "ConnectionHandle", "ConnectionState", "PimConnectionError", "PimConnectionManager",
    "PimGateway", "PimService", "PimUnavailableError", "StaleConnectionError", "create_gateway",
]
