"""让独立专家任务只继承本轮成本计量器，不透传其他回调或请求数据。"""

from contextvars import Context, ContextVar

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.tracers.context import register_configure_hook

meter: ContextVar[BaseCallbackHandler | None] = ContextVar("agent_cost_meter", default=None)
# 与 LangChain 的用量回调使用同一注册机制，只在模型配置期间按请求解析。
register_configure_hook(meter, inheritable=False)


def cost_context() -> Context:
    """给隔离子图传递本轮计量器，避免继承父图对访客的流式推送。"""
    context = Context()
    context.run(meter.set, meter.get())
    return context
