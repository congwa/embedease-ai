"""供客服交接使用的内部处理流程，不能签发访客原文链接。"""

from langchain_core.tools import BaseTool, tool

from app.schemas.agent import AgentConfig
from app.services.agent.tools.complaint.sources import allowed, search_documents


def create_complaint_case_sop_search_tool(config: AgentConfig) -> BaseTool | None:
    """按用途隔离内部流程与公开政策。"""
    if not allowed(config, "sop", "complaint_case_sop_search"):
        return None

    @tool(response_format="content_and_artifact")
    async def complaint_case_sop_search(issue_type: str) -> tuple[str, dict]:
        """检索内部处理步骤，仅供人工接手参考。"""
        return await search_documents(config, "sop", f"处理流程 SOP {issue_type}")

    return complaint_case_sop_search
