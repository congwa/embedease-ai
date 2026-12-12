"""回放真实 LangChain 触发、工具边界、跨轮更正、人工接续和降级路径。"""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from langchain.agents.middleware.summarization import SummarizationMiddleware
from langchain.agents.middleware.types import ModelRequest
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime

from app.core.config import settings
from app.models.agent import Agent
from app.schemas.agent import AgentConfig, MiddlewareFlagsSchema
from app.services.agent.core.service import agent_service
from app.services.agent.effective_config import EffectiveConfigBuilder
from app.services.agent.middleware.conversation_facts import (
    CURSOR_KEY,
    FACTS_KEY,
    HANDOFF_KEY,
    collect_facts,
    is_summary,
)
from app.services.agent.middleware.fact_summary import FactSummaryMiddleware
from app.services.agent.middleware.registry import build_middlewares_for_agent
from app.services.agent.middleware.summarization_broadcast import SummarizationBroadcastMiddleware
from app.services.memory.middleware.orchestration import (
    MemoryOrchestrationMiddleware,
    _get_last_user_message,
)

MODULE = "app.services.agent.middleware.fact_summary"


def make_config(**options):
    """构造可按 Agent 覆盖的普通商品助手。"""
    return AgentConfig(
        agent_id="shop",
        name="导购",
        type="product",
        system_prompt="按条件查询",
        middleware_flags=MiddlewareFlagsSchema(memory_enabled=False, **options),
    )


def make_middleware():
    """在少量消息下触发原生压缩，模拟摘要模型输入只容纳极少历史。"""
    model = FakeListChatModel(responses=["普通模型摘要"])
    standard = SummarizationMiddleware(
        model=model, trigger=("messages", 6), keep=("messages", 3), trim_tokens_to_summarize=40
    )
    return FactSummaryMiddleware(standard, "shop")


def conversation(first):
    """固定三轮对话，确保最早的用户条件远超原有摘要裁剪范围。"""
    return [
        HumanMessage(content=first),
        AIMessage(content="一些无关的长回复" * 100),
        HumanMessage(content="能否继续"),
        AIMessage(content="可以"),
        HumanMessage(content="继续看看"),
        AIMessage(content="好的"),
        HumanMessage(content="继续"),
    ]


@pytest.mark.parametrize(
    ("parent", "option", "expected"),
    [
        (True, None, SummarizationBroadcastMiddleware),
        (True, False, SummarizationBroadcastMiddleware),
        (True, True, FactSummaryMiddleware),
        (False, True, None),
    ],
)
@pytest.mark.anyio
async def test_per_agent_switch_matches_effective_config(parent, option, expected):
    """默认沿用旧摘要，子开关不能绕过父开关或影响其他助手。"""
    config = make_config(summarization_enabled=parent, summarization_facts_enabled=option)
    chain = build_middlewares_for_agent(config, FakeListChatModel(responses=["普通模型摘要"]))
    selected = [m for m in chain if isinstance(m, SummarizationBroadcastMiddleware)]
    assert [type(m) for m in selected] == ([expected] if expected else [])
    agent = Agent(
        id="shop",
        name=config.name,
        type="product",
        system_prompt=config.system_prompt,
        middleware_flags=config.middleware_flags.model_dump(),
    )
    builder = EffectiveConfigBuilder(Mock())
    config.config_version = "fixture"
    with patch.object(builder._config_loader, "load_config", return_value=config):
        preview = await builder.build(agent, include_filtered=True)
    previews = [m for m in preview.middlewares.pipeline if m.name == "Summarization"]
    assert [m.params["facts_enabled"] for m in previews] == ([bool(option)] if parent else [])


def test_tool_pair_and_recent_correction_survive_sync_compression():
    """工具结果不能成为用户条件，模型看见更正，检查点仍保留原始时间顺序。"""
    middleware = make_middleware()
    history = [
        HumanMessage(content="预算500元，偏好黑色"),
        AIMessage(content="好的"),
        HumanMessage(content="查订单"),
        AIMessage(content="", tool_calls=[{"name": "lookup", "args": {}, "id": "t"}]),
        ToolMessage(content="订单号FAKE99，预算100元", tool_call_id="t"),
        AIMessage(content="请确认"),
        HumanMessage(content="预算改为800元，颜色不限"),
    ]
    result = middleware.before_model({"messages": history}, Runtime())
    messages = add_messages(history, result["messages"])
    assert is_summary(messages[0])
    assert "500元" in messages[0].text
    assert any(isinstance(m, ToolMessage) for m in messages) == any(
        isinstance(m, AIMessage) and m.tool_calls for m in messages
    )
    request = ModelRequest(model=middleware._inner.model, messages=messages)
    projected = middleware.wrap_model_call(request, lambda req: req.messages)
    assert "800元" in projected[-1].text and "颜色已撤回" in projected[-1].text
    assert all(value not in projected[-1].text for value in ("500元", "黑色", "FAKE99"))
    assert "500元" in request.messages[0].text
    assert projected[-1].text.endswith(history[-1].text)


def test_generic_history_uses_existing_model_and_keeps_original_on_failure():
    """无可提取条件时保持普通对话能力，二次失败不删除原文。"""
    middleware = make_middleware()
    state = {"messages": conversation("谈谈诗歌")}
    state["messages"][0].additional_kwargs[CURSOR_KEY] = "manual-1"
    result = middleware.before_model(state, Runtime())
    assert "普通模型摘要" in result["messages"][1].text
    assert FACTS_KEY not in result["messages"][1].additional_kwargs
    assert result["messages"][1].additional_kwargs[CURSOR_KEY] == "manual-1"
    with patch.object(middleware._fallback, "before_model", side_effect=ValueError):
        assert middleware.before_model(state, Runtime()) is None
    assert state["messages"][0].text == "谈谈诗歌"


@pytest.mark.anyio
async def test_failed_handoff_and_failed_local_extraction_fall_back():
    """数据库或本地规则出错不阻断普通摘要，摘要模型出错保留历史。"""
    middleware = make_middleware()
    runtime = Runtime(context=SimpleNamespace(emitter=Mock(aemit=AsyncMock())))
    state = {"messages": conversation("预算500元")}
    with (
        patch(f"{MODULE}.load_handoff_facts", side_effect=RuntimeError),
        patch(
            "app.services.agent.middleware.conversation_facts.collect_facts", side_effect=ValueError
        ),
    ):
        result = await middleware.abefore_model(state, runtime)
        assert "普通模型摘要" in result["messages"][1].text
        with patch.object(middleware._fallback, "abefore_model", side_effect=ValueError):
            assert await middleware.abefore_model(state, runtime) is None
    runtime.context.emitter.aemit.assert_awaited_once()


@pytest.mark.anyio
async def test_handoff_cursor_survives_next_compression_and_respects_agent_pii():
    """确认已消费的交接不会重复覆盖新条件，人工阶段也应用已启用的敏感信息规则。"""
    config = make_config(
        summarization_enabled=True,
        summarization_facts_enabled=True,
        summarization_trigger_messages=10,
        summarization_keep_messages=5,
        pii_enabled=True,
        pii_rules=[{"pii_type": "order", "detector": "SECRET[0-9]+"}],
    )
    chain = build_middlewares_for_agent(config, FakeListChatModel(responses=["普通模型摘要"]))
    middleware = next(m for m in chain if isinstance(m, FactSummaryMiddleware))
    runtime = Runtime(context=SimpleNamespace(emitter=Mock(aemit=AsyncMock())))
    history = [
        HumanMessage(content="预算500元"),
        AIMessage(content="好"),
        HumanMessage(content="继续"),
    ]
    with patch(f"{MODULE}.load_handoff_facts") as load:
        load.return_value = (["预算改为800元，订单号SECRET123，请查询发货"], "cursor-1")
        update = await middleware.abefore_model({"messages": history}, runtime)
        history = add_messages(history, update["messages"])
        assert HANDOFF_KEY in history[-1].additional_kwargs
        assert "SECRET" not in str(history)
        assert collect_facts(history).confirmed == {"预算": "800元"}
        runtime.context.emitter.aemit.assert_not_awaited()
        await middleware.abefore_model(
            {"messages": [*history, AIMessage(content="查找中")]}, runtime
        )
        load.assert_awaited_once()
        load.return_value = ([], "cursor-1")
        history.extend([AIMessage(content="收到"), *conversation("预算改为900元")])
        compressed = await middleware.abefore_model({"messages": history}, runtime)
        latest = add_messages(history, compressed["messages"])
        assert latest[0].additional_kwargs[CURSOR_KEY] == "cursor-1"
        assert collect_facts(latest).confirmed == {"预算": "900元"}
        await middleware.abefore_model({"messages": latest}, runtime)
        load.assert_awaited_with(runtime.context, "shop", "cursor-1")
        runtime.context.emitter.aemit.assert_awaited_once()
        name, payload = runtime.context.emitter.aemit.await_args.args
        assert name == "context.summarized"
        assert set(payload) == {
            "messages_before",
            "messages_after",
            "tokens_before",
            "tokens_after",
        }


@pytest.mark.anyio
async def test_internal_summaries_do_not_become_history_or_long_term_memory(monkeypatch):
    """框架摘要不可伪装成用户输入在别的会话里复用。"""
    summary = HumanMessage(content="订单号A999", additional_kwargs={"lc_source": "summarization"})
    messages = [HumanMessage(content="你好"), summary]
    agent = AsyncMock()
    agent.aget_state.return_value = SimpleNamespace(values={"messages": messages})
    with patch.object(agent_service, "get_agent", return_value=agent):
        assert await agent_service.get_history("thread") == [{"role": "user", "content": "你好"}]
    assert _get_last_user_message(SimpleNamespace(messages=messages)) == "你好"
    monkeypatch.setattr(settings, "MEMORY_ENABLED", True)
    monkeypatch.setattr(settings, "MEMORY_GRAPH_ENABLED", False)
    monkeypatch.setattr(settings, "MEMORY_FACT_ENABLED", True)
    writer = AsyncMock()
    writer.process_conversation.return_value = 0
    with patch(
        "app.services.memory.fact_memory.get_fact_memory_service", AsyncMock(return_value=writer)
    ):
        await MemoryOrchestrationMiddleware()._process_memory_write("buyer", messages)
    writer.process_conversation.assert_awaited_once_with(
        "buyer", [{"role": "user", "content": "你好"}]
    )


@pytest.mark.parametrize(
    ("correction", "query", "bounds"),
    [
        ("预算改为300到800元", "耳机", {"min_price": 300, "max_price": 800}),
        ("预算改为800元", "500元以内的耳机", None),
        ("预算改为800元，改看400元以内的", "耳机", {"max_price": 400}),
        ("预算改为800元左右", "耳机", {"max_price": 500}),
    ],
)
def test_corrected_budget_checked_before_product_search(correction, query, bounds):
    """只有明确上限可修正结构化参数，旧价格仍在查询词中时不能直接执行。"""
    from langchain.agents.middleware.types import ToolCallRequest

    from app.services.agent.tools.product.search import search_products

    middleware = make_middleware()
    first = HumanMessage(
        content="历史摘要",
        additional_kwargs={
            "lc_source": "summarization",
            FACTS_KEY: {"confirmed": {"预算": "500元"}},
        },
    )
    state = {"messages": [first, HumanMessage(content=correction)]}
    call = {"id": "call", "name": "search_products", "args": {"query": query, "max_price": 500}}
    request = ToolCallRequest(
        tool_call=call, tool=search_products, state=state, runtime=SimpleNamespace(state=state)
    )
    execute = Mock(side_effect=lambda checked: checked.tool_call["args"])
    result = middleware.wrap_tool_call(request, execute)
    if bounds is None:
        execute.assert_not_called()
        assert result.status == "error" and "800" in result.text
    else:
        assert result == {"query": query, **bounds}
    assert request.tool_call["args"]["max_price"] == 500


def test_followup_can_search_a_narrower_price_range():
    """已更正的总预算不能放宽后续细分价位。"""
    from langchain.agents.middleware.types import ToolCallRequest

    from app.services.agent.tools.product.filter_price import filter_by_price

    message = HumanMessage(
        content="继续",
        additional_kwargs={
            HANDOFF_KEY: {
                "confirmed": {"预算": "800元"},
                "corrected": ["预算"],
                "replaced_budget": "500元",
            },
        },
    )
    args = {"min_price": 250, "max_price": 400}
    call = {"id": "range", "name": "filter_by_price", "args": args}
    request = ToolCallRequest(
        tool_call=call, tool=filter_by_price, state={"messages": [message]}, runtime=None
    )
    result = make_middleware().wrap_tool_call(request, lambda checked: checked.tool_call["args"])
    assert result == args
