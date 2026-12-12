"""用真实 create_agent 与本地流式模型验证内部节点隔离、单次工具执行、断流和取消。"""

import asyncio
import json
from unittest.mock import AsyncMock

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import before_model, wrap_model_call
from langchain.tools import ToolRuntime, tool
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import (
    AIMessage,
    AIMessageChunk,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.outputs import ChatGenerationChunk
from langgraph_agent_kit import ChatContext

from app.services.agent.middleware.llm_call_sse import SSEMiddleware
from app.services.agent.streams.message_stream import (
    ReplyStreamHandler,
    ReplyStreamMiddleware,
    stream_messages,
)

pytestmark = pytest.mark.anyio


class _Model(BaseChatModel):
    """模型只生成预设分片，LangChain 负责实际拼参、调用与工具循环。"""

    replies: list

    @property
    def _llm_type(self):
        """标识离线测试模型。"""
        return "synthetic"

    def bind_tools(self, tools, **kwargs):
        """让 create_agent 安装真实 ToolNode。"""
        return self

    def _generate(self, *args, **kwargs):
        """不允许非流式补跑。"""
        raise AssertionError("unexpected replay")

    async def _astream(self, *args, **kwargs):
        """按顺序消费同一份脚本，重复调用会触发列表越界。"""
        for item in self.replies.pop(0):
            if isinstance(item, Exception):
                raise item
            if isinstance(item, asyncio.Event):
                await item.wait()
                continue
            chunk = AIMessageChunk(content=item) if isinstance(item, str) else item
            yield ChatGenerationChunk(message=chunk)


class _Events:
    """统一观察同步工具和异步 SDK 发出的事件。"""

    def __init__(self):
        """每轮创建独立事件记录。"""
        self.rows = []
        self.first_text = asyncio.Event()

    def emit(self, type, payload):
        """记录完整事件，检查内部数据是否意外透传。"""
        self.rows.append((type, payload))
        if type == "assistant.delta":
            self.first_text.set()

    async def aemit(self, type, payload):
        """和真实队列一样使用同一个目的地。"""
        self.emit(type, payload)

    def select(self, event):
        """返回指定事件的 payload。"""
        return [p for t, p in self.rows if t == event]


def _turn(user_id="alice"):
    """每个聊天请求都使用自己的上下文、处理器和队列。"""
    events = _Events()
    ctx = ChatContext(
        conversation_id=f"chat-{user_id}",
        user_id=user_id,
        assistant_message_id="out",
        emitter=events,
    )
    return ctx, ReplyStreamHandler(emitter=events, context=ctx), events


async def _run(agent, context, handler):
    """复用生产适配器的调用方式，模拟上层仅在正常返回后 finalize。"""
    await stream_messages(
        agent,
        {"messages": [HumanMessage(content="查商品")]},
        config={"configurable": {"thread_id": context.conversation_id}},
        context=context,
        handler=handler,
    )
    return await handler.finalize()


async def test_private_models_and_fragmented_tool_calls():
    """内部模型与主模型同属 model 节点也必须隔离。只接纳真实本轮的成功商品结果。"""
    calls = []

    @before_model
    async def summarize(state, runtime):
        """模拟历史摘要对模型的内部请求。"""
        await _Model(replies=[["内部摘要"]]).ainvoke("历史")

    @wrap_model_call
    async def classify(request, handler):
        """主模型外层中间件也可能在同一个根模型节点调用另一个模型。"""
        await _Model(replies=[["内部分类"]]).ainvoke("意图")
        return await handler(request)

    @tool
    async def search_products(sku: str, runtime: ToolRuntime[ChatContext]) -> str:
        """清单只应展示允许的卡片字段。"""
        calls.append((runtime.context.user_id, sku))
        for event in ("tool.start", "custom", "debug", "error", "__end__", "assistant.final"):
            runtime.context.emitter.emit(event, {"input": sku})
            await runtime.context.emitter.aemit(event, {"message": sku})
        await runtime.context.emitter.aemit(
            "context.summarized",
            {"messages_before": 10, "messages_after": 2, "summary": sku, "tokens_before": sku},
        )
        await runtime.context.emitter.aemit("tool.end", {"output_preview": "内部工具预览"})
        await _Model(replies=[["内部工具模型"]]).ainvoke("工具内部")
        return json.dumps(
            {
                "products": [
                    {"id": "A", "name": "杯子", "price": 50, "matched_context": "内部检索片段"},
                    {"id": "A", "name": "重复结果"},
                ]
            }
        )

    @tool
    async def inspect_policy() -> str:
        """非商品工具即便返回相同结构也不能成为商品。"""
        calls.append("policy")
        return '[{"id":"B","name":"内部政策"}]'

    model = _Model(
        tags=["default"],
        replies=[
            [
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {"id": "one", "index": 0, "name": "search_products", "args": '{"sku":'},
                        {"id": "two", "index": 1, "name": "inspect_policy", "args": "{}"},
                    ],
                ),
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {"id": None, "index": 0, "name": None, "args": '"内部参数"}'},
                    ],
                ),
            ],
            [
                AIMessageChunk(content=[{"type": "reasoning", "reasoning": "内部推理"}]),
                "好",
                "好",
                "喝水",
            ],
        ],
    )
    agent = create_agent(
        model=model,
        tools=[search_products, inspect_policy],
        system_prompt="内部系统提示",
        context_schema=ChatContext,
        middleware=[summarize, classify, SSEMiddleware(), ReplyStreamMiddleware()],
    )
    ctx, handler, events = _turn()
    result = await _run(agent, ctx, handler)
    assert model.tags == ["default"] and not model.replies
    assert calls.count(("alice", "内部参数")) == calls.count("policy") == 1
    assert ctx.emitter is events
    assert result["content"] == "好好喝水"
    assert events.select("context.summarized") == [{"messages_before": 10, "messages_after": 2}]
    assert not events.select("error") and not events.select("__end__")
    assert result["products"] == [{"id": "A", "name": "杯子", "price": 50}]
    assert [p["delta"] for p in events.select("assistant.delta")] == ["好", "好", "喝水"]
    assert len(events.select("assistant.products")) == len(events.select("assistant.final")) == 1
    assert [p["llm_call_id"] for p in events.select("llm.call.start")] == [
        p["llm_call_id"] for p in events.select("llm.call.end")
    ]
    assert len(events.select("llm.call.start")) == 2
    for phase in ("tool.start", "tool.end"):
        assert sorted(p["tool_call_id"] for p in events.select(phase)) == ["one", "two"]
    assert "内部" not in str(events.rows)


@pytest.mark.parametrize(
    "reply,expected",
    [
        (AIMessageChunk(content="", additional_kwargs={"refusal": "无法回答"}), "无法回答"),
        (
            AIMessageChunk(content="", response_metadata={"normalized_finish_reason": "refusal"}),
            "抱歉，我无法回应这个请求。",
        ),
        (AIMessageChunk(content="一句话" * 7000), "一句话" * 7000),
    ],
    ids=["reason", "reason-marker", "long-text"],
)
async def test_visible_response_only(reply, expected):
    """拒答沿用既有 SDK 提示，长文本完整保留且只发送一个终态。"""
    model = _Model(replies=[[reply]])
    agent = create_agent(model=model, middleware=[ReplyStreamMiddleware()])
    context, handler, events = _turn()
    await _run(agent, context, handler)
    assert events.select("assistant.delta") == [{"delta": expected}]
    assert [p["content"] for p in events.select("assistant.final")] == [expected]


async def test_cancel_and_error_do_not_replay():
    """有第一段输出后取消时停止上游，出现异常也不重试，不发伪造终态。"""
    pause = asyncio.Event()
    model = _Model(replies=[["第一段", pause, "结束"], ["下一轮", RuntimeError("内部错误")]])
    agent = create_agent(model=model, middleware=[ReplyStreamMiddleware()])
    context, handler, events = _turn()
    task = asyncio.create_task(_run(agent, context, handler))
    await asyncio.wait_for(events.first_text.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert context.emitter is events
    assert len(model.replies) == 1
    assert events.select("assistant.delta") == [{"delta": "第一段"}]
    assert not events.select("assistant.final")
    context, handler, events = _turn("bob")
    with pytest.raises(RuntimeError, match="内部错误"):
        await _run(agent, context, handler)
    assert context.emitter is events
    assert events.select("assistant.delta") == [{"delta": "下一轮"}]
    assert not events.select("assistant.final")
    assert "内部" not in str(events.rows)


async def test_foreign_frames_ignored_and_stream_closed():
    """录制帧混入子图、系统、用户、无归属工具及重复终态时忽略这些数据。"""
    closed = asyncio.Event()
    tagged = {"langgraph_node": "model", "tags": ["embedease:reply"]}

    async def frames(*args, **kwargs):
        """只使用统一格式公开通道，无底层工具重放。"""
        try:
            for ns, message in [
                (("nested",), AIMessageChunk(content="内部子图")),
                ((), HumanMessage(content="内部访客")),
                ((), SystemMessage(content="内部提示词")),
                ((), ToolMessage(content="内部工具", tool_call_id="other")),
                ((), AIMessageChunk(content="可见", id="one")),
                ((), AIMessage(content="可见", id="one")),
            ]:
                yield {"ns": ns, "type": "messages", "data": (message, tagged)}
        finally:
            closed.set()

    agent = AsyncMock()
    agent.astream = frames
    context, handler, events = _turn()
    result = await _run(agent, context, handler)
    assert result["content"] == "可见" and closed.is_set()
    assert "内部" not in str(events.rows)


async def test_non_streaming_model_and_no_public_content():
    """关闭分片的模型仍输出正文。仅推理和未标记模型不能产生空的成功答复。"""
    for text, middleware in [
        ("完整内容", [ReplyStreamMiddleware()]),
        ([{"type": "reasoning", "reasoning": "内部分析"}], [ReplyStreamMiddleware()]),
        ("内部辅助模型", []),
    ]:
        model = FakeMessagesListChatModel(
            responses=[AIMessage(content=text)], disable_streaming=True
        )
        agent = create_agent(model=model, middleware=middleware)
        context, handler, events = _turn()
        if text == "完整内容":
            assert (await _run(agent, context, handler))["content"] == text
        else:
            with pytest.raises(RuntimeError, match="没有可展示"):
                await _run(agent, context, handler)
            assert not events.rows
        assert context.emitter is events


@pytest.mark.parametrize(
    "result,status",
    [
        ("raise", "error"),
        ('{"error":"内部错误"}', "error"),
        ('{"products":[]}', "empty"),
        (
            '{"products":[{"id":5,"name":"可见","url":"https://store.invalid/product","image":"javascript:内部","highlights":["轻巧",{"key":"内部"}],"rating":NaN},{"id":{"key":"内部"},"name":"内部"},{"id":"A","name":"商品","image_url":"https://user:内部@store.invalid/image","url":"https://[内部","image":"https://store.invalid:内部/image"}]}',
            "success",
        ),
    ],
)
async def test_tool_failures_and_public_projection(result, status):
    """工具异常不保留加载态，业务失败、空记录和已核实的商品字段分别处理。"""

    @tool
    async def search_products() -> str:
        """返回预设错误或候选商品。"""
        if result == "raise":
            raise RuntimeError("内部错误")
        return result

    call = AIMessageChunk(
        content="",
        tool_call_chunks=[{"id": "first", "index": 0, "name": "search_products", "args": "{}"}],
    )
    model = _Model(replies=[[call], ["完成"]])
    agent = create_agent(model=model, tools=[search_products], middleware=[ReplyStreamMiddleware()])
    context, handler, events = _turn()
    if result == "raise":
        with pytest.raises(RuntimeError, match="内部错误"):
            await _run(agent, context, handler)
        assert not events.select("assistant.final")
    else:
        await _run(agent, context, handler)
    assert len(events.select("tool.start")) == 1
    assert [item["status"] for item in events.select("tool.end")] == [status]
    if status == "success":
        assert events.select("assistant.products") == [
            {
                "items": [
                    {
                        "id": "5",
                        "name": "可见",
                        "url": "https://store.invalid/product",
                        "highlights": ["轻巧"],
                    },
                    {"id": "A", "name": "商品"},
                ]
            }
        ]
    else:
        assert not events.select("assistant.products")
    assert "内部" not in str(events.rows)
    assert context.emitter is events


async def test_interleaved_sessions_do_not_share_projection():
    """两个请求在同一缓存图中交叠，后一个先结束也不能影响前者的内容与队列。"""
    pause = asyncio.Event()
    model = _Model(replies=[["甲", pause, "结束"], ["乙"]])
    agent = create_agent(model=model, middleware=[ReplyStreamMiddleware()])
    first, h1, events1 = _turn()
    second, h2, events2 = _turn("bob")
    pending = asyncio.create_task(_run(agent, first, h1))
    try:
        await asyncio.wait_for(events1.first_text.wait(), timeout=3)
        assert (await _run(agent, second, h2))["content"] == "乙"
    finally:
        pause.set()
    assert (await pending)["content"] == "甲结束"
    assert first.emitter is events1 and second.emitter is events2
    assert "乙" not in str(events1.rows) and "甲" not in str(events2.rows)
