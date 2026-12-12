"""先按授权与时间筛选流水，再在数据库汇总。无权读取调用明细。"""

from datetime import date, datetime, time, timedelta
from decimal import Decimal, localcontext

from sqlalchemy import case, distinct, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent_model_call import AgentModelCall as Call
from app.schemas.agent_costs import CostBreakdown


async def group_costs(
    db: AsyncSession,
    agent_ids: frozenset[str],
    start: date,
    end: date,
    model: str | None,
) -> list[CostBreakdown]:
    """按 Agent、供应商、模型、币种和单价分组，不跨费率混算。"""
    keys = (
        Call.agent_id,
        Call.provider,
        Call.model,
        Call.currency,
        Call.input_per_million,
        Call.output_per_million,
    )
    query = (
        select(
            *keys,
            func.count().label("calls"),
            func.count(distinct(Call.turn_id)).label("turns"),
            func.sum(case((Call.status == "failed", 1), else_=0)).label("failed_calls"),
            func.sum(case((Call.status == "interrupted", 1), else_=0)).label("interrupted_calls"),
            func.count(Call.input_tokens).label("known"),
            func.sum(Call.input_tokens).label("known_input_tokens"),
            func.sum(Call.output_tokens).label("known_output_tokens"),
            func.avg(Call.elapsed_ms).label("mean_latency_ms"),
        )
        .where(
            Call.agent_id.in_(agent_ids),
            Call.started_at >= datetime.combine(start, time.min),
            Call.started_at < datetime.combine(end + timedelta(days=1), time.min),
        )
        .group_by(*keys)
        .order_by(*keys)
    )
    if model is not None:
        query = query.where(Call.model == model)
    groups = []
    for result in (await db.execute(query)).mappings():
        values = dict(result)
        known = values.pop("known")
        subtotal = None
        per_turn = None
        if known and values["currency"]:
            with localcontext() as context:
                context.prec = 40
                amount = (
                    Decimal(values["input_per_million"]) * values["known_input_tokens"]
                    + Decimal(values["output_per_million"]) * values["known_output_tokens"]
                ) / 1_000_000
                subtotal = format(amount.normalize(), "f")
                if values["calls"] == known:
                    mean = (amount / values["turns"]).quantize(Decimal("0.000000000001"))
                    per_turn = format(mean.normalize(), "f")
        groups.append(
            CostBreakdown(
                **values,
                missing_usage_calls=values["calls"] - known,
                priced_calls=known if subtotal is not None else 0,
                known_cost=subtotal,
                mean_cost_per_turn=per_turn,
                estimated_cost=subtotal if values["calls"] == known else None,
            )
        )
    return groups
