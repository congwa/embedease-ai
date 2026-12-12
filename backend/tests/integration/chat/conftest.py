"""真实聊天走现有 Agent 与工具，只将商品库、向量索引和会话落在测试进程内。"""

import json

import pytest
from langchain_core.embeddings import Embeddings
from langchain_qdrant import QdrantVectorStore
from qdrant_client import QdrantClient, models

# 合成货架覆盖同品类跨品牌比较、低价筛选、单品详情，以及多品类分开搜索。
_GOODS = (
    ("P001", "索尼", "降噪耳机", 399, "索尼 Sony A1 蓝牙耳机，主动降噪，续航 30 小时。"),
    ("P002", "Bose", "降噪耳机", 469, "Bose B2 蓝牙耳机，主动降噪，续航 25 小时，支持多点连接。"),
    ("P003", "轻声", "降噪耳机", 599, "轻声 C3 蓝牙耳机，主动降噪，续航 40 小时。"),
    ("P004", "小舟", "手机", 1399, "小舟 M1 手机，128 GB 存储。"),
    ("P005", "小舟", "电脑", 4299, "小舟 N1 笔记本电脑，16 GB 内存。"),
)
_TERMS = ("耳机", "降噪", "蓝牙", "索尼", "sony", "bose", "手机", "电脑")


class _CatalogEmbeddings(Embeddings):
    """只为合成货架编码类别和品牌，检索与入库使用相同的词表。"""

    def embed_query(self, text: str) -> list[float]:
        """对类别或品牌命中按词位编码，保留价格等条件给业务过滤器。"""
        query = text.casefold()
        return [float(term in query) for term in _TERMS]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        """保留生产索引中的商品标识和元数据，供真实 SQL 回查。"""
        return [self.embed_query(text) for text in texts]


@pytest.fixture
async def chat_catalog(tmp_path, monkeypatch):
    """每个聊天用例独占 SQLite、内存 Qdrant 和默认导购，禁止访问本机业务库。"""
    from app.core.config import settings
    from app.core.database import get_db_context, init_db
    from app.core.db import checkpointer, provider
    from app.core.llm import get_chat_model
    from app.models.agent import Agent
    from app.models.product import Product
    from app.services.agent.core.service import agent_service
    from app.services.agent.retrieval import enhanced, product
    from app.services.product_index import product_documents

    monkeypatch.setattr(settings, "DATABASE_BACKEND", "sqlite")
    monkeypatch.setattr(settings, "DATABASE_PATH", str(tmp_path / "catalog.db"))
    monkeypatch.setattr(settings, "CHECKPOINT_DB_PATH", str(tmp_path / "checkpoints.db"))
    monkeypatch.setattr(settings, "CRAWLER_DATABASE_PATH", str(tmp_path / "crawler.db"))
    monkeypatch.setattr(settings, "MEMORY_ENABLED", False)
    monkeypatch.setattr(settings, "MEMORY_ORCHESTRATION_ENABLED", False)
    monkeypatch.setattr(settings, "MODELS_DEV_ENABLED", False)
    monkeypatch.setattr(enhanced.settings, "RERANK_ENABLED", False)
    monkeypatch.setattr(settings, "EMBEDDING_DIMENSION", len(_TERMS))
    monkeypatch.setattr(provider, "_provider", None)
    monkeypatch.setattr(checkpointer, "_checkpoint_provider", None)
    monkeypatch.setattr(agent_service, "_default_agent_id", None)
    monkeypatch.setattr(agent_service, "_agent_configs", {})
    monkeypatch.setattr(agent_service, "_agents", {})
    monkeypatch.setattr(agent_service, "_agent_locks", {})
    monkeypatch.setattr(agent_service, "_checkpointer", None)

    client = QdrantClient(":memory:")
    encoder = _CatalogEmbeddings()

    async def embeddings():
        """仅替换商品向量编码端点，聊天模型继续读取真实服务配置。"""
        return encoder

    monkeypatch.setattr(product, "get_qdrant_client", lambda: client)
    monkeypatch.setattr(product, "get_product_embeddings", embeddings)
    get_chat_model.cache_clear()
    try:
        await init_db()
        client.create_collection(
            settings.QDRANT_COLLECTION,
            vectors_config=models.VectorParams(size=len(_TERMS), distance=models.Distance.COSINE),
        )
        index = QdrantVectorStore(
            client=client,
            collection_name=settings.QDRANT_COLLECTION,
            embedding=encoder,
        )
        async with get_db_context() as db:
            for sku, brand, category, price, summary in _GOODS:
                item = {
                    "id": sku,
                    "name": f"{brand} {category}",
                    "brand": brand,
                    "price": price,
                    "category": category,
                    "summary": summary,
                    "description": summary,
                    "specs": {"型号": sku},
                }
                db.add(Product(**{**item, "specs": json.dumps(item["specs"], ensure_ascii=False)}))
                texts, metadata = zip(*product_documents(item))
                index.add_texts(list(texts), metadatas=list(metadata))
        lead_id = await agent_service.get_default_agent_id()
        async with get_db_context() as db:
            lead = await db.get(Agent, lead_id)
            lead.system_prompt = (
                "你是合成货架的导购员。每个购物问题必须实际调用对应工具，再用一句简短中文回复。"
                "货架上索尼降噪耳机的商品 ID 是 P001，Bose 是 P002。"
                "对比这两款直接调用 compare_products 传入这两个 ID，无需再搜索或询问用户。"
                "已知 ID 的详情直接调用 get_product_details。搜索或推荐调用 search_products。"
                "明确价格筛选可调用 filter_by_price。多个类别分别搜索，每个工具同一参数只调用一次。"
                "工具调用成功就用结果作答，失败则简短说明，不要重试。问候用一句话回应。"
            )
            lead.middleware_flags = {"todo_enabled": False}
        yield
    finally:
        await agent_service.close()
        await provider.close_database_provider()
        client.close()
        get_chat_model.cache_clear()
