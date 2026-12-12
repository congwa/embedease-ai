"""按 Agent 筛选已启用的客诉 FAQ，不从问答推断政策原文。"""

from langchain_core.tools import BaseTool, tool
from sqlalchemy import select

from app.core.database import get_db_context
from app.core.logging import get_logger
from app.models.agent import FAQEntry
from app.schemas.agent import AgentConfig
from app.services.agent.tools.complaint.sources import allowed
from app.services.knowledge.faq_retriever import FAQRetriever

logger = get_logger("tools.complaint.faq_search")


def create_complaint_faq_search_tool(config: AgentConfig) -> BaseTool | None:
    """FAQ 使用独立的 Agent 过滤条件，不能借用公开政策集合。"""
    if not allowed(config, "faq", "complaint_faq_search"):
        return None
    source = config.knowledge_config
    faq = source if source and config.knowledge_scope == "complaint_faq" else None

    @tool(response_format="content_and_artifact")
    async def complaint_faq_search(query: str) -> tuple[str, dict]:
        """搜索当前客服的常见问答。FAQ 不可用作赔付依据。"""
        try:
            hits = await FAQRetriever(
                agent_id=config.agent_id,
                collection_name=faq.collection_name if faq else None,
                top_k=min(faq.top_k, 5) if faq else 5,
                similarity_threshold=faq.similarity_threshold if faq else None,
            ).search(query)
        except Exception as exc:
            logger.warning("客诉 FAQ 查询失败", error_type=type(exc).__name__)
            return "FAQ 暂不可用，请进一步核实。", {"unavailable": True}
        # 向量索引可能晚于停用、修订或删除。只采用当前 Agent 的有效 SQL 条目。
        identifiers = list(dict.fromkeys(hit["id"] for hit in hits if hit.get("id")))
        async with get_db_context() as db:
            entries = await db.scalars(
                select(FAQEntry).where(
                    FAQEntry.id.in_(identifiers),
                    FAQEntry.agent_id == config.agent_id,
                    FAQEntry.enabled.is_(True),
                )
            )
            current = {entry.id: entry for entry in entries}
        rows = [
            {
                "kind": "faq",
                "source_id": config.agent_id,
                "title": current[key].question[:300],
                "excerpt": current[key].answer[:240],
            }
            for key in identifiers
            if key in current
        ]
        if not rows:
            return "未找到匹配的 FAQ，请补充信息或转人工核实。", {}
        return "\n".join(f"{r['title']}：{r['excerpt']}" for r in rows), {"sources": rows}

    return complaint_faq_search
