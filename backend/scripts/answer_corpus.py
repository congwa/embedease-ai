"""在专用进程创建合成知识源，复用线上检索、工具注册和签发代码。"""

import secrets
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from qdrant_client import AsyncQdrantClient, models

from app.core.config import settings
from app.core.database import get_db_context
from app.core.db import provider
from app.models import Base
from app.models.agent import KnowledgeConfig
from app.models.knowledge_document import Document, DocumentChunk, DocumentRevision, RagSource
from app.schemas.agent import AgentConfig, KnowledgeConfigResponse
from app.services.agent.tools.knowledge.kb import create_kb_search_tool
from app.services.knowledge.rag import service
from app.services.knowledge.rag.settings import collection_name, embedding_profile, uid


@dataclass(frozen=True)
class Article:
    """同一逻辑文档可有不同发布状态，脏索引也参与真实过滤。"""

    title: str
    text: str
    state: str = "current"


ARTICLES = (
    Article("海蓝会员", "海蓝会员退货期限为签收后13天。"),
    Article("青松会员", "青松会员退货期限为签收后19天。"),
    Article("星河耳机", "星河耳机整机保修期为23个月。"),
    Article("雾白音箱", "雾白音箱整机保修期为16个月。"),
    Article("飞鸟配送", "飞鸟配送每单运费8元。"),
    Article("赤铜水杯", "赤铜水杯的额定容量为650毫升。"),
    Article("海蓝会员", "海蓝会员退货期限为签收后70天。", "old"),
    Article("紫苏会员", "紫苏会员退货期限为签收后81天。", "disabled"),
    Article("寒星音箱", "寒星音箱整机保修期为95个月。", "deleted"),
    Article("金叶配送", "金叶配送每单运费47元。", "foreign"),
)


class LocalEncoder:
    """用可复现的名称匹配隔离线上向量模型波动，保留异步向量查询及阈值。"""

    names = tuple(dict.fromkeys(article.title for article in ARTICLES))

    async def aembed_query(self, text: str) -> list[float]:
        """无对应名称时只命中保留维，保证不产生零向量。"""
        hits = [float(name in text) for name in self.names]
        return [*hits, float(not any(hits))]


async def seed(client: AsyncQdrantClient, encoder: LocalEncoder) -> AgentConfig:
    """填充临时 SQLite 和内存 Qdrant，包含过期、停用、已删除与异源向量。"""
    profile = embedding_profile()
    collection = collection_name(profile)
    await client.create_collection(
        collection,
        vectors_config=models.VectorParams(
            size=profile["dimension"], distance=models.Distance.COSINE
        ),
    )
    source = KnowledgeConfig(id=uid(), name="合成资料", top_k=3, similarity_threshold=0.6)
    other = KnowledgeConfig(id=uid(), name="隔离资料")
    points = []
    documents = {}
    async with get_db_context() as db:
        db.add_all([source, other])
        await db.flush()
        db.add_all([RagSource(config_id=s.id) for s in (source, other)])
        for article in ARTICLES:
            revision, chunk = uid(), uid()
            if article.state == "old":
                doc = documents[article.title]
            else:
                doc = Document(
                    id=uid(),
                    title=article.title,
                    source_type="text",
                    config_id=other.id if article.state == "foreign" else source.id,
                    enabled=article.state != "disabled",
                    deleted=article.state == "deleted",
                    current_revision_id=revision,
                )
                documents[article.title] = doc
                db.add(doc)
            db.add(
                DocumentRevision(
                    id=revision,
                    document_id=doc.id,
                    version=1 if article.state == "old" else 2,
                    object_key=revision,
                    filename="sample.txt",
                    mime_type="text/plain",
                    size=len(article.text.encode()),
                    file_hash=revision,
                    processing_hash=revision,
                    profile={"embedding": profile},
                    collection=collection,
                    status="ready",
                    chunk_size=200,
                    chunk_overlap=0,
                    full_text=article.text,
                )
            )
            db.add(
                DocumentChunk(
                    id=chunk,
                    revision_id=revision,
                    chunk_index=0,
                    content=article.text,
                    start_offset=0,
                    end_offset=len(article.text),
                )
            )
            points.append(
                models.PointStruct(
                    id=chunk,
                    vector=await encoder.aembed_query(article.text),
                    payload={
                        "config_id": doc.config_id,
                        "revision_id": revision,
                        "document_id": doc.id,
                    },
                )
            )
    await client.upsert(collection, points=points, wait=True)
    return AgentConfig(
        agent_id="evaluation",
        name="问答回归",
        type="kb",
        system_prompt="根据本轮资料回答。",
        knowledge_config=KnowledgeConfigResponse.model_validate(source),
    )


@asynccontextmanager
async def corpus():
    """仅供隔离回归进程使用，退出时关闭连接并恢复路径、签名和检索配置。"""
    encoder = LocalEncoder()
    client = AsyncQdrantClient(":memory:")

    @asynccontextmanager
    async def memory_client():
        """所有样本共享本次运行创建的集合。"""
        yield client

    with TemporaryDirectory(prefix="kb-check-") as directory:
        db = provider.SQLiteProvider(f"sqlite+aiosqlite:///{Path(directory) / 'eval.db'}")
        try:
            with (
                patch.object(provider, "_provider", db),
                patch.object(settings, "KNOWLEDGE_SIGNING_KEY", secrets.token_hex(32)),
                patch.object(settings, "KNOWLEDGE_RAG_ENABLED", True),
                patch.object(settings, "EMBEDDING_DIMENSION", len(encoder.names) + 1),
                patch.object(service, "qdrant", memory_client),
                patch.object(service, "get_embedding_model", return_value=encoder),
            ):
                await db.init_db(Base)
                yield create_kb_search_tool(await seed(client, encoder))
        finally:
            await client.close()
            await db.close()
