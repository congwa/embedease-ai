"""使用临时 SQLite、真实 LangChain 子图和本地模型验证并行咨询与访客输出边界。"""

import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest
from langchain.tools import tool
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langgraph.checkpoint.memory import InMemorySaver
from langgraph_agent_kit import ChatContext
from sqlalchemy import update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.config import settings
from app.models.agent import Agent, KnowledgeConfig
from app.models.app_metadata import AppMetadata
from app.schemas.agent import AgentConfig
from app.schemas.system_config import SupervisorGlobalConfig
from app.services.agent.core import factory
from app.services.agent.core.service import agent_service
from app.services.agent.middleware import consultation as team
from app.services.system_config import CONFIG_KEYS

pytestmark = pytest.mark.anyio

QUESTION = "帮我配平板键盘，整套不超过800元"
LEAD = AgentConfig(agent_id="lead", name="店员", type="product", system_prompt="负责最终答复")


def _rulebook():
    """让优先级更高但不可访问的角色先命中，并验证同一专家不会重复执行。"""
    return SupervisorGlobalConfig(
        enabled=True,
        allow_multi_agent=True,
        sub_agents=[
            {"agent_id": key, "name": key, "routing_hints": [" 平板 ", ""]}
            for key in ("lead", "other", "role", "domain", "disabled", "fit", "budget", "extra")
        ],
        routing_policy={
            "rules": [
                {"keywords": ["800"], "target_agent_id": "budget"},
                {"keywords": ["800"], "target_agent_id": "unknown", "priority": 100},
            ]
        },
    )


@pytest.fixture
async def team_db(tmp_path, monkeypatch):
    """服务端允许名单、数据库路由和角色状态分别生效。"""
    monkeypatch.setattr(settings, "SUPERVISOR_ENABLED", True)
    monkeypatch.setattr(settings, "SUPERVISOR_DEFAULT_AGENT_ID", "lead")
    ids = ["lead", "role", "domain", "disabled", "fit", "budget", "extra", "unknown"]
    monkeypatch.setattr(settings, "SUPERVISOR_EXPERT_IDS", ids)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'supervisor.db'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        for table in (AppMetadata, KnowledgeConfig, Agent):
            await conn.run_sync(table.__table__.create)
    async with sessions.begin() as db:
        db.add(AppMetadata(key=CONFIG_KEYS["supervisor"], value=_rulebook().model_dump_json()))
        for key in [*ids, "other"]:
            db.add(
                Agent(
                    id=key,
                    name=key,
                    system_prompt=f"专家-{key}",
                    status="disabled" if key == "disabled" else "enabled",
                    role_tag="planner" if key == "role" else None,
                    business_domain="complaint" if key == "domain" else None,
                )
            )

    @asynccontextmanager
    async def database():
        """与线上一样在咨询前关闭配置读取会话。"""
        async with sessions.begin() as db:
            yield db

    monkeypatch.setattr(team, "get_db_context", database)
    try:
        yield sessions
    finally:
        await engine.dispose()


class _OfflineModel(BaseChatModel):
    """让专家相互等待，串行执行会超时；主图需要一次真实工具查询才能给出综合答复。"""

    requests: list = []
    started: set = set()
    barrier: asyncio.Event
    mode: str = "normal"
    stopped: set = set()

    @property
    def _llm_type(self):
        """标注合成模型。"""
        return "offline"

    def bind_tools(self, tools, **kwargs):
        """主助手允许绑定测试工具。"""
        return self

    def _generate(self, *args, **kwargs):
        """禁止同步方法兜底。"""
        raise AssertionError("unexpected synchronous call")

    async def _agenerate(self, messages, **kwargs):
        """咨询只接收本轮用户文本和独立专家提示。"""
        self.requests.append(messages)
        tag = messages[0].text.splitlines()[0]
        self.started.add(tag)
        if len(self.started) == 2:
            self.barrier.set()
        try:
            await self.barrier.wait()
            if self.mode == "hang" or (self.mode == "partial" and tag == "专家-fit"):
                await asyncio.Event().wait()
            if self.mode == "error" and tag == "专家-budget":
                raise ValueError("private-model-error")
            row = (
                {"check": "budget", "quote": "整套不超过800元", "missing": ""}
                if tag == "专家-budget"
                else {"check": "fit", "quote": "配平板键盘", "missing": "设备型号"}
            )
            reply = AIMessage(content=json.dumps([row], ensure_ascii=False))
            return ChatResult(generations=[ChatGeneration(message=reply)])
        finally:
            self.stopped.add(tag)

    async def _astream(self, messages, **kwargs):
        """第一轮查询货架，第二轮根据合并后的条件追问缺失的平板型号。"""
        self.requests.append(messages)
        if messages[-1].text == "谢谢":
            chunk = AIMessageChunk(content="不客气")
        elif isinstance(messages[-1], ToolMessage):
            body = messages[-3].text
            if "总预算" in body and "设备型号" in body:
                chunk = AIMessageChunk(content="会按整套800元筛选，请问您的平板型号？")
            else:
                chunk = AIMessageChunk(content="缺少协作信息")
        else:
            chunk = AIMessageChunk(
                content="",
                tool_call_chunks=[
                    {"id": "call-one", "name": "search_products", "index": 0, "args": "{}"}
                ],
            )
        yield ChatGenerationChunk(message=chunk)


@pytest.mark.parametrize("isolated", [False, True])
async def test_end_to_end_consultation(team_db, monkeypatch, isolated):
    """真实主图和两个专家图，核验单个最终答复、工具次数、历史隔离及下一轮复位。"""
    lead = _OfflineModel(barrier=asyncio.Event())
    experts = _OfflineModel(barrier=asyncio.Event())
    tool_calls = []

    @tool
    async def search_products() -> str:
        """主 Agent 单次查询商品。"""
        tool_calls.append(1)
        return "有货"

    monkeypatch.setattr(settings, "AGENT_REPLY_STREAM_IDS", ["lead"] if isolated else [])
    monkeypatch.setattr(factory, "build_chat_models", lambda *args: (lead, None))
    monkeypatch.setattr(factory, "get_tools_for_agent", lambda config: [search_products])
    monkeypatch.setattr(factory, "build_middlewares_for_agent", lambda *a, **kw: [])
    client = Mock(return_value=experts)
    monkeypatch.setattr(team, "get_chat_model", client)
    graph = await factory.build_agent(LEAD, InMemorySaver())
    assert client.call_args.kwargs["max_retries"] == 0
    monkeypatch.setattr(agent_service, "get_agent", AsyncMock(return_value=graph))
    emitter = Mock(aemit=AsyncMock())
    context = ChatContext(
        conversation_id="thread", user_id="buyer", assistant_message_id="reply", emitter=emitter
    )
    config = {"configurable": {"thread_id": "thread"}}
    await graph.aupdate_state(
        config, {"messages": [HumanMessage(content="历史订单秘密"), AIMessage(content="历史回复")]}
    )
    for message in (QUESTION, "谢谢"):
        await agent_service.chat_emit(
            message=message,
            conversation_id="thread",
            user_id="buyer",
            context=context,
            agent_id="lead",
        )
    events = [c.args for c in emitter.aemit.await_args_list]
    assert not [event for event in events if event[0] == "error"]
    assert experts.started == experts.stopped == {"专家-budget", "专家-fit"}
    assert len(experts.requests) == 2
    for messages in experts.requests:
        assert len(messages) == 2 and messages[-1].text == QUESTION
        assert "历史订单秘密" not in str(messages)
    assert tool_calls == [1] and len(lead.requests) == 3
    assert "内部核对提示" not in str(lead.requests[-1])
    assert "expert_checks" not in context.model_dump()
    assert "专家-" not in str(events) and "内部核对" not in str(events)
    assert "missing" not in str(events) and "配平板键盘" not in str(events)
    assert [payload["content"] for name, payload in events if name == "assistant.final"] == [
        "会按整套800元筛选，请问您的平板型号？",
        "不客气",
    ]
    state = (await graph.aget_state(config)).values["messages"]
    assert "内部核对" not in str(state) and "专家-" not in str(state)
    assert [m.text for m in state if isinstance(m, HumanMessage)] == [
        "历史订单秘密",
        QUESTION,
        "谢谢",
    ]


async def test_live_route_revocation(team_db):
    """同一缓存图的数据库配置按轮次生效，主助手成为客诉角色后不得继续协作。"""
    assert await team._load_prompts("lead", QUESTION) == ["专家-budget", "专家-fit"]
    assert await team._load_prompts("lead", "没有关键词") == []
    async with team_db.begin() as session:
        await session.execute(update(Agent).where(Agent.id == "budget").values(status="disabled"))
    assert await team._load_prompts("lead", QUESTION) == ["专家-fit", "专家-extra"]
    async with team_db.begin() as session:
        await session.execute(update(Agent).where(Agent.id == "lead").values(role_tag="reviewer"))
    assert await team._load_prompts("lead", QUESTION) == []


@pytest.mark.parametrize("mode, keys", [("partial", ["budget"]), ("error", ["fit"]), ("hang", [])])
async def test_failure_keeps_completed_work(team_db, monkeypatch, mode, keys):
    """超时、全失败或部分失败时，仅复用已完成意见，回收未完成调用。"""
    monkeypatch.setattr(settings, "SUPERVISOR_CONSULT_TIMEOUT", 0.5)
    client = _OfflineModel(barrier=asyncio.Event(), mode=mode)
    result = await team.ConsultationMiddleware("lead", client)._consult(QUESTION)
    assert [check[0] for check in result] == keys
    assert client.stopped == client.started == {"专家-budget", "专家-fit"}


async def test_cancel_cleans_up_all_experts(team_db):
    """主请求取消须传给全部专家，不能转为单助手重试。"""
    client = _OfflineModel(barrier=asyncio.Event(), mode="hang")
    running = asyncio.create_task(team.ConsultationMiddleware("lead", client)._consult(QUESTION))
    await asyncio.wait_for(client.barrier.wait(), timeout=3)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert client.stopped == {"专家-fit", "专家-budget"}


async def test_disabled_scopes_and_invalid_config(team_db, monkeypatch):
    """主助手、专家集合及路由缺一不可，当前轮次读取配置失败时不影响主助手。"""
    factory_mock = Mock(side_effect=RuntimeError("private"))
    monkeypatch.setattr(team, "get_chat_model", factory_mock)
    for config in (
        {"agent_id": "other"},
        {"role_tag": "planner"},
        {"business_domain": "complaint"},
    ):
        assert team.build_consultation(LEAD.model_copy(update=config), None, False) is None
    assert team.build_consultation(LEAD, None, True) is None
    monkeypatch.setattr(settings, "SUPERVISOR_ENABLED", False)
    assert team.build_consultation(LEAD, None, False) is None
    monkeypatch.setattr(settings, "SUPERVISOR_ENABLED", True)
    monkeypatch.setattr(settings, "SUPERVISOR_EXPERT_IDS", [])
    assert team.build_consultation(LEAD, None, False) is None
    factory_mock.assert_not_called()
    monkeypatch.setattr(settings, "SUPERVISOR_EXPERT_IDS", ["fit"])
    assert team.build_consultation(LEAD, None, False) is None
    factory_mock.assert_called_once()
    for flag in ("enabled", "allow_multi_agent"):
        assert team._route(_rulebook().model_copy(update={flag: False}), "lead", QUESTION) == []
    policy = _rulebook()
    policy.routing_policy.type = "intent"
    assert team._route(policy, "lead", QUESTION) == []
    monkeypatch.setattr(
        team, "get_effective_supervisor_config", AsyncMock(side_effect=ValueError("bad"))
    )
    client = _OfflineModel(barrier=asyncio.Event())
    assert await team.ConsultationMiddleware("lead", client)._consult(QUESTION) == ()
    assert client.requests == []


async def test_reject_untrusted_expert_values():
    """专家不能凭空加入订单、授权、退款承诺、拒答或额外指令。"""
    normal = {"check": "fit", "quote": "平板", "missing": "设备型号"}
    raw = json.dumps([normal], ensure_ascii=False)
    assert team._validated_checks(AIMessage(content=raw), QUESTION) == (
        ("fit", "平板", "设备型号"),
    )
    for row in [
        {"check": "refund"},
        {"quote": "授权退款"},
        {"missing": "私密信息"},
        {"quote": ""},
        {"other": "tool_input"},
        {"check": []},
    ]:
        assert (
            team._validated_checks(AIMessage(content=json.dumps([{**normal, **row}])), QUESTION)
            == ()
        )
    for msg in [
        AIMessage(content=raw, additional_kwargs={"refusal": "no"}),
        AIMessage(content=raw, tool_calls=[{"id": "1", "name": "refund", "args": {}}]),
        AIMessage(content="this is a note"),
        AIMessage(content=raw * 50),
        AIMessage(content=json.dumps([normal] * 4)),
        AIMessage(content="{}"),
    ]:
        assert team._validated_checks(msg, QUESTION) == ()


async def test_concurrent_requests_and_meter(team_db, monkeypatch):
    """并行请求的计量分别归属主助手，不继承父任务的其他变量或对方的核对项。"""
    from contextvars import ContextVar

    from langchain_core.callbacks import BaseCallbackHandler

    from app.core.agent_meter import meter

    private = ContextVar("private", default="")
    records = []

    async def observe(self, messages, **kwargs):
        """实际调用层观察不同子任务能读取的状态。"""
        await asyncio.sleep(0)
        text = messages[-1].text
        records.append((text, meter.get(), private.get()))
        row = {"check": "fit", "quote": text, "missing": "设备型号"}
        return ChatResult(
            generations=[ChatGeneration(message=AIMessage(content=json.dumps([row])))]
        )

    monkeypatch.setattr(_OfflineModel, "_agenerate", observe)
    middleware = team.ConsultationMiddleware("lead", _OfflineModel(barrier=asyncio.Event()))

    async def one(query, counter):
        """模拟一条独立的主对话请求。"""
        meter.set(counter)
        private.set(query)
        return await middleware._consult(query)

    a, b = BaseCallbackHandler(), BaseCallbackHandler()
    first, second = await asyncio.gather(one("甲平板", a), one("乙平板", b))
    assert first == (("fit", "甲平板", "设备型号"),) and second == (("fit", "乙平板", "设备型号"),)
    assert records.count(("甲平板", a, "")) == records.count(("乙平板", b, "")) == 2


async def test_privacy_before_experts_and_annotations_after_memory(team_db, monkeypatch):
    """主助手启用的输入脱敏同样覆盖专家，临时提示不能污染记忆检索用的用户条件。"""
    from langchain.agents.middleware import wrap_model_call
    from langchain.agents.middleware.pii import PIIMiddleware

    seen = []

    @wrap_model_call
    async def observe(request, handler):
        """模拟记忆检索读入最近一条消息。"""
        seen.append(request.messages[-1].text)
        return await handler(request)

    lead = _OfflineModel(barrier=asyncio.Event())
    experts = _OfflineModel(barrier=asyncio.Event())
    monkeypatch.setattr(factory, "build_chat_models", lambda *args: (lead, None))
    monkeypatch.setattr(factory, "get_tools_for_agent", lambda config: [])
    monkeypatch.setattr(
        factory,
        "build_middlewares_for_agent",
        lambda *args, **kwargs: [PIIMiddleware("email", strategy="redact"), observe],
    )
    monkeypatch.setattr(team, "get_chat_model", Mock(return_value=experts))
    graph = await factory.build_agent(LEAD, InMemorySaver())
    context = ChatContext(
        conversation_id="pii", user_id="buyer", assistant_message_id="answer", emitter=Mock()
    )
    message = QUESTION + " 邮件联系 test@example.com"
    async for _ in graph.astream(
        {"messages": [HumanMessage(content=message)]},
        config={"configurable": {"thread_id": "pii"}},
        context=context,
        stream_mode="messages",
    ):
        pass
    assert len(experts.requests) == 2 and "test@example.com" not in str(experts.requests)
    assert "内部核对提示" not in str(seen)
    assert "内部核对提示" in str(lead.requests)
