"""生成可审批的受控外发询问，并按实时工单状态和坐席权限投影工作台数据。"""

from dataclasses import dataclass
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent
from app.models.complaint_approval import OPEN, ComplaintApproval
from app.models.complaint_task import ComplaintTask
from app.models.complaint_ticket import ComplaintTicket
from app.models.conversation import Conversation
from app.schemas.complaint_approval import ApprovalItem, ApprovalOption
from app.services.agent.core.config import COMPLAINT_ROLE_TOOL_CATEGORIES
from app.services.complaint.approval_access import ApprovalOperator

# 只允许询问核实意向。金额、资格、发货结果或任何自由文本均不可作为此工具的输入。
LOGISTICS = ApprovalOption(
    topic="logistics_check",
    label="询问物流核实意向",
    basis="当前问题单涉及延迟发货。本次仅询问是否需要客服进一步核实物流。",
    previews={
        "concise": "需要客服进一步核实这笔订单的发货和物流情况吗？",
        "empathetic": "很抱歉让您久等了。需要客服进一步核实这笔订单的发货和物流情况吗？",
    },
)
COMPENSATION = ApprovalOption(
    topic="compensation_review",
    label="询问补偿核实意向",
    basis="当前问题单记录了延迟发货补偿诉求。是否符合条件及具体金额仍需核实。",
    previews={
        "concise": "需要客服进一步核实延迟发货的补偿条件吗？具体结果以订单记录和适用条款为准。",
        "empathetic": "理解您的着急。是否需要客服进一步核实延迟发货的补偿条件？具体结果以订单记录和适用条款为准。",
    },
)
OPTIONS = {v.topic: v for v in (LOGISTICS, COMPENSATION)}


def now_utc() -> datetime:
    """与业务表约定一致，存入不带时区的 UTC 时间。"""
    return datetime.now(UTC).replace(tzinfo=None)


@dataclass(frozen=True)
class ApprovalScope:
    """一个数据库事务内的授权、会话和任务快照。外部图执行结束后必须重新读取。"""

    ticket: ComplaintTicket
    conversation: Conversation
    operator: ApprovalOperator
    options: dict[str, ApprovalOption]

    def status(self, row: ComplaintApproval) -> str:
        """即便定时巡查尚未运行，也不允许过期、跨版本或依据改变的动作被放行。"""
        if row.status not in OPEN:
            return row.status
        if row.expires_at <= now_utc():
            return "expired"
        option = self.options.get(row.topic)
        if (
            self.ticket.version != row.ticket_version
            or self.ticket.id != row.ticket_id
            or self.ticket.user_id != row.user_id
            or self.conversation.id != row.conversation_id
            or self.conversation.agent_id != row.agent_id
            or not option
            or option.previews != row.previews
            or option.basis != row.basis
        ):
            return "cancelled"
        return row.status

    def may_decide(self, row: ComplaintApproval) -> bool:
        """发起者不能复核自己的外发消息。"""
        return "decide" in self.operator.permissions and self.operator.name != row.created_by

    def may_retry(self, row: ComplaintApproval) -> bool:
        """只允许原操作人恢复原决定，不能抢占仍在运行的图或重新选择决定。"""
        if row.lease_until and row.lease_until > now_utc():
            return False
        match self.status(row):
            case "preparing":
                return (
                    self.operator.name == row.created_by and "propose" in self.operator.permissions
                )
            case "processing":
                return self.operator.name == row.decided_by and self.may_decide(row)
        return False

    def item(self, row: ComplaintApproval) -> ApprovalItem:
        """普通工作台接口和 WebSocket 不接收审批草稿、驳回理由或中断参数。"""
        status = self.status(row)
        can_decide = status == "pending" and self.may_decide(row)
        return ApprovalItem(
            id=row.id,
            ticket_id=row.ticket_id,
            ticket_version=row.ticket_version,
            topic=row.topic,
            label=OPTIONS[row.topic].label,
            tone=row.tone,
            basis=row.basis,
            thread_id=row.thread_id,
            interrupt_id=row.interrupt_id,
            previews=row.previews,
            draft=row.previews[row.tone],
            status=status,
            response_schema=row.response_schema if can_decide else {},
            allowed_decisions=row.allowed_decisions if can_decide else [],
            created_by=row.created_by,
            created_at=row.created_at.replace(tzinfo=UTC),
            expires_at=row.expires_at.replace(tzinfo=UTC),
            decision=row.decision,
            decided_by=row.decided_by,
            reason=row.reason,
            message_id=row.message_id,
            decided_at=row.decided_at.replace(tzinfo=UTC) if row.decided_at else None,
            final_text=row.previews[row.final_tone]
            if row.decision in {"approve", "edit"}
            else None,
            can_retry=self.may_retry(row),
        )


async def load_scope(
    db: AsyncSession, ticket_id: str, operator: ApprovalOperator, *, lock: bool = False
) -> ApprovalScope:
    """工单锁串行化同一版本的提请和回执。SQLite 在读取前取得写锁，避免升级事务冲突。"""
    query = (
        select(ComplaintTicket, Conversation, Agent)
        .join(Conversation, Conversation.id == ComplaintTicket.conversation_id)
        .join(Agent, Agent.id == Conversation.agent_id)
        .where(
            ComplaintTicket.id == ticket_id,
            ComplaintTicket.user_id == Conversation.user_id,
            Conversation.agent_id.in_(operator.agent_ids),
        )
    )
    if lock:
        if db.get_bind().dialect.name == "sqlite":
            await db.execute(text("BEGIN IMMEDIATE"))
        else:
            query = query.with_for_update()
    found = (await db.execute(query)).one_or_none()
    if not found:
        raise HTTPException(404, "问题单不存在或无访问权限")
    ticket, conversation, agent = found
    options = {}
    if (
        agent.status == "enabled"
        and (
            agent.business_domain == "complaint" or agent.role_tag in COMPLAINT_ROLE_TOOL_CATEGORIES
        )
        and conversation.current_ticket_id == ticket.id
        and conversation.handoff_state == conversation.conversation_mode == "ai"
        and ticket.is_primary_active
        and not ticket.handoff_required
        and ticket.status == "in_progress"
        and ticket.primary_issue_tag == "delivery_delay"
        and ticket.risk_level not in {"high", "critical"}
        and conversation.review_status == "passed"
        and ticket.current_task_id
    ):
        # 规划阶段也会短暂进入 in_progress。必须核对当轮执行任务，不能借用上一轮质检。
        task = await db.get(ComplaintTask, ticket.current_task_id, with_for_update=lock)
        if (
            task
            and task.ticket_id == ticket.id
            and task.status == "done"
            and task.review_status == "passed"
        ):
            options[LOGISTICS.topic] = LOGISTICS
            if (ticket.slot_data or {}).get("compensation_topic") == "delivery_delay":
                options[COMPENSATION.topic] = COMPENSATION
    return ApprovalScope(ticket, conversation, operator, options)
