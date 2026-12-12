"""显式运行时只编码内置合成验收题，比较线上检索器与本地规则的候选质量。"""

import asyncio

from app.services.agent.middleware.semantic_search import _TEXTS, SemanticProductToolRetriever
from app.services.agent.retrieval.product import get_default_product_embeddings
from scripts.verify_chinese_tool_search import (
    BACKEND,
    DEFERRED_PRODUCT_TOOLS,
    ChineseProductToolRetriever,
    evaluate,
    get_directory,
    load_challenges,
    load_corpus,
)


class ValidationEmbeddings:
    """仅在本次评测进程内复用静态题目向量，同一问题撤销授权后不重复计费。"""

    def __init__(self, vectors: dict[str, list[float]]):
        """根据公开语料原文查找实测向量，不使用题目标签。"""
        self.vectors = vectors

    async def aembed_documents(self, texts):
        """返回与实际检索器相同顺序的能力向量。"""
        return [self.vectors[text] for text in texts]

    async def aembed_query(self, text):
        """遇到语料外的查询直接失败。"""
        return self.vectors[text]


class HybridEvaluation:
    """同步评分脚本使用独立事件循环执行与应用相同的异步检索器。"""

    def __init__(self, retriever, runner):
        """同一次评测复用目录索引。"""
        self.retriever = retriever
        self.runner = runner

    def retrieve(self, query, tools, runtime):
        """实际调用 aretrieve，同时保留原评测器的权限断言。"""
        return self.runner.run(self.retriever.aretrieve(query, tools, runtime))


def main() -> int:
    """批量编码合成问题并逐条撤权复测，任何目录越权均使命令失败。"""
    source = BACKEND / "fixtures/chinese_tool_validation.json"
    sample = load_challenges(load_corpus(), source)["challenge"]
    directories = {blocked: get_directory(blocked) for blocked in (None, *DEFERRED_PRODUCT_TOOLS)}
    queries = [q for group in sample["positive"].values() for q in group]
    if len(queries) != 120 or len(sample["unrelated"]) != 24:
        raise ValueError("验收集应包含 120 条正例和 24 条无关请求")
    texts = [*_TEXTS, *queries, *sample["unrelated"]]
    model = get_default_product_embeddings()
    print(f"向嵌入模型 {model.model} 发送 {len(texts)} 条合成文本")
    with asyncio.Runner() as runner:
        raw = runner.run(model.aembed_documents(texts, chunk_size=50))
        embeddings = ValidationEmbeddings(dict(zip(texts, raw, strict=True)))
        retriever = SemanticProductToolRetriever(embeddings)
        violations = evaluate(ChineseProductToolRetriever(), sample, directories)
        violations += evaluate(HybridEvaluation(retriever, runner), sample, directories)
    return int(violations > 0)


if __name__ == "__main__":
    raise SystemExit(main())
