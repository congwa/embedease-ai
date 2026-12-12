"""用独立 SQLite 连接验证人工接管期间的用户原话如何衔接到下一轮 AI。"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langchain.agents.middleware.summarization import SummarizationMiddleware
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import HumanMessage
from langgraph.runtime import Runtime
from langgraph_agent_kit import ChatContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import get_db_context
from app.models import Agent, Base, Conversation, Message, User
from app.routers.chat import chat
from app.schemas.chat import ChatRequest
from app.schemas.websocket import WSAction, WSRole
from app.services.agent.middleware.conversation_facts import CURSOR_KEY, HANDOFF_KEY
from app.services.agent.middleware.fact_summary import FactSummaryMiddleware
from app.services.agent.middleware.handoff_facts import load_handoff_facts
from app.services.support.handoff import HandoffService
from app.services.websocket.handlers.user import handle_user_send_message
from app.services.websocket.manager import WSConnection

pytestmark = pytest.mark.anyio


@pytest.fixture
async def context(tmp_path, monkeypatch):
    """让聊天路由、WebSocket 和中间件都经过真实的独立提交与读取。"""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'handoff.db'}")
    provider = SimpleNamespace(session_factory=async_sessionmaker(engine, expire_on_commit=False))
    monkeypatch.setattr("app.core.database.get_database_provider", lambda: provider)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with get_db_context() as session:
        session.add_all(
            [
                User(id="u"),
                Agent(id="shop", name="导购", system_prompt="导购助手", status="enabled"),
                Conversation(id="c", user_id="u", agent_id="shop", handoff_state="human"),
                Conversation(id="other", user_id="u", agent_id="shop"),
            ]
        )
    try:
        yield ChatContext(
            conversation_id="c", user_id="u", assistant_message_id="reply", emitter=None
        )
    finally:
        await engine.dispose()


async def test_load_handoff_facts_scopes_rows_and_advances_once(context):
    """同一秒内的更正按微秒先后返回，过滤掉人工坐席、撤回、空消息和无标记记录。"""
    first = "2025-01-01T00:00:00.100000+00:00"
    last = "2025-01-01T00:00:00.100001+00:00"

    def record(message_id, text, **overrides):
        """除单项隔离条件外，记录都属于当前会话的人工阶段。"""
        fields = {
            "conversation_id": "c",
            "role": "user",
            "extra_metadata": {"handoff_user_at": last},
        }
        return Message(id=message_id, content=text, **(fields | overrides))

    async with get_db_context() as session:
        session.add_all(
            [
                record("a", "改为 600 元"),
                record("z", "预算 500 元", extra_metadata={"handoff_user_at": first}),
                record("b", "其他会话", conversation_id="other"),
                record("c", "已退款", role="human_agent"),
                record("d", "不要这条", is_withdrawn=True),
                record("e", "普通 AI 聊天", extra_metadata=None),
                record("f", "  "),
                record(
                    "g",
                    "未来消息",
                    extra_metadata={"handoff_user_at": "9999-01-01T00:00:00.000000+00:00"},
                ),
            ]
        )
        await session.flush()
        assert await load_handoff_facts(context, "shop", None) == ([], None)

    outsider = context.model_copy(update={"user_id": "someone_else"})
    assert await load_handoff_facts(outsider, "shop", None) == ([], None)
    assert await load_handoff_facts(context, "other_agent", None) == ([], None)
    assert await load_handoff_facts(context, "shop", None) == (["预算 500 元", "改为 600 元"], last)
    assert await load_handoff_facts(context, "shop", first) == (["改为 600 元"], last)
    assert await load_handoff_facts(context, "shop", last) == ([], last)


async def test_load_handoff_facts_limits_to_latest_fifty(context):
    """超长人工对话只恢复最近 50 条用户原话，最新更正排在最后。"""
    async with get_db_context() as session:
        session.add_all(
            Message(
                id=str(i),
                conversation_id="c",
                role="user",
                content=f"预算 {i} 元",
                extra_metadata={"handoff_user_at": f"2025-01-01T00:00:00.{i:06d}+00:00"},
            )
            for i in range(52)
        )
    texts, cursor = await load_handoff_facts(context, "shop", None)
    assert texts == [f"预算 {i} 元" for i in range(2, 52)]
    assert await load_handoff_facts(context, "shop", cursor) == ([], cursor)


async def test_human_chat_and_websocket_produce_server_only_markers(context, monkeypatch):
    """真实路由保留图片，真实 WS 不信任客户端人工标记，切回 AI 后只读一次。"""
    monkeypatch.setattr(HandoffService, "notify_new_message", AsyncMock())
    forged = {"handoff_user_at": "2020-01-01T00:00:00.000001+00:00"}
    request = ChatRequest.model_validate(
        {
            "conversation_id": "c",
            "user_id": "u",
            "message": "预算 400 元",
            "images": [{"id": "p", "url": "https://example.invalid/p"}],
            "extra_metadata": forged,
        }
    )
    start = datetime.now(UTC)
    response = await chat(request, SimpleNamespace())
    assert "support.human_mode" in "".join([chunk async for chunk in response.body_iterator])
    conn = WSConnection(
        id="user_ws", websocket=None, conversation_id="c", role=WSRole.USER, identity="u"
    )
    await handle_user_send_message(
        conn,
        WSAction.CLIENT_USER_SEND_MESSAGE,
        {
            "content": "预算改为 600 元",
            "message_id": "ws",
            "extra_metadata": forged,
        },
    )
    async with get_db_context() as session:
        conversation = await session.get(Conversation, "c")
        conversation.handoff_state = "ai"
        image = await session.scalar(
            select(Message.extra_metadata).where(Message.message_type == "text_with_images")
        )
        assert image["images"][0]["id"] == "p"
        assert start <= datetime.fromisoformat(image["handoff_user_at"]) <= datetime.now(UTC)
    await handle_user_send_message(
        conn,
        WSAction.CLIENT_USER_SEND_MESSAGE,
        {
            "content": "普通消息",
            "message_id": "ai",
            "extra_metadata": forged,
        },
    )
    texts, cursor = await load_handoff_facts(context, "shop", None)
    assert texts == ["预算 400 元", "预算改为 600 元"]
    assert start <= datetime.fromisoformat(cursor) <= datetime.now(UTC)
    assert await load_handoff_facts(context, "shop", cursor) == ([], cursor)

    # 本轮尚未达到压缩阈值，下一条 AI 请求仍应直接拿到人工阶段修订的条件。
    standard = SummarizationMiddleware(
        model=FakeListChatModel(responses=[]), trigger=("messages", 20), keep=("messages", 5)
    )
    middleware = FactSummaryMiddleware(standard, "shop")
    runtime = Runtime(context=context)
    current = HumanMessage(content="继续推荐", id="resume")
    result = await middleware.abefore_model({"messages": [current]}, runtime)
    (resumed,) = result["messages"]
    assert resumed.content == current.content and resumed.id == current.id
    assert resumed.additional_kwargs[HANDOFF_KEY]["confirmed"] == {"预算": "600元"}
    assert resumed.additional_kwargs[CURSOR_KEY] == cursor
    followup = {"messages": [resumed, HumanMessage(content="换一款")]}
    assert await middleware.abefore_model(followup, runtime) is None


@pytest.mark.parametrize("role,identity", [(WSRole.USER, "other_user"), (WSRole.AGENT, "u")])
async def test_handoff_rejects_wrong_websocket_sender(context, role, identity):
    """不能借其他用户或坐席连接写入将被 AI 恢复的用户条件。"""
    conn = WSConnection(id="ws", websocket=None, conversation_id="c", role=role, identity=identity)
    with pytest.raises(PermissionError):
        await handle_user_send_message(
            conn, WSAction.CLIENT_USER_SEND_MESSAGE, {"content": "预算 1 元"}
        )
    assert await load_handoff_facts(context, "shop", None) == ([], None)
