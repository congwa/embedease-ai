"""借助 LangChain 的条件降级，只在首轮模型尚未产生内容时尝试备用模型。"""

from collections.abc import Awaitable, Callable
from typing import Any

from langchain.agents.middleware import ModelFallbackMiddleware
from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage
from langchain_core.runnables.config import merge_configs
from langgraph_agent_kit import ChatContext

from app.core.model_fallback import ModelTurn
from app.schemas.events import StreamEventType
from app.services.agent.middleware.llm_call_sse import _emit, _get_emitter_from_request


class _OutputGuard(BaseCallbackHandler):
    """在提供商产出分片时立即记录，避免 SSE 队列消费落后导致重复输出。"""

    run_inline = True
    started = False

    def on_llm_new_token(self, token: str, *, chunk: Any = None, **kwargs: Any) -> None:
        """普通正文、推理、拒答及工具参数均会关闭重放，空角色分片除外。"""
        message = getattr(chunk, "message", None)
        if token or (
            message
            and (
                message.content
                or message.additional_kwargs
                or getattr(message, "tool_call_chunks", None)
                or message.response_metadata.get("finish_reason")
            )
        ):
            self.started = True


class SelectiveModelFallback(AgentMiddleware):
    """每个缓存图只保存备用客户端，尝试状态随本轮 ChatContext 销毁。"""

    def __init__(self, alternate: BaseChatModel):
        """主备客户端均须在初始化时关闭 SDK 自动重试。"""
        self.alternate = alternate

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """仅首个用户请求有备用额度。后续工具循环沿用相同截止时间。"""
        context = request.runtime.context
        if not isinstance(context, ChatContext):
            return await handler(request)
        turn = ModelTurn(request.model, self.alternate)
        if context.model_deadline is not None:
            turn.deadline = context.model_deadline
            return await turn.attempt(lambda: handler(request), allow_fallback=False)
        context.model_deadline = turn.deadline
        messages = request.state.get("messages", [])
        if (
            not messages
            or not isinstance(messages[-1], HumanMessage)
            or not turn.supports(
                tools=bool(request.tools), structured=request.response_format is not None
            )
        ):
            return await turn.attempt(lambda: handler(request), allow_fallback=False)

        guard = _OutputGuard()
        callbacks = merge_configs({"callbacks": request.model.callbacks}, {"callbacks": [guard]})[
            "callbacks"
        ]
        # 原模型会被不同用户并发复用，分片观察器只能挂在本次调用的浅拷贝上。
        primary = request.model.model_copy(update={"callbacks": callbacks})

        def fallback_on(exc: Exception) -> bool:
            """只发送模型角色和错误类型，供应商原始报文可能含密钥或用户输入。"""
            if guard.started or not turn.reserve(exc):
                return False
            emitter = _get_emitter_from_request(request)
            if emitter:
                _emit(
                    emitter,
                    StreamEventType.MODEL_FALLBACK,
                    {
                        "from_model": "primary",
                        "to_model": "fallback",
                        "fallback_index": 1,
                        "total_fallbacks": 1,
                        "error_type": type(exc).__name__,
                    },
                )
            return True

        async def timed(current: ModelRequest) -> ModelResponse:
            """限制主备两次真实调用的合计耗时。"""
            return await turn.attempt(lambda: handler(current), allow_fallback=True)

        middleware = ModelFallbackMiddleware(self.alternate, fallback_on=fallback_on)
        return await middleware.awrap_model_call(request.override(model=primary), timed)
