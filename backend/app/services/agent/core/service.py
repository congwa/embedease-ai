"""Agent 服务 - 多 Agent 架构核心

职责：
    - Agent 生命周期管理（创建、缓存、销毁）
    - 基于 (agent_id, mode) 缓存 Agent 实例
    - Checkpointer 管理
    - 聊天流程编排

依赖模块：
    - config.py: AgentConfig 加载器
    - factory.py: Agent 工厂
    - tools/registry.py: 工具注册表
    - middleware/registry.py: 中间件注册表
    - streams/response_handler.py: 流响应处理器
"""

import asyncio
import time
from dataclasses import dataclass
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph_agent_kit import ChatContext
from sqlalchemy import select

from app.core.config import settings
from app.core.database import get_db_context
from app.core.logging import get_logger
from app.models.agent import Agent
from app.schemas.agent import AgentConfig
from app.schemas.events import StreamEventType
from app.services.agent.core.config import AgentConfigLoader, get_or_create_default_agent
from app.services.agent.core.factory import build_agent
from app.services.agent.streams import BusinessResponseHandler

logger = get_logger("agent.service")


@dataclass
class CachedConfig:
    """带元数据的缓存配置项"""

    config: AgentConfig
    cached_at: float  # 缓存时间戳
    version: str  # 配置版本（用于校验）


class AgentService:
    """Agent 服务 - 管理多 Agent 的生命周期

    缓存键：(agent_id, mode)
    """

    _instance: "AgentService | None" = None
    _agents: dict[tuple[str, bool], CompiledStateGraph]
    _agent_configs: dict[str, CachedConfig]
    _agent_locks: dict[str, asyncio.Lock]
    _checkpointer: BaseCheckpointSaver | None = None
    _default_agent_id: str | None = None
    _init_lock: asyncio.Lock | None = None

    def __new__(cls) -> "AgentService":
        """单例模式"""
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._agents = {}
            cls._instance._agent_configs = {}
            cls._instance._agent_locks = {}
            cls._instance._init_lock = asyncio.Lock()
        return cls._instance

    async def _get_checkpointer(self) -> BaseCheckpointSaver:
        """获取 checkpointer（使用统一的 Checkpointer 工厂）"""
        if self._checkpointer is not None:
            return self._checkpointer

        from app.core.db.checkpointer import get_checkpointer

        self._checkpointer = await get_checkpointer()
        return self._checkpointer

    async def close(self) -> None:
        """关闭连接"""
        from app.core.db.checkpointer import close_checkpointer

        try:
            await close_checkpointer()
        except Exception:
            pass
        finally:
            self._checkpointer = None
            self._agents = {}
            self._agent_configs = {}

    async def get_default_agent_id(self) -> str:
        """获取默认 Agent ID"""
        if self._default_agent_id:
            return self._default_agent_id

        async with self._init_lock:
            if self._default_agent_id:
                return self._default_agent_id

            async with get_db_context() as session:
                self._default_agent_id = await get_or_create_default_agent(session)
                await session.commit()

            logger.info("初始化默认 Agent", agent_id=self._default_agent_id)
            return self._default_agent_id

    async def get_agent_config(
        self,
        agent_id: str | None = None,
    ) -> AgentConfig:
        """获取 Agent 配置

        Args:
            agent_id: Agent ID，为空时使用默认 Agent

        Returns:
            Agent 运行时配置
        """
        if agent_id is None:
            agent_id = await self.get_default_agent_id()

        cache_key = agent_id
        now = time.time()
        ttl = settings.AGENT_CACHE_TTL_SECONDS

        # 检查缓存
        if cache_key in self._agent_configs:
            cached = self._agent_configs[cache_key]

            # TTL 为 0 或未过期，直接返回
            if ttl <= 0 or (now - cached.cached_at < ttl):
                return cached.config

            # TTL 过期，校验版本
            current_version = await self._get_config_version(agent_id)
            if current_version == cached.version:
                # 版本未变，刷新 TTL
                self._agent_configs[cache_key] = CachedConfig(
                    config=cached.config,
                    cached_at=now,
                    version=cached.version,
                )
                return cached.config

            # 版本已变，清除缓存
            logger.info(
                "配置版本已变更，清除缓存",
                agent_id=agent_id,
                old_version=cached.version,
                new_version=current_version,
            )
            self.invalidate_agent(agent_id)

        # 从数据库加载
        async with get_db_context() as session:
            loader = AgentConfigLoader(session)
            config = await loader.load_config(agent_id)

        if config is None:
            raise ValueError(f"Agent 不存在或已禁用: {agent_id}")

        # 缓存配置（带版本和时间戳）
        self._agent_configs[cache_key] = CachedConfig(
            config=config,
            cached_at=now,
            version=config.config_version,
        )
        return config

    async def _get_config_version(self, agent_id: str) -> str:
        """轻量级版本查询（仅查 updated_at，避免全量加载）

        Args:
            agent_id: Agent ID

        Returns:
            版本字符串（基于 updated_at 时间戳）
        """
        async with get_db_context() as session:
            stmt = select(Agent.updated_at).where(Agent.id == agent_id)
            result = await session.execute(stmt)
            row = result.first()
            if not row or row[0] is None:
                return ""
            return str(row[0].timestamp())

    async def get_agent(
        self,
        agent_id: str | None = None,
        use_structured_output: bool = False,
    ) -> CompiledStateGraph:
        """获取 Agent 实例

        Args:
            agent_id: Agent ID，为空时使用默认 Agent
            use_structured_output: 是否使用结构化输出

        Returns:
            编译后的 Agent 图
        """
        if agent_id is None:
            agent_id = await self.get_default_agent_id()

        # 每个 Agent 独立构建锁；不同 Agent 冷启动可以同时进行。
        lock = self._agent_locks.setdefault(agent_id, asyncio.Lock())
        async with lock:
            cache_key = (agent_id, use_structured_output)
            # 每次获取都经过 TTL 校验，配置变化会清除该 Agent 的全部图缓存。
            config = await self.get_agent_config(agent_id)
            if cache_key not in self._agents:
                checkpointer = await self._get_checkpointer()
                async with get_db_context() as session:
                    agent = await build_agent(
                        config=config,
                        checkpointer=checkpointer,
                        use_structured_output=use_structured_output,
                        session=session,
                    )
                self._agents[cache_key] = agent
                logger.info(
                    "创建 Agent 实例",
                    agent_id=agent_id,
                    agent_type=config.type,
                )
            return self._agents[cache_key]

    def invalidate_agent(self, agent_id: str) -> None:
        """使 Agent 缓存失效

        Args:
            agent_id: Agent ID
        """
        for key in list(self._agents):
            if key[0] == agent_id:
                self._agents.pop(key, None)
        self._agent_configs.pop(agent_id, None)
        logger.info("Agent 缓存已失效", agent_id=agent_id)

    def invalidate_all(self) -> None:
        """清空所有 Agent 缓存"""
        count = len(self._agents)
        self._agents = {}
        self._agent_configs = {}
        logger.info("所有 Agent 缓存已清空", count=count)

    async def chat_emit(
        self,
        *,
        message: str,
        conversation_id: str,
        user_id: str,
        context: ChatContext,
        agent_id: str | None = None,
    ) -> None:
        """将聊天流事件写入 context.emitter

        Args:
            message: 用户消息
            conversation_id: 会话 ID
            user_id: 用户 ID
            context: 聊天上下文
            agent_id: 可选的 Agent ID
        """
        emitter = getattr(context, "emitter", None)
        if emitter is None or not hasattr(emitter, "aemit"):
            raise RuntimeError("chat_emit 需要 context.emitter.aemit()")

        try:
            # 获取 Agent
            agent = await self.get_agent(agent_id=agent_id)
        except Exception as e:
            # Agent 构建失败，通知前端
            error_msg = "智能助手初始化失败，可能是依赖服务（如 Qdrant）不可用，请稍后再试"
            logger.error(
                "Agent 构建失败",
                error_type=type(e).__name__,
                agent_id=agent_id,
                conversation_id=conversation_id,
            )
            try:
                await emitter.aemit(
                    StreamEventType.ERROR.value,
                    {
                        "message": error_msg,
                        "code": "agent_init_failed",
                    },
                )
                await emitter.aemit("__end__", None)
            except Exception:
                pass
            return

        # 使用业务扩展响应处理器
        # 每次调用只使用本轮来源，避免复用上下文导致历史来源混入。
        context.rag_sources.clear()
        context.rag_context_chars = 0
        context.model_deadline = None
        graph_config = getattr(agent, "config", None)
        metadata = graph_config.get("metadata") if isinstance(graph_config, dict) else None
        use_reply_stream = isinstance(metadata, dict) and metadata.get("reply_stream_v2") is True
        handler_class = BusinessResponseHandler
        if use_reply_stream:
            from app.services.agent.streams.message_stream import (
                ReplyStreamHandler,
                stream_messages,
            )

            handler_class = ReplyStreamHandler

        handler = handler_class(
            emitter=emitter,
            conversation_id=conversation_id,
            context=context,
        )

        # 准备 Agent 输入
        agent_input = {"messages": [HumanMessage(content=message)]}
        agent_config: dict[str, Any] = {"configurable": {"thread_id": conversation_id}}

        try:
            if use_reply_stream:
                # 执行过程中不可切换回旧协议。重跑会重复调用工具或写入消息。
                await stream_messages(
                    agent, agent_input, config=agent_config, context=context, handler=handler
                )
            else:
                async for item in agent.astream(
                    agent_input,
                    config=agent_config,
                    context=context,
                    stream_mode="messages",
                ):
                    msg = item[0] if isinstance(item, (tuple, list)) and item else item
                    # 摘要节点和工具内部也可能调用模型，不把它们的输出当作客户答复。
                    if isinstance(item, (tuple, list)) and len(item) > 1 and isinstance(item[1], dict):
                        node = item[1].get("langgraph_node")
                        if node and node != ("tools" if isinstance(msg, ToolMessage) else "model"):
                            continue
                    await handler.handle_message(msg)

            await handler.finalize()

            # 发送最终的 todos
            try:
                final_state = await agent.aget_state(
                    config={"configurable": {"thread_id": conversation_id}}
                )
                todos = final_state.values.get("todos")
                if todos:
                    await emitter.aemit(StreamEventType.ASSISTANT_TODOS.value, {"todos": todos})
            except Exception as e:
                logger.warning("发送最终 todos 失败", error=str(e))

        except Exception as e:
            logger.error("chat_emit 失败", error_type=type(e).__name__, conversation_id=conversation_id)
            # 保留已经发送的分片，避免把供应商错误或未完成的答复写成 assistant.final。
            reason = "回复中断。" if handler.content_events else "暂时无法完成回复。"
            message = reason + "如涉及订单操作，请先核对处理状态或联系人工客服。其他问题可稍后重试。"
            try:
                await emitter.aemit(StreamEventType.ERROR.value, {"message": message})
            except Exception:
                pass
        finally:
            # 消费流已关闭时不再向可能已满的队列写入终止事件。
            if not asyncio.current_task().cancelling():
                try:
                    await emitter.aemit("__end__", None)
                except Exception:
                    pass

    async def get_history(
        self,
        conversation_id: str,
        agent_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """获取会话历史"""
        agent = await self.get_agent(agent_id=agent_id)

        try:
            state = await agent.aget_state(config={"configurable": {"thread_id": conversation_id}})

            messages = state.values.get("messages", [])
            history = []

            for msg in messages:
                # 压缩节点生成的内部摘要不是访客发送的聊天记录。
                if isinstance(msg, HumanMessage) and msg.additional_kwargs.get("lc_source") != "summarization":
                    history.append({"role": "user", "content": msg.content})
                elif isinstance(msg, AIMessage):
                    history.append({"role": "assistant", "content": msg.content})

            return history
        except Exception as e:
            logger.error("获取历史失败", error=str(e))
            return []


# 全局单例
agent_service = AgentService()
