"""FastAPI 应用入口"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from app.core.config import settings
from app.core.crawler_database import get_crawler_db, init_crawler_db
from app.core.database import init_db
from app.core.errors import AppError, create_error_response
from app.core.logging import logger
from app.core.models_dev import get_model_profile
from app.routers import admin, chat, complaint_approvals, conversations, crawler, support, users, ws
from app.routers import health as health_router
from app.routers import ocr as ocr_router
from app.routers import prompts as prompts_router
from app.routers import quick_setup as quick_setup_router
from app.routers import skills as skills_router
from app.routers import system as system_router
from app.routers import system_config as system_config_router
from app.routers import upload as upload_router
from app.routers.agents import (
    faq_router,
    knowledge_router,
    suggested_question_item_router,
    suggested_questions_router,
)
from app.routers.agents import router as agents_router
from app.routers.knowledge_documents import citation_router
from app.routers.knowledge_documents import router as knowledge_documents_router
from app.scheduler import task_registry, task_scheduler
from app.scheduler.routers import router as scheduler_router
from app.scheduler.tasks import (
    ComplaintKnowledgeGapTask,
    ComplaintPatrolTask,
    ComplaintScoreSnapshotTask,
    CrawlSiteTask,
)
from app.services.agent.bootstrap import bootstrap_default_agents
from app.services.agent.core.service import agent_service
from app.services.crawler import crawler_config_service
from app.services.crawler.site_initializer import init_config_sites
from app.services.knowledge.rag.settings import RagError
from app.services.websocket.heartbeat import heartbeat_manager


def _init_model_profiles() -> None:
    """启动时初始化模型配置（拉取 models.dev 并打印）"""
    model_name = settings.LLM_CHAT_MODEL

    if settings.MODELS_DEV_ENABLED:
        logger.info(
            "正在从 models.dev 获取模型配置...",
            module="app",
            provider=settings.LLM_PROVIDER,
            model=model_name,
            provider_id=settings.effective_models_dev_provider_id,
            api_url=settings.MODELS_DEV_API_URL,
        )
        profile = get_model_profile(
            model_name=model_name,
            api_url=settings.MODELS_DEV_API_URL,
            provider_id=settings.effective_models_dev_provider_id,
            timeout_seconds=settings.MODELS_DEV_TIMEOUT_SECONDS,
            cache_ttl_seconds=settings.MODELS_DEV_CACHE_TTL_SECONDS,
            env_profiles=settings.model_profiles,
        )
    else:
        model_key = model_name.strip().lower()
        profile = settings.model_profiles.get(model_key, {})
        logger.info(
            "models.dev 已禁用，使用 .env 配置",
            module="app",
            provider=settings.LLM_PROVIDER,
            model=model_name,
        )

    # 打印最终生效的模型配置
    logger.info(
        "模型配置已加载",
        module="app",
        provider=settings.LLM_PROVIDER,
        model=model_name,
        profile=profile,
        reasoning_output=profile.get("reasoning_output"),
        tool_calling=profile.get("tool_calling"),
        structured_output=profile.get("structured_output"),
        max_input_tokens=profile.get("max_input_tokens"),
        max_output_tokens=profile.get("max_output_tokens"),
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """应用生命周期管理"""
    # 启动时配置日志（确保最先执行）
    logger.configure()

    logger.info("启动应用...", module="app")
    settings.ensure_data_dir()

    # 初始化模型配置（拉取 models.dev）
    _init_model_profiles()

    await init_db()

    # 初始化默认 Agent（从配置文件写入数据库）
    try:
        bootstrap_ids = await bootstrap_default_agents()
        if bootstrap_ids:
            logger.info(
                "默认 Agent 初始化完成",
                module="app",
                count=len(bootstrap_ids),
                agent_ids=bootstrap_ids,
            )
    except Exception as e:
        logger.warning("默认 Agent 初始化失败", module="app", error=str(e))

    # 始终初始化爬虫数据库（表结构），以便后续可以动态启用
    await init_crawler_db()
    logger.info("爬虫数据库已初始化", module="app")

    # 从数据库获取爬虫启用状态（首次启动时从 .env 初始化）
    from app.core.database import get_db_context
    async with get_db_context() as app_session:
        crawler_enabled = await crawler_config_service.is_enabled_with_init(app_session)

    # 注册客诉巡查任务。
    # 这个任务不依赖额外站点配置，启动时即可挂载，确保客诉主链路具备后台自愈能力。
    if "complaint_patrol_task" not in task_registry:
        task_registry.register(ComplaintPatrolTask())
    if "complaint_score_snapshot_task" not in task_registry:
        task_registry.register(ComplaintScoreSnapshotTask())
    if "complaint_knowledge_gap_task" not in task_registry:
        task_registry.register(ComplaintKnowledgeGapTask())

    from app.scheduler.tasks.knowledge_ingestion import KnowledgeIngestionTask
    if "knowledge_ingestion_task" not in task_registry:
        task_registry.register(KnowledgeIngestionTask())

    # 引用凭证不能进入 Uvicorn 的普通访问日志。
    import logging

    from app.services.knowledge.rag.security import CitationAccessLogFilter
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, CitationAccessLogFilter) for f in access_logger.filters):
        access_logger.addFilter(CitationAccessLogFilter())

    # 如果爬虫启用，初始化站点配置和调度任务
    if crawler_enabled:
        async with get_crawler_db() as crawler_session:
            imported_site_ids = await init_config_sites(crawler_session)

            # 为每个配置站点注册调度任务
            if imported_site_ids:
                from app.repositories.crawler import CrawlSiteRepository
                site_repo = CrawlSiteRepository(crawler_session)

                for site_id in imported_site_ids:
                    site = await site_repo.get_by_id(site_id)
                    if site and site.cron_expression:
                        task = CrawlSiteTask(
                            site_id=site_id,
                            cron_expression=site.cron_expression,
                            run_on_start=settings.CRAWLER_RUN_ON_START,
                        )
                        task_registry.register(task)
                        logger.info("注册配置站点任务", site_id=site_id, cron=site.cron_expression)
            else:
                # 如果没有配置站点，注册默认任务（兼容旧逻辑）
                task_registry.register(CrawlSiteTask())
        
        logger.info("爬虫模块已启用", module="app")

    # 启动调度器（即使没有任务也启动，方便后续动态注册）
    await task_scheduler.start()
    logger.info("任务调度器已启动", module="app", task_count=len(task_registry))

    # 启动 WebSocket 心跳检测
    await heartbeat_manager.start()

    # 运行依赖健康检查
    try:
        import app.core.health_checks  # noqa: F401 注册所有检查函数
        from app.core.health_checks import run_startup_checks
        health_summary = await run_startup_checks()
        logger.info(
            "依赖健康检查完成",
            module="app",
            overall=health_summary["overall"],
            healthy=health_summary["healthy"],
            unhealthy=health_summary["unhealthy"],
        )
    except Exception as e:
        logger.warning("健康检查运行失败", module="app", error=str(e))

    logger.info("应用启动完成", module="app", host=settings.API_HOST, port=settings.API_PORT)

    yield

    logger.info("正在关闭应用...", module="app")

    # 0. 关闭 WebSocket 心跳检测
    await heartbeat_manager.stop()
    logger.debug("WebSocket 心跳检测已关闭", module="app")

    # 1. 关闭任务调度器
    await task_scheduler.stop()
    logger.debug("任务调度器已关闭", module="app")

    # 1. 关闭 Agent 服务（checkpointer 连接）
    await agent_service.close()

    # 2. 关闭 Qdrant 客户端（仅清理已初始化的资源）
    try:
        from app.services.agent.retrieval.product import get_qdrant_client, get_vector_store

        # 检查是否有缓存的实例
        if get_qdrant_client.cache_info().currsize > 0:
            try:
                client = get_qdrant_client()
                client.close()
                logger.debug("Qdrant 客户端已关闭", module="app")
            except Exception:
                pass

        # 清理 LRU 缓存
        get_qdrant_client.cache_clear()
        get_vector_store.cache_clear()
        logger.debug("向量存储缓存已清理", module="app")
    except Exception as e:
        logger.warning("清理 Qdrant 资源时出错", module="app", error=str(e))

    # 3. 关闭数据库引擎
    try:
        from app.core.database import engine
        await engine.dispose()
        logger.debug("主数据库引擎已关闭", module="app")
    except Exception as e:
        logger.warning("关闭主数据库引擎时出错", module="app", error=str(e))

    # 3.1 关闭爬虫数据库 Provider
    if settings.CRAWLER_ENABLED:
        try:
            from app.core.crawler_database import close_crawler_provider
            await close_crawler_provider()
            logger.debug("爬虫数据库 Provider 已关闭", module="app")
        except Exception as e:
            logger.warning("关闭爬虫数据库 Provider 时出错", module="app", error=str(e))

    # 4. 关闭 OpenAI 客户端（仅清理已初始化的资源）
    try:
        from app.core.llm import get_chat_model, get_embeddings

        # 只有在缓存中有实例时才关闭
        if get_embeddings.cache_info().currsize > 0:
            try:
                embeddings = get_embeddings()
                if hasattr(embeddings, 'client') and embeddings.client:
                    await embeddings.client.close()
                if hasattr(embeddings, 'async_client') and embeddings.async_client:
                    await embeddings.async_client.aclose()
                logger.debug("Embeddings 客户端已关闭", module="app")
            except Exception:
                pass

        # 清理 LRU 缓存
        get_embeddings.cache_clear()
        get_chat_model.cache_clear()
        logger.debug("LLM 缓存已清理", module="app")
    except Exception as e:
        logger.warning("关闭 OpenAI 客户端时出错", module="app", error=str(e))

    logger.info("应用已关闭", module="app")


app = FastAPI(
    title="多智能体系统",
    description="基于 LangChain v1.1 的多 Agent 智能系统（商品推荐/FAQ/知识库）",
    version="0.2.0",
    lifespan=lifespan,
)

# CORS 配置
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# 统一异常处理
@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    """处理自定义 AppError 异常"""
    return JSONResponse(
        status_code=exc.status_code,
        content=create_error_response(
            code=exc.code,
            message=exc.error_message,
            data=exc.data,
        ),
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """处理标准 HTTPException，转换为统一格式"""
    # 根据状态码生成 code
    code_map = {
        400: "bad_request",
        401: "unauthorized",
        403: "forbidden",
        404: "not_found",
        405: "method_not_allowed",
        422: "validation_error",
        500: "internal_error",
        503: "service_unavailable",
    }
    code = code_map.get(exc.status_code, f"http_{exc.status_code}")
    message = exc.detail if isinstance(exc.detail, str) else str(exc.detail)

    return JSONResponse(
        status_code=exc.status_code,
        content=create_error_response(
            code=code,
            message=message,
        ),
    )


@app.exception_handler(RagError)
async def rag_error_handler(request: Request, exc: RagError):
    """托管 RAG 使用稳定业务错误状态，不暴露外部服务错误正文。"""
    return JSONResponse(status_code=exc.status, content={"detail": str(exc)})


# 注册路由
app.include_router(admin.router)
app.include_router(agents_router)
app.include_router(knowledge_router)
app.include_router(knowledge_documents_router)
app.include_router(citation_router)
app.include_router(faq_router)
app.include_router(suggested_questions_router)
app.include_router(suggested_question_item_router)
app.include_router(chat.router)
app.include_router(conversations.router)
app.include_router(crawler.router)
app.include_router(support.router)
app.include_router(complaint_approvals.router)
app.include_router(users.router)
app.include_router(ws.router)
app.include_router(scheduler_router)
app.include_router(health_router.router)
app.include_router(system_router.router)
app.include_router(system_config_router.router)
app.include_router(skills_router.router)
app.include_router(quick_setup_router.router)
app.include_router(ocr_router.router)
app.include_router(upload_router.router)
app.include_router(prompts_router.router)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "app.main:app",
        host=settings.API_HOST,
        port=settings.API_PORT,
        reload=True,
    )
