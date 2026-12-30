import asyncio

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from guguwebui.dependencies.auth import get_current_admin, get_current_user
from guguwebui.PIM.pim_helper.contract import SAFE_NAME_PATTERN
from guguwebui.services.operation_audit_service import record_operation
from guguwebui.structures import BusinessException
from guguwebui.structures.envelope import ApiSuccessEnvelope, success

router = APIRouter()


class PimBootstrapRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _request_server(request: Request, allowed=()):
    keys = request.query_params
    if set(keys) - set(allowed) - {'serverId'} or any(len(keys.getlist(key)) != 1 for key in keys):
        raise BusinessException('未知或重复的查询参数', 422, code='invalid_query')
    server_id = (request.headers.get('X-Target-Server') or '').strip()
    if not server_id:
        server_id = (keys.get('serverId') or '').strip()
    server_id = server_id or 'local'
    if not SAFE_NAME_PATTERN.fullmatch(server_id):
        raise BusinessException('无效的服务器标识', 422, code='invalid_query')
    return server_id


def _bootstrap(request):
    service = getattr(request.app.state, "pim_bootstrap", None)
    if service is None:
        raise BusinessException("PIM 尚未初始化", 503, code="pim_unavailable")
    return service


def _task_result(task_id, info):
    if info is None:
        raise BusinessException(
            f"Task not found: {task_id}", status_code=404, code="task_not_found"
        )
    return success({"task_info": info})


@router.get("/pim/tasks/bootstrap-{suffix}", response_model=ApiSuccessEnvelope, include_in_schema=False)
async def api_bootstrap_task_status(request: Request, suffix: str, _admin: dict = Depends(get_current_admin)):
    _request_server(request, ())
    task_id = f"bootstrap-{suffix}"
    return _task_result(task_id, _bootstrap(request).completed_task(task_id))


@router.get("/pim/tasks/{task_id}", response_model=ApiSuccessEnvelope)
async def api_pim_task_status(
    request: Request,
    task_id: str,
    user: dict = Depends(get_current_user),
):
    """获取 PIM 任务状态（原 GET /pim/task_status?task_id=）"""
    server_id = _request_server(request, ())
    info = await asyncio.to_thread(
        request.app.state.plugin_service.get_task_status,
        task_id=task_id,
        admin=user,
        server_id=server_id,
    )
    if info is None:
        raise BusinessException(
            f"Task not found: {task_id}", status_code=404, code="task_not_found"
        )
    return success({"task_info": info})


@router.get("/pim/status", response_model=ApiSuccessEnvelope)
async def api_check_pim_status(
    request: Request,
    admin: dict = Depends(get_current_admin),
):
    """检查PIM插件的安装状态（原 /check_pim_status）"""
    server_id = _request_server(request, ())
    result = await asyncio.to_thread(
        request.app.state.plugin_service.check_pim_status,
        admin=admin, server_id=server_id)
    data = {
        "pim_status": result.get("pim_status", "not_installed"),
        "message": result.get("message", ""),
    }
    for key in ("provider", "health", "reason_code", "external_version",
                "bundle_version", "recovery_required"):
        if key in result:
            data[key] = result.get(key)
    return success(data)


@router.post("/pim/bootstrap", response_model=ApiSuccessEnvelope)
async def api_install_pim_plugin(
    request: Request,
    body: PimBootstrapRequest | None = None,
    admin: dict = Depends(get_current_admin),
):
    """将PIM作为独立插件安装（原 GET /install_pim_plugin，改为 POST 副作用语义）"""
    server_id = _request_server(request, ())
    try:
        result = await request.app.state.plugin_service.install_pim_plugin_action(admin=admin)
    except BusinessException as exc:
        record_operation(
            admin,
            operation_type="pim.install_pim_bootstrap",
            summary="安装/启用内置 PIM 模块失败",
            detail={"server_id": server_id, "result": "failed", "code": exc.code},
        )
        raise
    if isinstance(result, dict) and result.get("status") == "success":
        record_operation(
            admin,
            operation_type="pim.install_pim_bootstrap",
            summary="安装/启用内置 PIM 模块",
            detail={
                "server_id": server_id,
                "result": "succeeded",
                **{k: v for k, v in result.items() if k in ("message", "task_id")},
            },
        )
        return success(
            message=result.get("message") or "PIM插件已成功安装并加载",
            data={"task_id": result.get("task_id")} if result.get("task_id") else None,
        )
    code = result.get("code") if isinstance(result, dict) else None
    status_code = result.get("status_code") if isinstance(result, dict) else None
    if not isinstance(status_code, int):
        status_code = 500
    final_code = code if isinstance(code, str) and code else "pim_bootstrap_failed"
    message = (result.get("message") if isinstance(result, dict) else None) or "PIM 插件安装失败"
    record_operation(
        admin,
        operation_type="pim.install_pim_bootstrap",
        summary="安装/启用内置 PIM 模块失败",
        detail={"server_id": server_id, "result": "failed", "code": final_code},
    )
    data = result.get("data") if isinstance(result, dict) else None
    raise BusinessException(message, status_code=status_code, code=final_code, data=data)
