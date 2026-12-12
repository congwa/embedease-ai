"""客诉工具仅检索绑定的托管源。公开条款与内部流程必须分开授权。"""

from typing import Literal

from app.core.logging import get_logger
from app.schemas.agent import AgentConfig
from app.services.knowledge.rag import service

logger = get_logger("tools.complaint.sources")


def allowed(config: AgentConfig, kind: str, name: str) -> bool:
    """执行器与签发引用时都检查工具类别、白名单和用途，空白名单表示禁用。"""
    if config.tool_whitelist is not None and name not in config.tool_whitelist:
        return False
    scope = f"complaint_{kind}"
    if config.tool_categories is not None and scope not in config.tool_categories:
        return False
    if kind == "faq":
        return bool(config.agent_id)
    return config.knowledge_scope == scope and config.knowledge_config is not None


async def search_documents(
    config: AgentConfig, kind: Literal["policy", "sop"], query: str
) -> tuple[str, dict]:
    """保留核验所需的结构化资料，禁止用通用惯例或异常信息代替搜索结果。"""
    source = config.knowledge_config
    if not source:
        return "未配置可用资料，请转人工核实。", {"unavailable": True}
    try:
        hits = await service.search(source.id, query)
    except Exception as exc:
        logger.warning("客诉知识查询暂不可用", kind=kind, error_type=type(exc).__name__)
        return "资料查询失败，请转人工核实。", {"unavailable": True}
    if not hits:
        return "没有匹配的资料，请补充信息或转人工核实。", {}
    rows = [
        {
            "kind": kind,
            "source_id": source.id,
            "title": hit["title"],
            "excerpt": hit["content"][:240],
            "document_id": hit["document_id"],
            "revision_id": hit["revision_id"],
            "chunk_id": hit["chunk_id"],
        }
        for hit in hits[:5]
        if hit.get("content", "").strip()
    ]
    # 普通工具调用只看到文本。客诉执行器通过 ToolMessage.artifact 登记并分配编号。
    text = "\n".join(f"{r['title']}：{r['excerpt']}" for r in rows)
    return text or "没有可引用的正文。", {"sources": rows}
