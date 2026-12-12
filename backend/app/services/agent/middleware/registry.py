"""中间件注册表 - 声明式配置，顺序即执行顺序

使用方式：
    from app.services.agent.middleware.registry import build_middlewares, build_middlewares_for_agent

    # 传统方式（兼容）
    middlewares = build_middlewares(model=model)

    # 基于 Agent 配置（推荐）
    from app.schemas.agent import AgentConfig
    from app.core.model_fallback import build_chat_models
    model, alternate = build_chat_models(config)
    middlewares = build_middlewares_for_agent(config, model, alternate=alternate)

扩展方式：
    在 _get_middleware_specs() 中添加新的 MiddlewareSpec 即可
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from app.core.config import settings
from app.core.logging import get_logger
from app.services.agent.middleware.model_fallback import SelectiveModelFallback

logger = get_logger("middleware.registry")

# 主备模式下工具层也限制为已知只读查询。新增写工具的回执不明时不能自动重复执行。
_READ_ONLY_TOOLS = [
    "search_products", "get_product_details", "compare_products", "filter_by_price",
    "list_products_by_attribute", "list_all_categories", "get_category_overview",
    "list_products_by_category", "suggest_related_categories", "find_similar_products",
    "list_featured_products", "get_product_purchase_links", "kb_search",
    "complaint_faq_search", "complaint_policy_search", "complaint_case_sop_search",
]


@dataclass
class MiddlewareSpec:
    """中间件规格定义

    Attributes:
        name: 中间件名称（用于日志）
        order: 执行顺序（数字越小越先执行）
        factory: 中间件工厂函数，返回中间件实例或 None
        enabled: 是否启用（可以是 bool 或返回 bool 的 callable）
        dependencies: 依赖的中间件名称列表（向后扩展预留）
    """

    name: str
    order: int
    factory: Callable[..., Any | None]
    enabled: bool | Callable[[], bool] = True
    dependencies: list[str] = field(default_factory=list)

    def is_enabled(self) -> bool:
        """检查是否启用"""
        if callable(self.enabled):
            return self.enabled()
        return self.enabled

    def create(self) -> Any | None:
        """创建中间件实例"""
        try:
            return self.factory()
        except Exception as e:
            logger.warning(f"{self.name} 初始化失败", error=str(e))
            return None


# ========== 中间件执行顺序表（一目了然） ==========
#
# Order │ 名称                     │ 说明
# ──────┼──────────────────────────┼────────────────────
#   10  │ MemoryOrchestration      │ 记忆注入 + 异步写入
#   15  │ PIIDetection             │ PII 检测（多规则）
#   20  │ ResponseSanitization     │ 响应内容安全过滤
#   25  │ ModelRetry               │ 模型调用重试（指数退避）
#   26  │ ModelFallback            │ 模型降级（备选模型）
#   27  │ ModelCallLimit           │ 模型调用限制（防死循环）
#   30  │ SSE                      │ LLM 调用事件推送
#   40  │ TodoList + TodoBroadcast │ 任务规划 + 广播
#   50  │ SequentialToolExecution  │ 工具串行执行
#   55  │ NoiseFilter              │ 工具输出噪音过滤
#   60  │ Logging                  │ 日志记录
#   70  │ ToolRetry                │ 工具重试
#   80  │ ToolCallLimit            │ 工具调用限制
#   84  │ ContextEditing           │ 上下文编辑（工具结果清理）
#   85  │ SlidingWindow            │ 滑动窗口裁剪
#   90  │ Summarization            │ 上下文压缩摘要
# ──────┴──────────────────────────┴────────────────────


def _get_middleware_specs(model: Any, alternate: Any = None) -> list[MiddlewareSpec]:
    """获取中间件规格列表

    Args:
        model: LLM 模型实例（部分中间件需要）

    Returns:
        中间件规格列表
    """
    from langchain.agents.middleware.summarization import SummarizationMiddleware
    from langchain.agents.middleware.todo import TodoListMiddleware
    from langchain.agents.middleware.tool_call_limit import ToolCallLimitMiddleware
    from langchain.agents.middleware.tool_retry import ToolRetryMiddleware

    from app.services.agent.middleware.llm_call_sse import SSEMiddleware
    from app.services.agent.middleware.logging import LoggingMiddleware
    from app.services.agent.middleware.noise_filter import NoiseFilterMiddleware
    from app.services.agent.middleware.response_sanitization import ResponseSanitizationMiddleware
    from app.services.agent.middleware.sequential_tools import SequentialToolExecutionMiddleware
    from app.services.agent.middleware.sliding_window import SlidingWindowMiddleware
    from app.services.agent.middleware.summarization_broadcast import (
        SummarizationBroadcastMiddleware,
    )
    from app.services.agent.middleware.todo_broadcast import TodoBroadcastMiddleware
    from app.services.memory.middleware.orchestration import MemoryOrchestrationMiddleware

    # ========== 工厂函数定义 ==========

    def _build_tool_limit_middleware():
        """构建工具调用限制中间件"""
        limit_kwargs: dict[str, Any] = {"exit_behavior": settings.AGENT_TOOL_LIMIT_EXIT_BEHAVIOR}
        if settings.AGENT_TOOL_LIMIT_THREAD is not None:
            limit_kwargs["thread_limit"] = settings.AGENT_TOOL_LIMIT_THREAD
        if settings.AGENT_TOOL_LIMIT_RUN is not None:
            limit_kwargs["run_limit"] = settings.AGENT_TOOL_LIMIT_RUN
        if "thread_limit" not in limit_kwargs and "run_limit" not in limit_kwargs:
            return None
        return ToolCallLimitMiddleware(**limit_kwargs)

    def _build_todo_middlewares():
        """构建 TODO 中间件列表"""
        todo_kwargs: dict[str, Any] = {}
        if settings.AGENT_TODO_SYSTEM_PROMPT:
            todo_kwargs["system_prompt"] = settings.AGENT_TODO_SYSTEM_PROMPT
        if settings.AGENT_TODO_TOOL_DESCRIPTION:
            todo_kwargs["tool_description"] = settings.AGENT_TODO_TOOL_DESCRIPTION
        return [TodoListMiddleware(**todo_kwargs), TodoBroadcastMiddleware()]

    def _build_sliding_window_middleware():
        """构建滑动窗口中间件"""
        return SlidingWindowMiddleware(
            strategy=settings.AGENT_SLIDING_WINDOW_STRATEGY,
            max_messages=settings.AGENT_SLIDING_WINDOW_MAX_MESSAGES,
            max_tokens=settings.AGENT_SLIDING_WINDOW_MAX_TOKENS,
        )

    def _build_noise_filter_middleware():
        """构建噪音过滤中间件"""
        return NoiseFilterMiddleware(
            enabled=settings.AGENT_NOISE_FILTER_ENABLED,
            max_output_chars=settings.AGENT_NOISE_FILTER_MAX_CHARS,
            preserve_head_chars=settings.AGENT_NOISE_FILTER_PRESERVE_HEAD,
            preserve_tail_chars=settings.AGENT_NOISE_FILTER_PRESERVE_TAIL,
        )

    def _build_pii_middlewares():
        """构建 PII 检测中间件列表（支持多规则）"""
        import json

        from langchain.agents.middleware.pii import PIIMiddleware

        middlewares = []

        # 解析默认规则
        try:
            rules = json.loads(settings.AGENT_PII_DEFAULT_RULES)
        except (json.JSONDecodeError, TypeError):
            rules = []

        for rule in rules:
            if not rule.get("enabled", True):
                continue

            pii_type = rule.get("pii_type")
            if not pii_type:
                continue

            try:
                middleware = PIIMiddleware(
                    pii_type=pii_type,
                    strategy=rule.get("strategy", "redact"),
                    detector=rule.get("detector"),
                    apply_to_input=rule.get("apply_to_input", True),
                    apply_to_output=rule.get("apply_to_output", False),
                    apply_to_tool_results=rule.get("apply_to_tool_results", False),
                )
                middlewares.append(middleware)
                logger.debug(f"PIIMiddleware 规则已加载: {pii_type}")
            except Exception as e:
                logger.warning(f"PIIMiddleware 规则加载失败: {pii_type}", error=str(e))

        return middlewares if middlewares else None

    def _build_summarization_middleware():
        """构建上下文压缩中间件（增强版：支持多触发条件）"""
        from langchain.chat_models import init_chat_model

        # 构建触发条件列表
        trigger_conditions: list[tuple[str, int | float]] = []
        if settings.AGENT_SUMMARIZATION_TRIGGER_MESSAGES > 0:
            trigger_conditions.append(("messages", settings.AGENT_SUMMARIZATION_TRIGGER_MESSAGES))
        if settings.AGENT_SUMMARIZATION_TRIGGER_TOKENS > 0:
            trigger_conditions.append(("tokens", settings.AGENT_SUMMARIZATION_TRIGGER_TOKENS))
        if settings.AGENT_SUMMARIZATION_TRIGGER_FRACTION > 0:
            trigger_conditions.append(("fraction", settings.AGENT_SUMMARIZATION_TRIGGER_FRACTION))

        # 如果没有配置任何触发条件，使用默认的消息数触发
        if not trigger_conditions:
            trigger_conditions.append(("messages", 50))

        # 构建保留策略
        if settings.AGENT_SUMMARIZATION_KEEP_STRATEGY == "tokens":
            keep = ("tokens", settings.AGENT_SUMMARIZATION_KEEP_TOKENS)
        else:
            keep = ("messages", settings.AGENT_SUMMARIZATION_KEEP_MESSAGES)

        # 摘要模型（可使用独立的轻量级模型）
        summarization_model = model
        if settings.AGENT_SUMMARIZATION_MODEL:
            try:
                summarization_model = init_chat_model(settings.AGENT_SUMMARIZATION_MODEL)
            except Exception as e:
                logger.warning("摘要模型初始化失败，使用主模型", error=str(e))

        inner = SummarizationMiddleware(
            model=summarization_model,
            trigger=trigger_conditions if len(trigger_conditions) > 1 else trigger_conditions[0],
            keep=keep,
            trim_tokens_to_summarize=settings.AGENT_SUMMARIZATION_TRIM_TOKENS,
        )
        return SummarizationBroadcastMiddleware(inner)

    def _build_model_retry_middleware():
        """构建模型重试中间件"""
        from langchain.agents.middleware.model_retry import ModelRetryMiddleware

        return ModelRetryMiddleware(
            max_retries=settings.AGENT_MODEL_RETRY_MAX_RETRIES,
            backoff_factor=settings.AGENT_MODEL_RETRY_BACKOFF_FACTOR,
            initial_delay=settings.AGENT_MODEL_RETRY_INITIAL_DELAY,
            max_delay=settings.AGENT_MODEL_RETRY_MAX_DELAY,
            jitter=settings.AGENT_MODEL_RETRY_JITTER,
            on_failure=settings.AGENT_MODEL_RETRY_ON_FAILURE,
        )

    def _build_model_call_limit_middleware():
        """构建模型调用限制中间件"""
        from langchain.agents.middleware.model_call_limit import ModelCallLimitMiddleware

        kwargs: dict[str, Any] = {"exit_behavior": settings.AGENT_MODEL_CALL_LIMIT_EXIT_BEHAVIOR}

        if settings.AGENT_MODEL_CALL_LIMIT_THREAD is not None:
            kwargs["thread_limit"] = settings.AGENT_MODEL_CALL_LIMIT_THREAD
        if settings.AGENT_MODEL_CALL_LIMIT_RUN is not None:
            kwargs["run_limit"] = settings.AGENT_MODEL_CALL_LIMIT_RUN

        if "thread_limit" not in kwargs and "run_limit" not in kwargs:
            return None

        return ModelCallLimitMiddleware(**kwargs)

    def _build_context_editing_middleware():
        """构建上下文编辑中间件"""
        import json

        from langchain.agents.middleware.context_editing import (
            ClearToolUsesEdit,
            ContextEditingMiddleware,
        )

        try:
            exclude_tools = json.loads(settings.AGENT_CONTEXT_EDITING_EXCLUDE_TOOLS)
        except (json.JSONDecodeError, TypeError):
            exclude_tools = []

        clear_edit = ClearToolUsesEdit(
            trigger=settings.AGENT_CONTEXT_EDITING_TRIGGER,
            keep=settings.AGENT_CONTEXT_EDITING_KEEP,
            clear_at_least=settings.AGENT_CONTEXT_EDITING_CLEAR_AT_LEAST,
            clear_tool_inputs=settings.AGENT_CONTEXT_EDITING_CLEAR_TOOL_INPUTS,
            exclude_tools=tuple(exclude_tools),
            placeholder=settings.AGENT_CONTEXT_EDITING_PLACEHOLDER,
        )

        return ContextEditingMiddleware(
            edits=[clear_edit],
            token_count_method=settings.AGENT_CONTEXT_EDITING_TOKEN_COUNT_METHOD,
        )

    # ========== 中间件规格列表（按 order 排序后依次构建） ==========

    return [
        # Order 10: 记忆编排（最先执行，注入记忆上下文）
        MiddlewareSpec(
            name="MemoryOrchestration",
            order=10,
            enabled=settings.MEMORY_ENABLED and settings.MEMORY_ORCHESTRATION_ENABLED,
            factory=MemoryOrchestrationMiddleware,
        ),
        # Order 15: PII 检测（记忆之后、响应净化之前）
        MiddlewareSpec(
            name="PIIDetection",
            order=15,
            enabled=settings.AGENT_PII_ENABLED,
            factory=_build_pii_middlewares,
        ),
        # Order 20: 响应安全过滤
        MiddlewareSpec(
            name="ResponseSanitization",
            order=20,
            enabled=True,
            factory=lambda: ResponseSanitizationMiddleware(
                enabled=settings.RESPONSE_SANITIZATION_ENABLED,
                custom_fallback_message=settings.RESPONSE_SANITIZATION_CUSTOM_MESSAGE,
            ),
        ),
        # Order 25: 模型重试（在 SSE 之前，应对网络抖动）
        MiddlewareSpec(
            name="ModelRetry",
            order=25,
            enabled=alternate is None and settings.AGENT_MODEL_RETRY_ENABLED,
            factory=_build_model_retry_middleware,
        ),
        # Order 26: 主备客户端关闭 SDK 重试，不能再叠加模型重试。
        MiddlewareSpec(
            name="ModelFallback",
            order=26,
            enabled=alternate is not None,
            factory=lambda: SelectiveModelFallback(alternate),
        ),
        # Order 27: 模型调用限制（在模型降级之后）
        MiddlewareSpec(
            name="ModelCallLimit",
            order=27,
            enabled=settings.AGENT_MODEL_CALL_LIMIT_ENABLED,
            factory=_build_model_call_limit_middleware,
        ),
        # Order 30: SSE 事件推送（llm.call.start/end）
        MiddlewareSpec(
            name="SSE",
            order=30,
            enabled=True,
            factory=SSEMiddleware,
        ),
        # Order 40: TODO 任务规划 + 广播
        MiddlewareSpec(
            name="TodoList",
            order=40,
            enabled=settings.AGENT_TODO_ENABLED,
            factory=_build_todo_middlewares,
        ),
        # Order 50: 工具串行执行
        MiddlewareSpec(
            name="SequentialToolExecution",
            order=50,
            enabled=settings.AGENT_SERIALIZE_TOOLS,
            factory=SequentialToolExecutionMiddleware,
        ),
        # Order 55: 噪音过滤
        MiddlewareSpec(
            name="NoiseFilter",
            order=55,
            enabled=settings.AGENT_NOISE_FILTER_ENABLED,
            factory=_build_noise_filter_middleware,
        ),
        # Order 60: 日志记录
        MiddlewareSpec(
            name="Logging",
            order=60,
            enabled=True,
            factory=LoggingMiddleware,
        ),
        # Order 70: 工具重试
        MiddlewareSpec(
            name="ToolRetry",
            order=70,
            enabled=settings.AGENT_TOOL_RETRY_ENABLED,
            factory=lambda: ToolRetryMiddleware(
                tools=_READ_ONLY_TOOLS if alternate is not None else None,
                max_retries=settings.AGENT_TOOL_RETRY_MAX_RETRIES,
                backoff_factor=settings.AGENT_TOOL_RETRY_BACKOFF_FACTOR,
                initial_delay=settings.AGENT_TOOL_RETRY_INITIAL_DELAY,
                max_delay=settings.AGENT_TOOL_RETRY_MAX_DELAY,
            ),
        ),
        # Order 80: 工具调用限制
        MiddlewareSpec(
            name="ToolCallLimit",
            order=80,
            enabled=settings.AGENT_TOOL_LIMIT_ENABLED,
            factory=_build_tool_limit_middleware,
        ),
        # Order 84: 上下文编辑（工具结果清理）
        MiddlewareSpec(
            name="ContextEditing",
            order=84,
            enabled=settings.AGENT_CONTEXT_EDITING_ENABLED,
            factory=_build_context_editing_middleware,
        ),
        # Order 85: 滑动窗口裁剪
        MiddlewareSpec(
            name="SlidingWindow",
            order=85,
            enabled=settings.AGENT_SLIDING_WINDOW_ENABLED,
            factory=_build_sliding_window_middleware,
        ),
        # Order 90: 上下文压缩摘要
        MiddlewareSpec(
            name="Summarization",
            order=90,
            enabled=settings.AGENT_SUMMARIZATION_ENABLED,
            factory=_build_summarization_middleware,
        ),
    ]


def build_middlewares(model: Any, *, alternate: Any = None) -> list[Any]:
    """构建中间件链（对外接口）

    Args:
        model: LLM 模型实例

    Returns:
        中间件实例列表（按 order 排序）
    """
    specs = _get_middleware_specs(model, alternate)
    middlewares: list[Any] = []

    for spec in sorted(specs, key=lambda s: s.order):
        if not spec.is_enabled():
            continue
        result = spec.create()
        if result is None:
            continue
        # 支持返回列表（如 TodoList 返回 [TodoListMiddleware, TodoBroadcastMiddleware]）
        if isinstance(result, list):
            middlewares.extend(result)
            logger.debug(f"✓ {spec.name} (order={spec.order})", count=len(result))
        else:
            middlewares.append(result)
            logger.debug(f"✓ {spec.name} (order={spec.order})")

    return middlewares


def build_middlewares_for_agent(config: "AgentConfig", model: Any, *, alternate: Any = None) -> list[Any]:
    """根据 Agent 配置构建中间件链

    支持 Agent 级别的中间件配置：
    1. 开关配置：是否启用某个中间件
    2. 参数配置：中间件的详细参数（滑动窗口、摘要、噪音过滤）

    配置继承链：Agent 配置 > 全局 settings

    Args:
        config: Agent 运行时配置
        model: LLM 模型实例

    Returns:
        中间件实例列表（按 order 排序）
    """
    from langchain.agents.middleware.summarization import SummarizationMiddleware
    from langchain.agents.middleware.todo import TodoListMiddleware
    from langchain.agents.middleware.tool_call_limit import ToolCallLimitMiddleware
    from langchain.agents.middleware.tool_retry import ToolRetryMiddleware

    from app.services.agent.middleware.llm_call_sse import SSEMiddleware
    from app.services.agent.middleware.logging import LoggingMiddleware
    from app.services.agent.middleware.noise_filter import NoiseFilterMiddleware
    from app.services.agent.middleware.response_sanitization import ResponseSanitizationMiddleware
    from app.services.agent.middleware.sequential_tools import SequentialToolExecutionMiddleware
    from app.services.agent.middleware.sliding_window import SlidingWindowMiddleware
    from app.services.agent.middleware.summarization_broadcast import (
        SummarizationBroadcastMiddleware,
    )
    from app.services.agent.middleware.todo_broadcast import TodoBroadcastMiddleware
    from app.services.memory.middleware.orchestration import MemoryOrchestrationMiddleware

    middlewares: list[Any] = []
    flags = config.middleware_flags

    # 辅助函数：获取配置值（优先 Agent 配置，fallback 到全局 settings）
    def _get(key: str, default: Any = None) -> Any:
        if flags:
            value = getattr(flags, key, None)
            if value is not None:
                return value
        return getattr(settings, f"AGENT_{key.upper()}", default)

    def _is_enabled(flag_key: str, settings_key: str) -> bool:
        if flags:
            value = getattr(flags, flag_key, None)
            if value is not None:
                return value
        return getattr(settings, settings_key, False)

    # ========== 构建中间件列表（按 order 排序） ==========

    # Order 10: 记忆编排
    if _is_enabled("memory_enabled", "MEMORY_ENABLED") and settings.MEMORY_ORCHESTRATION_ENABLED:
        middlewares.append(MemoryOrchestrationMiddleware())
        logger.debug("✓ MemoryOrchestration (order=10)", agent_id=config.agent_id)

    # Order 15: PII 检测（支持多规则）
    if _is_enabled("pii_enabled", "AGENT_PII_ENABLED"):
        import json

        from langchain.agents.middleware.pii import PIIMiddleware

        # 获取规则（优先 Agent 配置，fallback 到全局默认）
        pii_rules = _get("pii_rules", None)
        if pii_rules is None:
            try:
                pii_rules = json.loads(settings.AGENT_PII_DEFAULT_RULES)
            except (json.JSONDecodeError, TypeError):
                pii_rules = []

        pii_count = 0
        for rule in pii_rules:
            # Agent 的规则来自 Pydantic，全局 JSON 则已经是字典。
            if not isinstance(rule, dict):
                rule = rule.model_dump()
            if not rule.get("enabled", True):
                continue
            pii_type = rule.get("pii_type")
            if not pii_type:
                continue
            try:
                middlewares.append(PIIMiddleware(
                    pii_type=pii_type,
                    strategy=rule.get("strategy", "redact"),
                    detector=rule.get("detector"),
                    apply_to_input=rule.get("apply_to_input", True),
                    apply_to_output=rule.get("apply_to_output", False),
                    apply_to_tool_results=rule.get("apply_to_tool_results", False),
                ))
                pii_count += 1
            except Exception as e:
                logger.warning(f"PIIMiddleware 规则加载失败: {pii_type}", error=str(e))

        if pii_count > 0:
            logger.debug(f"✓ PIIDetection (order=15, rules={pii_count})", agent_id=config.agent_id)

    # Order 20: 响应安全过滤
    middlewares.append(ResponseSanitizationMiddleware(
        enabled=settings.RESPONSE_SANITIZATION_ENABLED,
        custom_fallback_message=settings.RESPONSE_SANITIZATION_CUSTOM_MESSAGE,
    ))
    logger.debug("✓ ResponseSanitization (order=20)", agent_id=config.agent_id)

    # Order 25: 模型重试（支持 Agent 级配置）
    if alternate is None and _is_enabled("model_retry_enabled", "AGENT_MODEL_RETRY_ENABLED"):
        from langchain.agents.middleware.model_retry import ModelRetryMiddleware

        middlewares.append(ModelRetryMiddleware(
            max_retries=_get("model_retry_max_retries", settings.AGENT_MODEL_RETRY_MAX_RETRIES),
            backoff_factor=_get("model_retry_backoff_factor", settings.AGENT_MODEL_RETRY_BACKOFF_FACTOR),
            initial_delay=_get("model_retry_initial_delay", settings.AGENT_MODEL_RETRY_INITIAL_DELAY),
            max_delay=_get("model_retry_max_delay", settings.AGENT_MODEL_RETRY_MAX_DELAY),
            jitter=_get("model_retry_jitter", settings.AGENT_MODEL_RETRY_JITTER),
            on_failure=_get("model_retry_on_failure", settings.AGENT_MODEL_RETRY_ON_FAILURE),
        ))
        logger.debug("✓ ModelRetry (order=25)", agent_id=config.agent_id)

    # Order 26: 只绑定经过提供商和重试预算校验的备用客户端。
    if alternate is not None:
        middlewares.append(SelectiveModelFallback(alternate))
        logger.debug("✓ ModelFallback (order=26)", agent_id=config.agent_id)

    # Order 27: 模型调用限制（支持 Agent 级配置）
    if _is_enabled("model_call_limit_enabled", "AGENT_MODEL_CALL_LIMIT_ENABLED"):
        from langchain.agents.middleware.model_call_limit import ModelCallLimitMiddleware

        limit_kwargs: dict[str, Any] = {
            "exit_behavior": _get("model_call_limit_exit_behavior", settings.AGENT_MODEL_CALL_LIMIT_EXIT_BEHAVIOR)
        }
        thread_limit = _get("model_call_limit_thread", settings.AGENT_MODEL_CALL_LIMIT_THREAD)
        run_limit = _get("model_call_limit_run", settings.AGENT_MODEL_CALL_LIMIT_RUN)

        if thread_limit is not None:
            limit_kwargs["thread_limit"] = thread_limit
        if run_limit is not None:
            limit_kwargs["run_limit"] = run_limit

        if "thread_limit" in limit_kwargs or "run_limit" in limit_kwargs:
            middlewares.append(ModelCallLimitMiddleware(**limit_kwargs))
            logger.debug("✓ ModelCallLimit (order=27)", agent_id=config.agent_id)

    # Order 30: SSE 事件推送
    middlewares.append(SSEMiddleware())
    logger.debug("✓ SSE (order=30)", agent_id=config.agent_id)

    # Order 40: TODO 任务规划
    if _is_enabled("todo_enabled", "AGENT_TODO_ENABLED"):
        todo_kwargs: dict[str, Any] = {}
        if settings.AGENT_TODO_SYSTEM_PROMPT:
            todo_kwargs["system_prompt"] = settings.AGENT_TODO_SYSTEM_PROMPT
        if settings.AGENT_TODO_TOOL_DESCRIPTION:
            todo_kwargs["tool_description"] = settings.AGENT_TODO_TOOL_DESCRIPTION
        middlewares.append(TodoListMiddleware(**todo_kwargs))
        middlewares.append(TodoBroadcastMiddleware())
        logger.debug("✓ TodoList (order=40)", agent_id=config.agent_id)

    # Order 50: 工具串行执行
    if settings.AGENT_SERIALIZE_TOOLS:
        middlewares.append(SequentialToolExecutionMiddleware())
        logger.debug("✓ SequentialToolExecution (order=50)", agent_id=config.agent_id)

    # Order 55: 噪音过滤（支持 Agent 级配置）
    if _is_enabled("noise_filter_enabled", "AGENT_NOISE_FILTER_ENABLED"):
        middlewares.append(NoiseFilterMiddleware(
            enabled=True,
            max_output_chars=_get("noise_filter_max_chars", settings.AGENT_NOISE_FILTER_MAX_CHARS),
            preserve_head_chars=_get("noise_filter_preserve_head", settings.AGENT_NOISE_FILTER_PRESERVE_HEAD),
            preserve_tail_chars=_get("noise_filter_preserve_tail", settings.AGENT_NOISE_FILTER_PRESERVE_TAIL),
        ))
        logger.debug("✓ NoiseFilter (order=55)", agent_id=config.agent_id)

    # Order 60: 日志记录
    middlewares.append(LoggingMiddleware())
    logger.debug("✓ Logging (order=60)", agent_id=config.agent_id)

    # Order 70: 工具重试
    if _is_enabled("tool_retry_enabled", "AGENT_TOOL_RETRY_ENABLED"):
        middlewares.append(ToolRetryMiddleware(
            tools=_READ_ONLY_TOOLS if alternate is not None else None,
            max_retries=settings.AGENT_TOOL_RETRY_MAX_RETRIES,
            backoff_factor=settings.AGENT_TOOL_RETRY_BACKOFF_FACTOR,
            initial_delay=settings.AGENT_TOOL_RETRY_INITIAL_DELAY,
            max_delay=settings.AGENT_TOOL_RETRY_MAX_DELAY,
        ))
        logger.debug("✓ ToolRetry (order=70)", agent_id=config.agent_id)

    # Order 80: 工具调用限制
    if _is_enabled("tool_limit_enabled", "AGENT_TOOL_LIMIT_ENABLED"):
        limit_kwargs: dict[str, Any] = {"exit_behavior": settings.AGENT_TOOL_LIMIT_EXIT_BEHAVIOR}
        if settings.AGENT_TOOL_LIMIT_THREAD is not None:
            limit_kwargs["thread_limit"] = settings.AGENT_TOOL_LIMIT_THREAD
        if settings.AGENT_TOOL_LIMIT_RUN is not None:
            limit_kwargs["run_limit"] = settings.AGENT_TOOL_LIMIT_RUN
        if "thread_limit" in limit_kwargs or "run_limit" in limit_kwargs:
            middlewares.append(ToolCallLimitMiddleware(**limit_kwargs))
            logger.debug("✓ ToolCallLimit (order=80)", agent_id=config.agent_id)

    # Order 84: 上下文编辑（支持 Agent 级配置）
    if _is_enabled("context_editing_enabled", "AGENT_CONTEXT_EDITING_ENABLED"):
        import json

        from langchain.agents.middleware.context_editing import (
            ClearToolUsesEdit,
            ContextEditingMiddleware,
        )

        exclude_tools = _get("context_editing_exclude_tools", None)
        if exclude_tools is None:
            try:
                exclude_tools = json.loads(settings.AGENT_CONTEXT_EDITING_EXCLUDE_TOOLS)
            except (json.JSONDecodeError, TypeError):
                exclude_tools = []

        clear_edit = ClearToolUsesEdit(
            trigger=_get("context_editing_trigger", settings.AGENT_CONTEXT_EDITING_TRIGGER),
            keep=_get("context_editing_keep", settings.AGENT_CONTEXT_EDITING_KEEP),
            clear_at_least=_get("context_editing_clear_at_least", settings.AGENT_CONTEXT_EDITING_CLEAR_AT_LEAST),
            clear_tool_inputs=_get("context_editing_clear_tool_inputs", settings.AGENT_CONTEXT_EDITING_CLEAR_TOOL_INPUTS),
            exclude_tools=tuple(exclude_tools),
            placeholder=_get("context_editing_placeholder", settings.AGENT_CONTEXT_EDITING_PLACEHOLDER),
        )

        middlewares.append(ContextEditingMiddleware(
            edits=[clear_edit],
            token_count_method=_get("context_editing_token_count_method", settings.AGENT_CONTEXT_EDITING_TOKEN_COUNT_METHOD),
        ))
        logger.debug("✓ ContextEditing (order=84)", agent_id=config.agent_id)

    # Order 85: 滑动窗口（支持 Agent 级配置）
    if _is_enabled("sliding_window_enabled", "AGENT_SLIDING_WINDOW_ENABLED"):
        middlewares.append(SlidingWindowMiddleware(
            strategy=_get("sliding_window_strategy", settings.AGENT_SLIDING_WINDOW_STRATEGY),
            max_messages=_get("sliding_window_max_messages", settings.AGENT_SLIDING_WINDOW_MAX_MESSAGES),
            max_tokens=_get("sliding_window_max_tokens", settings.AGENT_SLIDING_WINDOW_MAX_TOKENS),
        ))
        logger.debug("✓ SlidingWindow (order=85)", agent_id=config.agent_id)

    # Order 90: 上下文压缩（支持 Agent 级配置）
    if _is_enabled("summarization_enabled", "AGENT_SUMMARIZATION_ENABLED"):
        from langchain.chat_models import init_chat_model

        # 构建触发条件
        trigger_messages = _get("summarization_trigger_messages", settings.AGENT_SUMMARIZATION_TRIGGER_MESSAGES)
        trigger_tokens = _get("summarization_trigger_tokens", settings.AGENT_SUMMARIZATION_TRIGGER_TOKENS)

        trigger_conditions: list[tuple[str, int | float]] = []
        if trigger_messages and trigger_messages > 0:
            trigger_conditions.append(("messages", trigger_messages))
        if trigger_tokens and trigger_tokens > 0:
            trigger_conditions.append(("tokens", trigger_tokens))
        if not trigger_conditions:
            trigger_conditions.append(("messages", 50))

        # 构建保留策略
        keep_strategy = _get("summarization_keep_strategy", settings.AGENT_SUMMARIZATION_KEEP_STRATEGY)
        if keep_strategy == "tokens":
            keep = ("tokens", _get("summarization_keep_tokens", settings.AGENT_SUMMARIZATION_KEEP_TOKENS))
        else:
            keep = ("messages", _get("summarization_keep_messages", settings.AGENT_SUMMARIZATION_KEEP_MESSAGES))

        # 摘要模型
        summarization_model_name = _get("summarization_model", settings.AGENT_SUMMARIZATION_MODEL)
        summarization_model = model
        if summarization_model_name:
            try:
                summarization_model = init_chat_model(summarization_model_name)
            except Exception as e:
                logger.warning("摘要模型初始化失败，使用主模型", error=str(e))

        inner = SummarizationMiddleware(
            model=summarization_model,
            trigger=trigger_conditions if len(trigger_conditions) > 1 else trigger_conditions[0],
            keep=keep,
            trim_tokens_to_summarize=settings.AGENT_SUMMARIZATION_TRIM_TOKENS,
        )
        if _get("summarization_facts_enabled", False):
            from langchain.agents.middleware.pii import PIIMiddleware

            from app.services.agent.middleware.fact_summary import FactSummaryMiddleware

            pii = tuple(m for m in middlewares if isinstance(m, PIIMiddleware))
            middlewares.append(FactSummaryMiddleware(inner, config.agent_id, pii=pii))
        else:
            middlewares.append(SummarizationBroadcastMiddleware(inner))
        logger.debug("✓ Summarization (order=90)", agent_id=config.agent_id)

    return middlewares


if TYPE_CHECKING:
    from app.schemas.agent import AgentConfig
