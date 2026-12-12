"""可选的语义补召回，仅在授权的异步导购工具搜索中启用。"""

import asyncio
import math
import re
import unicodedata
from collections.abc import Sequence

from langchain.agents.middleware.tool_search import SearchHit
from langchain.tools import ToolRuntime
from langchain_core.embeddings import Embeddings
from langchain_core.tools import BaseTool

from app.core.logging import get_logger
from app.services.agent.middleware.product_tool_search import (
    _COMPARE_ITEMS,
    _DETAIL_QUERY,
    _OUT_OF_SCOPE,
    DEFERRED_PRODUCT_TOOLS,
    ChineseProductToolRetriever,
)

logger = get_logger("agent.tool_search")

# 只编码静态能力说明和本轮 query，不把真实商品、聊天历史、工具结果或授权配置作为语料。
_INTENTS = {
    "find_similar_products": "参考一个已选商品，找同款、替代品、近似外形或同档次的其他选择。",
    "get_product_purchase_links": "用户已选中商品，需要购买地址、链接、下单入口或可直接打开的商品页面。",
    "list_all_categories": "你们商店经营什么品类？店里都有些什么商品大类，能展示整个分类目录吗？",
    "list_featured_products": "获取商家主推、编辑精选、热销排行榜、新品、口碑好物推荐。",
    "list_products_by_attribute": "店里哪些型号符合我的要求？只看具备特定功能、尺寸、颜色或规格的，帮我挑几款能用的。",
    "list_products_by_category": "想看看你们家卖的这种商品，店里有哪些款式可以选？这类东西都有哪些在售的？",
    "get_category_overview": "你们这一类商品总共有多少款，大概什么价位？平均价格和品牌分布怎么样？",
    "suggest_related_categories": "推荐与当前商品关联、适合搭配或可以顺便浏览的其他品类和分区。",
}
_NEGATIVES = (
    "other 日常闲聊、打招呼、结束对话、天气和与购物无关的问题。",
    "other 对比两个指定商品有什么不同、哪一个更好，询问具体某款的参数、尺寸、功能或价格。",
    "other 订单、发货、付款故障、售后处理、联系人工客服。",
    "other 按预算筛选价格区间，三百元以内的便宜产品。",
)
_TEXTS = [f"{name} {description}" for name, description in _INTENTS.items()] + list(_NEGATIVES)


def _unit(vector: Sequence[float]) -> tuple[float, ...]:
    """归一化并拒绝空向量、无效维度和非有限数，避免错误结果污染缓存。"""
    magnitude = math.hypot(*vector)
    if not magnitude or not math.isfinite(magnitude):
        raise ValueError("invalid embedding")
    return tuple(value / magnitude for value in vector)


class SemanticProductToolRetriever(ChineseProductToolRetriever):
    """复用本地匹配，异步调用按语义最多补三项，失败时保留完整本地结果。"""

    def __init__(self, embeddings: Embeddings, *, timeout: float = 5.0, k: int = 5) -> None:
        """每个 Agent 实例独立保存固定能力向量，绝不缓存用户输入。"""
        super().__init__(k=k)
        self.embeddings = embeddings
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._index = None

    async def _load_index(self):
        """并发冷启动只建一次完整索引，失败后允许下一轮重新建立。"""
        async with self._lock:
            if self._index is None:
                rows = await self.embeddings.aembed_documents(list(_TEXTS))
                if len(rows) != len(_TEXTS) or len({len(row) for row in rows}) != 1:
                    raise ValueError("incomplete intent index")
                self._index = tuple(_unit(row) for row in rows)
            return self._index

    async def aretrieve(
        self, query: str, tools: Sequence[BaseTool], runtime: ToolRuntime
    ) -> list[SearchHit]:
        """用近邻补全有歧义的口语请求。常驻意图、未授权意图均不改派其他工具。"""
        local = self.retrieve(query, tools, runtime)
        allowed = {tool.name: tool for tool in tools if tool.name in DEFERRED_PRODUCT_TOOLS}
        text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", query).casefold())
        if (
            not allowed
            or not text
            or len(query) > 256
            or text in DEFERRED_PRODUCT_TOOLS
            or _OUT_OF_SCOPE.search(text)
            or _DETAIL_QUERY.search(text)
            or _COMPARE_ITEMS.search(text)
            or len(local) >= self.k
        ):
            return local
        try:
            async with asyncio.timeout(self.timeout):
                index = await self._load_index()
                embedding = _unit(await self.embeddings.aembed_query(query))
                similarities = [
                    math.fsum(a * b for a, b in zip(row, embedding, strict=True)) for row in index
                ]
        except Exception as exc:
            logger.warning("工具语义检索回退本地", error_type=type(exc).__name__)
            return local
        scores = dict(zip(_INTENTS, similarities[: len(_INTENTS)], strict=True))
        ranked = sorted(scores, key=scores.get, reverse=True)
        best = scores[ranked[0]]
        other = max(similarities[len(_INTENTS) :])
        if ranked[0] not in allowed or best < 0.33 or best <= other:
            return local
        seen = {hit.tool.name for hit in local}
        for name in ranked[:3]:
            if name in allowed and name not in seen and scores[name] >= max(other - 0.03, best - 0.075):
                local.append(SearchHit(allowed[name], scores[name]))
        return local[: self.k]
