"""确保历史 Agent 服务的初始化错误会结束调用方等待的聊天流。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.schemas.events import StreamEventType
from app.services.agent.core import service_legacy


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["agent", "model"])
async def test_chat_emit_initialization_error_closes_stream(monkeypatch, failure):
    """构建 Agent 或加载模型失败时，事件消费者应收到一次错误和一个结束标记。"""
    service = service_legacy.AgentService()
    agent_loader = AsyncMock()
    model_loader = Mock()
    if failure == "agent":
        agent_loader.side_effect = RuntimeError("Agent 初始化失败")
    else:
        model_loader.side_effect = RuntimeError("模型不可用")
    monkeypatch.setattr(service, "get_agent", agent_loader)
    monkeypatch.setattr(service_legacy, "get_chat_model", model_loader)
    emitter = SimpleNamespace(aemit=AsyncMock())

    await service.chat_emit(
        message="有货吗",
        conversation_id="chat",
        user_id="buyer",
        agent_id="shop",
        context=SimpleNamespace(emitter=emitter),
    )

    error, end = emitter.aemit.await_args_list
    assert error.args[0] == StreamEventType.ERROR.value
    assert error.args[1]["code"] == "agent_init_failed"
    assert end.args == ("__end__", None)
