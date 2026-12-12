"""用真实授权目录回归中文召回、排序和非导购查询，无外部模型开销。"""

import json

import pytest

from app.services.agent.middleware.product_tool_search import ChineseProductToolRetriever
from scripts.verify_chinese_tool_search import get_directory, load_challenges, load_corpus, main


@pytest.mark.parametrize("group", ["fixed", "holdout", "round1", "round2", "blind"])
def test_chinese_recall_and_authorization(group):
    """分组要求至少 95% 的问题前五命中，不能用固定集中较多的样本掩盖其他组的退化。"""
    corpus = load_corpus()
    sample = {"fixed": corpus, "holdout": corpus["holdout"], **load_challenges(corpus)}[group]
    directory = get_directory()
    retriever = ChineseProductToolRetriever()
    missed = []
    total = 0
    for name, queries in sample["positive"].items():
        blocked = get_directory(name)
        for query in queries:
            hits = retriever.retrieve(query, directory, None)
            assert len(hits) <= 5
            total += 1
            if name not in {hit.tool.name for hit in hits}:
                missed.append(query)
        for query in set(queries + sample["restricted"][name]):
            assert all(hit.tool in blocked for hit in retriever.retrieve(query, blocked, None))
    assert len(missed) * 100 <= 5 * total, missed
    for query in sample.get("unrelated", []):
        assert not retriever.retrieve(query, directory, None), query


@pytest.mark.parametrize(
    ("query", "tool"),
    [
        ("我想找外观跟这个很像的", "find_similar_products"),
        ("把同款的结算入口给我", "get_product_purchase_links"),
        ("按大类列出所有类别的商品数", "list_all_categories"),
        ("有什么最近才上架的好物？", "list_featured_products"),
        ("只看电量为 4500mAh 的机型", "list_products_by_attribute"),
        ("涂层为陶瓷的商品有哪些", "list_products_by_attribute"),
        ("摘要中出现「降噪」的耳机都有哪些", "list_products_by_attribute"),
        ("数码电器还有什么在卖的？", "list_products_by_category"),
        ("给户外装备的标价做个小结", "get_category_overview"),
        ("逛完童装，还能顺路看看哪个区", "suggest_related_categories"),
    ],
)
def test_top_result_for_colloquial_actions(query, tool):
    """明确的动作应优先于上下文中出现的单个词，限制只返回一个工具时也能使用。"""
    hits = ChineseProductToolRetriever(k=1).retrieve(query, get_directory(), None)
    assert [hit.tool.name for hit in hits] == [tool]


@pytest.mark.parametrize(
    "query",
    [
        "付款后迟迟没收到货，怎么办",
        "帮我找一下重置密码的链接",
        "帮我介绍一下 P0012",
        "第一件现在卖多少钱",
        "比较一下这两款哪个划算",
        "预算是三百元以内，给我推荐个杯子",
        "P0079 容量是多少毫升",
        "这款的产地是江苏吗",
        "P342 净含量是250克吗",
        "我刚才看了一个 500ml 的杯子",
        "这台手机的容量是 256GB 吗",
        "那双鞋是什么材质",
        "北京到上海有多少厘米",
        "这款和上一款有什么区别",
        "你能给我发新闻网站的网址吗",
        "这台电视怎么连接无线网络",
    ],
)
def test_resident_and_non_product_requests(query):
    """用户求助、单品详情和比较已由其他功能处理，不能仅凭“链接”等词加载商品工具。"""
    assert not ChineseProductToolRetriever().retrieve(query, get_directory(), None)


def test_challenge_command_only_evaluates_new_local_queries(tmp_path, monkeypatch, capsys):
    """新语料隔离执行，重复或混用外部嵌入选项均提前报错。"""
    source = tmp_path / "challenge.json"
    sample = {
        "positive": {tool.name: [tool.name] for tool in get_directory()},
        "unrelated": ["这周末有台风吗"],
    }
    source.write_text(json.dumps(sample), encoding="utf-8")
    argv = ["verify_chinese_tool_search", "--challenge", str(source)]
    monkeypatch.setattr("sys.argv", argv)
    assert main() == 0
    output = capsys.readouterr().out
    assert "Top 5 8/8" in output
    assert "受限空返回 8/8" in output
    assert "原生" not in output and "BM25" not in output
    sample["unrelated"] = [load_corpus()["unrelated"][0]]
    source.write_text(json.dumps(sample), encoding="utf-8")
    with pytest.raises(ValueError, match="重复"):
        main()
    monkeypatch.setattr("sys.argv", [*argv, "--embeddings"])
    with pytest.raises(SystemExit, match="2"):
        main()


def test_semantic_validation_encodes_only_packaged_text(monkeypatch, capsys):
    """验证批量评测使用固定合成语料且每条仅计费一次，撤权复放不另发请求。"""
    from unittest.mock import AsyncMock, Mock

    from scripts import verify_semantic_tool_search as verify

    fake = Mock(model="synthetic")
    fake.aembed_documents = AsyncMock(return_value=[[1., 0.]] * 156)
    monkeypatch.setattr(verify, "get_default_product_embeddings", lambda: fake)
    assert verify.main() == 0
    fake.aembed_documents.assert_awaited_once()
    assert len(set(fake.aembed_documents.await_args.args[0])) == 156
    assert capsys.readouterr().out.count("受限越权召回 0/120") == 2
