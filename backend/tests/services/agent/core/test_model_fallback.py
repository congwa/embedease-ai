"""离线注入模型故障，覆盖真实图、流式输出、请求次数及主备配置隔离。"""

import json
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from langchain.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph_agent_kit import ChatContext

from app.core.chat_models import create_chat_model
from app.core.config import settings
from app.core.llm import get_chat_model
from app.core.model_fallback import build_chat_models, select_fallback
from app.schemas.agent import AgentConfig, MiddlewareFlagsSchema
from app.schemas.system_config import LLMConfigBase
from app.services.agent.core.factory import build_agent
from app.services.agent.core.service import agent_service


def make_config(**overrides):
    """主动开启旧重试开关，确认和主备模式不会叠加。"""
    flags = {
        "model_retry_enabled": True,
        "model_fallback_enabled": True,
        "model_fallback_models": ["other:ignored", "test:primary", "test:backup", "test:third"],
        "memory_enabled": False,
        "todo_enabled": False,
        "summarization_enabled": False,
    }
    return AgentConfig(
        agent_id="shop",
        name="导购",
        type="custom",
        system_prompt="帮助顾客",
        middleware_flags=MiddlewareFlagsSchema(**(flags | overrides)),
    )


def test_config_respects_disable_empty_override_and_same_provider(monkeypatch):
    """显式禁用、空列表和不合法的全局配置不能意外启用其他模型。"""
    monkeypatch.setattr(settings, "AGENT_MODEL_FALLBACK_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_MODEL_FALLBACK_MODELS", '["test:global"]')
    assert select_fallback(None, "test", "primary") == "global"
    assert select_fallback(make_config(), "test", "primary") == "backup"
    assert select_fallback(make_config(model_fallback_enabled=False), "test", "primary") is None
    assert select_fallback(make_config(model_fallback_models=[]), "test", "primary") is None
    for raw in ["{", "null", '"test:backup"', '["other:B", "test:https://evil", 42]']:
        monkeypatch.setattr(settings, "AGENT_MODEL_FALLBACK_MODELS", raw)
        assert select_fallback(None, "test", "primary") is None


def test_disabled_or_unusable_backup_keeps_primary():
    """备用模型初始化异常不能破坏原有单模型路径。"""
    with patch("app.core.llm.get_chat_model", side_effect=[ValueError(), "single"]):
        assert build_chat_models(
            make_config(), LLMConfigBase(provider="test", api_key="test-db")
        ) == ("single", None)
    with patch("app.core.llm.get_chat_model", return_value="single") as get_model:
        assert build_chat_models(make_config(model_fallback_enabled=False)) == ("single", None)
        get_model.assert_called_once_with()


class FaultStream(httpx.AsyncByteStream):
    """在指定分片后断流，用来检测重放及重复外部写入。"""

    def __init__(self, mode):
        """记录本次 HTTP 响应要模拟的结果。"""
        self.mode = mode

    async def __aiter__(self):
        """模拟 OpenAI Chat Completions 分片和接收不到终态的情况。"""
        deltas = [{"role": "assistant"}]
        finish = "stop"
        if self.mode in {"tool", "tool_partial"}:
            deltas.append(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "write-1",
                            "type": "function",
                            "function": {"name": "submit", "arguments": "{}"},
                        }
                    ]
                }
            )
            finish = "tool_calls"
        elif self.mode == "refusal":
            deltas.append({"content": "无法处理。"})
            finish = "content_filter"
        elif self.mode != "empty_disconnect":
            deltas.append({"content": "已输出" if self.mode == "partial" else "已回复"})
        for delta in [*deltas, {}]:
            if not delta and self.mode in {"partial", "tool_partial", "empty_disconnect"}:
                raise httpx.ReadError("synthetic-secret")
            frame = {
                "id": "chatcmpl-response",
                "created": 1,
                "object": "chat.completion.chunk",
                "model": "test",
                "choices": [
                    {"index": 0, "delta": delta, "finish_reason": None if delta else finish}
                ],
            }
            yield f"data: {json.dumps(frame)}\n\n".encode()
        yield b"data: [DONE]\n\n"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("fault", "expected", "writes", "error"),
    [
        (429, ["primary", "backup"], 0, False),
        (503, ["primary", "backup"], 0, False),
        ("timeout", ["primary", "backup"], 0, False),
        ("empty_disconnect", ["primary", "backup"], 0, False),
        ("both_down", ["primary", "backup"], 0, True),
        (400, ["primary"], 0, True),
        (401, ["primary"], 0, True),
        (403, ["primary"], 0, True),
        ("refusal", ["primary"], 0, False),
        ("partial", ["primary"], 0, True),
        ("tool_partial", ["primary"], 0, True),
        ("tool", ["primary", "primary"], 1, True),
        ("lost_receipt", ["primary"], 1, True),
        ("two_turns", ["primary", "backup"] * 2, 0, False),
    ],
)
@pytest.mark.parametrize("reply_stream", [False, True])
async def test_chat_faults(monkeypatch, fault, expected, writes, error, reply_stream):
    """真实创建主备客户端，拦截网络传输，保证 SDK、业务层和中间件合计只切换一次。"""
    monkeypatch.setattr(settings, "MODELS_DEV_ENABLED", False)
    monkeypatch.setattr(settings, "AGENT_REPLY_STREAM_IDS", ["shop"] if reply_stream else [])
    calls = []
    submissions = []

    @tool
    async def submit() -> str:
        """提交一次订单操作。"""
        submissions.append(True)
        if fault == "lost_receipt":
            raise httpx.ReadTimeout("synthetic-secret")
        return "已提交"

    def respond(request: httpx.Request) -> httpx.Response:
        """在真实 SDK 的传输层记录目标模型、地址和故障后的请求顺序。"""
        model = json.loads(request.content)["model"]
        calls.append(model)
        assert request.url.host == "gateway.invalid"
        assert request.headers["Authorization"] == "Bearer test-db"
        mode = fault if model == "primary" else "ok"
        if fault == "both_down" or (fault == "tool" and len(calls) > 1):
            mode = 503
        if mode == "lost_receipt":
            mode = "tool"
        if mode == "two_turns":
            mode = 429
        if mode == "timeout":
            raise httpx.ReadTimeout("synthetic-secret")
        if isinstance(mode, int):
            return httpx.Response(mode, json={"error": {"message": "synthetic-secret"}})
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=FaultStream(mode)
        )

    emitter = Mock(aemit=AsyncMock())
    context = ChatContext(
        user_id="u",
        conversation_id="c",
        assistant_message_id="a",
        emitter=emitter,
    )
    llm = LLMConfigBase(
        provider="test",
        base_url="https://gateway.invalid/v1",
        chat_model="primary",
        api_key="test-db",
    )
    get_chat_model.cache_clear()
    try:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            with (
                patch(
                    "app.core.llm.create_chat_model",
                    side_effect=lambda **kwargs: create_chat_model(
                        http_async_client=client, **kwargs
                    ),
                ),
                patch("app.services.agent.core.factory.get_tools_for_agent", return_value=[submit]),
                patch("app.services.system_config.get_effective_llm_config", return_value=llm),
            ):
                graph = await build_agent(make_config(), InMemorySaver(), session=Mock())
                assert bool((graph.config or {}).get("metadata", {}).get("reply_stream_v2")) == reply_stream
                with patch.object(agent_service, "get_agent", return_value=graph):
                    for _ in range(2 if fault == "two_turns" else 1):
                        await agent_service.chat_emit(
                            message="查询订单",
                            conversation_id="c",
                            user_id="u",
                            context=context,
                            agent_id="shop",
                        )
    finally:
        get_chat_model.cache_clear()

    events = [c.args for c in emitter.aemit.await_args_list]
    signals = [c.args for c in emitter.emit.call_args_list]
    assert calls == expected
    assert len(submissions) == writes
    assert [n for n, _ in signals].count("model.fallback") == expected.count("backup")
    assert [n for n, _ in signals].count("llm.call.end") == len(expected)
    assert "synthetic-secret" not in str([events, signals])
    assert bool([n for n, _ in events if n == "error"]) is error
    assert events[-1][0] == "__end__"
    finals = [p["content"] for n, p in events if n == "assistant.final"]
    if error:
        assert not finals
    elif fault == "refusal":
        assert finals == ["无法处理。"]
    else:
        assert finals == ["已回复"] * expected.count("backup")
    if fault == "partial":
        assert [p["delta"] for n, p in events if n == "assistant.delta"] == ["已输出"]
        assert "中断" in next(p["message"] for n, p in events if n == "error")


def test_custom_gateway_does_not_borrow_environment_key(monkeypatch):
    """数据库中更换了服务地址却缺少密钥时，不能使用环境中的其他服务凭据。"""
    monkeypatch.setattr(settings, "LLM_BASE_URL", "https://private.invalid/v1")
    config = LLMConfigBase(provider="test", base_url="https://other.invalid/v1", api_key="")
    with pytest.raises(ValueError, match="独立凭据"):
        build_chat_models(make_config(), config)


@pytest.mark.anyio
async def test_presets_and_profiles_use_provider_id_and_ignore_unrelated_cache(monkeypatch):
    """界面展示名称，调用使用 ID；同名模型不同网关的能力不可混用。"""
    from app.core import models_dev
    from app.routers.quick_setup import get_provider_models

    models = {
        "provider": {"models": {"model-id": {"name": "Model Display Name", "tool_call": True}}},
        "other": {"models": {"model-id": {"name": "Other Name", "tool_call": False}}},
    }
    response = httpx.Response(
        200, request=httpx.Request("GET", "https://example.invalid"), json=models
    )
    with patch("httpx.AsyncClient.get", return_value=response):
        assert (await get_provider_models("provider"))[0]["id"] == "model-id"
    monkeypatch.setattr(models_dev, "_cached_profiles", None)
    monkeypatch.setattr(models_dev, "_cache_source", None)
    monkeypatch.setattr(models_dev, "_cache_timestamp", 0)
    with patch("httpx.get", return_value=response) as get:
        assert models_dev.get_model_profile("model-id", provider_id="provider")["tool_calling"]
        assert models_dev.get_model_profile("Model Display Name", provider_id="provider")[
            "tool_calling"
        ]
        assert not models_dev.get_model_profile("model-id", provider_id="other")["tool_calling"]
        assert get.call_count == 2


@pytest.mark.anyio
async def test_preview_matches_selected_gateway_without_credentials():
    """预览按生效的提供商筛选配置，只返回额度和超时信息。"""
    from app.services.agent.effective_config import EffectiveConfigBuilder

    builder = EffectiveConfigBuilder(Mock())
    llm = LLMConfigBase(provider="test", chat_model="primary", api_key="internal-key")
    with patch("app.services.system_config.get_effective_llm_config", return_value=llm):
        preview = await builder._build_middlewares(make_config(), True)
        missing = await builder._build_middlewares(make_config(model_fallback_models=[]), True)

    selected = next(m for m in preview.pipeline if m.name == "ModelFallback")
    assert selected.params["max_fallbacks"] == 1
    assert "internal-key" not in preview.model_dump_json()
    assert "当前提供商" in next(m.reason for m in missing.disabled if m.name == "ModelFallback")
