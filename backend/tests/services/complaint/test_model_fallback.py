"""客诉规划、执行和工具调用共享的降级次数、超时和规则兜底。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from langchain_core.messages import AIMessage

from app.core.config import settings
from app.core.model_fallback import ModelTurn
from app.services.complaint.executor_service import ExecutorService
from app.services.complaint.planner_service import PlannerService
from tests.services.complaint.test_executor_service import (
    build_planner_decision,
    build_ticket,
    build_triage_result,
)


@pytest.mark.anyio
async def test_planner_switch_consumes_executor_budget():
    """规划阶段用尽唯一备用额度后，执行阶段再超时直接走现有规则。"""
    primary, backup = MagicMock(), MagicMock()
    turn = ModelTurn(primary, backup)
    decision = build_planner_decision()
    primary.with_structured_output.return_value.ainvoke = AsyncMock(
        side_effect=httpx.ConnectError("down")
    )
    backup.with_structured_output.return_value.ainvoke = AsyncMock(return_value=decision)
    primary.ainvoke = AsyncMock(side_effect=TimeoutError())
    backup.ainvoke = AsyncMock()
    args = {
        "ticket": build_ticket(),
        "triage_result": build_triage_result(),
        "last_user_message": "物流一直不动",
        "model_turn": turn,
    }

    planned = await PlannerService(MagicMock()).plan(**args)
    assert planned == decision
    executor = ExecutorService(MagicMock())
    with patch.object(executor, "_build_executor_tools", return_value=[]):
        result = await executor.execute(planner_decision=planned, **args)

    assert result.content
    primary.ainvoke.assert_awaited_once()
    backup.ainvoke.assert_not_awaited()
    backup.with_structured_output.return_value.ainvoke.assert_awaited_once()


@pytest.mark.anyio
async def test_invalid_plan_does_not_switch_and_executor_rebinds_tools():
    """结构校验返回无效结果时按规则规划；执行阶段的连接中断可以用备用模型。"""
    primary, backup = MagicMock(), MagicMock()
    turn = ModelTurn(primary, backup)
    primary.with_structured_output.return_value.ainvoke = AsyncMock(return_value={"invalid": 1})
    primary.bind_tools.return_value.ainvoke = AsyncMock(side_effect=httpx.ReadError("down"))
    backup.bind_tools.return_value.ainvoke = AsyncMock(
        return_value=AIMessage(content="请提供订单号。")
    )
    args = {
        "ticket": build_ticket(),
        "triage_result": build_triage_result(missing_slots=["order_id"]),
        "last_user_message": "物流一直不动",
        "model_turn": turn,
    }
    decision = await PlannerService(MagicMock()).plan(**args)
    backup.with_structured_output.assert_not_called()
    assert not turn.used
    executor = ExecutorService(MagicMock())
    tools = [MagicMock()]
    with patch.object(executor, "_build_executor_tools", return_value=tools):
        result = await executor.execute(planner_decision=decision, **args)

    assert result.content == "请提供订单号。"
    primary.bind_tools.assert_called_once_with(tools)
    backup.bind_tools.assert_called_once_with(tools)
    assert turn.used


@pytest.mark.anyio
async def test_tool_execution_prevents_replay():
    """执行过一次工具后，下个模型响应超时不得再切换模型或重复执行工具。"""
    primary, backup = MagicMock(), MagicMock()
    turn = ModelTurn(primary, backup)
    primary.bind_tools.return_value.ainvoke = AsyncMock(
        side_effect=[
            AIMessage(content="", tool_calls=[{"name": "submit", "id": "write", "args": {}}]),
            httpx.ReadTimeout("down"),
        ]
    )
    submit = MagicMock(ainvoke=AsyncMock(return_value="已提交"))
    submit.name = "submit"
    executor = ExecutorService(MagicMock())
    with patch.object(executor, "_build_executor_tools", return_value=[submit]):
        result = await executor.execute(
            ticket=build_ticket(),
            triage_result=build_triage_result(),
            planner_decision=build_planner_decision(),
            last_user_message="提交问题",
            model_turn=turn,
        )

    assert result.content
    submit.ainvoke.assert_awaited_once()
    backup.bind_tools.assert_not_called()


@pytest.mark.anyio
async def test_deadline_stops_both_attempts_and_followup(monkeypatch):
    """主备都挂起时受同一个截止时间约束，超时后不能再发起第三次请求。"""
    monkeypatch.setattr(settings, "AGENT_MODEL_FALLBACK_TIMEOUT_SECONDS", 0.5)
    turn = ModelTurn("primary", "backup")
    calls = []

    async def hang(model):
        """模拟供应商建立连接后持续挂起。"""
        calls.append(model)
        await asyncio.Event().wait()

    async with asyncio.timeout(2):
        with pytest.raises(TimeoutError):
            await turn.invoke(hang)
        with pytest.raises(TimeoutError):
            await turn.invoke(hang)
    assert calls == ["primary", "backup"]


@pytest.mark.anyio
async def test_cancellation_never_switches():
    """用户断开时让取消信号直达上层，避免后台继续产生费用。"""
    turn = ModelTurn("primary", "backup")
    call = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await turn.invoke(call)
    assert not turn.used
    call.assert_awaited_once_with("primary")


@pytest.mark.anyio
@pytest.mark.parametrize("required", ["structured_output", "tool_calling"])
async def test_incompatible_backup_never_receives_ticket(required):
    """供应商已标注缺失关键能力时，禁止把相同工单再发送给备用模型。"""
    unsupported = MagicMock(profile={required: False})
    turn = ModelTurn("primary", unsupported)
    call = AsyncMock(side_effect=TimeoutError())
    with pytest.raises(TimeoutError):
        await turn.invoke(call, tools=True, structured=True)
    assert not turn.used
    call.assert_awaited_once_with("primary")


@pytest.mark.anyio
async def test_missing_clients_never_select_unconfigured_environment_model():
    """保留数据库主模型。主模型也无法初始化时，调用方可以安全回退到业务规则。"""
    call = AsyncMock(return_value="single")
    with pytest.raises(RuntimeError):
        await ModelTurn(None, None).invoke(call)
    call.assert_not_awaited()
    assert await ModelTurn("primary", None).invoke(call) == "single"
    call.assert_awaited_once_with("primary")
