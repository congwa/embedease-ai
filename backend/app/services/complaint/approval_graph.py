"""一个客诉动作对应一条持久化审批线程。工具只核验参数，业务事务负责唯一外发。"""

from contextlib import asynccontextmanager
from hashlib import sha256
from typing import Any, NotRequired, get_args

from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain.tools import tool
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.graph import MessagesState, StateGraph
from langgraph.prebuilt import ToolNode
from langgraph.types import Command, Interrupt, StateSnapshot

from app.core.db import checkpointer
from app.schemas.complaint_approval import Decision, Tone

_DECISIONS = get_args(Decision)


class ApprovalGraphConflict(Exception):
    """输入与当前审批步骤不符。调用方应重新读取动作，而非创建新中断。"""


class ApprovalGraphUnavailable(RuntimeError):
    """存储或图执行暂时不可用。保留原动作，供调用方安全重试。"""


class _ApprovalState(MessagesState):
    """决定与工具结果一起持久化，允许业务事务在图已完成后重取相同回执。"""

    receipt: NotRequired[dict[str, str]]


@tool
def approve_reply(tone: Tone) -> str:
    """核准客诉跟进模板语气。禁止传入正文、金额或其他工具参数。"""
    return tone


@asynccontextmanager
async def _session(thread_id: str, action_id: str, tone: str):
    """从现有检查点提供者恢复专用审批图，不调用聊天模型或加载会话消息。"""
    if tone not in get_args(Tone) or not all(
        isinstance(value, str) and value.strip() for value in (thread_id, action_id)
    ):
        raise ApprovalGraphConflict("审批参数无效")

    try:
        gate = HumanInTheLoopMiddleware(
            interrupt_mode="per_call",
            interrupt_on={approve_reply.name: {"allowed_decisions": list(_DECISIONS)}},
            edit_notice=None,
        )
        tools = ToolNode(
            [approve_reply],
            handle_tool_errors=False,
            awrap_tool_call=gate.awrap_tool_call,
            wrap_tool_call=gate.wrap_tool_call,
        )
        builder = StateGraph(_ApprovalState)
        builder.add_node("review", tools)
        builder.set_entry_point("review")
        builder.set_finish_point("review")
        graph = builder.compile(checkpointer=await checkpointer.get_checkpointer())
        config = {"configurable": {"thread_id": thread_id}}
        yield graph, config, await graph.aget_state(config)
    except ApprovalGraphConflict:
        raise
    except Exception:
        # 不向工作台暴露检查点路径、连接异常或框架内部消息。
        raise ApprovalGraphUnavailable("暂时无法读取或保存审批进度") from None


def _pending(state: StateSnapshot, action_id: str) -> Interrupt:
    """只信任当前快照中的原生逐调用中断，拒绝聊天线程及其他动作。"""
    if len(state.interrupts) != 1 or state.next != ("review",):
        raise ApprovalGraphConflict("当前动作没有待处理的审批")
    pending = state.interrupts[0]
    value = pending.value
    if (
        not isinstance(value, dict)
        or value.get("type") != "tool_approval"
        or value.get("tool_call_id") != action_id
        or value.get("name") != approve_reply.name
        or value.get("args", {}).get("tone") not in get_args(Tone)
    ):
        raise ApprovalGraphConflict("审批动作不一致")
    return pending


async def open_approval(thread_id: str, action_id: str, tone: str) -> dict:
    """首次提交触发中断。相同草稿重试时读取原中断，禁止覆盖已提交的草稿。"""
    async with _session(thread_id, action_id, tone) as (graph, config, state):
        marker = {"approval_action": action_id, "approval_tone": tone}
        if state.metadata is None:
            proposal = AIMessage(
                content="",
                tool_calls=[{"id": action_id, "name": approve_reply.name, "args": {"tone": tone}}],
            )
            await graph.ainvoke(
                {"messages": [proposal]}, {**config, "metadata": marker}, durability="sync"
            )
            state = await graph.aget_state(config)
        elif not state.interrupts and not state.values.get("receipt"):
            # 进程可能在保存图输入与保存中断之间停止。只能续跑原动作，禁止重放聊天线程。
            if any(state.metadata.get(key) != value for key, value in marker.items()):
                raise ApprovalGraphConflict("审批草稿与已保存的输入不一致")
            await graph.ainvoke(None, {**config, "metadata": marker}, durability="sync")
            state = await graph.aget_state(config)

        pending = _pending(state, action_id)
        if pending.value["args"] != {"tone": tone} or state.values.get("receipt"):
            raise ApprovalGraphConflict("当前审批草稿已变更")
        schema = pending.response_schema
        if not isinstance(schema, dict) or set(schema["discriminator"]["mapping"]) != set(
            _DECISIONS
        ):
            raise ApprovalGraphConflict("审批选项已变更")
        return {
            "interrupt_id": pending.id,
            "response_schema": schema,
            "allowed_decisions": list(_DECISIONS),
        }


async def resume_approval(
    thread_id: str,
    action_id: str,
    interrupt_id: str,
    decision: str,
    tone: str,
    reason: str | None = None,
) -> dict:
    """只恢复指定中断。业务落库重试必须与图中持久化的决定和核验结果完全一致。"""
    if not isinstance(interrupt_id, str) or not interrupt_id or decision not in _DECISIONS:
        raise ApprovalGraphConflict("无效的审批决定")
    if decision == "reject":
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ApprovalGraphConflict("请填写不超过 500 字的驳回原因")
    elif reason is not None:
        raise ApprovalGraphConflict("只有驳回时可以填写原因")

    result = {"decision": decision, "tone": tone, "action_id": action_id}
    receipt = {
        **result,
        "interrupt_id": interrupt_id,
        # 驳回原文仅存于业务审计记录，检查点只需区分决定是否一致。
        "reason_digest": sha256((reason or "").encode()).hexdigest(),
    }
    async with _session(thread_id, action_id, tone) as (graph, config, state):
        if state.values.get("receipt") not in (None, receipt):
            raise ApprovalGraphConflict("该动作已记录其他审批决定")
        if state.interrupts:
            pending = _pending(state, action_id)
            if pending.id != interrupt_id:
                raise ApprovalGraphConflict("审批中断已变更")
            answer: dict[str, Any] = {"type": decision}
            if decision == "edit":
                answer["edited_action"] = {"name": approve_reply.name, "args": {"tone": tone}}
            elif pending.value["args"] != {"tone": tone}:
                raise ApprovalGraphConflict("只有编辑时可以更改语气")

            # 数据库故障可能只留下决定写入，重复写同一通道会导致图无法再恢复。
            update = None if state.values.get("receipt") else {"receipt": receipt}
            command = Command(resume={interrupt_id: answer}, update=update)
            await graph.ainvoke(command, config, durability="sync")
            state = await graph.aget_state(config)

        # 以最新检查点中的执行回执为准，避免把未完成的中断或错误当作放行。
        messages = state.values.get("messages", [])
        response = messages[-1] if messages else None
        if (
            state.next
            or state.values.get("receipt") != receipt
            or not isinstance(response, ToolMessage)
            or response.tool_call_id != action_id
            or response.name != approve_reply.name
            or response.status != ("error" if decision == "reject" else "success")
            or (decision != "reject" and response.content != tone)
        ):
            raise ApprovalGraphConflict("审批回执不一致")
        return result
