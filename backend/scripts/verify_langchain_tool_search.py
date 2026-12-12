"""离线比较商品工具的首轮请求体及中文检索结果，不发起外部请求。

从 backend 运行 uv run --locked python -m scripts.verify_langchain_tool_search。
仅用于评估 LangChain 1.6 的测试版中间件，不改变在线 Agent 的配置。
"""

import asyncio
import json

import httpx
from langchain.agents import create_agent
from langchain.agents.middleware import BM25ToolRetriever, ToolSearchMiddleware
from langchain.tools import ToolRuntime
from langchain_openai import ChatOpenAI
from langgraph_agent_kit import ChatContext

from app.schemas.agent import AgentConfig
from app.services.agent.tools.registry import get_tools_for_agent

# 每个低频工具取一个直接查询样例。真实模型可能改写搜索词。
QUERIES = {
    "find_similar_products": "有类似的商品吗",
    "get_product_purchase_links": "给我购买链接",
    "list_all_categories": "有哪些分类",
    "list_featured_products": "看看精选商品",
    "list_products_by_attribute": "按品牌筛选",
    "list_products_by_category": "这个分类里有哪些商品",
    "get_category_overview": "介绍一下这个类别",
    "suggest_related_categories": "推荐相关分类",
}


async def main() -> None:
    """固定同一工具目录和输入，只改变是否开启按需搜索。"""
    config = AgentConfig(agent_id="qa", type="product", name="qa", system_prompt="qa")
    tools = get_tools_for_agent(config)
    deferred = [t for t in tools if t.name in QUERIES]
    assert {t.name for t in deferred} == QUERIES.keys(), "商品工具目录已变化，请更新查询样例"

    def respond(request: httpx.Request) -> httpx.Response:
        """记录 OpenAI 兼容接口收到的工具定义，返回固定文本以免真实执行工具。"""
        schemas = json.loads(request.content)["tools"]
        encoded = json.dumps(schemas, ensure_ascii=False, separators=(",", ":")).encode()
        print(f"首轮工具数 {len(schemas)}，工具定义 {len(encoded)} 字节")
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-qa",
                "object": "chat.completion",
                "created": 1,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        model = ChatOpenAI(
            model="test",
            api_key="test",
            base_url="https://example.invalid/v1",
            http_async_client=client,
            max_retries=0,
        )
        for middleware in ([], [ToolSearchMiddleware(searchable_tools=list(QUERIES))]):
            agent = create_agent(model, tools, middleware=middleware, context_schema=ChatContext)
            await agent.ainvoke({"messages": [("user", "test")]})

    retriever = BM25ToolRetriever(k=5)
    runtime = ToolRuntime(
        state={},
        context=None,
        config={},
        stream_writer=lambda _: None,
        tool_call_id="qa",
        store=None,
    )
    for mode in ("中文原句", "精确工具名"):
        matches = 0
        for name, phrase in QUERIES.items():
            query = phrase if mode == "中文原句" else name
            hits = retriever.retrieve(query, deferred, runtime)
            matches += any(hit.tool.name == name for hit in hits)
        print(f"{mode} Top 5 命中 {matches}/{len(QUERIES)}")


if __name__ == "__main__":
    asyncio.run(main())
