"""从专供访客阅读的托管政策库获取可核验的条款。"""

from langchain_core.tools import BaseTool, tool

from app.schemas.agent import AgentConfig
from app.services.agent.tools.complaint.sources import allowed, search_documents


def create_complaint_policy_search_tool(config: AgentConfig) -> BaseTool | None:
    """只有显式授权为公开政策的知识源才可用于对客引用。"""
    if not allowed(config, "policy", "complaint_policy_search"):
        return None

    @tool(response_format="content_and_artifact")
    async def complaint_policy_search(query: str) -> tuple[str, dict]:
        """查询平台公开规则及适用条件，例如延迟发货赔偿标准。"""
        return await search_documents(config, "policy", query)

    return complaint_policy_search
