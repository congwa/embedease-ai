"""客诉工作台审批入口。公开开关不含权限与身份，业务接口均使用独立的坐席凭证。"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.schemas.complaint_approval import (
    ApprovalDecision,
    ApprovalItem,
    ApprovalPage,
    ApprovalProposal,
)
from app.services.complaint import approval_service
from app.services.complaint.approval_access import ApprovalOperator, identify, operators


def _no_store(response: Response) -> None:
    """防止浏览器或代理缓存坐席私有内容。"""
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(prefix="/api/v1/support", tags=["support"], dependencies=[Depends(_no_store)])
_PATH = "/tickets/{ticket_id}/approvals"


def _authenticate(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
    ],
) -> ApprovalOperator:
    """不接受请求体、用户 ID 或客服昵称作为审批授权依据。"""
    if not operators():
        raise HTTPException(404, "审批功能未启用")
    operator = identify(credentials.credentials) if credentials else None
    if not operator:
        raise HTTPException(401, "需要有效的审批凭证", headers={"WWW-Authenticate": "Bearer"})
    return operator


Operator = Annotated[ApprovalOperator, Depends(_authenticate)]


@router.get("/approvals/capabilities")
async def capabilities() -> dict[str, bool]:
    """让未配置授权的工作台隐藏入口。"""
    return {"enabled": bool(operators())}


@router.get(_PATH)
async def list_approvals(ticket_id: str, operator: Operator) -> ApprovalPage:
    """返回当前坐席可见的预览、决策和回执。"""
    return await approval_service.list_approvals(ticket_id, operator)


@router.post(_PATH)
async def propose(ticket_id: str, body: ApprovalProposal, operator: Operator) -> ApprovalItem:
    """按当前问题单的服务端模板提请复核。"""
    return await approval_service.propose(ticket_id, operator, body)


@router.post(_PATH + "/{action_id}/decision")
async def decide(
    ticket_id: str, action_id: str, body: ApprovalDecision, operator: Operator
) -> ApprovalItem:
    """只批准、编辑或驳回指定的中断。"""
    return await approval_service.decide(ticket_id, action_id, operator, body)


@router.post(_PATH + "/{action_id}/retry")
async def retry(ticket_id: str, action_id: str, operator: Operator) -> ApprovalItem:
    """从持久检查点恢复同一动作。"""
    return await approval_service.retry(ticket_id, action_id, operator)
