"""比较中文原句的工具召回，不调用聊天模型或执行业务工具。

在 backend 下运行 uv run --locked python -m scripts.verify_chinese_tool_search
默认离线。--embeddings 会将合成语料与公开工具说明发给项目配置的商品嵌入模型。
--challenge 文件名 可用外部新样本独立复核，禁止与 --embeddings 混用。
可加 --show-misses 查看首位未命中或负样本非空的原句及候选顺序。
"""

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from langchain.agents.middleware import BM25ToolRetriever, EmbeddingToolRetriever
from langchain.agents.middleware.tool_search import SearchHit, ToolRetriever
from langchain.tools import ToolRuntime
from langchain_core.embeddings import Embeddings
from langchain_core.tools import BaseTool

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.schemas.agent import AgentConfig  # noqa: E402
from app.services.agent.middleware.product_tool_search import (  # noqa: E402
    DEFERRED_PRODUCT_TOOLS,
    ChineseProductToolRetriever,
)
from app.services.agent.tools.registry import get_tools_for_agent  # noqa: E402


def load_corpus() -> dict:
    """检查固定集的工具覆盖、样本量和全局去重，避免漏测或重复计分。"""
    source = BACKEND / "fixtures/chinese_tool_search.json"
    corpus = json.loads(source.read_text(encoding="utf-8"))
    unrelated = corpus["unrelated"]
    if len(DEFERRED_PRODUCT_TOOLS) != 8 or not isinstance(unrelated, list) or len(unrelated) != 24:
        raise ValueError("固定集应覆盖 8 个低频工具和 24 条无关问法")
    queries = list(unrelated)
    for sample, positives, restricted in ((corpus, 20, 2), (corpus["holdout"], 5, 1)):
        for group, count in (("positive", positives), ("restricted", restricted)):
            if sample[group].keys() != DEFERRED_PRODUCT_TOOLS:
                raise ValueError(f"{group} 的工具与当前低频工具目录不一致")
            for tool, cases in sample[group].items():
                if not isinstance(cases, list) or len(cases) != count:
                    raise ValueError(f"{group} 需要为 {tool} 提供 {count} 条问法")
                queries.extend(cases)
    if any(not isinstance(q, str) or not q.strip() for q in queries):
        raise ValueError("问法必须是非空字符串")
    if len({q.strip() for q in queries}) != len(queries):
        raise ValueError("问法重复")
    return corpus


def load_challenges(corpus: dict, extra: Path | None = None) -> dict:
    """独立语料仅在本地评估，逐条撤销目标授权。新样本不得重复已有问题。"""
    source = BACKEND / "fixtures/chinese_tool_challenges.json"
    samples = json.loads(source.read_text(encoding="utf-8"))
    if samples.keys() != {"round1", "round2", "blind"}:
        raise ValueError("追加语料必须保留三轮评估")
    if extra:
        samples["challenge"] = json.loads(extra.read_text(encoding="utf-8"))
    seen = set(corpus["unrelated"])
    for sample in (corpus, corpus["holdout"]):
        for group in ("positive", "restricted"):
            for queries in sample[group].values():
                seen.update(q.strip() for q in queries)
    for name, sample in samples.items():
        if sample["positive"].keys() != DEFERRED_PRODUCT_TOOLS:
            raise ValueError(f"{name} 缺少工具")
        groups = [*sample["positive"].values(), sample["unrelated"]]
        for queries in groups:
            if not isinstance(queries, list) or not queries:
                raise ValueError(f"{name} 各组问法不能为空")
            for query in queries:
                if not isinstance(query, str) or not query.strip() or query.strip() in seen:
                    raise ValueError(f"{name} 问法为空或重复，{query!r}")
                seen.add(query.strip())
        sample["restricted"] = sample["positive"]
    return {"challenge": samples["challenge"]} if extra else samples


def get_directory(blocked: str | None = None) -> tuple[BaseTool, ...]:
    """走实际 Agent 白名单过滤流程，受限场景单独移除目标工具。"""
    allowed = DEFERRED_PRODUCT_TOOLS - {blocked}
    config = AgentConfig(
        agent_id="qa",
        type="product",
        name="qa",
        system_prompt="qa",
        tool_whitelist=sorted(allowed) if blocked else None,
    )
    tools = tuple(t for t in get_tools_for_agent(config) if t.name in DEFERRED_PRODUCT_TOOLS)
    if {t.name for t in tools} != allowed or len(tools) != len(allowed):
        raise ValueError(f"Agent 的低频工具与预期不一致，已禁用工具为 {blocked}")
    return tools


class BatchEmbeddings(Embeddings):
    """仅在手动评估时启用，按批编码，向量只保留在本进程内。"""

    def __init__(self, corpus: dict) -> None:
        """收集两组原句，不传标签、用户数据或业务记录。"""
        self.queries = list(corpus["unrelated"])
        for sample in (corpus, corpus["holdout"]):
            for group in ("positive", "restricted"):
                for questions in sample[group].values():
                    self.queries.extend(questions)
        self.vectors: dict[str, list[float]] = {}

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """首次索引完整授权目录时一并编码原句，后续受限目录复用已编码的工具说明。"""
        if not self.vectors:
            from app.services.agent.retrieval.product import get_default_product_embeddings

            model = get_default_product_embeddings()
            inputs = texts + self.queries
            print(f"嵌入模型 {model.model}，共 {len(inputs)} 条文本")
            vectors = asyncio.run(model.aembed_documents(inputs, chunk_size=64))
            self.vectors = dict(zip(inputs, vectors, strict=True))
        return [self.vectors[text] for text in texts]

    def embed_query(self, text: str) -> list[float]:
        """查找批量计算的原句向量，每条检索不再调用外部接口。"""
        return self.vectors[text]


class ScopedEmbeddingRetriever:
    """各授权目录使用独立的 LangChain 内存索引，仅对允许的工具计算相似度。"""

    def __init__(self, corpus: dict) -> None:
        """各索引可共享同一份合成语料和公开工具文本向量。"""
        self.embeddings = BatchEmbeddings(corpus)
        self.catalogs: dict[tuple[str, ...], EmbeddingToolRetriever] = {}

    def retrieve(
        self, query: str, tools: Sequence[BaseTool], runtime: ToolRuntime
    ) -> list[SearchHit]:
        """保留默认相似度排序，不按固定集或留出集调拒答阈值。"""
        key = tuple(t.name for t in tools)
        if key not in self.catalogs:
            self.catalogs[key] = EmbeddingToolRetriever(self.embeddings, k=5)
        return self.catalogs[key].retrieve(query, tools, runtime)


def evaluate(
    retriever: ToolRetriever,
    corpus: dict,
    directories: dict[str | None, tuple[BaseTool, ...]],
    show_misses: bool = False,
) -> int:
    """分别统计首位、前五位、负样本空返回和越权召回，返回越权召回的请求数。"""
    deferred = directories[None]
    violations = 0

    def search(query: str, tools: tuple[BaseTool, ...], target: str | None) -> list[str]:
        """每条原句使用独立上下文，原样计入检索器返回的所有候选。"""
        nonlocal violations
        runtime = ToolRuntime(
            state={},
            context=None,
            config={},
            stream_writer=lambda _: None,
            tool_call_id="qa",
            store=None,
        )
        names = [hit.tool.name for hit in retriever.retrieve(query, tools, runtime)]
        if len(names) > 5 or len(names) != len(set(names)):
            raise ValueError(f"候选超过 5 个或重复：{query} -> {names}")
        unauthorized = set(names) - {t.name for t in tools}
        if unauthorized:
            violations += 1
            print(f"越权召回 {query} -> {sorted(unauthorized)}")
        expected = [target] if target else []
        if show_misses and names[:1] != expected:
            print(f"  {query} 预期 {expected}，实际 {names}")
        return names

    print(f"\n{type(retriever).__name__}（中文原句）")
    total = top1 = top5 = candidates = 0
    for tool, queries in corpus["positive"].items():
        rows = [search(q, deferred, tool) for q in queries]
        first = sum(row[:1] == [tool] for row in rows)
        found = sum(tool in row for row in rows)
        print(f"{tool:30} Top 1 {first:2}/{len(rows)}  Top 5 {found:2}/{len(rows)}")
        total += len(rows)
        candidates += sum(len(row) for row in rows)
        top1 += first
        top5 += found
    print(
        f"正例 Top 1 {top1}/{total} ({top1 / total:.2%})  Top 5 {top5}/{total} ({top5 / total:.2%})"
    )

    print(f"每条正例平均返回 {candidates / total:.2f} 个候选")
    unrelated = [search(q, deferred, None) for q in corpus.get("unrelated", [])]
    if unrelated:
        print(f"无关空返回 {unrelated.count([])}/{len(unrelated)}")
    # 受限请求可能召回其他已授权工具，单独记录空返回和越权。
    before = violations
    restricted = [
        search(q, directories[blocked], None)
        for blocked, queries in corpus["restricted"].items()
        for q in queries
    ]
    print(
        f"受限空返回 {restricted.count([])}/{len(restricted)}  "
        f"受限越权召回 {violations - before}/{len(restricted)}"
    )
    negative = unrelated + restricted
    if unrelated:
        print(f"负样本空返回 {negative.count([])}/{len(negative)}")
    return violations


def main() -> int:
    """输出检索基线，遇到越权召回时以非零状态退出。"""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--show-misses", action="store_true", help="打印原句和失配候选")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--challenge", type=Path, help="只用本地检索器评估新的独立 JSON 语料")
    mode.add_argument(
        "--embeddings",
        action="store_true",
        help="额外向项目配置的嵌入服务发送合成语料和公开工具说明",
    )
    args = parser.parse_args()
    corpus = load_corpus()
    directories = {blocked: get_directory(blocked) for blocked in [None, *corpus["restricted"]]}
    challenges = load_challenges(corpus, args.challenge)
    if args.challenge:
        violations = evaluate(
            ChineseProductToolRetriever(), challenges["challenge"], directories, args.show_misses
        )
        return int(violations > 0)
    retrievers: list[ToolRetriever] = [BM25ToolRetriever(k=5), ChineseProductToolRetriever(k=5)]
    if args.embeddings:
        retrievers.append(ScopedEmbeddingRetriever(corpus))
    violations = 0
    for label, sample in (("固定集", corpus), ("留出集", corpus["holdout"])):
        print(f"\n=== {label} ===")
        for retriever in retrievers:
            violations += evaluate(retriever, sample, directories, args.show_misses)
    for label, sample in challenges.items():
        print(f"\n=== 本地追加语料 {label} ===")
        violations += evaluate(ChineseProductToolRetriever(), sample, directories, args.show_misses)
    return int(violations > 0)


if __name__ == "__main__":
    raise SystemExit(main())
