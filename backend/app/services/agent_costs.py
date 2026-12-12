"""按聊天轮次隔离 LangChain 计量。只在流停止后执行一次短事务。"""

import re
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from threading import Lock
from time import monotonic
from typing import Any
from uuid import UUID, uuid4

from anyio import move_on_after
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.outputs import LLMResult
from pydantic import TypeAdapter, ValidationError

from app.core.agent_meter import meter as _meter
from app.core.config import settings
from app.core.database import get_db_context
from app.core.logging import get_logger
from app.models.agent_model_call import AgentModelCall
from app.schemas.agent_costs import CostReader, ModelPrice

logger = get_logger("agent_costs")
_readers = TypeAdapter(list[CostReader])
_prices = TypeAdapter(list[ModelPrice])


def cost_readers() -> list[CostReader]:
    """无有效授权时连采集也停用，不能用重复令牌叠加查询范围。"""
    raw = settings.AGENT_COST_READERS
    if not raw:
        return []
    try:
        readers = _readers.validate_json(raw)
    except ValidationError:
        return []
    return readers if len(readers) == len({r.sha256 for r in readers}) else []


def _rates() -> dict[tuple[str, str], ModelPrice]:
    """无效或歧义配置按未定价处理，保留用量以排查缺失。"""
    if not settings.AGENT_COST_PRICES:
        return {}
    try:
        entries = _prices.validate_json(settings.AGENT_COST_PRICES)
    except ValidationError:
        return {}
    rates = {(p.provider, p.model): p for p in entries}
    return rates if len(rates) == len(entries) else {}


def _label(value: Any, limit: int) -> str | None:
    """拒收 URL、任意文本和超长模型标签。"""
    if isinstance(value, str) and len(value) <= limit and re.fullmatch(r"[\w./:+-]+", value):
        return value if "://" not in value else None
    return None


def _tokens(result: LLMResult) -> tuple[int, int] | None:
    """每次请求只读最终一份用量，分片、缺字段、非法或不一致计数不参与估算。"""
    if not result.generations or not result.generations[0]:
        return None
    message = getattr(result.generations[0][0], "message", None)
    usage = getattr(message, "usage_metadata", None)
    raw = getattr(message, "response_metadata", {}).get("token_usage")
    if isinstance(raw, dict):
        # OpenAI 兼容层可能把缺失的字段规范化为 0，优先核对原始回执。
        values = raw.get("prompt_tokens"), raw.get("completion_tokens")
        total = raw.get("total_tokens")
    elif isinstance(usage, dict):
        values = usage.get("input_tokens"), usage.get("output_tokens")
        total = usage.get("total_tokens")
    else:
        return None
    if not all(type(value) is int and 0 <= value <= 2_147_483_647 for value in values):
        return None
    if total is not None and (type(total) is not int or total != sum(values)):
        return None
    return values if sum(values) else None


class _TurnMeter(BaseCallbackHandler):
    """每个根聊天请求持有独立的回调，按运行 ID 匹配并发、备用和辅助模型。"""

    run_inline = True
    ignore_chain = True
    ignore_agent = True
    ignore_retriever = True

    def __init__(self, agent_id: str):
        """在调用开始前固定费率快照。"""
        self.agent_id = agent_id
        self.turn_id = str(uuid4())
        self.rates = _rates()
        self.lock = Lock()
        self.calls: dict[UUID, tuple[float, AgentModelCall]] = {}
        self.closed = False

    def on_chat_model_start(
        self, serialized, messages, *, run_id: UUID, metadata=None, **kwargs
    ) -> None:
        """不保留请求、用户、序列化配置、调用链或提示词。"""
        metadata = metadata or {}
        provider = _label(metadata.get("cost_provider", metadata.get("ls_provider")), 128)
        model = _label(metadata.get("cost_model", metadata.get("ls_model_name")), 256)
        rate = self.rates.get((provider, model)) if provider and model else None
        call = AgentModelCall(
            id=str(uuid4()),
            turn_id=self.turn_id,
            agent_id=self.agent_id,
            started_at=datetime.now(UTC).replace(tzinfo=None),
            status="interrupted",
            provider=provider,
            model=model,
            currency=rate.currency if rate else None,
            input_per_million=format(rate.input_per_million.normalize(), "f") if rate else None,
            output_per_million=format(rate.output_per_million.normalize(), "f") if rate else None,
        )
        with self.lock:
            if not self.closed:
                self.calls.setdefault(run_id, (monotonic(), call))

    def _finish(self, run_id: UUID, status: str, tokens: tuple[int, int] | None) -> None:
        """同一 ID 只接受一次终态。回调迟于流关闭时不能更改已落库记录。"""
        with self.lock:
            if self.closed or run_id not in self.calls:
                return
            started, call = self.calls[run_id]
            if call.elapsed_ms is not None:
                return
            call.elapsed_ms = round((monotonic() - started) * 1000)
            call.status = status
            if tokens:
                call.input_tokens, call.output_tokens = tokens

    def on_llm_end(self, response: LLMResult, *, run_id: UUID, **kwargs) -> None:
        """只统计最终用量，避免累计每个 chunk 导致的重复。"""
        self._finish(run_id, "completed", _tokens(response))

    def on_llm_error(self, error, *, run_id: UUID, **kwargs) -> None:
        """失败可能已产生费用，缺失有效回执时记为未知。"""
        self._finish(run_id, "failed" if isinstance(error, Exception) else "interrupted", None)

    async def persist(self) -> None:
        """独立写入，超时或数据库故障不影响已经生成的消息。"""
        with self.lock:
            if self.closed or not self.calls:
                self.closed = True
                return
            self.closed = True
            rows = [call for _, call in self.calls.values()]
        try:
            with move_on_after(3, shield=True) as timeout:
                async with get_db_context() as db:
                    db.add_all(rows)
            if timeout.cancel_called:
                logger.warning("模型用量写入超时", count=len(rows))
        except Exception:
            logger.warning("模型用量写入失败", count=len(rows))


def meter_stream(agent_id: str, source: AsyncGenerator[str]) -> AsyncGenerator[str]:
    """只采集显式配置的 Agent。关闭时沿用原生成器，完全跳过数据库计量。"""
    if not any(agent_id in reader.agent_ids for reader in cost_readers()):
        return source
    meter = _TurnMeter(agent_id)

    async def tracked() -> AsyncGenerator[str]:
        """只在上游运行期间设置上下文，跨任务关闭或交错消费不会串轮。"""
        try:
            while True:
                token = _meter.set(meter)
                try:
                    item = await anext(source)
                except StopAsyncIteration:
                    return
                finally:
                    _meter.reset(token)
                yield item
        finally:
            try:
                await source.aclose()
            finally:
                await meter.persist()

    return tracked()
