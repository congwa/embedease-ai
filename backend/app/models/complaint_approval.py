"""可恢复的单项外发审批。独立于自动质检和接管状态，不把内部决定写进公共时间线。"""

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base

OPEN = ("preparing", "pending", "processing")


class ComplaintApproval(Base):
    """一行对应一次业务动作。检查点可重放，最终决定和聊天消息共享一个数据库事务。"""

    __tablename__ = "complaint_approvals"
    __table_args__ = (UniqueConstraint("ticket_id", "request_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(36))
    ticket_id: Mapped[str] = mapped_column(
        ForeignKey("complaint_tickets.id", ondelete="CASCADE"), index=True
    )
    ticket_version: Mapped[int]
    conversation_id: Mapped[str] = mapped_column(String(36), index=True)
    user_id: Mapped[str] = mapped_column(String(36))
    agent_id: Mapped[str] = mapped_column(String(36))
    topic: Mapped[str] = mapped_column(String(40))
    tone: Mapped[str] = mapped_column(String(20))
    basis: Mapped[str] = mapped_column(Text)
    previews: Mapped[dict[str, str]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16), index=True)
    created_by: Mapped[str] = mapped_column(String(64))
    # 库内时间均为 UTC，接口加上时区后再交给浏览器。
    created_at: Mapped[datetime] = mapped_column(DateTime)
    expires_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    interrupt_id: Mapped[str | None] = mapped_column(String(128))
    response_schema: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    allowed_decisions: Mapped[list[str]] = mapped_column(JSON, default=list)
    decision: Mapped[str | None] = mapped_column(String(16))
    final_tone: Mapped[str | None] = mapped_column(String(20))
    decided_by: Mapped[str | None] = mapped_column(String(64))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    reason: Mapped[str | None] = mapped_column(String(500))
    message_id: Mapped[str | None] = mapped_column(String(36), unique=True)
    lease_id: Mapped[str | None] = mapped_column(String(36))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime)

    @property
    def thread_id(self) -> str:
        """隔离于常规聊天线程。线程由业务主键派生，不接受客户端指定。"""
        return f"complaint-approval:{self.id}"
