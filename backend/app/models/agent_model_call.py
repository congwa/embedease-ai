"""Agent 用量流水只记模型计量字段，禁止写入会话标识、用户身份或内容。"""

from datetime import datetime

from sqlalchemy import DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class AgentModelCall(Base):
    """按轮归集模型执行，保留请求时单价，供汇总估算成本。"""

    __tablename__ = "agent_model_calls"
    __table_args__ = (Index("ix_agent_model_calls_agent_time", "agent_id", "started_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    turn_id: Mapped[str] = mapped_column(String(36))
    agent_id: Mapped[str] = mapped_column(String(36))
    started_at: Mapped[datetime] = mapped_column(DateTime)
    provider: Mapped[str | None] = mapped_column(String(128))
    model: Mapped[str | None] = mapped_column(String(256))
    status: Mapped[str] = mapped_column(String(16))
    elapsed_ms: Mapped[int | None]
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    currency: Mapped[str | None] = mapped_column(String(3))
    # SQLite NUMERIC 可能转为浮点。保留精确十进制单价，汇总时按 Decimal 计算。
    input_per_million: Mapped[str | None] = mapped_column(String(24))
    output_per_million: Mapped[str | None] = mapped_column(String(24))
