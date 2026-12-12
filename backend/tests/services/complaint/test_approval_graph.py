"""用独立 SQLite 检查点验证逐项审批，不访问聊天模型或业务数据库。"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from app.core.db import checkpointer
from app.services.complaint.approval_graph import (
    ApprovalGraphConflict,
    ApprovalGraphUnavailable,
    open_approval,
    resume_approval,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
async def checkpoints(monkeypatch, tmp_path):
    """每次重新连接同一临时文件，防止进程内状态掩盖重启后问题。"""
    path = str(tmp_path / "approvals.db")
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        provider = AsyncMock(return_value=saver)
        monkeypatch.setattr(checkpointer, "get_checkpointer", provider)
        yield path, provider


async def test_per_call_schema_and_independent_decisions(checkpoints):
    """同一工单的两个动作独立暂停。拒绝其一不会执行工具，也不会解除另一项中断。"""
    first, second = await asyncio.gather(
        open_approval("approvals:a", "a", "concise"),
        open_approval("approvals:b", "b", "empathetic"),
    )
    assert first["interrupt_id"] != second["interrupt_id"]
    assert first["allowed_decisions"] == ["approve", "edit", "reject"]
    schema = first["response_schema"]
    assert set(schema["discriminator"]["mapping"]) == set(first["allowed_decisions"])
    properties = schema["$defs"]["approve_reply"]["properties"]
    assert set(properties) == {"tone"}
    assert set(properties["tone"]["enum"]) == {"concise", "empathetic"}

    with pytest.raises(ApprovalGraphConflict):
        await resume_approval("approvals:a", "a", second["interrupt_id"], "approve", "concise")

    reason = "该处理方案尚缺必要凭证"
    rejected = await resume_approval(
        "approvals:b", "b", second["interrupt_id"], "reject", "empathetic", reason
    )
    assert rejected == {"decision": "reject", "action_id": "b", "tone": "empathetic"}
    assert await open_approval("approvals:a", "a", "concise") == first
    approved = await resume_approval(
        "approvals:a", "a", first["interrupt_id"], "approve", "concise"
    )
    assert approved == {"decision": "approve", "action_id": "a", "tone": "concise"}

    # 检查原生工具结果，避免仅将客户端的审批决定回显为成功。
    _, provider = checkpoints
    for action, status in [("a", "success"), ("b", "error")]:
        checkpoint = await provider.return_value.aget(
            {"configurable": {"thread_id": f"approvals:{action}"}}
        )
        request, response = checkpoint["channel_values"]["messages"]
        assert request.tool_calls[0]["id"] == response.tool_call_id == action
        assert response.status == status
        assert reason not in repr(checkpoint)


@pytest.mark.parametrize(
    ("decision", "tone", "reason"),
    [
        ("approve", "concise", None),
        ("edit", "empathetic", None),
        ("edit", "concise", None),
        ("reject", "concise", "条件未满足"),
    ],
)
async def test_restart_and_exact_replay(tmp_path, monkeypatch, decision, tone, reason):
    """重启后接受原中断。业务落库失败后只允许以完全相同的决定读取已完成回执。"""
    path = str(tmp_path / "restart.db")
    provider = AsyncMock()
    monkeypatch.setattr(checkpointer, "get_checkpointer", provider)
    thread, action = "approvals:restart", "reply"
    async with AsyncSqliteSaver.from_conn_string(path) as initial:
        provider.return_value = initial
        draft = await open_approval(thread, action, "concise")
    async with AsyncSqliteSaver.from_conn_string(path) as reopened:
        provider.return_value = reopened
        assert await open_approval(thread, action, "concise") == draft
        args = (thread, action, draft["interrupt_id"], decision, tone, reason)
        receipt = await resume_approval(*args)
        assert receipt == {"decision": decision, "action_id": action, "tone": tone}
    async with AsyncSqliteSaver.from_conn_string(path) as restarted:
        provider.return_value = restarted
        # 已完成的决定只读，不得触发新的工具或生成新的检查点。
        monkeypatch.setattr(restarted, "aput", AsyncMock(side_effect=AssertionError))
        assert await resume_approval(*args) == receipt
        other = "approve" if decision == "edit" else "edit"
        with pytest.raises(ApprovalGraphConflict):
            await resume_approval(thread, action, draft["interrupt_id"], other, "concise")
        with pytest.raises(ApprovalGraphConflict):
            await resume_approval(thread, action, "expired", decision, tone, reason)
        with pytest.raises(ApprovalGraphConflict):
            await resume_approval(thread, "other", draft["interrupt_id"], decision, tone, reason)
        if decision == "reject":
            with pytest.raises(ApprovalGraphConflict):
                await resume_approval(
                    thread, action, draft["interrupt_id"], decision, tone, "更改理由"
                )
        with pytest.raises(ApprovalGraphConflict):
            await open_approval(thread, action, "concise")


async def test_invalid_input_preserves_the_pending_interrupt(checkpoints):
    """不能替换原始动作、伪造中断、越权修改语气或输入不符合规则的原因。"""
    thread, action = "approvals:pending", "a"
    for bad in [("", action, "concise"), (thread, "", "concise"), (thread, action, "free_text")]:
        with pytest.raises(ApprovalGraphConflict):
            await open_approval(*bad)
    draft = await open_approval(thread, action, "concise")
    key = draft["interrupt_id"]
    for other, tone in [("b", "concise"), (action, "empathetic")]:
        with pytest.raises(ApprovalGraphConflict):
            await open_approval(thread, other, tone)
    for attempt in [
        ("approvals:missing", action, key, "approve", "concise", None),
        (thread, "b", key, "approve", "concise", None),
        (thread, action, "old-id", "approve", "concise", None),
        (thread, action, key, "respond", "concise", None),
        (thread, action, key, "approve", "empathetic", None),
        (thread, action, key, "approve", "concise", "附加指令"),
        (thread, action, key, "edit", "free_text", None),
        (thread, action, key, "reject", "empathetic", "否决"),
        (thread, action, key, "reject", "concise", None),
        (thread, action, key, "reject", "concise", " "),
        (thread, action, key, "reject", "concise", "字" * 501),
    ]:
        with pytest.raises(ApprovalGraphConflict):
            await resume_approval(*attempt)
    assert await open_approval(thread, action, "concise") == draft


async def test_storage_failure_is_safe_and_retryable(checkpoints):
    """检查点暂不可用时不得返回审批成功或泄露连接消息。"""
    _, provider = checkpoints
    provider.side_effect = OSError("private database location")
    with pytest.raises(ApprovalGraphUnavailable) as error:
        await open_approval("approvals:another", "c", "concise")
    assert "private" not in str(error.value)
    provider.side_effect = None
    opened = await open_approval("approvals:another", "c", "concise")
    provider.side_effect = OSError("private database location")
    with pytest.raises(ApprovalGraphUnavailable) as error:
        await resume_approval(
            "approvals:another", "c", opened["interrupt_id"], "approve", "concise"
        )
    assert "private" not in str(error.value)


@pytest.mark.parametrize("phase", ["opening", "deciding"])
async def test_process_stops_between_checkpoint_writes(tmp_path, monkeypatch, phase):
    """在输入已写、尚未中断，或决定已写、尚无工具结果时停止，再用新连接恢复。"""
    path = str(tmp_path / "partial.db")
    provider = AsyncMock()
    monkeypatch.setattr(checkpointer, "get_checkpointer", provider)
    thread, action = "approvals:partial", "partial"
    async with AsyncSqliteSaver.from_conn_string(path) as saver:
        provider.return_value = saver
        if phase == "deciding":
            opened = await open_approval(thread, action, "concise")
            key = opened["interrupt_id"]
        put, put_writes = saver.aput, saver.aput_writes

        async def fail_after_input(config, checkpoint, metadata, new_versions):
            """只允许首个输入落盘，模拟后续执行阶段存储失效。"""
            if metadata["source"] != "input":
                raise OSError("checkpoint interrupted")
            return await put(config, checkpoint, metadata, new_versions)

        async def fail_after_decision(config, writes, *args, **kwargs):
            """决定可以落盘，但工具结果尚未来得及写入。"""
            if any(channel != "receipt" for channel, _ in writes):
                raise OSError("tool result missing")
            return await put_writes(config, writes, *args, **kwargs)

        monkeypatch.setattr(saver, "aput", fail_after_input)
        monkeypatch.setattr(saver, "aput_writes", fail_after_decision)
        with pytest.raises(ApprovalGraphUnavailable):
            if phase == "opening":
                await open_approval(thread, action, "concise")
            else:
                await resume_approval(thread, action, key, "edit", "empathetic")
    async with AsyncSqliteSaver.from_conn_string(path) as reopened:
        provider.return_value = reopened
        if phase == "opening":
            with pytest.raises(ApprovalGraphConflict):
                await open_approval(thread, "wrong", "concise")
            opened = await open_approval(thread, action, "concise")
            key = opened["interrupt_id"]
        else:
            with pytest.raises(ApprovalGraphConflict):
                await resume_approval(thread, action, key, "approve", "concise")
        result = await resume_approval(thread, action, key, "edit", "empathetic")
        assert result == {"decision": "edit", "action_id": action, "tone": "empathetic"}
