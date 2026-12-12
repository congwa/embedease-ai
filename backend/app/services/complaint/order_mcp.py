"""只调用商户配置的只读 MCP 工具。工具文本、错误正文和业务凭据均不进入对话。"""

import asyncio
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, StrictStr

from app.core.config import settings
from app.schemas.agent import AgentConfig
from app.services.agent.core.config import COMPLAINT_ROLE_TOOL_CATEGORIES

TOOL = "get_order_progress"
UNAVAILABLE = "订单查询服务暂时不可用，目前无法确认订单和物流进度。"
FORBIDDEN = "当前账号无权查看这笔订单，请核对登录账号或联系人工客服。"
_MISSING = "在当前账号下未查到匹配的记录，暂时无法确认订单进度。"
_ORDER = {
    "processing": "处理中",
    "shipped": "已发货",
    "completed": "已完成",
    "cancelled": "已取消",
}
_SHIPMENT = {
    "pending": "待揽收",
    "in_transit": "运输中",
    "out_for_delivery": "派送中",
    "delivered": "已签收",
    "unknown": "暂无可核实的物流进度",
}


def allowed(config: AgentConfig | None) -> bool:
    """运行开关、指定 Agent 和现有工具白名单必须同时允许查询。"""
    return bool(
        config
        and (
            config.business_domain == "complaint"
            or config.role_tag in COMPLAINT_ROLE_TOOL_CATEGORIES
        )
        and settings.ORDER_MCP_ENABLED
        and config.agent_id in settings.ORDER_MCP_AGENT_IDS
        and (config.tool_whitelist is None or TOOL in config.tool_whitelist)
    )


def configured() -> bool:
    """不接受明文连接、URL 凭据或共用密钥。目标只能来自服务端设置。"""
    try:
        endpoint = urlsplit(settings.ORDER_MCP_URL)
    except ValueError:
        return False
    key, token = settings.ORDER_MCP_SIGNING_KEY, settings.ORDER_MCP_BEARER
    return bool(
        endpoint.scheme == "https"
        and endpoint.hostname
        and endpoint.username is None
        and not endpoint.query
        and not endpoint.fragment
        and token.strip()
        and len(key.strip()) >= 32
        and key != token
    )


class _Progress(BaseModel):
    """只接受明确回显归属和查询对象的结构化响应，拒绝自由文本字段。"""

    model_config = ConfigDict(extra="forbid")
    customer_id: StrictStr
    order_id: StrictStr
    result: Literal["found", "forbidden", "not_found"]
    order_state: StrictStr | None = None
    shipment_state: StrictStr | None = None

    def render(self, customer: str, order: str) -> str:
        """仅用本地固定文案呈现服务端枚举。无法核实的回执绝不表示未发货。"""
        if self.customer_id != customer or self.order_id != order:
            return FORBIDDEN
        if self.result == "forbidden":
            return FORBIDDEN
        if self.result == "not_found":
            return _MISSING
        if self.order_state not in _ORDER or self.shipment_state not in _SHIPMENT:
            return UNAVAILABLE
        return f"订单状态：{_ORDER[self.order_state]}。物流状态：{_SHIPMENT[self.shipment_state]}。"


async def query_progress(customer: str, order: str) -> str:
    """每次查询独立初始化 MCP 会话，整个握手和查询共用时限，失败不自动重试。"""
    if not configured():
        return UNAVAILABLE
    try:
        import httpx2
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client

        timeout = settings.ORDER_MCP_TIMEOUT_SECONDS
        async with (
            asyncio.timeout(timeout),
            httpx2.AsyncClient(
                headers={"Authorization": f"Bearer {settings.ORDER_MCP_BEARER}"},
                timeout=timeout,
                trust_env=False,
                follow_redirects=False,
            ) as client,
            streamable_http_client(settings.ORDER_MCP_URL, http_client=client) as streams,
            ClientSession(*streams) as session,
        ):
            await session.initialize()
            reply = await session.call_tool(
                TOOL, arguments={"customer_id": customer, "order_id": order}
            )
            if reply.is_error or not reply.structured_content:
                return UNAVAILABLE
            return _Progress.model_validate(reply.structured_content).render(customer, order)
    except TimeoutError:
        return "订单查询超时，目前无法确认订单和物流进度，请稍后重试。"
    except Exception:
        # 包括缺少选装依赖、协议错误和无效回执；异常正文可能含敏感响应。
        return UNAVAILABLE
