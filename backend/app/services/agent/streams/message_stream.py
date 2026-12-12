"""使用 LangGraph 统一流格式，将一轮普通 Agent 的公开信息投影到现有聊天事件。"""

import json
import math
import re
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from typing import Any
from urllib.parse import urlsplit

from langchain.agents.middleware.types import AgentMiddleware, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph_agent_kit import ChatContext
from langgraph_agent_kit.streaming.content_parser import parse_content_blocks

from app.services.agent.streams.business_handler import (
    BusinessResponseHandler,
)
from app.services.agent.tools.product import __all__ as PRODUCT_TOOLS

_REPLY_TAG = "embedease:reply"
_CARD_FIELDS = {
    "id",
    "name",
    "price",
    "summary",
    "description",
    "image",
    "image_url",
    "url",
    "brand",
    "category",
    "rating",
    "reviewsCount",
    "reviews_count",
}


class ReplyStreamMiddleware(AgentMiddleware):
    """放在模型调用链最内层，区分真正答复和同一节点中辅助模型的私有输出。"""

    async def awrap_model_call(
        self, request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]]
    ) -> ModelResponse:
        """只标记当前请求选中的模型副本，保留备用模型及分片观察器原有配置。"""
        tags = [*(request.model.tags or []), _REPLY_TAG]
        return await handler(
            request.override(model=request.model.model_copy(update={"tags": tags}))
        )


class ReplyStreamHandler(BusinessResponseHandler):
    """已由 SSEMiddleware 按模型实际调用发送成对边界，避免再生成一对跨工具的边界。"""

    async def _handle_ai_chunk(self, msg: AIMessageChunk) -> None:
        """沿用 SDK 的正文聚合与增量事件。"""
        await self._handle_ai_chunk_v1(msg)


_METRICS = {
    "llm.call.start": {"message_count"},
    "llm.call.end": {"elapsed_ms", "message_count"},
    "context.summarized": {"messages_before", "messages_after", "tokens_before", "tokens_after"},
    "context.trimmed": {"messages_before", "messages_after"},
    "memory.extraction.start": set(),
    "memory.extraction.complete": {
        "facts_added",
        "entities_created",
        "relations_created",
        "duration_ms",
    },
}


class _GraphEmitter:
    """只允许既有中间件的调用边界和计数。正文、工具、待办和终态分别由上层专门处理。"""

    def __init__(self, emitter):
        """绑定本轮原始队列，禁止跨请求共享。"""
        self._emitter = emitter

    @staticmethod
    def _public(event: str, payload: Any) -> dict | None:
        """过滤自定义事件、原始参数、预览和内部错误详情。"""
        if not isinstance(payload, dict):
            return None
        if event == "model.fallback":
            return {
                "from_model": "primary",
                "to_model": "fallback",
                "fallback_index": 1,
                "total_fallbacks": 1,
            }
        if event not in _METRICS:
            return None
        data = {key: payload[key] for key in _METRICS[event] if type(payload.get(key)) is int}
        if event.startswith("llm."):
            call_id = payload.get("llm_call_id")
            if not isinstance(call_id, str) or not re.fullmatch("[0-9a-f]{32}", call_id):
                return None
            data["llm_call_id"] = call_id
            if payload.get("error"):
                data["error"] = "model_error"
        return data

    def emit(self, type: str, payload: Any) -> None:
        """保留同步模型边界、降级等已有通知。"""
        if (data := self._public(type, payload)) is not None:
            self._emitter.emit(type, data)

    async def aemit(self, type: str, payload: Any) -> None:
        """保留异步压缩统计等已有通知。"""
        if (data := self._public(type, payload)) is not None:
            await self._emitter.aemit(type, data)


def _safe_url(value: Any) -> bool:
    """商品链接仅允许无内嵌凭证的 HTTP(S) 绝对地址。"""
    if not isinstance(value, str) or not value.isprintable() or "\\" in value or " " in value:
        return False
    try:
        url = urlsplit(value)
        return (
            url.scheme in {"http", "https"}
            and bool(url.hostname)
            and url.username is None
            and url.port != 0  # 读取 port 时也会校验端口格式和范围。
        )
    except ValueError:
        return False


def _product_cards(content: Any) -> list[dict[str, Any]]:
    """只保留商品卡字段，去掉检索上下文、内部参数及扩展对象。"""
    if isinstance(content, dict):
        content = content.get("products", [content])
    if not isinstance(content, list):
        return []
    cards = {}
    for item in content:
        if not isinstance(item, dict) or type(item.get("id")) not in (str, int):
            continue
        if not isinstance(item.get("name"), str) or not item["name"].strip():
            continue
        card = {
            key: value
            for key, value in item.items()
            if key in _CARD_FIELDS
            and (
                isinstance(value, str)
                or type(value) is int
                or isinstance(value, float)
                and math.isfinite(value)
            )
            and (key not in {"url", "image", "image_url"} or _safe_url(value))
        }
        if isinstance(item.get("highlights"), list):
            card["highlights"] = [value for value in item["highlights"] if isinstance(value, str)]
        cards.setdefault(str(card["id"]), card)
    return list(cards.values())


async def _finish_tool(result: ToolMessage, handler: BusinessResponseHandler) -> None:
    """工具状态以最终结果为准，绝不把工具抛错、业务错误和未命中混为一次成功。"""
    payload = {"tool_call_id": result.tool_call_id, "name": result.name, "status": result.status}
    if result.status == "success":
        content = result.content
        if isinstance(content, str):
            try:
                content = json.loads(content)
            except ValueError:
                content = None
        if isinstance(content, dict) and content.get("error"):
            payload["status"] = "error"
        elif result.name in PRODUCT_TOOLS:
            cards = _product_cards(content)
            if cards:
                payload["count"] = len(cards)
                await handler.handle_message(
                    ToolMessage(content=cards, tool_call_id=result.tool_call_id, name=result.name)
                )
            elif content == [] or isinstance(content, dict) and content.get("products") == []:
                payload.update(status="empty", count=0)
    await handler.emitter.aemit("tool.end", payload)


async def stream_messages(
    agent, agent_input, *, config, context: ChatContext, handler: BusinessResponseHandler
) -> None:
    """一次执行，模型分片实时展示，工具以本轮完整调用和最终结果为准。由上层负责终态。"""
    emitter = context.emitter
    context.emitter = _GraphEmitter(emitter)
    declared: dict[str, str] = {}
    started: dict[str, str] = {}
    ended: set[str] = set()
    model_ids: set[str] = set()
    try:
        stream = agent.astream(
            agent_input,
            config=config,
            context=context,
            version="v2",
            subgraphs=False,
            stream_mode=["messages", "tools", "updates"],
        )
        async with aclosing(stream):
            async for part in stream:
                if part["ns"]:
                    continue
                data = part["data"]
                if part["type"] == "messages":
                    message, meta = data
                    if (
                        meta.get("langgraph_node") != "model"
                        or _REPLY_TAG not in (meta.get("tags") or [])
                        or not isinstance(message, AIMessage)
                    ):
                        continue
                    # 同一输出可能既有增量也有完整消息。不能按文本去重，重复字可能合法。
                    if not isinstance(message, AIMessageChunk) and message.id in model_ids:
                        continue
                    if message.id:
                        model_ids.add(message.id)
                    text = parse_content_blocks(message).reply_text(
                        has_content=handler.content_events > 0
                    )
                    if text:
                        await handler.handle_message(AIMessageChunk(content=text))
                elif part["type"] == "tools" and data["event"] == "tool-started":
                    call_id = data["tool_call_id"]
                    name = data["tool_name"]
                    if (
                        declared.pop(call_id, None) == name
                        and call_id not in started
                        and call_id not in ended
                    ):
                        started[call_id] = name
                        await emitter.aemit("tool.start", {"tool_call_id": call_id, "name": name})
                elif part["type"] == "updates":
                    # 框架已拼好工具参数。只读取调用归属和最终结果，绝不手动拼参、解析或再次执行。
                    for message in (data.get("model") or {}).get("messages", []):
                        if isinstance(message, AIMessage) and message.id in model_ids:
                            for call in message.tool_calls:
                                if call.get("id"):
                                    declared[call["id"]] = call["name"]
                    for result in (data.get("tools") or {}).get("messages", []):
                        if not isinstance(result, ToolMessage):
                            continue
                        call_id = result.tool_call_id
                        if call_id not in started or started[call_id] != result.name:
                            continue
                        started.pop(call_id)
                        ended.add(call_id)
                        await _finish_tool(result, handler)
        if started or not (handler.full_content.strip() or handler.products_data):
            raise RuntimeError("本轮没有可展示的完整答复")
    except Exception:
        # 消费者取消时不继续向可能已满的队列写入。其余失败需关闭仍显示为处理中的工具。
        for call_id, name in started.items():
            await emitter.aemit(
                "tool.end", {"tool_call_id": call_id, "name": name, "status": "error"}
            )
        raise
    finally:
        context.emitter = emitter
