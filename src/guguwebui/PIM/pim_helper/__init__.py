"""MCDR 通过 pim_helper 加载此入口；作为内置包导入时不启动服务或注册命令。"""

from .commands import register_commands
from .contract import API_MAJOR
from .service import PimService, state_root

_service: PimService | None = None
_command_registered = False


def _current_service() -> PimService:
    if _service is None:
        raise RuntimeError("PIM service is not ready")
    return _service


def on_load(server, old_module):
    global _service, _command_registered
    if _service is not None:
        _service._invalidate()
    _service = PimService(server, root=state_root(server))
    if not _command_registered:
        try:
            register_commands(server, _current_service)
        except Exception:
            _service._invalidate()
            _service = None
            raise
        _command_registered = True


def on_unload(server):
    global _service, _command_registered
    if _service is not None:
        _service._invalidate()
        _service = None
    _command_registered = False


def get_api(major: int = API_MAJOR) -> PimService:
    """获取当前实例只读 API；服务重载后，调用方须重新向 MCDR 发现入口。"""
    if major != API_MAJOR:
        raise ValueError("Unsupported PIM API major")
    if _service is None:
        raise RuntimeError("PIM service is not ready")
    return _service
