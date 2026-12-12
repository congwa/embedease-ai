"""通过隔离数据库和真实客诉调用链检验政策原文、审查与转人工边界。"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlsplit

import pytest
from langchain_core.messages import AIMessage, ToolMessage
from sqlalchemy import select

from app.core.config import settings
from app.core.database import get_db_context
from app.core.db.provider import SQLiteProvider
from app.models.agent import Agent, AgentTool, FAQEntry, KnowledgeConfig
from app.models.base import Base
from app.models.complaint_ticket import ComplaintTicket
from app.models.conversation import Conversation
from app.models.knowledge_document import (
    Document,
    DocumentChunk,
    DocumentRevision,
    MessageCitation,
    RagSource,
)
from app.models.message import Message
from app.models.user import User
from app.routers.agents import create_agent
from app.routers.chat import chat
from app.routers.knowledge_documents import read_citation
from app.schemas.agent import AgentCreate
from app.schemas.chat import ChatRequest
from app.schemas.complaint import ExecutorResult
from app.schemas.websocket import WSRole
from app.services.agent.core.config import AgentConfigLoader
from app.services.agent.tools.complaint.case_sop_search import create_complaint_case_sop_search_tool
from app.services.agent.tools.complaint.faq_search import create_complaint_faq_search_tool
from app.services.agent.tools.complaint.policy_search import create_complaint_policy_search_tool
from app.services.complaint.approval_access import ApprovalOperator
from app.services.complaint.approval_scope import load_scope
from app.services.complaint.evidence import record_tool_result, review_evidence
from app.services.complaint.planner_service import PlannerService
from app.services.knowledge.rag.citations import history_metadata
from app.services.support.handoff import HandoffService
from app.services.websocket.manager import WSConnection

pytestmark = pytest.mark.anyio
CLAUSE = "超过约定发货时间仍未发货的普通订单，可以申请延迟发货补偿。"
HIT = {
    "title": "商家履约规则",
    "content": CLAUSE,
    "document_id": "doc",
    "chunk_id": "chunk",
    "revision_id": "rev",
}


def revision(identifier):
    """构造一个已发布的文档修订，便于验证旧引用。"""
    return DocumentRevision(
        id=identifier,
        document_id="doc",
        version=1 if identifier == "rev" else 2,
        object_key="test",
        filename="test.txt",
        mime_type="text/plain",
        size=100,
        file_hash="hash",
        processing_hash="hash",
        profile={},
        collection="policy",
        chunk_size=240,
        chunk_overlap=0,
        full_text=CLAUSE,
        status="ready",
    )


@pytest.fixture
async def case(tmp_path, monkeypatch):
    """创建公开政策源和客诉 Agent。只替代外部模型、检索命中和通知。"""
    provider = SQLiteProvider(f"sqlite+aiosqlite:///{tmp_path}/complaint.db")
    monkeypatch.setattr("app.core.db.provider._provider", provider)
    monkeypatch.setattr(settings, "KNOWLEDGE_RAG_ENABLED", True)
    monkeypatch.setattr(settings, "KNOWLEDGE_SIGNING_KEY", "test-only-" * 5)
    monkeypatch.setattr(HandoffService, "notify_new_message", AsyncMock())
    monkeypatch.setattr(PlannerService, "_plan_with_llm", PlannerService._plan_with_rules)
    search = AsyncMock(return_value=[HIT])
    monkeypatch.setattr("app.services.knowledge.rag.service.search", search)
    model = MagicMock()
    invoke = AsyncMock(return_value=AIMessage(content="已赔付999元 [S1]"))
    model.bind_tools.return_value.ainvoke = invoke
    monkeypatch.setattr("app.core.llm.get_chat_model", lambda: model)
    try:
        await provider.init_db(Base)
        async with get_db_context() as db:
            db.add(User(id="user"))
            db.add(KnowledgeConfig(id="policy", name="公开条款", type="vector"))
            db.add(KnowledgeConfig(id="private", name="内部资料", type="vector"))
            await db.flush()
            db.add(RagSource(config_id="policy"))
            db.add(
                Document(
                    id="doc",
                    config_id="policy",
                    title=HIT["title"],
                    source_type="text",
                    current_revision_id="rev",
                )
            )
            await db.flush()
            db.add_all([revision("rev"), revision("next")])
            await db.flush()
            db.add(
                DocumentChunk(
                    id="chunk",
                    revision_id="rev",
                    chunk_index=0,
                    content=CLAUSE,
                    start_offset=0,
                    end_offset=len(CLAUSE),
                )
            )
            agent = await create_agent(
                AgentCreate(
                    name="售后",
                    type="custom",
                    system_prompt="帮助核实发货情况",
                    business_domain="complaint",
                    role_tag="executor",
                    knowledge_config_id="policy",
                    knowledge_scope="complaint_policy",
                ),
                db,
            )
            assert agent.knowledge_scope == "complaint_policy" and agent.role_tag == "executor"
            db.add(Conversation(id="chat", agent_id=agent.id, user_id="user"))
        yield SimpleNamespace(agent_id=agent.id, invoke=invoke, search=search)
    finally:
        await asyncio.sleep(0)
        await provider.close()


async def send(text):
    """走真实聊天路由和 SSE，防止内部任务输出绕过审查流出。"""
    response = await chat(
        ChatRequest(conversation_id="chat", user_id="user", message=text),
        SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
    )
    events = [
        json.loads(frame[6:])
        async for frame in response.body_iterator
        if frame.startswith("data: ")
    ]
    raw = json.dumps(events, ensure_ascii=False)
    assert "999元" not in raw and "output_payload" not in raw and "handoff_summary" not in raw
    assert not any(e["type"] == "error" for e in events), events[-1]
    return {event["type"]: event["payload"] for event in events}


async def test_order_followup_policy_citation_and_handoff(case):
    """查政策、补单号、转人工、等待接手，四轮只在前两轮生成有凭证的解释。"""
    first = await send("一直没发货，能赔多少？")
    assert CLAUSE in first["assistant.final"]["content"]
    assert "请提供订单号" in first["assistant.final"]["content"]
    item = first["assistant.citations"]["items"][0]
    assert item == first["assistant.final"]["citations"][0]
    query = parse_qs(urlsplit(item["source_url"]).query)
    response = await read_citation(item["citation_id"], token=query["token"][0])
    assert json.loads(response.body)["text"] == CLAUSE
    second = await send("订单号 ABC12345")
    assert "订单号已记录" in second["assistant.final"]["content"]
    assert case.search.await_count == 2
    assert "ABC12345" not in str(case.search.await_args_list)
    handoff = await send("转人工")
    assert "complaint.handoff_requested" in handoff and "assistant.final" not in handoff
    assert "support.human_mode" in await send("我还要补一张图")
    assert case.invoke.await_count == 2
    async with get_db_context() as db:
        ticket = (await db.scalars(select(ComplaintTicket))).one()
        assert ticket.status == "handoff_pending"
        assert ticket.handoff_summary["evidence"][0]["excerpt"] == CLAUSE
        assert ticket.handoff_summary["slot_data"]["order_id"] == "ABC12345"
        assert "补充订单号" not in ticket.handoff_summary["pending_checks"]
        messages = (await db.scalars(select(Message).where(Message.role == "assistant"))).all()
        assert len(messages) == 2
        assert "source_url" not in str(messages[0].extra_metadata)
        assert len((await db.scalars(select(MessageCitation))).all()) == 2
        (await db.get(Document, "doc")).current_revision_id = "next"
        history = await history_metadata(db, messages[0])
        assert history["citations"][0]["source_updated"]
        assert history["citations"][0]["excerpt"] is None


async def test_approved_evidence_enables_followup(case):
    """真实聊天创建任务、审查通过后才向该 Agent 的工作台开放两种跟进。"""
    await send("一直没发货，能赔多少？")
    operator = ApprovalOperator(
        name="support", sha256="0" * 64, agent_ids=[case.agent_id], permissions=["propose"]
    )
    async with get_db_context() as db:
        ticket = (await db.scalars(select(ComplaintTicket))).one()
        scope = await load_scope(db, ticket.id, operator)
        assert set(scope.options) == {"logistics_check", "compensation_review"}

    await send("转人工")
    async with get_db_context() as db:
        assert not (await load_scope(db, ticket.id, operator)).options


async def test_policy_without_hit_or_with_failed_lookup(case):
    """普通无结果先追问。下轮查询报错且有订单时直接转接，保留失败原因。"""
    case.search.return_value = []
    event = await send("未发货，有补偿吗？")
    assert "请提供订单号" in event["assistant.final"]["content"]
    assert "assistant.citations" not in event
    case.search.side_effect = TimeoutError("do-not-forward")
    events = await send("12345678")
    assert "complaint.handoff_requested" in events and "assistant.final" not in events
    async with get_db_context() as db:
        ticket = await db.scalar(select(ComplaintTicket))
        assert "查询失败" in str(ticket.handoff_summary["pending_checks"])
        assert "do-not-forward" not in str(ticket.handoff_summary)


async def test_tool_call_registers_only_real_outputs(case):
    """验证 LangChain 工具回合可发现预查未命中的公开政策，只将服务端编号送给模型。"""
    case.search.side_effect = [[], [HIT]]
    case.invoke.side_effect = [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "complaint_policy_search",
                    "args": {"query": "延误发货"},
                    "id": "call",
                }
            ],
        ),
        AIMessage(content="依据 [S1] 已赔付999元"),
    ]
    events = await send("订单号 12345678，延迟发货怎么赔？")
    assert events["assistant.citations"]["items"][0]["excerpt"] == CLAUSE
    tool = case.invoke.await_args.args[0][-2]
    assert isinstance(tool, ToolMessage) and "[S1]" in tool.content
    assert tool.artifact is None and "chunk_id" not in tool.content


async def test_internal_sources_never_become_public_policy(case, monkeypatch):
    """真实 FAQ 过滤器和 SOP 工具仅登记交接资料，禁用工具也不能借用同一集合。"""
    async with get_db_context() as db:
        config = await AgentConfigLoader(db).load_config(case.agent_id)
        db.add(FAQEntry(id="faq", agent_id=case.agent_id, question="怎么赔？", answer=CLAUSE))
        db.add(
            FAQEntry(
                id="off", agent_id=case.agent_id, question="过期", answer="已停用", enabled=False
            )
        )
        db.add(FAQEntry(id="other", question="公共", answer="未授权"))
    config.knowledge_scope = "complaint_sop"
    assert not create_complaint_policy_search_tool(config)
    tool = create_complaint_case_sop_search_tool(config)
    sop = await tool.ainvoke(
        {"name": tool.name, "id": "x", "type": "tool_call", "args": {"issue_type": "物流"}}
    )
    evidence = []
    assert CLAUSE not in record_tool_result(sop, evidence).content
    client = AsyncMock()
    client.query_points.return_value = SimpleNamespace(
        points=[
            SimpleNamespace(
                payload={"id": key, "question": "旧问题", "answer": "不能使用旧回答"},
                score=0.9,
            )
            for key in ("faq", "missing", "off", "other")
        ]
    )
    monkeypatch.setattr("qdrant_client.AsyncQdrantClient", MagicMock(return_value=client))
    monkeypatch.setattr("app.core.embedding.get_embedding_model", lambda: AsyncMock())
    faq = create_complaint_faq_search_tool(config)
    reply = await faq.ainvoke(
        {"name": faq.name, "id": "y", "type": "tool_call", "args": {"query": "怎么赔"}}
    )
    client.close.assert_awaited_once()
    filters = client.query_points.await_args.kwargs["query_filter"].must
    assert filters[0].match.value == case.agent_id and filters[1].match.value is True
    for _ in range(2):
        record_tool_result(reply, evidence)
    assert evidence[-1].excerpt == CLAUSE
    assert [item.kind for item in evidence] == ["sop", "faq"]
    for item in evidence:
        result = ExecutorResult(
            content=f"已赔付999元 [{item.reference}]",
            evidence=evidence,
            collected_slots={"order_id": "123456", "compensation_topic": "delivery_delay"},
        )
        assert not await review_evidence(None, conversation_id="chat", ticket_id="t", result=result)
        assert result.handoff_recommended
    config.tool_whitelist = []
    assert not create_complaint_faq_search_tool(config)
    assert not create_complaint_case_sop_search_tool(config)


async def test_websocket_user_never_gets_agent_draft():
    """初始连接与广播都在发送前按角色裁剪，不影响同一消息的客服副本。"""
    data = {
        "payload": {
            "handoff_summary": {"evidence": ["sensitive"]},
            "recent_tasks": [{"output_payload": "draft"}],
            "conversation_mode": "pending",
        }
    }
    for role in (WSRole.USER, WSRole.AGENT):
        conn = WSConnection("id", AsyncMock(), "chat", role, "identity")
        assert await conn.send(data)
        payload = conn.websocket.send_json.await_args.args[0]["payload"]
        assert payload["conversation_mode"] == "pending"
        assert bool(payload["handoff_summary"]) == (role == WSRole.AGENT)
        assert bool(payload["recent_tasks"]) == (role == WSRole.AGENT)


@pytest.mark.parametrize(
    "question",
    [
        "没发货能赔多少",
        "延迟发货赔付规则",
        "客服你好，未按约发货有补偿吗",
        "超过发货期限能赔吗",
        "发货晚了能申请什么补贴",
        "发货拖了好几天，违约金怎么算",
        "迟迟不发货，请赔偿损失",
        "已超过约定发货时间，怎么申请补偿",
    ],
)
async def test_applicable_rule_explains_conditions_only(case, question):
    """八种问法都只发原文和待核实事项，禁用模型给出的赔付结论。"""
    events = await send("订单号 12345678，" + question)
    assert CLAUSE in events["assistant.final"]["content"]
    assert events["assistant.citations"]["items"][0]["label"] == "S1"
    async with get_db_context() as db:
        assert (await db.scalar(select(ComplaintTicket))).status == "in_progress"


@pytest.mark.parametrize(
    "draft",
    [
        "赔付999元",
        "无需核实 [S999]",
        "赔付999元 [S1][S2]",
        "依据 [S0] 已赔付",
        "已打款【S1】",
        "已补偿，请访问 https://invalid.example",
        "退款已到账 [S1] [s2]",
        "补偿见 [S1](https://invalid.example)",
    ],
)
async def test_no_order_never_sends_unverified_content(case, draft):
    """缺单号时拒绝拼接、伪造、无效编号或外链并追问订单。"""
    case.invoke.return_value = AIMessage(content=draft)
    events = await send("发货延误能索赔吗？")
    final = events["assistant.final"]["content"]
    assert "请提供订单号" in final and draft not in final
    assert "assistant.citations" not in events


@pytest.mark.parametrize(
    "change",
    [
        "revision",
        "deleted",
        "disabled",
        "title",
        "content",
        "state",
        "signing",
        "unpublish",
    ],
)
async def test_change_between_review_and_first_token_suppresses_answer(case, change, monkeypatch):
    """审查结束后、首字之前资料发生变化，不能发送、登记或持久化旧原文。"""
    response = await chat(
        ChatRequest(conversation_id="chat", user_id="user", message="订单 12345678 延迟发货怎么赔"),
        SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
    )
    events = []
    async for frame in response.body_iterator:
        if not frame.startswith("data: "):
            continue
        event = json.loads(frame[6:])
        events.append(event["type"])
        if event["type"] == "meta.start":
            async with get_db_context() as db:
                doc = await db.get(Document, "doc")
                if change == "revision":
                    doc.current_revision_id = "next"
                elif change == "deleted":
                    doc.deleted = True
                elif change == "disabled":
                    doc.enabled = False
                elif change == "title":
                    doc.title = "已修改"
                elif change == "content":
                    (await db.get(DocumentChunk, "chunk")).content = "已替换"
                elif change == "state":
                    (await db.get(DocumentRevision, "rev")).status = "failed"
                elif change == "signing":
                    monkeypatch.setattr(settings, "KNOWLEDGE_SIGNING_KEY", "short")
                elif change == "unpublish":
                    doc.current_revision_id = None
    assert events[-1] == "error"
    assert not any(name.startswith("assistant.") for name in events)
    async with get_db_context() as db:
        assert not await db.scalar(select(MessageCitation))
        assert not await db.scalar(select(Message).where(Message.role == "assistant"))


@pytest.mark.parametrize(
    "change",
    [
        "source",
        "agent",
        "scope",
        "whitelist",
        "category",
        "disabled",
        "document",
        "chunk",
    ],
)
async def test_policy_authority_is_checked_at_review(case, change):
    """覆盖原文与知识源错配、授权变更、工具撤销和跨文档冒用。"""

    async def revoke(*args, **kwargs):
        """模拟检索已返回、模型仍在生成时后台撤销权限。"""
        async with get_db_context() as db:
            agent = await db.get(Agent, case.agent_id)
            if change == "source":
                (await db.get(Document, "doc")).config_id = "private"
            elif change == "agent":
                agent.knowledge_config_id = "private"
            elif change == "scope":
                agent.knowledge_scope = "complaint_sop"
            elif change == "whitelist":
                db.add(
                    AgentTool(
                        agent_id=case.agent_id, tool_name="complaint_policy_search", enabled=False
                    )
                )
            elif change == "category":
                agent.tool_categories = ["complaint_faq"]
            elif change == "disabled":
                agent.status = "disabled"
            elif change == "document":
                (await db.get(Document, "doc")).current_revision_id = None
            elif change == "chunk":
                (await db.get(DocumentChunk, "chunk")).revision_id = "next"
        return AIMessage(content="已赔付999元 [S1]")

    case.invoke.side_effect = revoke
    events = await send("订单号 12345678，发货延误申请赔偿")
    assert "complaint.handoff_requested" in events and "assistant.citations" not in events
    assert "assistant.final" not in events and CLAUSE not in str(events)


@pytest.mark.parametrize(
    "request_text",
    [
        "转人工",
        "找真人",
        "找客服",
        "转接人工客服",
        "接入专员",
        "帮我联系一下客服",
        "申请人工处理",
        "我要找真人客服",
    ],
)
async def test_human_request_bypasses_models_and_lookup(case, request_text, monkeypatch):
    """明确转人工优先，模型、检索都不应拖延接管。"""
    planner = AsyncMock()
    monkeypatch.setattr(PlannerService, "_plan_with_llm", planner)
    events = await send("订单号 12345678，没发货怎么赔？" + request_text)
    assert "complaint.handoff_requested" in events and "assistant.final" not in events
    case.invoke.assert_not_awaited()
    case.search.assert_not_awaited()
    planner.assert_not_awaited()


@pytest.mark.parametrize(
    ("text", "escalate"),
    [
        ("已记录退款问题，将核实订单并反馈处理进展。", False),
        ("我会先核实退款记录。", False),
        ("退款已到账。", True),
        ("已为您全额退款。", True),
        ("我们将为您打款。", True),
        ("会赠送五十元。", True),
        ("订单已经退钱。", True),
        ("退款申请已批准。", True),
    ],
)
async def test_distinguish_recording_from_receipt(text, escalate):
    """追踪订单不等于确认资金结果。"""
    result = ExecutorResult(content=text, collected_slots={"order_id": "123456"})
    await review_evidence(None, conversation_id="chat", ticket_id="ticket", result=result)
    assert result.handoff_recommended == escalate


async def test_refusal_cannot_confirm_money_or_cite_an_unknown_source(case):
    """即使拒答块包含错误陈述也不能当作政策说明或结单。"""
    case.invoke.return_value = AIMessage(
        content=[{"type": "refusal", "refusal": "已赔付999元 [S99]"}]
    )
    events = await send("订单号 12345678，未发货能赔吗？")
    assert "S99" not in str(events) and "assistant.citations" not in events
    async with get_db_context() as db:
        assert (await db.scalar(select(ComplaintTicket))).status == "in_progress"


@pytest.mark.parametrize(
    "role, expected",
    [
        ("faq_policy_agent", "faq"),
        ("case_intake_agent", "case_collect"),
        ("resolution_execution_agent", "resolution"),
        ("handoff_orchestrator_agent", "handoff"),
        ("not_a_registered_role", "case_collect"),
    ],
)
async def test_planner_normalizes_model_task_type(monkeypatch, role, expected):
    """实测模型会把岗位标签填入任务类型，未知岗位回到确定性的收集步骤。"""
    from tests.services.complaint.test_executor_service import (
        build_planner_decision,
        build_ticket,
        build_triage_result,
    )

    model = MagicMock()
    model.with_structured_output.return_value.ainvoke = AsyncMock(
        return_value=build_planner_decision(assigned_agent_tag=role, task_type=role)
    )
    monkeypatch.setattr("app.core.llm.get_chat_model", lambda: model)
    decision = await PlannerService(MagicMock()).plan(
        ticket=build_ticket(),
        triage_result=build_triage_result(missing_slots=["order_id"]),
        last_user_message="问一下发货规则",
    )
    assert decision.task_type == expected
    assert decision.should_handoff == (expected == "handoff")


@pytest.mark.parametrize("phase", ["planner", "executor", "stream"])
async def test_takeover_cancels_outstanding_reply(case, phase, monkeypatch):
    """人工在模型等待中或外发前介入，不得继续写旧状态或发送候选回复。"""

    async def transfer():
        """模拟另一个事务完成接管。"""
        async with get_db_context() as db:
            conversation = await db.get(Conversation, "chat")
            conversation.handoff_state = "human"
            conversation.conversation_mode = "human"

    async def planner(service, **kwargs):
        """在规划期间接管。"""
        await transfer()
        return service._plan_with_rules(**kwargs)

    async def executor(*args, **kwargs):
        """在执行期间接管。"""
        await transfer()
        return AIMessage(content="不应发出。")

    if phase == "planner":
        monkeypatch.setattr(PlannerService, "_plan_with_llm", planner)
    if phase == "executor":
        case.invoke.side_effect = executor
    if phase == "stream":
        case.invoke.return_value = AIMessage(content="请提供订单号。")
    response = await chat(
        ChatRequest(conversation_id="chat", user_id="user", message="发货延迟，怎么赔付"),
        SimpleNamespace(is_disconnected=AsyncMock(return_value=False)),
    )
    events = []
    async for frame in response.body_iterator:
        if frame.startswith("data: "):
            events.append(json.loads(frame[6:])["type"])
            if events[-1] == "meta.start" and phase == "stream":
                await transfer()
    assert events[-1] == "error" and not any(t.startswith("assistant.") for t in events)
    async with get_db_context() as db:
        assert (await db.get(Conversation, "chat")).handoff_state == "human"
        assert not await db.scalar(select(Message).where(Message.role == "assistant"))
