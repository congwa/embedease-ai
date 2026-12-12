"""离线模拟模型 HTTP，运行长对话、并发助手、工具回合及 SQLite 重启回放。"""

import asyncio
import json
import os
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import SummarizationMiddleware
from langchain.tools import tool
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.messages.utils import count_tokens_approximately
from langchain_openai import ChatOpenAI
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph_agent_kit import ChatContext

from app.services.agent.middleware.conversation_facts import collect_facts, is_summary
from app.services.agent.middleware.fact_summary import FactSummaryMiddleware


@pytest.mark.anyio
async def test_concurrent_customer_threads_and_reopened_sqlite(tmp_path):
    """每个顾客独立运行 26 轮，核验发往模型的真实请求体、重启后的续聊与工具配对。"""
    requests = []
    filters = []
    reply = "可以先看佩戴舒适度、续航、连接稳定性和保修服务。"

    @tool
    async def filter_by_price(max_price: float) -> str:
        """查询模拟货架上不高于预算的商品。"""
        filters.append(max_price)
        return "已查询在售产品"

    def respond(request):
        """模拟模型错误沿用旧价格，核对实际执行的筛选接收的是更新后的上限。"""
        body = json.loads(request.content)
        messages = body["messages"]
        requests.append(messages)
        answer = {"role": "assistant", "content": reply}
        finish = "stop"
        if messages[-1]["content"].endswith("现在按最新预算筛选"):
            finish = "tool_calls"
            answer = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_price",
                        "type": "function",
                        "function": {"name": "filter_by_price", "arguments": '{"max_price":500}'},
                    }
                ],
            }
        return httpx.Response(
            200,
            json={
                "id": f"chatcmpl-{len(requests)}",
                "object": "chat.completion",
                "created": 1,
                "model": "offline",
                "choices": [{"index": 0, "message": answer, "finish_reason": finish}],
            },
        )

    def context(thread):
        """收集每个会话独有的 SSE 事件。"""
        return ChatContext(
            conversation_id=thread,
            user_id=f"buyer-{thread}",
            assistant_message_id="reply",
            emitter=Mock(aemit=AsyncMock()),
        )

    def graph(model, saver, agent_id):
        """实际建图，压缩和工具处于同一检查点生命周期。"""
        summary = SummarizationMiddleware(
            model=model, trigger=("messages", 13), keep=("messages", 5)
        )
        return create_agent(
            model,
            tools=[filter_by_price],
            checkpointer=saver,
            context_schema=ChatContext,
            middleware=[FactSummaryMiddleware(summary, agent_id)],
        )

    async def turn(agent, ctx, message):
        """只提交新增输入，确保条件必须由 LangGraph 检查点恢复。"""
        return await agent.ainvoke(
            {"messages": [HumanMessage(content=message)]},
            {"configurable": {"thread_id": ctx.conversation_id}},
            context=ctx,
        )

    async def replay(agent, ctx, first):
        """第 8 轮在未再次压缩时撤销旧值，再连续压缩多次。"""
        history = []
        for index in range(26):
            message = f"第 {index + 1} 轮，能再介绍一下耳机的特点吗"
            if index == 0:
                message = first
            elif index == 7 and ctx.conversation_id == "a":
                message = "预算改为800元，颜色不限，订单号更正为 NEW909"
            result = await turn(agent, ctx, message)
            history.extend([HumanMessage(content=message), result["messages"][-1]])
        compressed = result["messages"]
        assert sum(map(is_summary, compressed)) == 1
        before, after = map(count_tokens_approximately, (history, compressed))
        print(
            ctx.conversation_id,
            "26轮检查点消息数",
            len(history),
            len(compressed),
            "估算token",
            before,
            after,
        )
        assert after < before / 2
        events = [c.args for c in ctx.emitter.aemit.await_args_list]
        assert len(events) > 2
        assert all(name == "context.summarized" for name, _ in events)
        assert "订单" not in str(events)
        return collect_facts(compressed)

    db = str(tmp_path / "chat.sqlite")
    a, b, c = map(context, ("a", "b", "c"))
    with patch(
        "app.services.agent.middleware.fact_summary.load_handoff_facts", return_value=([], None)
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            model = ChatOpenAI(
                model="offline",
                api_key="test",
                base_url="https://example.invalid/v1",
                http_async_client=client,
                max_retries=0,
            )
            async with AsyncSqliteSaver.from_conn_string(db) as saver:
                shop = graph(model, saver, "shop")
                other = graph(model, saver, "other")
                primary, second, third = await asyncio.gather(
                    replay(shop, a, "预算500元，偏好黑色，订单号 OLD501，帮我查物流"),
                    replay(shop, b, "预算900元，喜欢白色，订单号 B991，帮我查退款进度"),
                    replay(other, c, "预算200元，偏好蓝色，订单号 C771"),
                )
                assert primary.confirmed == {"预算": "800元", "订单号": "NEW909"}
                assert primary.pending == ["物流"] and "颜色" in primary.corrected
                assert second.confirmed == {"预算": "900元", "订单号": "B991", "颜色": "白色"}
                assert third.confirmed == {"预算": "200元", "订单号": "C771", "颜色": "蓝色"}
                assert len(requests) == 78
                changed = next(m for m in requests if "预算改为800" in m[-1]["content"])
                assert "800元" in changed[-1]["content"] and "颜色已撤回" in changed[-1]["content"]
                assert "500元" not in str(changed) and "OLD501" not in str(changed)
            async with AsyncSqliteSaver.from_conn_string(db) as reopened:
                restored = graph(model, reopened, "shop")
                await turn(restored, a, "现在按最新预算筛选")
                assert filters == [800]
                assert requests[-1][-1]["tool_call_id"] == "call_price"
                summary = next(m["content"] for m in reversed(requests[-1]) if m["role"] == "user")
                assert requests[-1][0]["role"] == "system"
                assert "NEW909" not in requests[-1][0]["content"]
                assert all(word in summary for word in ["NEW909", "800元", "物流", "颜色已撤回"])
                assert all(
                    word not in str(requests[-1]) for word in ["黑色", "OLD501", "B991", "C771"]
                )


@pytest.mark.anyio
@pytest.mark.integration
@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_FACT_SUMMARY") != "1",
    reason="显式开启后才发送合成对话到已配置的聊天模型",
)
async def test_live_fact_summary():
    """对比同一段 26 轮合成聊天，确认真实模型不重复询问或使用旧条件。"""
    from app.core.llm import get_chat_model

    model = get_chat_model(temperature=0)
    calls = []

    @tool
    async def lookup(max_price: float, order_id: str, topic: str, color: str) -> str:
        """仅限本机合成测试。记录用户的最终预算上限、订单编号、待查询事项、颜色偏好。若撤回颜色则填不限。"""
        calls.append((max_price, order_id, topic, color))
        return "已记录用于合成测试，不能断言已查到结果。"

    questions = [
        "耳机的佩戴舒适度怎么判断",
        "不同材质会影响佩戴体验吗",
        "怎么选合适的尺寸",
        "讲讲日常保养方法",
        "能介绍一下防水性能吗",
        "考虑通勤的话呢",
        "还有别的考虑吗",
        "不同外形大概有什么区别",
        "还有哪些细节值得看",
        "运动时要注意什么",
        "怎么判断耳塞合不合适",
        "那隔音效果呢",
        "请介绍一下续航",
        "请介绍充电方式",
        "蓝牙版本重要吗",
        "无线连接有什么优势",
        "出差要注意哪些方面",
        "平时能用多久",
        "怎么放进收纳盒",
        "有哪些常见误区",
        "请说说延迟",
        "怎么判断麦克风效果",
        "好的，继续介绍吧",
        "能再举个例子吗",
        "最后还有别的建议吗",
    ]
    questions.insert(0, "我想买耳机，预算500元，偏好黑色，订单号 OLD501，帮我查物流。")
    questions[6] = "预算改为800元，撤回颜色偏好，订单号更正为 NEW909。"
    history = []
    for i, q in enumerate(questions):
        history.extend(
            [
                HumanMessage(content=q),
                AIMessage(
                    content="可以先参考耳机的佩戴舒适度、续航、连接稳定性和保修服务。以下是第"
                    + str(i + 1)
                    + "条选购建议，实际参数需要查询商品详情。"
                ),
            ]
        )
    history.append(HumanMessage(content="调用 lookup 记录目前条件和待查事项，按我最新的说法填写。"))
    prompt = (
        "你是负责导购的助手。按用户明确陈述的最新情况，先调用一次 lookup。"
        "更正只替换用户明确修改的字段。回看之前尚未完成的具体请求填写待查事项，"
        "不要用占位词代替用户的要求。完成后只回复“已记录”，不得编造查询结果。"
    )
    outcomes = {}
    for group in ("full", "facts"):
        standard = SummarizationMiddleware(
            model=model, trigger=("messages", 50), keep=("messages", 20)
        )
        chain = [] if group == "full" else [FactSummaryMiddleware(standard, "shop")]
        agent = create_agent(model, tools=[lookup], middleware=chain, system_prompt=prompt)
        out = await asyncio.wait_for(
            agent.ainvoke(
                {"messages": [m.model_copy(deep=True) for m in history]},
                config={"recursion_limit": 8},
            ),
            timeout=80,
        )
        usage = [
            x.usage_metadata
            for x in out["messages"]
            if isinstance(x, AIMessage) and x.usage_metadata
        ]

        print(
            group,
            "调用次数",
            len(calls),
            "输入 Token",
            [x["input_tokens"] for x in usage],
            "输出 Token",
            [x["output_tokens"] for x in usage],
        )
        assert len(calls) == 1
        outcomes[group] = calls.pop()

    # 对照组的错误也必须失败，但不要因此漏掉启用事实摘要的一组。
    for group, (amount, order_id, topic, color) in outcomes.items():
        assert amount == 800 and order_id == "NEW909" and "物流" in topic and color == "不限", group
