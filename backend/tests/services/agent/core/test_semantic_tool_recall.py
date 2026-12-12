"""用正交向量验证语义补召回、目录授权、并发缓存和降级，全程离线。"""

import asyncio
from collections import Counter
from unittest.mock import AsyncMock

import pytest

from app.services.agent.middleware.product_tool_search import (
    DEFERRED_PRODUCT_TOOLS,
    ChineseProductToolRetriever,
)
from app.services.agent.middleware.semantic_search import SemanticProductToolRetriever
from scripts.verify_chinese_tool_search import get_directory

pytestmark = pytest.mark.anyio

SIMILAR = "find_similar_products"
PURCHASE = "get_product_purchase_links"
REPHRASED = "给我再来个那种味道的"
SHARE = "我要让朋友也能拍它"
OTHER = "今天天空为什么是蓝的"
LOCAL = "给我购买链接"
LABELS = (*sorted(DEFERRED_PRODUCT_TOOLS), "other")


def vector(label):
    """给每个业务场景分配互相垂直的向量，负例共享单独的方向。"""
    return [float(name == label) for name in LABELS]


async def encode_scenarios(texts):
    """保留异步调度点，让多个请求有机会在首次建索引时同时进入。"""
    await asyncio.sleep(0)
    return [vector(next(name for name in LABELS if text.startswith(name))) for text in texts]


async def encode_query(text):
    """合成查询用意图决定相似度，模型不得收到整段历史或用户标识。"""
    return vector({REPHRASED: SIMILAR, SHARE: PURCHASE}.get(text, "other"))


@pytest.fixture
def embeddings():
    """记录静态语料和动态查询，逐测试隔离模型状态。"""
    model = AsyncMock()
    model.aembed_documents.side_effect = encode_scenarios
    model.aembed_query.side_effect = encode_query
    return model


async def test_concurrent_turns_share_only_scenario_index(embeddings):
    """同一图并发服务多轮查询，静态语料只编码一遍，相同用户问法每次独立编码。"""
    retriever = SemanticProductToolRetriever(embeddings=embeddings, timeout=0.2)
    tools = get_directory()
    queries = [REPHRASED, SHARE, OTHER] * 4
    assert all(not retriever.retrieve(query, tools, None) for query in queries)
    embeddings.aembed_documents.assert_not_called()
    embeddings.aembed_query.assert_not_called()
    replies = await asyncio.gather(*(retriever.aretrieve(q, tools, None) for q in queries))
    for query, hits in zip(queries, replies, strict=True):
        expected = {REPHRASED: SIMILAR, SHARE: PURCHASE}.get(query)
        if expected:
            assert hits[0].tool.name == expected
        else:
            assert not hits
    assert (await retriever.aretrieve(REPHRASED, tools, None))[0].tool.name == SIMILAR
    embeddings.aembed_documents.assert_awaited_once()
    texts = embeddings.aembed_documents.await_args.args[0]
    for name in DEFERRED_PRODUCT_TOOLS:
        assert sum(text.startswith(name) for text in texts) == 1
    assert any(text.startswith("other") for text in texts)
    assert all(query not in text for query in queries for text in texts)
    actual = [call.args[0] for call in embeddings.aembed_query.await_args_list]
    assert Counter(actual) == Counter([*queries, REPHRASED])


async def test_index_never_grants_previous_catalog_permissions(embeddings):
    """同一份静态索引不能把前一轮授权带进缩小后的目录。"""
    retriever = SemanticProductToolRetriever(embeddings=embeddings, timeout=0.2)
    full = get_directory()
    assert (await retriever.aretrieve(REPHRASED, full, None))[0].tool.name == SIMILAR
    restricted = get_directory(SIMILAR)
    for query in [REPHRASED, SHARE]:
        hits = await retriever.aretrieve(query, restricted, None)
        assert all(any(hit.tool is allowed for allowed in restricted) for hit in hits)
        if query == SHARE:
            assert hits[0].tool.name == PURCHASE
        else:
            assert not hits


async def test_local_only_queries_do_not_reach_provider(embeddings):
    """精确名称、被禁名称、售后问题和空目录均不能向外发送查询。"""
    retriever = SemanticProductToolRetriever(embeddings=embeddings, timeout=0.2)
    tools = get_directory()
    hits = await retriever.aretrieve(PURCHASE, tools, None)
    assert [hit.tool.name for hit in hits] == [PURCHASE]
    assert not await retriever.aretrieve(PURCHASE, get_directory(PURCHASE), None)
    assert not await retriever.aretrieve("退款后重新下单", tools, None)
    assert not await retriever.aretrieve(REPHRASED, [], None)
    assert not await retriever.aretrieve("  ", tools, None)
    assert not await retriever.aretrieve("甲" * 257, tools, None)
    assert (await retriever.aretrieve(PURCHASE.upper(), tools, None))[0].tool.name == PURCHASE
    assert await SemanticProductToolRetriever(embeddings, k=1).aretrieve(LOCAL, tools, None)
    embeddings.aembed_documents.assert_not_called()
    embeddings.aembed_query.assert_not_called()


@pytest.mark.parametrize("failure", ["index", "query", "missing", "zero", "nan", "size", "timeout"])
async def test_embedding_failures_preserve_local_results(embeddings, failure):
    """依赖出错或向量损坏时，保留本地候选并拒绝用空分数任意补齐工具。"""
    if failure == "index":
        embeddings.aembed_documents.side_effect = RuntimeError("索引失败")
    elif failure == "query":
        embeddings.aembed_query.side_effect = RuntimeError("查询失败")
    elif failure == "missing":
        embeddings.aembed_documents.side_effect = None
        embeddings.aembed_documents.return_value = []
    elif failure == "timeout":

        async def hang(text):
            """模拟连接不返回，外层测试超时大于业务超时。"""
            await asyncio.Event().wait()

        embeddings.aembed_query.side_effect = hang
    else:
        embeddings.aembed_query.side_effect = None
        embeddings.aembed_query.return_value = {
            "zero": [0.0] * len(LABELS),
            "nan": [float("nan")] * len(LABELS),
            "size": [1.0],
        }[failure]
    retriever = SemanticProductToolRetriever(embeddings=embeddings, timeout=0.05)
    tools = get_directory()
    for query in [REPHRASED, LOCAL]:
        expected = ChineseProductToolRetriever().retrieve(query, tools, None)
        assert retriever.retrieve(query, tools, None) == expected
        hits = await asyncio.wait_for(retriever.aretrieve(query, tools, None), timeout=1)
        assert hits == expected
    embeddings.aembed_documents.assert_awaited()
    if failure not in {"index", "missing"}:
        embeddings.aembed_query.assert_awaited()


async def test_caller_cancellation_propagates_and_does_not_poison_index(embeddings):
    """用户离开时应终止查询，不能把主动取消当成模型故障返回本地结果。"""
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def wait_for_cancellation(text):
        """先确认查询已进入传输层，再验证上层取消确实传到传输层。"""
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    embeddings.aembed_query.side_effect = wait_for_cancellation
    retriever = SemanticProductToolRetriever(embeddings=embeddings, timeout=2)
    tools = get_directory()
    task = asyncio.create_task(retriever.aretrieve(REPHRASED, tools, None))
    await asyncio.wait_for(started.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert stopped.is_set()
    embeddings.aembed_query.side_effect = encode_query
    assert (await retriever.aretrieve(SHARE, tools, None))[0].tool.name == PURCHASE


async def test_partial_index_failure_allows_retry_on_next_turn(embeddings):
    """不完整的模型响应不能污染下轮缓存，恢复后重新生成一次完整索引。"""
    retriever = SemanticProductToolRetriever(embeddings, timeout=0.2)
    tools = get_directory()
    embeddings.aembed_documents.side_effect = None
    embeddings.aembed_documents.return_value = [vector(SIMILAR)]
    assert not await retriever.aretrieve(REPHRASED, tools, None)
    embeddings.aembed_query.assert_not_called()
    embeddings.aembed_documents.side_effect = encode_scenarios
    assert (await retriever.aretrieve(REPHRASED, tools, None))[0].tool.name == SIMILAR
    assert (await retriever.aretrieve(SHARE, tools, None))[0].tool.name == PURCHASE
    assert embeddings.aembed_documents.await_count == 2


async def test_ambiguous_neighbors_keep_local_order_and_respect_restrictions(embeddings):
    """相邻候选不重复本地命中，最高分工具禁用时不得改派给相近工具。"""
    retriever = SemanticProductToolRetriever(embeddings, timeout=0.2)
    tools = get_directory()
    embeddings.aembed_query.side_effect = None
    embeddings.aembed_query.return_value = [
        a + 0.98 * b for a, b in zip(vector(SIMILAR), vector(PURCHASE), strict=True)
    ]
    hits = await retriever.aretrieve(LOCAL, tools, None)
    assert [hit.tool.name for hit in hits] == [PURCHASE, SIMILAR]
    assert not await retriever.aretrieve(REPHRASED, get_directory(SIMILAR), None)
    embeddings.aembed_query.return_value = [
        a + b for a, b in zip(vector(SIMILAR), vector("other"), strict=True)
    ]
    assert not await retriever.aretrieve(REPHRASED, tools, None)
