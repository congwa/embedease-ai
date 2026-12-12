"""在模型规划之前识别客诉订单查询，并将商户认证限制在当前聊天请求。"""

import hmac
import json
import re
import time
from dataclasses import dataclass, field

from fastapi import HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db_context
from app.models.complaint_ticket import ComplaintTicket
from app.models.conversation import Conversation
from app.models.message import Message
from app.schemas.agent import AgentConfig
from app.schemas.chat import ChatRequest
from app.schemas.complaint import ExecutorResult, PlannerDecision
from app.services.agent.core.config import AgentConfigLoader
from app.services.complaint import order_mcp
from app.services.complaint.evidence import compensation_topic

_PROGRESS = re.compile(
    r"物流|快递|包裹|查.{0,5}订单|订单.{0,48}(?:进度|状态|到哪|在哪|什么时候到)|"
    r"发货(?:了|没|吗|进度)|(?:何时|什么时候|还没|没|是否|多久|几时)发货"
)
_OTHER = re.compile(r"退款|退货|退钱|换货|改地址|修改|取消|支付|发票|运费|规则|政策")
_NUMBER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{5,39}")
_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
_FOLLOW_UP = re.compile(
    r"重试|再查|进度呢|到哪了|还没到|找不到|没找到|不知道|没有单号|没有订单号|稍等|找一下"
)
_NONCE = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")


def _number(message: str) -> str | None:
    """拒绝截断、多单号及明显异常的候选，不把无关数字和订单号混用。"""
    tokens = [s for s in _TOKEN.findall(message) if re.search("[0-9]", s)]
    if len(tokens) != 1 or not _NUMBER.fullmatch(tokens[0]):
        return None
    number = tokens[0]
    if message.strip(" ，。？！!?,.") == number:
        return number
    prefix = message.partition(number)[0].rstrip(" ：:#，,")
    if re.search(r"(?:订单号?|(?<!快递)(?<!物流)单号|查物流|更正|改成)(?:是|为)?$", prefix):
        return number
    return None


@dataclass(frozen=True)
class OrderReceipt:
    """一次性只读回执。历史记录保留中性提示，实时结果仅允许在已验证请求的 SSE 展示。"""

    agent_id: str
    task_id: str
    content: str = field(repr=False)


async def authorized(db: AsyncSession, agent_id: str, conversation_id: str, task_id: str) -> bool:
    """调用前和投递前复核接待状态、工单任务、Agent 和工具权限。"""
    current = await db.scalar(
        select(Conversation.agent_id)
        .join(ComplaintTicket, ComplaintTicket.id == Conversation.current_ticket_id)
        .where(
            Conversation.id == conversation_id,
            Conversation.user_id == ComplaintTicket.user_id,
            Conversation.handoff_state == "ai",
            Conversation.conversation_mode == "ai",
            ComplaintTicket.current_task_id == task_id,
        )
    )
    return current == agent_id and order_mcp.allowed(
        await AgentConfigLoader(db).load_config(agent_id)
    )


@dataclass
class OrderLookup:
    """仅在本次对话实例上携带通过验签的商户身份，不注入模型、任务或工具列表。"""

    agent_id: str
    customer: str | None = field(default=None, repr=False)
    nonce: str | None = None
    receipt: OrderReceipt | None = None

    @classmethod
    async def from_request(
        cls, db: AsyncSession, config: AgentConfig, data: ChatRequest, request: Request
    ) -> "OrderLookup | None":
        """商户后端签名同时覆盖账号、会话、Agent 和正文。消息主键持久化防重放。"""
        if not settings.ORDER_MCP_ENABLED or config.agent_id not in settings.ORDER_MCP_AGENT_IDS:
            return None
        unavailable = cls(config.agent_id)
        if not order_mcp.allowed(config) or not order_mcp.configured():
            return unavailable
        customer, stamp, nonce, signature = (
            request.headers.get(f"x-order-{name}", "")
            for name in ("customer", "timestamp", "nonce", "signature")
        )
        if not any((customer, stamp, nonce, signature)):
            return unavailable
        if not (
            re.fullmatch(r"[A-Za-z0-9_.@:-]{1,128}", customer)
            and re.fullmatch(r"[0-9]{10}", stamp)
            and -5 <= time.time() - int(stamp) <= 60
            and _NONCE.fullmatch(nonce)
            and re.fullmatch(r"[0-9a-f]{64}", signature)
        ):
            raise HTTPException(403, "订单查询身份验证失败")
        payload = [
            "orders.v1",
            stamp,
            nonce,
            customer,
            data.user_id,
            data.conversation_id,
            config.agent_id,
            data.message,
            [img.model_dump(mode="json") for img in data.images or []],
        ]
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        mac = hmac.digest(settings.ORDER_MCP_SIGNING_KEY.encode(), encoded.encode(), "sha256")
        if not hmac.compare_digest(mac.hex(), signature):
            raise HTTPException(403, "订单查询身份验证失败")
        if await db.get(Message, nonce):
            raise HTTPException(409, "该订单查询请求已处理")
        return cls(config.agent_id, customer, nonce)

    def matches(self, ticket: ComplaintTicket, message: str) -> bool:
        """先保留赔付核验和写操作边界，仅在本工单内识别补单号或重试。"""
        slots = ticket.slot_data or {}
        if compensation_topic(message, slots, ticket.primary_issue_tag) or _OTHER.search(message):
            return False
        if _PROGRESS.search(message):
            return True
        return bool(
            slots.get("order_lookup")
            and (
                _FOLLOW_UP.search(message)
                or re.search("订单号|单号|改成|更正", message)
                or _number(message)
                or (_TOKEN.fullmatch(message.strip()) and re.search("[0-9]", message))
            )
        )

    def plan(self) -> PlannerDecision:
        """任务类型独立于 resolution，读到进度也不会自动解决投诉。"""
        return PlannerDecision(
            task_type="order_lookup",
            assigned_agent_tag="resolution_execution_agent",
            next_node_key="order_lookup",
            goal="核实当前账号的订单和物流进度",
            reasoning="只读查询，仅依据订单服务的授权回执说明进度。",
        )

    def _scope(self, ticket: ComplaintTicket, order: str) -> str:
        """只保存不可用于请求签名的摘要，避免跨客户或更正单号后复用旧候选。"""
        data = json.dumps(["scope.v1", self.agent_id, ticket.id, self.customer, order])
        return hmac.digest(settings.ORDER_MCP_SIGNING_KEY.encode(), data.encode(), "sha256").hex()

    async def execute(self, ticket: ComplaintTicket, message: str) -> ExecutorResult:
        """缺信息只问一次。失败时保留工单，任何重试都重新验签、校验订单归属。"""
        if not self.customer:
            return ExecutorResult(
                content="当前无法验证订单查询权限，请通过商户登录后查询或联系人工客服。"
            )
        slots = ticket.slot_data or {}
        order = _number(message)
        previous = slots.get("order_id")
        if not order and previous and not re.search("[0-9]|订单号|单号|更正|改成", message):
            if slots.get("order_lookup") == self._scope(ticket, previous):
                order = previous
        if not order:
            return ExecutorResult(
                content=(
                    "暂时无法确认对应订单。找到单号后可以继续查询，或联系人工客服。"
                    if slots.get("order_lookup") == "pending"
                    else "请提供一个订单号，我会为您核实订单和物流进度。"
                ),
                collected_slots={"order_lookup": "pending"},
            )

        task_id = ticket.current_task_id
        async with get_db_context() as db:
            if not task_id or not await authorized(
                db, self.agent_id, ticket.conversation_id, task_id
            ):
                return ExecutorResult(content="接待状态或查询权限已变更，请刷新会话。")
        content = await order_mcp.query_progress(self.customer, order)
        self.receipt = OrderReceipt(self.agent_id, task_id, content)
        return ExecutorResult(
            content="为保护隐私，订单查询结果仅在当次回复中展示。可重新查询最新进度。",
            collected_slots={"order_id": order, "order_lookup": self._scope(ticket, order)},
        )
