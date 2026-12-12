"""同一提供商内切换一次模型，普通聊天和客诉共享故障分类及时间预算。"""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from time import monotonic

import httpx
from langchain_core.language_models import BaseChatModel
from openai import APIConnectionError, APIStatusError

from app.core.config import settings
from app.core.logging import get_logger
from app.schemas.agent import AgentConfig
from app.schemas.system_config import LLMConfigBase

logger = get_logger("model.fallback")


def fallback_enabled(config: AgentConfig | None) -> bool:
    """Agent 显式关闭时也要覆盖全局开关。"""
    flags = config.middleware_flags if config else None
    if flags and flags.model_fallback_enabled is not None:
        return flags.model_fallback_enabled
    return settings.AGENT_MODEL_FALLBACK_ENABLED


def select_fallback(config: AgentConfig | None, provider: str, primary: str) -> str | None:
    """列表按优先级选一个不同模型，不接受端点、凭据或跨提供商路由。"""
    if not fallback_enabled(config):
        return None
    flags = config.middleware_flags if config else None
    candidates = flags.model_fallback_models if flags else None
    if candidates is None:
        try:
            candidates = json.loads(settings.AGENT_MODEL_FALLBACK_MODELS)
        except (ValueError, TypeError):
            candidates = None
    if isinstance(candidates, list):
        for item in candidates:
            if not isinstance(item, str):
                continue
            name, _, model = item.strip().partition(":")
            if (
                name.casefold() == provider.casefold()
                and re.fullmatch(r"[\w.~+-][\w./:~+-]{0,199}", model, re.ASCII)
                and "://" not in model
                and model.casefold() != primary.casefold()
            ):
                return model
    logger.warning("找不到当前提供商的可用备用模型，保持单模型调用")
    return None


def build_chat_models(
    config: AgentConfig | None,
    llm: LLMConfigBase | None = None,
) -> tuple[BaseChatModel, BaseChatModel | None]:
    """沿用已生效的服务器配置。仅为主备调用单独创建关闭 SDK 重试的缓存实例。"""
    from app.core.llm import get_chat_model

    provider = llm.provider if llm else settings.LLM_PROVIDER
    primary = llm.chat_model if llm else settings.LLM_CHAT_MODEL
    if llm and not llm.api_key and llm.base_url.rstrip("/") != settings.LLM_BASE_URL.rstrip("/"):
        # get_chat_model 默认回退到环境变量凭据。切换了网关时不能跨地址借用。
        raise ValueError("当前模型服务缺少独立凭据")
    backup = select_fallback(config, provider, primary)
    options = (
        {"provider": provider, "api_key": llm.api_key, "base_url": llm.base_url} if llm else {}
    )
    if backup:
        try:
            alternate = get_chat_model(model=backup, max_retries=0, **options)
        except Exception as exc:
            logger.warning("备用模型初始化失败，保持单模型调用", error_type=type(exc).__name__)
        else:
            return get_chat_model(model=primary, max_retries=0, **options), alternate
    return (get_chat_model(model=primary, **options) if llm else get_chat_model()), None


def is_transient(exc: Exception) -> bool:
    """仅放行连接中断、超时、限流和可恢复的上游服务错误。"""
    if isinstance(exc, (APIStatusError, httpx.HTTPStatusError)):
        return exc.response.status_code in {408, 429, 500, 502, 503, 504}
    return isinstance(
        exc,
        (
            APIConnectionError,
            TimeoutError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        ),
    )


@dataclass
class ModelTurn:
    """只在一条用户消息内共享。绝不把使用次数保存在缓存的 Agent 或模型上。"""

    primary: BaseChatModel | None = field(repr=False)
    alternate: BaseChatModel | None = field(repr=False)
    deadline: float = field(
        default_factory=lambda: monotonic() + settings.AGENT_MODEL_FALLBACK_TIMEOUT_SECONDS
    )
    used: bool = False

    def supports(self, *, tools: bool, structured: bool) -> bool:
        """已知能力不足时不切换，自建网关没有 profile 时沿用管理员的显式选择。"""
        if self.alternate is None:
            return False
        profile = getattr(self.alternate, "profile", None) or {}
        return not (
            (tools and profile.get("tool_calling") is False)
            or (structured and profile.get("structured_output") is False)
        )

    def reserve(self, exc: Exception) -> bool:
        """第一次符合条件的失败占用唯一备用名额。"""
        if self.used or not is_transient(exc) or monotonic() >= self.deadline:
            return False
        self.used = True
        logger.info("切换备用模型", error_type=type(exc).__name__)
        return True

    async def attempt[T](self, call: Callable[[], Awaitable[T]], *, allow_fallback: bool) -> T:
        """首选模型最多使用一半总时限，后续调用只用剩余时间。"""
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError("本轮模型调用已超时")
        if allow_fallback and not self.used:
            remaining = min(remaining, settings.AGENT_MODEL_FALLBACK_TIMEOUT_SECONDS / 2)
        async with asyncio.timeout(remaining):
            return await call()

    async def invoke[T](
        self,
        call: Callable[[BaseChatModel], Awaitable[T]],
        *,
        after_tools: bool = False,
        tools: bool = False,
        structured: bool = False,
    ) -> T:
        """客诉直接调用仅重放模型请求，已经发起过工具调用时禁止切换。"""
        if self.primary is None:
            raise RuntimeError("主模型初始化失败")
        if self.alternate is None:
            return await call(self.primary)
        eligible = not after_tools and self.supports(tools=tools, structured=structured)
        try:
            return await self.attempt(lambda: call(self.primary), allow_fallback=eligible)
        except Exception as exc:
            if not eligible or not self.reserve(exc):
                raise
        return await self.attempt(lambda: call(self.alternate), allow_fallback=False)
