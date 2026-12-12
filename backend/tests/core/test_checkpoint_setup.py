"""检查点建表失败或被取消时应释放资源。重试必须重新完成迁移才能恢复审批。"""

import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import psycopg
import psycopg_pool
import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from psycopg import sql
from psycopg.conninfo import make_conninfo

from app.core.db import checkpointer
from app.services.complaint.approval_graph import open_approval, resume_approval

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize("failure", [OSError, asyncio.CancelledError])
async def test_sqlite_failed_setup_retries_with_fresh_connection(tmp_path, monkeypatch, failure):
    """SQLite 初始化中断后必须关闭原连接，并让并发请求共用重新建表的连接。"""
    monkeypatch.setattr(checkpointer, "settings", SimpleNamespace(ensure_data_dir=lambda: None))
    provider = checkpointer.SQLiteCheckpointProvider(str(tmp_path / "checkpoint.db"))
    original = AsyncSqliteSaver.setup
    attempts = []

    async def setup(saver):
        """只在第一次建表时发生故障，第二次使用真实 SQLite 建表。"""
        attempts.append(saver)
        if len(attempts) == 1:
            raise failure
        await original(saver)

    monkeypatch.setattr(AsyncSqliteSaver, "setup", setup)
    try:
        with pytest.raises(failure):
            await provider.get_checkpointer()
        with pytest.raises(ValueError, match="no active connection"):
            await attempts[0].conn.execute("SELECT 1")
        first, second = await asyncio.gather(
            provider.get_checkpointer(), provider.get_checkpointer()
        )
        assert len(attempts) == 2
        assert first is second is attempts[1]
        assert first.conn.isolation_level is None
        assert await first.aget({"configurable": {"thread_id": "unknown"}}) is None
    finally:
        await provider.close()


@pytest.mark.parametrize("stage", ["connect", "setup", "cancel"])
async def test_postgres_releases_incomplete_pool(monkeypatch, stage):
    """不依赖 PostgreSQL 服务也能验证迁移要求的自动提交，以及失败后的连接池生命周期。"""
    failed, ready = AsyncMock(), AsyncMock()
    factory = Mock(side_effect=[failed, ready])
    monkeypatch.setattr(psycopg_pool, "AsyncConnectionPool", factory)
    failure = asyncio.CancelledError if stage == "cancel" else OSError
    if stage == "connect":
        failed.open.side_effect = failure
    setup = AsyncMock(side_effect=[None] if stage == "connect" else [failure, None])
    monkeypatch.setattr(AsyncPostgresSaver, "setup", setup)
    provider = checkpointer.PostgresCheckpointProvider("unused")
    try:
        with pytest.raises(failure):
            await provider.get_checkpointer()
        failed.close.assert_awaited_once()
        first, second = await asyncio.gather(
            provider.get_checkpointer(), provider.get_checkpointer()
        )
        assert first is second and first.conn is ready
        assert factory.call_count == 2
        assert all(call.kwargs["kwargs"]["autocommit"] for call in factory.call_args_list)
        assert setup.await_count == (1 if stage == "connect" else 2)
        ready.close.assert_not_awaited()
    finally:
        await provider.close()
    ready.close.assert_awaited_once()


@pytest.mark.integration
async def test_postgres_migrations_and_approval_restart(monkeypatch):
    """只在显式指定的测试库、独立临时 schema 中验证全新迁移和跨连接池的中断恢复。"""
    dsn = os.getenv("CHECKPOINT_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("需要指定独立 PostgreSQL 测试库 CHECKPOINT_TEST_POSTGRES_DSN")
    schema = f"checkpoint_test_{uuid4().hex}"
    isolated = make_conninfo(dsn, options=f"-c search_path={schema}")
    provider = checkpointer.PostgresCheckpointProvider(isolated)
    monkeypatch.setattr(checkpointer, "_checkpoint_provider", provider)
    thread, action = "complaint-approval:postgres", "postgres"
    async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as admin:
        await admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        try:
            original = await open_approval(thread, action, "concise")
            await provider.close()
            assert await open_approval(thread, action, "concise") == original
            args = (thread, action, original["interrupt_id"], "edit", "empathetic")
            receipt = await resume_approval(*args)
            assert receipt == {"decision": "edit", "tone": "empathetic", "action_id": action}
            await provider.close()
            assert await resume_approval(*args) == receipt
        finally:
            await provider.close()
            await admin.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
