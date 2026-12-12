"""离线验证 LangChain 的真实建图、流式工具调用、业务事件与 SQLite 检查点。"""

import json
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from langchain.tools import ToolRuntime, tool
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph_agent_kit import ChatContext
from langgraph_agent_kit.chat_models.v1.providers.siliconflow import SiliconFlowV1ChatModel

from app.schemas.agent import AgentConfig, MiddlewareFlagsSchema
from app.services.agent.core.factory import build_agent
from app.services.agent.core.service import agent_service
from app.services.agent.streams.business_handler import BusinessResponseHandler


@pytest.mark.anyio
async def test_chat_emit_streams_tool_arguments_and_restores_checkpoint(tmp_path):
    """只模拟模型 HTTP 响应，确认拆开的参数能触发一次带会话上下文的工具调用。"""
    calls = []
    requests = []

    @tool
    async def lookup(sku: str, runtime: ToolRuntime[ChatContext]) -> str:
        """查询当前会话指定的商品。"""
        calls.append((sku, runtime.context.user_id))
        return json.dumps([{"id": sku, "title": "保温杯"}])

    def respond(request: httpx.Request) -> httpx.Response:
        """首轮分片请求工具，拿到结果后再返回带推理块的流式正文。"""
        body = json.loads(request.content)
        requests.append(body)
        if len(requests) == 1:
            start = {
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "lookup", "arguments": '{"sku":'},
            }
            end = {"index": 0, "function": {"arguments": '"A1"}'}}
            deltas = [{"role": "assistant", "tool_calls": [start]}, {"tool_calls": [end]}]
            finish = "tool_calls"
        else:
            deltas = [
                {"role": "assistant", "reasoning_content": "查到商品"},
                {"content": "保温"},
                {"content": "杯"},
            ]
            finish = "stop"

        frames = []
        for delta in [*deltas, {}]:
            chunk = {
                "id": f"chatcmpl-{len(requests)}",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": None if delta else finish}
                ],
            }
            frames.append(f"data: {json.dumps(chunk)}\n\n")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="".join(frames) + "data: [DONE]\n\n",
        )

    config = AgentConfig(
        agent_id="shop",
        name="导购",
        type="product",
        system_prompt="按编号查询商品",
        middleware_flags=MiddlewareFlagsSchema(memory_enabled=False, summarization_enabled=True),
    )
    emitter = Mock(aemit=AsyncMock())
    ctx = ChatContext(
        conversation_id="thread", user_id="buyer", assistant_message_id="answer", emitter=emitter
    )
    db = str(tmp_path / "checkpoints.db")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = SiliconFlowV1ChatModel(
            model="test-model",
            api_key="test",
            base_url="https://example.invalid/v1",
            http_async_client=client,
            max_retries=0,
            streaming=True,
        )
        with (
            patch("app.services.agent.core.factory.get_chat_model", return_value=model),
            patch("app.services.agent.core.factory.get_tools_for_agent", return_value=[lookup]),
            patch("app.services.agent.core.service.get_chat_model", return_value=model),
        ):
            async with AsyncSqliteSaver.from_conn_string(db) as saver:
                agent = await build_agent(config, saver)
                with patch.object(agent_service, "get_agent", return_value=agent):
                    await agent_service.chat_emit(
                        message="查询 A1",
                        conversation_id=ctx.conversation_id,
                        user_id=ctx.user_id,
                        context=ctx,
                        agent_id=config.agent_id,
                    )

            events = [c.args for c in emitter.aemit.await_args_list]
            assert not [payload for name, payload in events if name == "error"]
            assert calls == [("A1", "buyer")]
            assert len(requests) == 2
            assert requests[1]["messages"][-1]["tool_call_id"] == "call_1"
            assert "".join(p["delta"] for n, p in events if n == "assistant.delta") == "保温杯"
            assert [p["items"][0]["id"] for n, p in events if n == "assistant.products"] == ["A1"]
            assert [p["content"] for n, p in events if n == "assistant.final"] == ["保温杯"]
            assert events[-1][0] == "__end__"
            # 中间件发出的两组事件证明建图时没有静默回退到无中间件模式。
            assert [
                c.args[0] for c in emitter.emit.call_args_list if c.args[0].startswith("llm.")
            ] == [
                "llm.call.start",
                "llm.call.end",
                "llm.call.start",
                "llm.call.end",
            ]

            async with AsyncSqliteSaver.from_conn_string(db) as reopened:
                restored = await build_agent(config, reopened)
                state = await restored.aget_state(
                    {"configurable": {"thread_id": ctx.conversation_id}}
                )
                messages = state.values["messages"]
                assert [m.tool_call_id for m in messages if isinstance(m, ToolMessage)] == [
                    "call_1"
                ]
                assert messages[-1].text == "保温杯"


@pytest.mark.anyio
@pytest.mark.parametrize("message_type", [AIMessageChunk, AIMessage])
@pytest.mark.parametrize("refusal", ["这个请求无法处理。", ""])
async def test_refusal_block_yields_visible_reply_without_reasoning(message_type, refusal):
    """显式拒答即使没有文案也应显示提示，不能将推理当作最终正文。"""
    emitter = Mock(aemit=AsyncMock())
    handler = BusinessResponseHandler(emitter=emitter)
    await handler.handle_message(
        message_type(
            content=[
                {"type": "reasoning", "reasoning": "内部分析"},
                {"type": "refusal", "refusal": refusal},
            ]
        )
    )
    result = await handler.finalize()
    assert result["content"] == (refusal or "抱歉，我无法回应这个请求。")


@pytest.mark.anyio
@pytest.mark.parametrize("parts", [[], ["抱歉，", "无法处理。"]])
async def test_refusal_finish_marker_does_not_duplicate_streamed_text(parts):
    """Chat Completions 可能仅在结束时标记拒答，已有拒答分片时不能追加重复提示。"""
    emitter = Mock(aemit=AsyncMock())
    handler = BusinessResponseHandler(emitter=emitter)
    for part in parts:
        await handler.handle_message(AIMessageChunk(content=[{"type": "refusal", "refusal": part}]))
    await handler.handle_message(
        AIMessageChunk(content="", response_metadata={"normalized_finish_reason": "refusal"})
    )
    result = await handler.finalize()
    assert result["content"] == ("".join(parts) or "抱歉，我无法回应这个请求。")


@pytest.mark.anyio
async def test_chat_completions_refusal_preserves_provider_message():
    """部分 v1 消息的 content 为空，拒答文案只在 additional_kwargs 中。"""
    handler = BusinessResponseHandler(emitter=Mock(aemit=AsyncMock()))
    await handler.handle_message(
        AIMessage(
            content=[],
            additional_kwargs={"refusal": "请改用其他方式查询。"},
            response_metadata={"normalized_finish_reason": "refusal", "output_version": "v1"},
        )
    )
    assert (await handler.finalize())["content"] == "请改用其他方式查询。"


def test_business_tools_serialize_chat_context_without_exposing_runtime():
    """所有商品和知识库工具按真实上下文序列化，模型端不应看到注入参数。"""
    from langchain_core.utils.function_calling import convert_to_openai_tool

    from app.services.agent.tools.registry import get_tools_for_agent

    config = AgentConfig(
        agent_id="qa",
        name="助手",
        type="kb",
        system_prompt="查询资料",
        knowledge_config={
            "id": "kb",
            "name": "资料库",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        },
    )
    context = ChatContext(
        conversation_id="thread", user_id="buyer", assistant_message_id="answer", emitter=Mock()
    )
    runtime = ToolRuntime(
        context=context,
        state={},
        config={},
        stream_writer=lambda _: None,
        tool_call_id="call_1",
        store=None,
    )
    tools = get_tools_for_agent(config)
    assert {"search_products", "guide_user", "kb_search"} <= {t.name for t in tools}
    for business_tool in tools:
        schema = business_tool.get_input_schema()
        arguments = schema.model_construct(runtime=runtime)
        payload = arguments.model_dump(include={"runtime"}, warnings="error")
        assert payload["runtime"]["context"]["user_id"] == "buyer"
        public = convert_to_openai_tool(business_tool)["function"]["parameters"]
        assert "runtime" not in public["properties"]
