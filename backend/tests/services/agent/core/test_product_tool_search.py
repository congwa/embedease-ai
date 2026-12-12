"""通过真实 Agent、内存 SQLite 和固定模型响应验证中文工具搜索及执行权限。"""

import json
import os
from contextlib import ExitStack
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from langchain.agents.middleware.types import ToolCallRequest
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, ToolMessage
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.memory import InMemorySaver
from langgraph_agent_kit import ChatContext
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.models.product import Product
from app.schemas.agent import AgentConfig, MiddlewareFlagsSchema
from app.services.agent.core.factory import build_agent
from app.services.agent.middleware.product_tool_search import (
    DEFERRED_PRODUCT_TOOLS,
    ChineseProductToolRetriever,
    ProductToolSearchMiddleware,
)
from app.services.agent.tools.registry import get_tools_for_agent
from scripts.verify_chinese_tool_search import load_corpus

PURCHASE = "get_product_purchase_links"
RESIDENT = {
    "search_products",
    "get_product_details",
    "filter_by_price",
    "compare_products",
    "guide_user",
}
SEARCH = ("tool_search", {"query": "给我购买链接"})
BUY = (PURCHASE, {"product_ids": "P0079"})


def config(**overrides):
    """固定对工具目录没有影响的中间件，保留项目的真实 Agent 构建过程。"""
    flags = MiddlewareFlagsSchema(
        product_tool_search_enabled=True,
        todo_enabled=False,
        memory_enabled=False,
        summarization_enabled=False,
        tool_retry_enabled=False,
        model_retry_enabled=False,
    )
    base = dict(
        agent_id="store", name="导购", type="product", system_prompt="导购", middleware_flags=flags
    )
    return AgentConfig(**(base | overrides))


class ModelScript:
    """只替换 HTTP 响应，每步都记录 OpenAI 兼容接口收到的实际请求。"""

    def __init__(self):
        """每个测试独立记录模型请求、工具调用及业务事件。"""
        self.requests = []
        self.steps = []
        self.emitter = Mock()

    def respond(self, request):
        """一批工具调用后由测试指定下一步动作，空批次表示结束本轮。"""
        self.requests.append(json.loads(request.content))
        calls = self.steps.pop(0)
        message = {"role": "assistant", "content": "完成"}
        if calls:
            message["tool_calls"] = [
                {
                    "id": f"call_{len(self.requests)}_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
                for i, (name, args) in enumerate(calls)
            ]
        return httpx.Response(
            200,
            json={
                "id": f"reply_{len(self.requests)}",
                "object": "chat.completion",
                "created": 1,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "message": message,
                        "finish_reason": "tool_calls" if calls else "stop",
                    }
                ],
            },
        )

    async def run(self, graph, *steps, thread="buyer"):
        """同一图可重复调用，模拟同一会话的新一轮与其他用户的独立会话。"""
        self.steps = [*steps, []]
        ctx = ChatContext(
            conversation_id=thread,
            user_id=thread,
            assistant_message_id="answer",
            emitter=self.emitter,
        )
        result = await graph.ainvoke(
            {"messages": [("user", "我要买 P0079")]},
            config={"configurable": {"thread_id": thread}},
            context=ctx,
        )
        assert not self.steps
        return [m for m in result["messages"] if isinstance(m, ToolMessage)]

    def tools(self, index):
        """检查实际下发的工具定义，避免仅断言注册表。"""
        return {tool["function"]["name"] for tool in self.requests[index].get("tools", [])}


@pytest.fixture
async def script():
    """阻止真实模型请求。普通调用和带备用模型的工厂共用此传输层。"""
    script = ModelScript()
    async with httpx.AsyncClient(transport=httpx.MockTransport(script.respond)) as client:
        model = ChatOpenAI(
            model="test",
            api_key="test",
            base_url="https://example.invalid/v1",
            http_async_client=client,
            max_retries=0,
        )
        with (
            patch("app.services.agent.core.factory.get_chat_model", return_value=model),
            patch("app.core.llm.get_chat_model", return_value=model),
        ):
            yield script


@pytest.fixture
async def catalog():
    """离线和可选的真实模型测试都只读本轮创建的虚构商品。"""
    db = create_async_engine("sqlite+aiosqlite://")
    sessions = async_sessionmaker(db)
    try:
        async with db.begin() as conn:
            await conn.run_sync(Product.__table__.create)
        async with sessions.begin() as session:
            session.add(
                Product(
                    id="P0079",
                    name="旅行杯",
                    price=24,
                    category="家居生活",
                    url="https://example.invalid/cup",
                )
            )
        yield sessions
    finally:
        await db.dispose()


@pytest.mark.anyio
async def test_discovery_executes_real_purchase_then_resets_each_turn(script, catalog):
    """真实 SQL 查询只发生在发现之后，旧检查点不能放行下一轮直接调用。"""
    graph = await build_agent(config(), InMemorySaver())
    with patch("app.services.agent.tools.product.purchase.get_db_context", wraps=catalog) as query:
        messages = await script.run(graph, [SEARCH], [BUY])
        assert script.tools(0) == RESIDENT | {"tool_search"}
        assert script.tools(1) == script.tools(2) == script.tools(0) | {PURCHASE}
        assert "先查找购买链接工具" in script.requests[0]["messages"][0]["content"]
        assert messages[0].artifact == [PURCHASE]
        link = json.loads(messages[1].content)["links"][0]
        assert link["url"] == "https://example.invalid/cup"
        assert link["name"] == "旅行杯"
        for thread in ["buyer", "other"]:
            blocked = await script.run(graph, [BUY], thread=thread)
            assert blocked[-1].status == "error"
            assert script.tools(-2) == script.tools(0)
        assert query.call_count == 1


@pytest.mark.anyio
async def test_no_simultaneous_or_unauthorized_call(script):
    """同批先搜后调不能抢跑，白名单收紧后旧状态也不能授权，空结果仍有常驻工具。"""
    saver = InMemorySaver()
    with patch("app.services.agent.tools.product.purchase.get_db_context") as query:
        graph = await build_agent(config(), saver)
        messages = await script.run(graph, [SEARCH, BUY])
        assert "先查找购买链接工具" in script.requests[0]["messages"][0]["content"]
        assert messages[0].artifact == [PURCHASE]
        assert messages[1].status == "error"
        reduced = config(tool_whitelist=["search_products", "find_similar_products"])
        graph = await build_agent(reduced, saver)
        messages = await script.run(graph, [SEARCH], [BUY])
        assert messages[-2].artifact == []
        assert "澄清" in messages[-2].content
        assert messages[-1].status == "error"
        for i in (-3, -2, -1):
            assert script.tools(i) == {"search_products", "tool_search"}
        query.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (
            {"middleware_flags": MiddlewareFlagsSchema(todo_enabled=False, memory_enabled=False)},
            RESIDENT | DEFERRED_PRODUCT_TOOLS,
        ),
        ({"role_tag": "planner", "tool_whitelist": [PURCHASE]}, {PURCHASE}),
        ({"type": "custom", "tool_whitelist": [PURCHASE]}, {PURCHASE}),
        ({"tool_categories": ["core"]}, {"search_products", "get_product_details"}),
        ({"tool_whitelist": []}, set()),
        ({"tool_categories": ["purchase"]}, {"tool_search"}),
    ],
)
async def test_tool_search_is_opt_in_and_product_only(script, options, expected):
    """不扩大分类、白名单、角色或其他 Agent 的工具范围。"""
    graph = await build_agent(config(**options), InMemorySaver())
    await script.run(graph)
    assert script.tools(0) == expected
    prompt = script.requests[0]["messages"][0]["content"]
    assert ("先调用 tool_search" in prompt) == ("tool_search" in expected)
    if options.get("role_tag") or options.get("type") == "custom":
        assert "先查找购买链接工具" not in prompt


@pytest.mark.anyio
async def test_build_failure_cannot_bypass_guard(script):
    """建图失败时不能降级到绕开工具校验的兼容模式。"""
    with patch("app.services.agent.core.factory.create_agent", side_effect=TypeError) as create:
        with pytest.raises(TypeError):
            await build_agent(config(), InMemorySaver())
        create.assert_called_once()


def test_retriever_limits_results_to_the_supplied_catalog():
    """逐个从真实工具中移除目标工具，精确名称、自然语言均不得绕过目录。"""
    corpus = load_corpus()["positive"]
    assert corpus.keys() == DEFERRED_PRODUCT_TOOLS
    tools = get_tools_for_agent(config())
    with pytest.raises(ValueError):
        ChineseProductToolRetriever(k=0)
    retriever = ChineseProductToolRetriever(k=1)
    assert not retriever.retrieve("", tools, None)
    for name, queries in corpus.items():
        assert retriever.retrieve(name.upper(), tools, None)[0].tool.name == name
        restricted = [tool for tool in tools if tool.name != name]
        assert not retriever.retrieve(name, restricted, None)
        for phrase in queries:
            hits = retriever.retrieve(phrase, restricted, None)
            assert len(hits) <= 1
            assert all(hit.tool in restricted for hit in hits)


def test_sync_tool_call_checks_both_grants():
    """即使上游传入旧工具实例和加载状态，同步调用仍受本图授权限制。"""
    middleware = ProductToolSearchMiddleware(frozenset({PURCHASE}))
    runtime = ToolRuntime(
        state={"tool_search_loaded": {"find_similar_products": "old"}},
        context=None,
        config={},
        stream_writer=lambda _: None,
        tool_call_id="qa",
        store=None,
    )
    handler = Mock(return_value=ToolMessage("OK", tool_call_id="qa"))
    tools = {tool.name: tool for tool in get_tools_for_agent(config())}
    for name in ("find_similar_products", PURCHASE, "search_products"):
        request = ToolCallRequest(
            tool_call={"name": name, "id": "qa", "args": {}},
            tool=tools[name],
            runtime=runtime,
            state=runtime.state,
        )
        response = middleware.wrap_tool_call(request, handler)
        assert response.status == ("success" if name == "search_products" else "error")
    handler.assert_called_once()


def test_full_catalog_evaluation(monkeypatch):
    """默认离线，显式开启对照时只批量编码一次合成语料，目录之间不共享检索权限。"""
    from scripts.verify_chinese_tool_search import main

    target = "app.services.agent.retrieval.product.get_default_product_embeddings"
    with patch(target) as factory:
        monkeypatch.setattr("sys.argv", ["verify_chinese_tool_search"])
        assert main() == 0
        factory.assert_not_called()
        encode = AsyncMock(return_value=[[1.0, 0.0]] * 256)
        factory.return_value.aembed_documents = encode
        monkeypatch.setattr("sys.argv", ["verify_chinese_tool_search", "--embeddings"])
        assert main() == 0
        encode.assert_awaited_once()
        assert len(set(encode.await_args.args[0])) == 256


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_PRODUCT_TOOL_SEARCH") != "1",
    reason="仅显式开启时调用配置的真实聊天模型",
)
async def test_live_product_tool_search(catalog):
    """对比同一任务全量和按需绑定的实际工具调用，记录模型自行生成的搜索词。"""
    question = "P0079 这个杯子我想要，能发个让我直接下单的地址吗？"
    # 严格限定为可在独立内存库中执行的商品工具，不读取本机业务数据。
    allowed = {
        "purchase": PURCHASE,
        "category_overview": "get_category_overview",
        "categories": "list_all_categories",
        "by_category": "list_products_by_category",
    }
    with ExitStack() as stack:
        for module in allowed:
            target = f"app.services.agent.tools.product.{module}.get_db_context"
            stack.enter_context(patch(target, catalog))
        for enabled in (False, True):
            cfg = config(
                system_prompt="你是导购助手。请用工具核实商品信息，禁止编造链接。",
                tool_whitelist=list(allowed.values()),
            )
            cfg.middleware_flags.product_tool_search_enabled = enabled
            graph = await build_agent(cfg, InMemorySaver())
            ctx = ChatContext(
                conversation_id="demo", user_id="buyer", assistant_message_id="demo", emitter=Mock()
            )
            result = await graph.ainvoke(
                {"messages": [("user", question)]},
                config={"configurable": {"thread_id": "demo"}, "recursion_limit": 14},
                context=ctx,
            )
            replies = [m for m in result["messages"] if isinstance(m, AIMessage)]
            calls = [c for m in replies for c in m.tool_calls]
            queries = [c["args"]["query"] for c in calls if c["name"] == "tool_search"]
            names = [c["name"] for c in calls]
            tokens = [(m.usage_metadata or {}).get("input_tokens") for m in replies]
            print(
                "按需加载",
                enabled,
                "原句",
                question,
                "改写",
                queries,
                "调用",
                names,
                "输入",
                tokens,
            )
            assert PURCHASE in names
            assert not enabled or (queries and names.index("tool_search") < names.index(PURCHASE))
            assert "https://example.invalid/cup" in replies[-1].text


@pytest.mark.anyio
@pytest.mark.parametrize("enabled", [True, False])
async def test_semantic_search_requires_explicit_agent(script, monkeypatch, enabled):
    """验证真实图的工具目录在本轮查询后才附加语义结果，未授权的图不创建模型。"""
    from app.core.config import settings

    query = "想要我上次收藏的那个"
    monkeypatch.setattr(settings, "PRODUCT_TOOL_EMBEDDING_AGENT_IDS", ["store" if enabled else "else"])
    target = "app.services.agent.retrieval.product.get_default_product_embeddings"
    with patch(target) as factory:
        async def encode(items):
            """仅购买入口的向量与手工查询方向一致。"""
            return [[1.0, 0.0] if row.startswith(PURCHASE) else [0.0, 1.0] for row in items]

        factory.return_value.aembed_documents = encode
        factory.return_value.aembed_query = AsyncMock(return_value=[1.0, 0.0])
        graph = await build_agent(config(), InMemorySaver())
        await script.run(graph, [("tool_search", {"query": query})])
        assert PURCHASE not in script.tools(0)
        assert (PURCHASE in script.tools(1)) == enabled
        assert factory.call_count == int(enabled)
        if enabled:
            factory.return_value.aembed_query.assert_awaited_once_with(query)
