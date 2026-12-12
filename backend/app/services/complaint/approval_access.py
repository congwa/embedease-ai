"""审批专用授权。只信任服务端配置的令牌摘要，绝不把工作台传入的昵称当成权限。"""

import hashlib
import hmac
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from app.core.config import settings


class ApprovalOperator(BaseModel):
    """每个坐席仅能处理授权范围内的 Agent。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    name: str = Field(pattern=r"^[\w.-]{1,64}$")
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$", repr=False, exclude=True)
    agent_ids: frozenset[str] = Field(min_length=1)
    permissions: frozenset[Literal["propose", "decide"]] = Field(min_length=1)


_OPERATOR_LIST = TypeAdapter(list[ApprovalOperator])


def operators() -> list[ApprovalOperator]:
    """缺配置、重复身份或重复凭证一律停用，避免因配置顺序授予错误权限。"""
    raw = settings.COMPLAINT_APPROVAL_OPERATORS
    if not raw:
        return []
    try:
        staff = _OPERATOR_LIST.validate_json(raw)
    except ValidationError:
        return []
    if len({op.name for op in staff}) != len(staff) or len({op.sha256 for op in staff}) != len(
        staff
    ):
        return []
    return staff


def identify(token: str) -> ApprovalOperator | None:
    """只比较摘要。令牌不进入 URL、日志、图状态或业务记录。"""
    if not 32 <= len(token) <= 256 or not token.isascii() or not token.isprintable():
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    return next((op for op in operators() if hmac.compare_digest(op.sha256, digest)), None)
