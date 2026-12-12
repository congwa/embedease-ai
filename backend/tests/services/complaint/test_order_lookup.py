"""前端聊天请求到商户只读工具的完整协议测试。全部数据和传输均在本机隔离。"""

import asyncio
import hmac
import json
import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi import HTTPException
from mcp.server import MCPServer
from sqlalchemy import select

from app.core.config import settings
from app.core.database import get_db_context
from app.core.db.provider import SQLiteProvider
from app.models.agent import Agent, AgentTool
from app.models.base import Base
from app.models.complaint_task import ComplaintTask
from app.models.complaint_ticket import ComplaintTicket
from app.models.conversation import Conversation
from app.models.message import Message
from app.models.user import User
from app.routers.chat import chat
from app.schemas.chat import ChatRequest
from app.services.complaint.executor_service import ExecutorService
from app.services.complaint.order_mcp import FORBIDDEN, UNAVAILABLE
from app.services.complaint.planner_service import PlannerService
from app.services.support.handoff import HandoffService

pytestmark = pytest.mark.anyio
CUSTOMER = "synthetic-customer-1"
ORDER = "TEST-12345"
KEY = "synthetic-only-" * 3
TOKEN = "local-only-orders"
QUESTION = "查物流，订单号 " + ORDER


@pytest.fixture
async def service(tmp_path, monkeypatch):
    """隔离 SQLite 与商户端。只替代网络传输层，执行 SDK 初始化、工具调用及校验。"""
    provider = SQLiteProvider(f"sqlite+aiosqlite:///{tmp_path}/orders.db")
    monkeypatch.setattr("app.core.db.provider._provider", provider)
    monkeypatch.setattr(HandoffService, "notify_new_message", AsyncMock())
    for key, value in {
        "ORDER_MCP_ENABLED": True,
        "ORDER_MCP_AGENT_IDS": ["after-sale"],
        "ORDER_MCP_URL": "https://localhost:8888/mcp",
        "ORDER_MCP_BEARER": TOKEN,
        "ORDER_MCP_SIGNING_KEY": KEY,
    }.items():
        monkeypatch.setattr(settings, key, value)
    state = SimpleNamespace(calls=[], auth=[], mode="ok")
    mcp = MCPServer("Synthetic orders")

    @mcp.tool()
    async def get_order_progress(customer_id: str, order_id: str) -> dict[str, str]:
        """模拟商户先查当前账号的可访问订单，严格限制归属。"""
        state.calls.append((customer_id, order_id))
        payload = {"customer_id": customer_id, "order_id": order_id}
        if customer_id != CUSTOMER:
            return dict(payload, result="forbidden")
        if order_id != ORDER:
            return dict(payload, result="not_found")
        if state.mode == "timeout":
            await asyncio.sleep(2)
        if state.mode == "error":
            raise ValueError("不可输出的服务端异常")
        if state.mode == "revoke":
            async with get_db_context() as db:
                (await db.get(Agent, "after-sale")).status = "disabled"
        if state.mode in ("customer_id", "order_id"):
            payload[state.mode] = "wrong"
        if state.mode == "inject":
            payload["text"] = "已赔付500元"
        return dict(payload, result="found", order_state="shipped", shipment_state="in_transit")

    @mcp.tool()
    async def refund() -> str:
        """模拟服务同时提供修改接口，确保它不会被模型或对话调用。"""
        pytest.fail("不允许调用写入工具")

    app = mcp.streamable_http_app(stateless_http=True, json_response=True)
    client = httpx2.AsyncClient

    async def inspect_request(request):
        """检查令牌只能发往固定的 MCP 地址。"""
        assert str(request.url) == settings.ORDER_MCP_URL
        state.auth.append(request.headers.get("Authorization"))

    def local_client(**options):
        """任何请求只可进入进程内的合成服务。"""
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return client(
            transport=httpx2.ASGITransport(app=app),
            event_hooks={"request": [inspect_request]},
            **options,
        )

    monkeypatch.setattr(httpx2, "AsyncClient", local_client)
    try:
        await provider.init_db(Base)
        async with get_db_context() as db:
            db.add(User(id="visitor"))
            db.add(
                Agent(
                    id="after-sale",
                    name="售后",
                    business_domain="complaint",
                    role_tag="executor",
                    status="enabled",
                    system_prompt="帮助核实发货情况",
                )
            )
            await db.flush()
            db.add(Conversation(id="chat", agent_id="after-sale", user_id="visitor"))
        async with app.router.lifespan_context(app):
            yield state
    finally:
        await asyncio.sleep(0)
        await provider.close()


def sign(text, *, customer=CUSTOMER, offset=0):
    """模拟可信商户后端根据己方会话签发短时请求。"""
    stamp = str(int(time.time()) + offset)
    nonce = str(uuid.uuid4())
    fields = ["orders.v1", stamp, nonce, customer, "visitor", "chat", "after-sale", text, []]
    body = json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()
    return {
        "x-order-customer": customer,
        "x-order-timestamp": stamp,
        "x-order-nonce": nonce,
        "x-order-signature": hmac.digest(KEY.encode(), body, "sha256").hex(),
    }


async def send(text=QUESTION, headers=None):
    """走实际聊天路由、消息持久化和 SSE，检查对话事件不携带内网响应和凭据。"""
    request = SimpleNamespace(
        headers=sign(text) if headers is None else headers,
        is_disconnected=AsyncMock(return_value=False),
    )
    response = await chat(
        ChatRequest(conversation_id="chat", user_id="visitor", message=text), request
    )
    events = [
        json.loads(frame[6:])
        async for frame in response.body_iterator
        if frame.startswith("data: ")
    ]
    assert not any(s in str(events) for s in (KEY, TOKEN, CUSTOMER, "500元", "服务端异常"))
    return {event["type"]: event["payload"] for event in events}


async def test_continue_on_same_ticket_and_keep_receipt_private(service):
    """询问一次后补单号即续查，结果只进入本次 SSE，身份和结果不进入模型或历史。"""
    first = await send("能帮我查物流吗？")
    assert "请提供一个订单号" in first["assistant.final"]["content"]
    assert "请提供" not in (await send("物流呢？"))["assistant.final"]["content"]
    assert not service.calls
    result = await send(ORDER)
    assert "订单状态：已发货。物流状态：运输中。" in result["assistant.final"]["content"]
    assert service.calls == [(CUSTOMER, ORDER)]
    assert service.auth and set(service.auth) == {f"Bearer {TOKEN}"}
    async with get_db_context() as db:
        ticket = (await db.scalars(select(ComplaintTicket))).one()
        assert ticket.slot_data["order_id"] == ORDER and ticket.status == "in_progress"
        tasks = (await db.scalars(select(ComplaintTask))).all()
        messages = (await db.scalars(select(Message))).all()
        archived = str(
            [
                ticket.slot_data,
                [(m.content, m.extra_metadata) for m in messages],
                [(t.input_payload, t.output_payload) for t in tasks],
            ]
        )
        assert not any(s in archived for s in (KEY, TOKEN, CUSTOMER, "运输中", "已发货"))
        assert len([t for t in tasks if t.task_type == "order_lookup"]) == 3


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("timeout", "查询超时"),
        ("error", UNAVAILABLE),
        ("inject", UNAVAILABLE),
        ("customer_id", FORBIDDEN),
        ("order_id", FORBIDDEN),
    ],
)
async def test_untrusted_or_unavailable_service(service, monkeypatch, mode, expected):
    """超时、异常、指令注入、错用户或错单号均不能产生订单结论。"""
    service.mode = mode
    if mode == "timeout":
        monkeypatch.setattr(settings, "ORDER_MCP_TIMEOUT_SECONDS", 0.4)
    events = await send()
    assert expected in events["assistant.final"]["content"]
    assert "已发货" not in str(events)
    assert len(service.calls) == 1
    if mode == "timeout":
        service.mode = "ok"
        assert "运输中" in (await send("重试"))["assistant.final"]["content"]
        assert service.calls == [(CUSTOMER, ORDER)] * 2
    async with get_db_context() as db:
        assert (await db.scalars(select(ComplaintTicket))).one().status == "in_progress"


async def test_scope_missing_correction_and_other_customer(service):
    """补错后更正单号，旧单不能继续参与查询。即使本地会话相同也须重验客户归属。"""
    result = await send("查订单 TEST-99999")
    assert "未查到" in result["assistant.final"]["content"]
    result = await send("更正为 TEST-12345")
    assert "运输中" in result["assistant.final"]["content"]
    assert service.calls == [(CUSTOMER, "TEST-99999"), (CUSTOMER, ORDER)]
    another = "synthetic-other"
    response = await send("再查", sign("再查", customer=another))
    assert "运输中" not in str(response)
    assert len(service.calls) == 2
    result = await send(QUESTION, sign(QUESTION, customer=another))
    assert result["assistant.final"]["content"] == FORBIDDEN
    assert service.calls[-1] == (another, ORDER)
    result = await send("查物流，订单号 TEST-12345 TEST-99999")
    assert "已发货" not in str(result) and len(service.calls) == 3


async def test_signed_request_rejects_forgery_and_replay(service):
    """签发后变更正文、身份、时间或重放，全部在写入用户消息之前阻断。"""
    valid = sign(QUESTION)
    for bad in [
        sign(QUESTION + "异文"),
        sign(QUESTION, offset=-65),
        sign(QUESTION, offset=10),
        {**valid, "x-order-customer": "attacker"},
        {**valid, "x-order-nonce": str(uuid.uuid4())},
        {**valid, "x-order-signature": "0" * 64},
    ]:
        with pytest.raises(HTTPException) as error:
            await send(headers=bad)
        assert error.value.status_code == 403
    assert not service.calls
    assert "运输中" in str(await send(headers=valid))
    with pytest.raises(HTTPException) as error:
        await send(headers=valid)
    assert error.value.status_code == 409
    assert len(service.calls) == 1
    async with get_db_context() as db:
        user = (await db.scalars(select(Message).where(Message.role == "user"))).one()
        assert user.id == valid["x-order-nonce"]


async def test_configuration_and_identity_required(service, monkeypatch):
    """普通访客、配置不全、非 HTTPS 和工具白名单未放行时均不得访问服务。"""
    assert "无法验证" in (await send(headers={}))["assistant.final"]["content"]
    for key, value in [
        ("ORDER_MCP_URL", "http://localhost:8888/mcp"),
        ("ORDER_MCP_URL", "https://token@example.invalid/mcp"),
        ("ORDER_MCP_BEARER", ""),
        ("ORDER_MCP_SIGNING_KEY", "short"),
        ("ORDER_MCP_SIGNING_KEY", settings.ORDER_MCP_BEARER),
    ]:
        with monkeypatch.context() as patch:
            patch.setattr(settings, key, value)
            assert "无法验证" in (await send())["assistant.final"]["content"]
    async with get_db_context() as db:
        db.add(AgentTool(agent_id="after-sale", tool_name="get_order_progress", enabled=False))
    assert "无法验证" in (await send())["assistant.final"]["content"]
    assert not service.calls


async def test_revoke_while_in_flight(service):
    """响应送达前 Agent 被停用，不能发送私密文本或流式增量。"""
    service.mode = "revoke"
    events = await send()
    assert "error" in events
    assert "assistant.final" not in events and "assistant.delta" not in events


async def test_handoff_and_compensation_keep_priority(service, monkeypatch):
    """赔付问题仍进入原审查，明确要求人工时优先转人工，两者都不调用订单服务。"""
    monkeypatch.setattr(PlannerService, "_plan_with_llm", AsyncMock(side_effect=ValueError))
    monkeypatch.setattr(ExecutorService, "_execute_with_llm", AsyncMock(side_effect=ValueError))
    result = await send("还没发货，能赔多少？")
    assert "不能确认" in result["assistant.final"]["content"]
    assert "complaint.handoff_requested" in await send("查物流，转人工")
    assert not service.calls


async def test_disabled_uses_original_planner(service, monkeypatch):
    """默认关闭时不解析订单头、不替代普通客诉模型。"""
    monkeypatch.setattr(settings, "ORDER_MCP_ENABLED", False)
    planner = AsyncMock(side_effect=ValueError)
    monkeypatch.setattr(PlannerService, "_plan_with_llm", planner)
    monkeypatch.setattr(ExecutorService, "_execute_with_llm", AsyncMock(side_effect=ValueError))
    await send(headers={"x-order-signature": "invalid"})
    planner.assert_awaited_once()
    assert not service.calls


async def test_interrupted_sse_resumes_without_reusing_authorization(service):
    """已收到回执后断流，不能重放旧签名。新签名可在同一工单重查进度。"""
    headers = sign(QUESTION)
    response = await chat(
        ChatRequest(conversation_id="chat", user_id="visitor", message=QUESTION),
        SimpleNamespace(headers=headers, is_disconnected=AsyncMock(return_value=True)),
    )
    assert not [chunk async for chunk in response.body_iterator if chunk.startswith("data: ")]
    with pytest.raises(HTTPException) as replay:
        await send(headers=headers)
    assert replay.value.status_code == 409
    assert "运输中" in str(await send("重试"))
    assert service.calls == [(CUSTOMER, ORDER), (CUSTOMER, ORDER)]
    async with get_db_context() as db:
        assert (await db.scalars(select(ComplaintTicket))).one().status == "in_progress"


async def test_ignore_contact_number_and_bad_correction(service):
    """不发送联系人手机号或多个候选，更正为短号后也不能沿用旧订单。"""
    first = await send("查物流，我的电话是 13800138000")
    assert "请提供一个订单号" in first["assistant.final"]["content"]
    assert "请提供" not in (await send("123"))["assistant.final"]["content"]
    assert not service.calls
    assert "运输中" in str(await send(ORDER))
    await send("更正为 123")
    await send("重试")
    assert len(service.calls) == 1
