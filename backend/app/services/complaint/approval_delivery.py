"""审批提交后按现有客服消息协议投递。消息表是回执来源，离线用户重连时按同一 ID 补收。"""

from app.core.database import get_db_context
from app.core.logging import get_logger
from app.models.message import Message
from app.repositories.message import MessageRepository
from app.schemas.websocket import WSAction, WSRole
from app.services.websocket.handlers.base import build_server_message
from app.services.websocket.manager import ws_manager

logger = get_logger("support.approval_delivery")


async def deliver(message: Message) -> None:
    """只有首次完成业务事务的请求可触发通知。断线不重建消息，也不回退已经完成的决定。"""
    payload = {
        "message_id": message.id,
        "content": message.content,
        "role": message.role,
        "created_at": message.created_at.isoformat(),
    }
    event = build_server_message(
        action=WSAction.SERVER_MESSAGE, payload=payload, conversation_id=message.conversation_id
    )
    try:
        if await ws_manager.send_to_role(message.conversation_id, WSRole.USER, event):
            async with get_db_context() as db:
                await MessageRepository(db).mark_as_delivered([message.id])
            payload["is_delivered"] = True
    except Exception as exc:
        logger.warning("审批消息已保存，等待用户重连", error_type=type(exc).__name__)
    try:
        await ws_manager.send_to_role(
            message.conversation_id,
            WSRole.AGENT,
            build_server_message(
                action=WSAction.SERVER_MESSAGE,
                payload=payload,
                conversation_id=message.conversation_id,
            ),
        )
    except Exception as exc:
        logger.warning("工作台消息同步失败", error_type=type(exc).__name__)
