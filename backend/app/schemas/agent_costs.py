"""报表授权、单价快照与聚合结果。金额通过十进制字符串传输。"""

from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

Price = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=6)]
AgentID = Annotated[str, Field(min_length=1, max_length=36)]


class CostReader(BaseModel):
    """每个独立令牌摘要只允许查询明确列出的 Agent。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False, exclude=True)
    agent_ids: frozenset[AgentID] = Field(min_length=1, max_length=200)


class ModelPrice(BaseModel):
    """供应商和请求模型标识须同时匹配，禁止跨供应商套价。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    provider: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=256)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    input_per_million: Price
    output_per_million: Price


class CostBreakdown(BaseModel):
    """不同货币或费率分别展示，缺少用量时区分已知小计与整组估计。"""

    agent_id: str
    provider: str | None
    model: str | None
    currency: str | None
    input_per_million: str | None
    output_per_million: str | None
    calls: int
    turns: int
    failed_calls: int
    interrupted_calls: int
    missing_usage_calls: int
    priced_calls: int
    known_input_tokens: int | None
    known_output_tokens: int | None
    mean_latency_ms: float | None
    known_cost: str | None
    estimated_cost: str | None
    mean_cost_per_turn: str | None


class CostReport(BaseModel):
    """时间范围含开始日与结束日，均按 UTC 划分。"""

    start: date
    end: date
    groups: list[CostBreakdown]
