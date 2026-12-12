"""真实模型回调、异步数据库和报表 HTTP 链路，传输层始终使用合成数据。"""

import asyncio
import json
import os
from contextlib import asynccontextmanager
from contextvars import ContextVar
from hashlib import sha256
from secrets import token_urlsafe
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from sqlalchemy import select
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core import database, llm
from app.core.agent_meter import cost_context, meter
from app.core.config import settings
from app.core.db.provider import PostgresProvider, SQLiteProvider
from app.models import Agent, AgentModelCall, Base, Conversation, User
from app.routers import chat
from app.routers.admin import router
from app.services import agent_costs

pytestmark = pytest.mark.anyio
PATH = "/api/v1/admin/agent-costs"
PG = os.environ.get("CHECKPOINT_TEST_POSTGRES_DSN")
RATE = dict(
    provider="vendor",
    model="shop-v1",
    currency="CNY",
    input_per_million="0.35",
    output_per_million="3.8",
)
USAGE = {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15}


@pytest.fixture(params=["sqlite", "postgres"] if PG else ["sqlite"])
async def report(request, monkeypatch, tmp_path):
    """针对每个用例提供独立的数据库、测试令牌、单价和应用。"""
    if request.param == "sqlite":
        provider = SQLiteProvider(f"sqlite+aiosqlite:///{tmp_path / 'costs.db'}")
    else:
        schema = f"costs_{uuid4().hex}"
        url = make_url(PG).set(drivername="postgresql+asyncpg")
        provider = PostgresProvider(url.render_as_string(hide_password=False))
        provider.engine.update_execution_options(schema_translate_map={None: schema})
        async with provider.engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
    try:
        await provider.init_db(Base)
        monkeypatch.setattr(database, "get_database_provider", lambda: provider)
        tokens = [token_urlsafe(32) for _ in range(2)]
        readers = [
            {"sha256": sha256(token.encode()).hexdigest(), "agent_ids": [agent_id]}
            for token, agent_id in zip(tokens, ["shop", "support"], strict=True)
        ]
        monkeypatch.setattr(settings, "AGENT_COST_READERS", json.dumps(readers))
        monkeypatch.setattr(settings, "AGENT_COST_PRICES", json.dumps([RATE]))
        app = FastAPI()
        app.include_router(router)
        app.include_router(chat.router)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://local"
        ) as client:
            yield (
                client,
                provider.session_factory,
                [{"Authorization": f"Bearer {token}"} for token in tokens],
            )
    finally:
        if request.param == "postgres":
            async with provider.engine.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True))
        await provider.close()


async def _reply(*usages, model="shop-v1"):
    """供应商按运行顺序提供完整用量、缺失用量或失败状态。"""
    fake = FakeMessagesListChatModel(
        metadata={"cost_provider": "vendor", "cost_model": model},
        responses=[AIMessage(content="confidential-answer", usage_metadata=u) for u in usages],
    )
    for _ in usages:
        await fake.ainvoke("private-message")
    yield "public-reply"


async def _consume(source, agent="shop"):
    """完整消费一轮，保证数据库在模型结束后完成提交。"""
    return [part async for part in agent_costs.meter_stream(agent, source)]


async def test_access_scope_and_concurrent_turns(report, monkeypatch):
    """并发会话按 Agent 隔离，历史价格固定，不暴露消息、身份或原始调用 ID。"""
    client, sessions, (shop, support) = report
    await asyncio.gather(
        _consume(_reply(USAGE, USAGE)),
        _consume(_reply(USAGE)),
        _consume(_reply(USAGE), "support"),
        _consume(_reply(USAGE), "disabled"),
    )
    assert meter.get() is None
    async with sessions() as db:
        rows = (await db.scalars(select(AgentModelCall))).all()
        assert len(rows) == 4
        assert all("private-message" not in str(vars(row)) for row in rows)
    assert (await client.get(PATH)).status_code == 401
    assert (
        await client.get(PATH, headers={"Authorization": "Bearer " + "x" * 40})
    ).status_code == 401
    assert (await client.get(PATH, headers=shop, params={"agent_id": "support"})).status_code == 403
    result = await client.get(PATH, headers=shop)
    assert result.status_code == 200
    assert result.headers["cache-control"] == "no-store"
    assert not any(s in result.text for s in ("private-message", "confidential-answer", "turn_id"))
    (group,) = result.json()["groups"]
    assert group["calls"] == group["priced_calls"] == 3
    assert group["turns"] == 2 and group["agent_id"] == "shop"
    assert group["known_input_tokens"] == 30 and group["known_output_tokens"] == 15
    assert group["estimated_cost"] == "0.0000675"
    assert group["mean_cost_per_turn"] == "0.00003375"
    assert group["mean_latency_ms"] >= 0
    monkeypatch.setattr(settings, "AGENT_COST_PRICES", json.dumps([{**RATE, "currency": "USD"}]))
    await _consume(_reply(USAGE))
    assert [row["currency"] for row in (await client.get(PATH, headers=shop)).json()["groups"]] == [
        "CNY",
        "USD",
    ]
    assert (await client.get(PATH, headers=support)).json()["groups"][0]["calls"] == 1
    for params in [{"start": "2020-01-01", "end": "2020-01-01"}, {"model": "missing"}]:
        assert (await client.get(PATH, headers=shop, params=params)).json()["groups"] == []
    for params in [
        {"start": "2020-01-01", "end": "2020-12-31"},
        {"start": "2020-03-01", "end": "2020-01-01"},
    ]:
        assert (await client.get(PATH, headers=shop, params=params)).status_code == 422


async def test_invalid_config_disables_collection(report, monkeypatch):
    """未配置、凭证重复或格式损坏时，报表和采集均不能启用。"""
    client, _, (headers, _) = report
    duplicate = json.loads(settings.AGENT_COST_READERS) * 2
    for raw in ("", "invalid", json.dumps(duplicate)):
        monkeypatch.setattr(settings, "AGENT_COST_READERS", raw)
        source = _reply(USAGE)
        assert agent_costs.meter_stream("shop", source) is source
        assert (await client.get(PATH, headers=headers)).status_code == 404
    assert "AGENT_COST_READERS" not in settings.model_dump()


async def test_missing_receipts_and_price_coverage(report, monkeypatch):
    """缺失、零值占位或不一致回执均不按免费处理，零费率与未知费率不同。"""
    client, _, (headers, _) = report
    await _consume(_reply(USAGE, None, dict.fromkeys(USAGE, 0), {**USAGE, "total_tokens": 80}))
    await _consume(_reply(USAGE, model="new"))
    groups = (await client.get(PATH, headers=headers)).json()["groups"]
    missing, partial = groups
    assert missing["currency"] is missing["estimated_cost"] is missing["known_cost"] is None
    assert missing["known_input_tokens"] == 10 and missing["priced_calls"] == 0
    assert partial["estimated_cost"] is None and partial["known_cost"] == "0.0000225"
    assert partial["mean_cost_per_turn"] is None
    assert partial["missing_usage_calls"] == 3 and partial["priced_calls"] == 1
    for raw in ("bad", json.dumps([RATE, RATE]), json.dumps([{**RATE, "output_per_million": -1}])):
        monkeypatch.setattr(settings, "AGENT_COST_PRICES", raw)
        assert not agent_costs._rates()
    free = {**RATE, "input_per_million": 0, "output_per_million": 0, "model": "free"}
    monkeypatch.setattr(settings, "AGENT_COST_PRICES", json.dumps([free]))
    await _consume(_reply(USAGE, model="free"))
    free_result = await client.get(PATH, headers=headers, params={"model": "free"})
    assert free_result.json()["groups"][0]["estimated_cost"] == "0"


async def test_specialists_and_interruption(report):
    """只传递计量上下文给独立专家，重复终态、错误或提前断流均按一次尝试记。"""
    client, _, (headers, _) = report
    private = ContextVar("private", default=None)
    private.set("sensitive")

    async def collaborator():
        """专家回调不携带请求上下文。"""
        assert private.get() is None
        return [v async for v in _reply(USAGE)]

    async def stream():
        """首个模型失败，第二个模型在流关闭时仍没有终态。"""
        await asyncio.create_task(collaborator(), context=cost_context())
        handler = meter.get()
        run = uuid4()
        for rid in (run, uuid4()):
            handler.on_chat_model_start(
                {}, [], run_id=rid, metadata={"cost_model": "shop-v1", "cost_provider": "vendor"}
            )
        for _ in range(2):
            handler.on_llm_error(ValueError("private-error"), run_id=run)
        yield "partial"

    source = agent_costs.meter_stream("shop", stream())
    assert await anext(source) == "partial"
    assert meter.get() is None
    await asyncio.create_task(source.aclose())
    result = await client.get(PATH, headers=headers)
    assert "private-error" not in result.text
    (group,) = result.json()["groups"]
    assert group["calls"] == 3 and group["turns"] == 1
    assert group["failed_calls"] == group["interrupted_calls"] == 1
    assert group["estimated_cost"] is None and group["known_cost"] == "0.0000225"


async def test_store_failure_keeps_reply(report, monkeypatch):
    """统计写入失败时仍完成聊天，不重跑模型。"""

    @asynccontextmanager
    async def failed_store():
        """模拟独立事务失败。"""
        raise RuntimeError("offline")
        yield

    monkeypatch.setattr(agent_costs, "get_db_context", failed_store)
    assert await _consume(_reply(USAGE)) == ["public-reply"]


async def test_agent_graph_stream_with_usage_receipt(report, monkeypatch):
    """走实际适配器、流式图和标准回执，验证供应商标签和多分片总计。"""
    client, _, (headers, _) = report
    requests = []

    async def respond(request):
        """兼容端点只在流末尾提供一次用量。"""
        requests.append(json.loads(request.content))
        chunks = []
        for delta in [{"role": "assistant", "content": "first"}, {"content": "second"}, {}, None]:
            item = {
                "id": "chatcmpl-1",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "versioned",
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": None if delta else "stop"}
                ]
                if delta is not None
                else [],
            }
            if delta is None:
                item["usage"] = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
            chunks.append(f"data: {json.dumps(item)}\n\n")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(chunks) + "data: [DONE]\n\n",
        )

    monkeypatch.setattr(settings, "MODELS_DEV_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_COST_STREAM_USAGE_PROVIDERS", ["vendor"])
    factory = llm.create_chat_model
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as transport:
        monkeypatch.setattr(
            llm,
            "create_chat_model",
            lambda **kwargs: factory(**kwargs, http_async_client=transport, streaming=True),
        )
        graph = create_agent(
            llm.get_chat_model.__wrapped__(
                provider="vendor",
                model="shop-v1",
                base_url="https://example.invalid",
                api_key="test",
            )
        )

        async def stream():
            """直接使用 LangChain 图的消息流。"""
            async for msg, _ in graph.astream(
                {"messages": [("user", "synthetic")]}, stream_mode="messages"
            ):
                yield msg.text

        assert "".join(await _consume(stream())) == "firstsecond"
    assert len(requests) == 1 and requests[0]["stream_options"]["include_usage"]
    (group,) = (await client.get(PATH, headers=headers)).json()["groups"]
    assert group["calls"] == 1 and group["provider"] == "vendor" and group["model"] == "shop-v1"
    assert group["estimated_cost"] == "0.0000225"


async def test_chat_route_scopes_costs_to_bound_agent(report, monkeypatch):
    """真实 SSE 路由只在会话归属校验后计量，不向访客推送后台费用。"""
    client, sessions, (headers, _) = report
    async with sessions.begin() as db:
        db.add_all([Agent(id="shop", name="店铺", system_prompt="问答"), User(id="visitor")])
        await db.flush()
        db.add(Conversation(id="private-session", user_id="visitor", agent_id="shop"))

    class ChatStream:
        """在工作任务内模拟两次模型调用，替代依赖外部服务的聊天编排器。"""

        def __init__(self, **kwargs):
            """校验运行配置来自已绑定的会话。"""
            assert kwargs["agent_id"] == "shop"

        async def run(self):
            """模拟模型运行任务继承计量上下文。"""

            async def worker():
                """模拟普通导购的一轮工具前后问答。"""
                return [v async for v in _reply(USAGE, USAGE)]

            (reply,) = await asyncio.create_task(worker())
            yield {"type": "assistant.final", "payload": {"content": reply}}

    monkeypatch.setattr(chat, "get_chat_stream_orchestrator", lambda: ChatStream)
    body = dict(user_id="visitor", conversation_id="private-session", message="hello")
    denied = await client.post("/api/v1/chat", json={**body, "agent_id": "support"})
    assert denied.status_code == 409
    response = await client.post("/api/v1/chat", json=body)
    assert "public-reply" in response.text
    assert all(k not in response.text for k in ("estimated_cost", "vendor", "shop-v1"))
    result = await client.get(PATH, headers=headers)
    assert "private-session" not in result.text and "visitor" not in result.text
    (group,) = result.json()["groups"]
    assert group["turns"] == 1 and group["calls"] == 2


async def test_fallback_and_private_labels(report):
    """失败主模型、成功备用模型和非法供应商标识不可套用同一价格。"""
    client, _, (headers, _) = report

    async def stream():
        """验证请求模型归属、原始回执缺字段以及标签脱敏。"""
        handler = meter.get()
        run = uuid4()
        handler.on_chat_model_start(
            {}, [], run_id=run, metadata={"cost_model": "primary", "cost_provider": "vendor"}
        )
        handler.on_llm_error(TimeoutError("backend"), run_id=run)
        for label in ("vendor", "https://private.example"):
            response = AIMessage(content="reply", usage_metadata=USAGE)
            if label != "vendor":
                response.response_metadata["token_usage"] = {"prompt_tokens": 10}
            model = FakeMessagesListChatModel(
                metadata={"cost_provider": label, "cost_model": "shop-v1"}, responses=[response]
            )
            await model.ainvoke("question")
        yield "done"

    assert await _consume(stream()) == ["done"]
    result = await client.get(PATH, headers=headers)
    assert "private.example" not in result.text
    groups = {(row["provider"], row["model"]): row for row in result.json()["groups"]}
    assert groups["vendor", "primary"]["failed_calls"] == 1
    assert groups["vendor", "primary"]["estimated_cost"] is None
    assert groups[None, "shop-v1"]["missing_usage_calls"] == 1
    assert groups["vendor", "shop-v1"]["estimated_cost"] == "0.0000225"
