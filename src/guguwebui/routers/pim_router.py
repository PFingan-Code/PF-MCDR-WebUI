import asyncio
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from guguwebui.dependencies.auth import get_current_admin, get_current_user
from guguwebui.PIM.pim_helper.contract import SAFE_NAME_PATTERN
from guguwebui.services.operation_audit_service import record_operation
from guguwebui.structures import BusinessException
from guguwebui.structures.envelope import ApiSuccessEnvelope, success

router = APIRouter()


class PimBootstrapRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PimTaskCancelRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PimRecoveryResolveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal['mark_resolved', 'cleanup_only', 'cancel_unchanged']
    confirmation: str = Field(min_length=64, max_length=64, pattern=r'^[a-f0-9]{64}$')
    idempotency_key: Optional[str] = Field(
        default=None, min_length=1, max_length=128, pattern=r'^[A-Za-z0-9._:-]{1,128}$')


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


@router.get("/pim/tasks", response_model=ApiSuccessEnvelope)
async def api_pim_list_tasks(
    request: Request,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    plugin_id: str | None = None,
    stage: str | None = None,
    active: bool = False,
    user: dict = Depends(get_current_user),
):
    """获取 PIM 任务列表（历史或仅活跃任务）"""
    server_id = _request_server(
        request, ('limit', 'offset', 'plugin_id', 'stage', 'active'))
    result = await asyncio.to_thread(
        request.app.state.plugin_service.list_tasks,
        admin=user, server_id=server_id, limit=limit, offset=offset,
        plugin_id=plugin_id, stage=stage, active=active,
    )
    return success(result)


@router.delete("/pim/tasks", response_model=ApiSuccessEnvelope)
async def api_pim_clear_tasks(
    request: Request,
    admin: dict = Depends(get_current_admin),
):
    """清除当前管理员的终态任务历史（保留活跃任务与待恢复任务）"""
    server_id = _request_server(request, ())
    try:
        result = await asyncio.to_thread(
            request.app.state.plugin_service.clear_task_history,
            admin=admin, server_id=server_id,
        )
    except BusinessException as exc:
        record_operation(
            admin,
            operation_type="pim.clear_tasks",
            summary="清除 PIM 任务记录失败",
            detail={"server_id": server_id, "result": "failed", "code": exc.code},
        )
        raise
    record_operation(
        admin,
        operation_type="pim.clear_tasks",
        summary=f"清除 PIM 任务记录: {result.get('cleared', 0)} 条",
        detail={"server_id": server_id, "result": "succeeded",
                "cleared": result.get("cleared", 0),
                "remaining": result.get("remaining")},
    )
    return success(result, message="已清除历史任务记录")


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


@router.get("/pim/tasks/{task_id}/events", response_model=ApiSuccessEnvelope)
async def api_pim_task_events(
    request: Request,
    task_id: str,
    after_seq: int = Query(0, ge=0),
    limit: int = Query(200, ge=1, le=200),
    wait: float = Query(0.0, ge=0.0, le=10.0),
    user: dict = Depends(get_current_user),
):
    """增量获取 PIM 任务事件（支持长轮询）"""
    server_id = _request_server(request, ('after_seq', 'limit', 'wait'))
    result = await asyncio.to_thread(
        request.app.state.plugin_service.get_task_events,
        task_id, admin=user, server_id=server_id,
        after_seq=after_seq, limit=limit, wait=wait,
    )
    return success(result)


@router.post("/pim/tasks/{task_id}/cancel", response_model=ApiSuccessEnvelope)
async def api_pim_cancel_task(
    request: Request,
    task_id: str,
    body: PimTaskCancelRequest | None = None,
    admin: dict = Depends(get_current_admin),
):
    """请求取消 PIM 任务（管理员）"""
    server_id = _request_server(request, ())
    try:
        info = await asyncio.to_thread(
            request.app.state.plugin_service.cancel_task,
            task_id, admin=admin, server_id=server_id,
        )
    except BusinessException as exc:
        record_operation(
            admin,
            operation_type="pim.cancel_task",
            summary=f"取消 PIM 任务失败: {task_id}",
            detail={"task_id": task_id, "server_id": server_id,
                    "result": "failed", "code": exc.code},
        )
        raise
    record_operation(
        admin,
        operation_type="pim.cancel_task",
        summary=f"取消 PIM 任务: {task_id}",
        detail={"task_id": task_id, "plugin_id": info.get("plugin_id"),
                "action": info.get("action"), "server_id": server_id,
                "result": "succeeded"},
    )
    return success({"task_info": info}, message="已提交取消请求")


@router.get("/pim/recovery", response_model=ApiSuccessEnvelope)
async def api_pim_get_recovery(
    request: Request,
    admin: dict = Depends(get_current_admin),
):
    """获取 PIM 人工恢复诊断与待处理项（管理员）"""
    server_id = _request_server(request, ())
    result = await asyncio.to_thread(
        request.app.state.plugin_service.get_recovery,
        admin=admin, server_id=server_id,
    )
    return success(result)


@router.post("/pim/recovery/{recovery_id}/resolve", response_model=ApiSuccessEnvelope)
async def api_pim_resolve_recovery(
    request: Request,
    recovery_id: str,
    body: PimRecoveryResolveRequest,
    admin: dict = Depends(get_current_admin),
):
    """管理员确认处理 PIM 待恢复项"""
    server_id = _request_server(request, ())
    try:
        result = await asyncio.to_thread(
            request.app.state.plugin_service.resolve_recovery,
            recovery_id, body.action, body.confirmation,
            idempotency_key=body.idempotency_key,
            admin=admin, server_id=server_id,
        )
    except BusinessException as exc:
        record_operation(
            admin,
            operation_type="pim.recovery_resolve",
            summary=f"处理 PIM 恢复项失败: {recovery_id}",
            detail={"recovery_id": recovery_id, "action": body.action,
                    "server_id": server_id, "result": "failed", "code": exc.code},
        )
        raise
    record_operation(
        admin,
        operation_type="pim.recovery_resolve",
        summary=f"处理 PIM 恢复项: {recovery_id}",
        detail={"recovery_id": recovery_id, "action": body.action,
                "server_id": server_id, "result": "succeeded",
                "task_id": (result.get("task_info") or {}).get("id")
                if isinstance(result.get("task_info"), dict) else None},
    )
    return success(result, message="恢复项已处理")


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
