"""独立凭证保护的 Agent 成本报表，只读当前凭证范围内的统计。"""

import hashlib
import hmac
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.repositories.agent_costs import group_costs
from app.schemas.agent_costs import CostReader, CostReport
from app.services.agent_costs import cost_readers

router = APIRouter()


def _reader(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None, Depends(HTTPBearer(auto_error=False))
    ],
) -> CostReader:
    """不依赖管理页面的可见性，只比较独立报表令牌的摘要。"""
    readers = cost_readers()
    if not readers:
        raise HTTPException(404, "成本报表未启用")
    key = credentials.credentials if credentials else ""
    if 32 <= len(key) <= 256 and key.isascii() and key.isprintable():
        digest = hashlib.sha256(key.encode()).hexdigest()
        for reader in readers:
            if hmac.compare_digest(reader.sha256, digest):
                return reader
    raise HTTPException(401, "需要有效报表凭证", headers={"WWW-Authenticate": "Bearer"})


@router.get("/agent-costs")
async def agent_costs(
    response: Response,
    reader: Annotated[CostReader, Depends(_reader)],
    db: Annotated[AsyncSession, Depends(get_db)],
    start: date | None = None,
    end: date | None = None,
    agent_id: Annotated[str | None, Query(min_length=1, max_length=36)] = None,
    model: Annotated[str | None, Query(min_length=1, max_length=256)] = None,
) -> CostReport:
    """默认最近七个 UTC 自然日，单次最多覆盖连续 93 天。"""
    response.headers["Cache-Control"] = "no-store"
    end = end or datetime.now(UTC).date()
    start = start or end - timedelta(days=min(6, end.toordinal() - 1))
    if end == date.max or not 0 <= (end - start).days < 93:
        raise HTTPException(422, "请指定有效的起止日期，最多 93 天")
    if agent_id and agent_id not in reader.agent_ids:
        raise HTTPException(403, "不可查询此 Agent")
    allowed = frozenset({agent_id}) if agent_id else reader.agent_ids
    groups = await group_costs(db, allowed, start, end, model)
    return CostReport(start=start, end=end, groups=groups)
