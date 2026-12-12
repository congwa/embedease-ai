"""客诉单项审批。短事务认领动作，锁外执行图，然后按最新状态原子保存决定和消息。"""

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db_context
from app.models.complaint_approval import OPEN, ComplaintApproval
from app.models.message import Message
from app.schemas.complaint_approval import (
    ApprovalDecision,
    ApprovalItem,
    ApprovalPage,
    ApprovalProposal,
)
from app.services.complaint import approval_delivery, approval_graph
from app.services.complaint.approval_access import ApprovalOperator, operators
from app.services.complaint.approval_scope import ApprovalScope, load_scope, now_utc


def _rows(scope: ApprovalScope):
    """工单归属发生变化后，不向新归属人展示历史审批的内部数据。"""
    return select(ComplaintApproval).where(
        ComplaintApproval.ticket_id == scope.ticket.id,
        ComplaintApproval.agent_id == scope.conversation.agent_id,
        ComplaintApproval.conversation_id == scope.conversation.id,
        ComplaintApproval.user_id == scope.ticket.user_id,
    )


async def _get(db: AsyncSession, scope: ApprovalScope, action_id: str) -> ComplaintApproval:
    """调用者先锁定工单，再读取对应动作。"""
    row = await db.scalar(_rows(scope).where(ComplaintApproval.id == action_id).with_for_update())
    if row is None:
        raise HTTPException(404, "审批不存在")
    return row


async def _busy(db: AsyncSession, scope: ApprovalScope) -> set[str]:
    """同版本已发或进行中的动作不得再次提请，已驳回、过期的动作可重新发起。"""
    rows = await db.scalars(
        _rows(scope).where(
            ComplaintApproval.ticket_version == scope.ticket.version,
            ComplaintApproval.status.in_((*OPEN, "sent")),
        )
    )
    return {row.topic for row in rows if scope.status(row) in (*OPEN, "sent")}


async def list_approvals(ticket_id: str, operator: ApprovalOperator) -> ApprovalPage:
    """优先列出待处理动作，历史记录最多展示 50 条。"""
    async with get_db_context() as db:
        scope = await load_scope(db, ticket_id, operator)
        busy = await _busy(db, scope)
        rows = await db.scalars(
            _rows(scope)
            .order_by(
                (
                    ComplaintApproval.status.in_(OPEN)
                    & (ComplaintApproval.ticket_version == scope.ticket.version)
                    & (ComplaintApproval.expires_at > now_utc())
                ).desc(),
                ComplaintApproval.created_at.desc(),
            )
            .limit(50)
        )
        can_propose = "propose" in operator.permissions
        return ApprovalPage(
            ticket_id=ticket_id,
            ticket_version=scope.ticket.version,
            operator=operator.name,
            can_propose=can_propose,
            can_decide="decide" in operator.permissions,
            options=[opt for key, opt in scope.options.items() if can_propose and key not in busy],
            items=[scope.item(row) for row in rows],
        )


def _claim(row: ComplaintApproval) -> None:
    """执行超时小于租约。进程崩溃后原坐席仍能继续同一动作。"""
    row.lease_id = str(uuid4())
    row.lease_until = now_utc() + timedelta(seconds=60)


async def propose(
    ticket_id: str, operator: ApprovalOperator, body: ApprovalProposal
) -> ApprovalItem:
    """为一次业务提请生成独立的线程，客户端重复提交返回原记录。"""
    if "propose" not in operator.permissions:
        raise HTTPException(403, "无提请权限")
    async with get_db_context() as db:
        scope = await load_scope(db, ticket_id, operator, lock=True)
        request_id = str(body.request_id)
        existing = await db.scalar(
            select(ComplaintApproval).where(
                ComplaintApproval.ticket_id == ticket_id, ComplaintApproval.request_id == request_id
            )
        )
        if existing:
            if (
                existing.agent_id,
                existing.user_id,
                existing.conversation_id,
                existing.created_by,
                existing.topic,
                existing.tone,
                existing.ticket_version,
            ) != (
                scope.conversation.agent_id,
                scope.ticket.user_id,
                scope.conversation.id,
                operator.name,
                body.topic,
                body.tone,
                body.ticket_version,
            ):
                raise HTTPException(409, "请求编号已被使用")
            return scope.item(existing)
        option = scope.options.get(body.topic)
        if (
            not option
            or scope.ticket.version != body.ticket_version
            or body.topic in await _busy(db, scope)
        ):
            raise HTTPException(409, "问题单状态已变化或已有相同动作，请刷新")
        now = now_utc()
        row = ComplaintApproval(
            id=str(uuid4()),
            request_id=request_id,
            ticket_id=ticket_id,
            ticket_version=body.ticket_version,
            conversation_id=scope.conversation.id,
            agent_id=scope.conversation.agent_id,
            user_id=scope.ticket.user_id,
            topic=option.topic,
            tone=body.tone,
            basis=option.basis,
            previews=option.previews,
            created_by=operator.name,
            created_at=now,
            status="preparing",
            expires_at=now + timedelta(minutes=settings.COMPLAINT_APPROVAL_TTL_MINUTES),
        )
        _claim(row)
        db.add(row)
    return await _advance(row, operator)


async def decide(
    ticket_id: str, action_id: str, operator: ApprovalOperator, body: ApprovalDecision
) -> ApprovalItem:
    """在恢复图前固定决定。相同回执可读，另一个坐席或不同决定不能覆盖。"""
    async with get_db_context() as db:
        scope = await load_scope(db, ticket_id, operator, lock=True)
        row = await _get(db, scope, action_id)
        if not scope.may_decide(row):
            raise HTTPException(403, "需要其他具备审批权限的坐席复核")
        if (body.ticket_version, body.thread_id, body.interrupt_id) != (
            row.ticket_version,
            row.thread_id,
            row.interrupt_id,
        ):
            raise HTTPException(409, "中断或问题单版本不匹配")
        tone = body.tone or row.tone
        if row.status in {"sent", "rejected"} and (
            row.decided_by,
            row.decision,
            row.final_tone,
            row.reason,
        ) == (operator.name, body.decision, tone, body.reason):
            return scope.item(row)
        if scope.status(row) != "pending" or body.decision not in row.allowed_decisions:
            raise HTTPException(409, "当前审批已变化，请刷新")
        if body.tone == row.tone:
            raise HTTPException(422, "编辑后批准需要选择不同的语气")
        row.decision, row.final_tone, row.reason = body.decision, tone, body.reason
        row.decided_by, row.decided_at = operator.name, now_utc()
        row.status = "processing"
        _claim(row)
    return await _advance(row, operator)


async def retry(ticket_id: str, action_id: str, operator: ApprovalOperator) -> ApprovalItem:
    """中断后只恢复已有业务意图，重试接口不接收新的决定或消息。"""
    async with get_db_context() as db:
        scope = await load_scope(db, ticket_id, operator, lock=True)
        row = await _get(db, scope, action_id)
        if not scope.may_retry(row):
            raise HTTPException(409, "仅原操作人可重试未完成且已释放的审批")
        _claim(row)
    return await _advance(row, operator)


async def _advance(row: ComplaintApproval, operator: ApprovalOperator) -> ApprovalItem:
    """LangGraph 检查点可以先于业务库提交。失败时保留相同线程与决定，绝不自动放行。"""
    result = None
    conflict = False
    try:
        async with asyncio.timeout(15):
            if row.status == "preparing":
                result = await approval_graph.open_approval(row.thread_id, row.id, row.tone)
            else:
                receipt = await approval_graph.resume_approval(
                    row.thread_id,
                    row.id,
                    row.interrupt_id,
                    row.decision,
                    row.final_tone,
                    row.reason,
                )
                if receipt != {
                    "decision": row.decision,
                    "tone": row.final_tone,
                    "action_id": row.id,
                }:
                    raise approval_graph.ApprovalGraphConflict("审批回执不一致")
                result = receipt
    except approval_graph.ApprovalGraphConflict:
        conflict = True
    except (TimeoutError, approval_graph.ApprovalGraphUnavailable):
        # 在下一个短事务释放租约，原坐席可立即重试。
        pass

    message = None
    async with get_db_context() as db:
        scope = await load_scope(db, row.ticket_id, operator, lock=True)
        current = await _get(db, scope, row.id)
        if current.lease_id != row.lease_id or current.status != row.status:
            raise HTTPException(409, "审批已失效或由其他请求处理")
        current.lease_id = current.lease_until = None
        status = scope.status(current)
        if operator not in operators() or conflict:
            current.status = "cancelled"
        elif status != row.status:
            current.status = status
        elif result is not None:
            if current.status == "preparing":
                current.interrupt_id = result["interrupt_id"]
                current.response_schema = result["response_schema"]
                current.allowed_decisions = result["allowed_decisions"]
                current.status = "pending"
            elif current.decision == "reject":
                current.status = "rejected"
            else:
                message = Message(
                    id=current.id,
                    conversation_id=current.conversation_id,
                    content=current.previews[current.final_tone],
                    role="human_agent",
                    # 沿用 HandoffService 客服消息的本地时间，确保聊天排序一致。
                    created_at=datetime.now(),
                    is_delivered=False,
                )
                db.add(message)
                current.message_id, current.status = message.id, "sent"
                scope.conversation.updated_at = message.created_at
        item = scope.item(current)

    if item.status in {"expired", "cancelled"}:
        raise HTTPException(409, "审批已失效，请刷新后按最新状态处理")
    if result is None:
        raise HTTPException(503, "审批暂时无法完成，请在审批记录中重试")
    if message:
        await approval_delivery.deliver(message)
    return item
