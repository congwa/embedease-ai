"""逐项审批接口。不接受来自浏览器的操作者名、任意外发文本、付款或订单写入参数。"""

from datetime import datetime
from typing import Any, Literal, Self

from pydantic import UUID4, BaseModel, ConfigDict, Field, model_validator

Topic = Literal["compensation_review", "logistics_check"]
Tone = Literal["concise", "empathetic"]
Decision = Literal["approve", "edit", "reject"]


class ApprovalProposal(BaseModel):
    """客户端重试沿用同一个随机请求编号，实际动作编号由服务端生成。"""

    model_config = ConfigDict(extra="forbid")
    ticket_version: int = Field(gt=0, strict=True)
    request_id: UUID4
    topic: Topic
    tone: Tone


class ApprovalDecision(BaseModel):
    """仅允许修改模板语气。拒绝原因留在内部审批记录中。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    ticket_version: int = Field(gt=0, strict=True)
    thread_id: str = Field(min_length=1, max_length=128)
    interrupt_id: str = Field(min_length=1, max_length=128)
    decision: Decision
    tone: Tone | None = None
    reason: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def check_arguments(self) -> Self:
        """确保每项决定使用恰当的参数。"""
        if (self.decision == "edit") != (self.tone is not None):
            raise ValueError("只有编辑后批准需要指定新语气")
        if (self.decision == "reject") != (self.reason is not None):
            raise ValueError("只有驳回需要填写原因")
        return self


class ApprovalOption(BaseModel):
    """工作台展示的动作依据和服务端生成的两份可选文案。"""

    topic: Topic
    label: str
    basis: str
    previews: dict[Tone, str]


class ApprovalItem(ApprovalOption):
    """审批详情和收据，权限按本次访问者重新计算。"""

    id: str
    ticket_id: str
    ticket_version: int
    thread_id: str
    interrupt_id: str | None
    tone: Tone
    draft: str
    status: Literal[
        "preparing", "pending", "processing", "sent", "rejected", "expired", "cancelled"
    ]
    allowed_decisions: list[Decision]
    response_schema: dict[str, Any]
    created_by: str
    created_at: datetime
    expires_at: datetime
    decided_by: str | None
    decided_at: datetime | None
    decision: Decision | None
    reason: str | None
    message_id: str | None
    final_text: str | None
    can_retry: bool


class ApprovalPage(BaseModel):
    """仅向被授权的坐席返回本问题单的审批。"""

    ticket_id: str
    ticket_version: int
    operator: str
    can_propose: bool
    can_decide: bool
    options: list[ApprovalOption]
    items: list[ApprovalItem]
