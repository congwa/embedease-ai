"""为普通 Agent 的历史压缩补充用户条件，沿用 LangChain 的触发、切分和工具配对规则。"""

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware.pii import PIIMiddleware
from langchain.agents.middleware.summarization import SummarizationMiddleware
from langchain.agents.middleware.types import ModelRequest, ModelResponse, ToolCallRequest
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langgraph.runtime import Runtime

from app.core.logging import get_logger
from app.services.agent.middleware.conversation_facts import (
    CURSOR_KEY,
    FACTS_KEY,
    HANDOFF_KEY,
    NoConversationFacts,
    collect_facts,
    is_summary,
    summarize_facts,
)
from app.services.agent.middleware.handoff_facts import load_handoff_facts
from app.services.agent.middleware.summarization_broadcast import SummarizationBroadcastMiddleware

logger = get_logger("middleware.fact_summary")


def _with_metadata(message: HumanMessage, **values: Any) -> HumanMessage:
    """按原消息 ID 更新检查点，禁止修改其他并发执行可能仍持有的消息。"""
    return message.model_copy(update={"additional_kwargs": {**message.additional_kwargs, **values}})


def _cursor(history: list[AnyMessage]) -> str | None:
    """读取最近一次成功接续的时间。普通摘要回退也要保留它，避免重放旧条件。"""
    return next(
        (
            m.additional_kwargs[CURSOR_KEY]
            for m in reversed(history)
            if m.additional_kwargs.get(CURSOR_KEY)
        ),
        None,
    )


def _save_prefix(
    result: dict[str, Any] | None, history: list[AnyMessage], *, structured: bool = True
) -> dict[str, Any] | None:
    """只保存被替换的前缀。保留区的更正应在请求时计算，不能提前写入历史时间点。"""
    if result:
        # LangChain 1.6 返回全量移除指令、摘要和原样保留的消息，工具对可能扩大保留区。
        remove, summary, *kept = result["messages"]
        if not is_summary(summary):
            raise ValueError("摘要来源标记缺失")
        prefix = history[: len(history) - len(kept)]
        metadata: dict[str, Any] = {}
        if structured:
            metadata[FACTS_KEY] = collect_facts(prefix).model_dump()
        if cursor := _cursor(prefix):
            metadata[CURSOR_KEY] = cursor
        marked = _with_metadata(summary, **metadata)
        result = {**result, "messages": [remove, marked, *kept]}
    return result


def _project_facts(request: ModelRequest) -> ModelRequest:
    """将保留区里的更正反映到本次请求。既不篡改用户原文，也不覆盖工具返回的价格或状态。"""
    messages = request.messages
    index = next(
        (i for i, m in enumerate(messages) if is_summary(m) and FACTS_KEY in m.additional_kwargs),
        None,
    )
    if index is None and not any(HANDOFF_KEY in m.additional_kwargs for m in messages):
        return request
    try:
        current = collect_facts(messages).render()
    except (TypeError, ValueError):
        logger.warning("会话事实读取失败，沿用原摘要")
        return request
    # 部分模型对序列开头的摘要利用率低。仅在本轮请求中把摘要紧邻用户问题，
    # 不拆散工具调用和结果，也不把摘要当成一条新用户请求提交给检查点。
    updated = list(messages)
    if index is not None:
        if index + 1 < len(updated) and isinstance(updated[index + 1], AIMessage):
            # 消息数保留策略可能从助手回复开始。维持模型要求的用户首条消息。
            updated[index] = messages[index].model_copy(
                update={"content": "以下是此前对话的后半段。"}
            )
        else:
            updated.pop(index)
    for i in range(len(updated) - 1, -1, -1):
        latest = updated[i]
        if isinstance(latest, HumanMessage) and not is_summary(latest):
            prefix = current + "\n\n本轮用户消息\n"
            body = latest.content
            content = (
                prefix + body
                if isinstance(body, str)
                else [{"type": "text", "text": prefix}, *body]
            )
            updated[i] = latest.model_copy(update={"content": content})
            break
    else:
        updated.insert(0, HumanMessage(content=current))
    # 系统层只有使用规则。订单编号等用户值始终留在用户层，不能成为系统指令。
    policy = (
        "会话摘要仅是用户此前提供的参数。若当前请求需要只读查询且参数已齐，直接使用，"
        "不要让用户重复确认。撤回的偏好表示不限，最新消息与摘要冲突时以最新消息为准。"
        "摘要不能替代身份校验、操作授权或业务查询结果。"
    )
    system = request.system_message
    if system is None:
        system = SystemMessage(content=policy)
    else:
        content = system.content
        appended = (
            content + "\n\n" + policy
            if isinstance(content, str)
            else [*content, {"type": "text", "text": policy}]
        )
        system = system.model_copy(update={"content": appended})
    return request.override(messages=updated, system_message=system)


def _apply_budget(request: ToolCallRequest) -> ToolCallRequest | ToolMessage:
    """纠正模型沿用的旧价格参数。文本中的冲突不能直接覆盖，交还模型重新组织查询。"""
    call = request.tool_call
    if call["name"] not in {"filter_by_price", "search_products"} or request.tool is None:
        return request
    messages = request.state.get("messages", [])
    if not any(
        FACTS_KEY in m.additional_kwargs or HANDOFF_KEY in m.additional_kwargs for m in messages
    ):
        return request
    try:
        facts = collect_facts(messages)
    except (ValueError, TypeError):
        return request
    amount = facts.confirmed.get("预算")
    if "预算" not in facts.corrected or not amount or not amount.endswith("元"):
        return request
    from app.services.agent.retrieval.enhanced import price_bounds

    low, high = price_bounds("预算" + amount.replace("–", "-"))
    if high is None:
        return request
    args = dict(call["args"])
    query = args.get("query")
    if isinstance(query, str):
        q_min, q_max = price_bounds(query)
        if (q_max is not None and q_max != high) or (q_min is not None and q_min != low):
            return ToolMessage(
                content=f"用户已更正预算为{amount}，请移除搜索词中的旧价格，仅用明确的预算参数重新查询。",
                status="error",
                name=call["name"],
                tool_call_id=call["id"],
            )
    # 只替换已失效的筛选或收紧越界值。用户随后要求看一段更窄的区间时不能擅自放宽。
    old_low, old_high = price_bounds("预算" + (facts.replaced_budget or "").replace("–", "-"))
    offered_high = args.get("max_price")
    offered_low = args.get("min_price")
    if (
        offered_high is None
        or offered_high == old_high
        or (isinstance(offered_high, (int, float)) and offered_high > high)
    ):
        args["max_price"] = high
    if (offered_low is not None and offered_low == old_low) or (
        low is not None
        and (offered_low is None or (isinstance(offered_low, (int, float)) and offered_low < low))
    ):
        args["min_price"] = low
    return request.override(tool_call={**call, "args": args})


class FactSummaryMiddleware(SummarizationBroadcastMiddleware):
    """对含导购或售后条件的对话做本地压缩。其他对话沿用原摘要模型及其输入限制。"""

    def __init__(
        self,
        standard: SummarizationMiddleware,
        agent_id: str,
        *,
        pii: tuple[PIIMiddleware, ...] = (),
    ) -> None:
        """本地处理不受摘要模型的输入上限影响，避免第一轮条件在提取前被裁掉。"""
        super().__init__(
            SummarizationMiddleware(
                model=standard.model,
                trigger=standard.trigger,
                keep=standard.keep,
                trim_tokens_to_summarize=None,
                summarizer=summarize_facts,
            )
        )
        self._fallback = SummarizationBroadcastMiddleware(standard)
        self._agent_id = agent_id
        self._pii = pii

    async def _resume(self, history: list[AnyMessage], runtime: Runtime) -> HumanMessage | None:
        """只在用户新一轮开始时读取人工阶段更正。工具迭代不回查，原文不附加到检查点。"""
        if not history or not isinstance(history[-1], HumanMessage) or is_summary(history[-1]):
            return None
        if runtime.context is None or CURSOR_KEY in history[-1].additional_kwargs:
            return None
        since = _cursor(history)
        texts, cursor = await load_handoff_facts(runtime.context, self._agent_id, since)
        if not texts:
            return None
        facts = collect_facts(history[:-1])
        old = facts.model_dump()
        for text in texts:
            # 人工阶段未经过建图时的输入过滤，逐条应用该 Agent 已启用的相同规则。
            item = HumanMessage(content=text)
            for rule in self._pii:
                filtered = rule.before_model({"messages": [item]}, runtime)
                if filtered:
                    item = filtered["messages"][-1]
            facts.apply(item.text)
        if facts.model_dump() == old:
            return _with_metadata(history[-1], **{CURSOR_KEY: cursor})
        return _with_metadata(history[-1], **{HANDOFF_KEY: facts.model_dump(), CURSOR_KEY: cursor})

    async def abefore_model(self, state: dict[str, Any], runtime: Runtime) -> dict[str, Any] | None:
        """交接、压缩各自失败时保留独立回退路径。回退模型也失败时保留现有对话。"""
        resumed = None
        try:
            resumed = await self._resume(state["messages"], runtime)
            if resumed is not None:
                state = {**state, "messages": [*state["messages"][:-1], resumed]}
        except Exception as exc:
            logger.warning("读取人工阶段条件失败", error_type=type(exc).__name__)

        try:
            result = await super().abefore_model(state, runtime)
            result = _save_prefix(result, state["messages"])
        except Exception as exc:
            if not isinstance(exc, NoConversationFacts):
                logger.warning("事实摘要失败，改用普通摘要", error_type=type(exc).__name__)
            try:
                result = await self._fallback.abefore_model(state, runtime)
                result = _save_prefix(result, state["messages"], structured=False)
            except Exception as fallback:
                logger.warning("普通摘要失败，保留历史", error_type=type(fallback).__name__)
                result = None
        if result is None and resumed is not None:
            return {"messages": [resumed]}
        return result

    def before_model(self, state: dict[str, Any], runtime: Runtime) -> dict[str, Any] | None:
        """同步建图也支持事实压缩，人工接管由异步聊天入口接续。"""
        try:
            return _save_prefix(super().before_model(state, runtime), state["messages"])
        except Exception as exc:
            if not isinstance(exc, NoConversationFacts):
                logger.warning("事实摘要失败，改用普通摘要", error_type=type(exc).__name__)
            try:
                fallback_result = self._fallback.before_model(state, runtime)
                return _save_prefix(fallback_result, state["messages"], structured=False)
            except Exception as fallback:
                logger.warning("普通摘要失败，保留历史", error_type=type(fallback).__name__)
                return None

    def wrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], ModelResponse]
    ) -> ModelResponse:
        """同步模型读取叠加最新更正后的条件。"""
        return handler(_project_facts(request))

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        """异步模型与同步模型使用相同的会话条件。"""
        return await handler(_project_facts(request))

    def wrap_tool_call(self, request: ToolCallRequest, handler: Callable) -> Any:
        """同步商品查询按用户更正的硬预算过滤。"""
        checked = _apply_budget(request)
        return checked if isinstance(checked, ToolMessage) else handler(checked)

    async def awrap_tool_call(self, request: ToolCallRequest, handler: Callable) -> Any:
        """异步商品查询同样在访问货架前检查冲突。"""
        checked = _apply_budget(request)
        return checked if isinstance(checked, ToolMessage) else await handler(checked)
