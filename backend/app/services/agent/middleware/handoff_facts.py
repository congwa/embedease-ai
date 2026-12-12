"""AI 恢复服务时，仅从已提交的人工接管记录中读取新增的用户原话。"""

from datetime import UTC, datetime

from langgraph_agent_kit import ChatContext
from sqlalchemy import func, select

from app.core.database import get_db_context
from app.models.conversation import Conversation
from app.models.message import Message

_HANDOFF_AT = "handoff_user_at"


def handoff_user_metadata() -> dict[str, str]:
    """仅由服务端在人工模式写入，统一 UTC 微秒精度，避免 SQLite 秒级时间丢失更正。"""
    return {_HANDOFF_AT: datetime.now(UTC).isoformat(timespec="microseconds")}


async def load_handoff_facts(
    context: ChatContext, agent_id: str, since: str | None
) -> tuple[list[str], str | None]:
    """按会话归属和上次读取时间筛选，先限最近 50 条，再按原顺序交给事实提取器。"""
    received_at = Message.extra_metadata[_HANDOFF_AT].as_string()
    statement = (
        select(Message.content, received_at)
        .join(Conversation, Conversation.id == Message.conversation_id)
        .where(
            Message.conversation_id == context.conversation_id,
            Conversation.user_id == context.user_id,
            Conversation.agent_id == agent_id,
            Message.role == "user",
            Message.is_withdrawn.is_(False),
            received_at > (since or ""),
            received_at <= datetime.now(UTC).isoformat(timespec="microseconds"),
            func.trim(Message.content) != "",
        )
        .order_by(received_at.desc(), Message.id.desc())
        .limit(50)
    )
    # 只读已提交的人工消息，不借用推理事务，也不让模型调用占用这条连接。
    async with get_db_context() as db:
        rows = (await db.execute(statement)).all()
    return [text for text, _ in reversed(rows) if text.strip()], rows[0][1] if rows else since
