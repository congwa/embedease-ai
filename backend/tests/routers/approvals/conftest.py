"""审批接口使用独立的业务库、检查点和临时坐席，不接触开发环境数据或真实连接。"""

import json
import os
from hashlib import sha256
from secrets import token_urlsafe
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from psycopg.conninfo import make_conninfo
from sqlalchemy.engine import make_url
from sqlalchemy.schema import CreateSchema, DropSchema

from app.core import database
from app.core.config import settings
from app.core.db import checkpointer
from app.core.db.provider import PostgresProvider, SQLiteProvider
from app.models.agent import Agent
from app.models.base import Base
from app.models.complaint_task import ComplaintTask
from app.models.complaint_ticket import ComplaintTicket
from app.models.conversation import Conversation
from app.models.user import User
from app.routers.complaint_approvals import router
from app.services.websocket.manager import ws_manager

_POSTGRES = os.environ.get("CHECKPOINT_TEST_POSTGRES_DSN")


@pytest.fixture(params=["sqlite", "postgres"] if _POSTGRES else ["sqlite"])
async def approval_storage(request, tmp_path):
    """在 CI 专用库为每个用例创建独立 schema，同时使用真实业务库和原生检查点。"""
    if request.param == "sqlite":
        provider = SQLiteProvider(f"sqlite+aiosqlite:///{tmp_path / 'business.db'}")
        try:
            async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "approvals.db")) as saver:
                yield provider, saver
        finally:
            await provider.close()
        return

    schema = f"approval_test_{uuid4().hex}"
    url = make_url(_POSTGRES).set(drivername="postgresql+asyncpg")
    provider = PostgresProvider(url.render_as_string(hide_password=False))
    provider.engine.update_execution_options(schema_translate_map={None: schema})
    checkpoints = checkpointer.PostgresCheckpointProvider(
        make_conninfo(_POSTGRES, options=f"-c search_path={schema}")
    )
    async with provider.engine.begin() as connection:
        await connection.execute(CreateSchema(schema))
    try:
        yield provider, await checkpoints.get_checkpointer()
    finally:
        await checkpoints.close()
        async with provider.engine.begin() as connection:
            await connection.execute(DropSchema(schema, cascade=True))
        await provider.close()


@pytest.fixture
async def approval_client(approval_storage, monkeypatch):
    """同一店铺两个独立坐席和一个其他店铺坐席，共用已通过质检的延迟发货问题单。"""
    tokens = {name: token_urlsafe(32) for name in ("alice", "bob", "other")}
    headers = {name: {"Authorization": f"Bearer {token}"} for name, token in tokens.items()}
    operators = [
        {
            "name": name,
            "sha256": sha256(token.encode()).hexdigest(),
            "agent_ids": ["elsewhere" if name == "other" else "shop"],
            "permissions": ["propose", "decide"],
        }
        for name, token in tokens.items()
    ]
    monkeypatch.setattr(settings, "COMPLAINT_APPROVAL_OPERATORS", json.dumps(operators))
    monkeypatch.setattr(ws_manager, "send_to_role", AsyncMock(return_value=False))

    provider, saver = approval_storage
    monkeypatch.setattr(database, "get_database_provider", lambda: provider)
    await provider.init_db(Base)
    async with provider.session_factory.begin() as db:
        db.add_all(
            [
                Agent(
                    id="shop",
                    name="售后",
                    status="enabled",
                    business_domain="complaint",
                    system_prompt="测试客诉",
                ),
                User(id="buyer"),
                Conversation(
                    id="chat",
                    user_id="buyer",
                    agent_id="shop",
                    current_ticket_id="ticket",
                    handoff_state="ai",
                    conversation_mode="ai",
                    review_status="passed",
                ),
                ComplaintTicket(
                    id="ticket",
                    version=1,
                    conversation_id="chat",
                    user_id="buyer",
                    status="in_progress",
                    primary_issue_tag="delivery_delay",
                    risk_level="low",
                    is_primary_active=True,
                    handoff_required=False,
                    current_task_id="task",
                    slot_data={"compensation_topic": "delivery_delay"},
                ),
                ComplaintTask(
                    id="task",
                    ticket_id="ticket",
                    task_type="execute",
                    agent_tag="resolution_execution_agent",
                    status="done",
                    review_status="passed",
                ),
            ]
        )

    app = FastAPI()
    app.include_router(router)
    monkeypatch.setattr(checkpointer, "get_checkpointer", AsyncMock(return_value=saver))
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client, provider.session_factory, headers
