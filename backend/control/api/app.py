"""MCP 管理平台控制面 FastAPI 应用工厂与启动入口。

支持两种运行形态：
1. 统一平台模式（当前阶段默认）：由 langgraph.json 通过 backend/control/api/unified_app.py 挂载，
   在单个端口（默认 127.0.0.1:8000）同时承载前端静态页、控制面 API (/api/*)、
   LangGraph Agent Server (/threads, /runs, /assistants) 与无状态 FastMCP 网关 (/mcp, /health, /v1/servers)；
2. 独立运行模式：`.venv\\Scripts\\python.exe -m backend.control.api.app`（默认 127.0.0.1:8005，供按需独立调试或单测）。
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import redis.asyncio as aioredis
import uvicorn
from fastapi import FastAPI, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastmcp.utilities.lifespan import combine_lifespans
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from psycopg_pool import AsyncConnectionPool
from starlette.routing import Route

from backend.control.api.jobs import GovernanceJobManager, JobConflictError
from backend.control.api.routes_chat import router as chat_router
from backend.control.api.routes_governance import router as governance_router
from backend.control.evaluation.retrieval import EXTRA_CAPTURE_CACHE_PATH, SNAPSHOT_PATH
from backend.control.release import ReleaseConflictError, ReleaseGateBlockedError
from backend.core.database import (
    PostCommitSyncError,
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    ensure_selector_event_loop_on_windows,
)
from backend.core.logging import setup_logging
from backend.core.schema import ensure_tables
from backend.core.settings import FRONTEND_DIST_DIR, Settings, get_settings
from backend.gateway.policy import PolicyEngine

SPA_PAGE_ROUTES: tuple[str, ...] = (
    "/",
    "/governance",
    "/chat",
    "/tools",
    "/snapshots",
    "/logs",
)


@dataclass
class WebApiContext:
    settings: Settings
    pool: AsyncConnectionPool
    redis: aioredis.Redis
    embeddings: OpenAIEmbeddings
    policy_engine: PolicyEngine
    jobs: GovernanceJobManager
    snapshot_path: Path
    extra_cache_path: Path


def _mount_frontend_spa(app: FastAPI, dist_dir: Path) -> None:
    """将已构建的前端产物 (frontend/dist) 以显式路由托管到当前 FastAPI 应用（不遮蔽 LangGraph 路由）。"""
    resolved = dist_dir.resolve()
    index_html = resolved / "index.html"
    if not index_html.is_file():
        logger.warning(
            "未检测到前端构建产物 {}，跳过静态页托管（请先执行 `cd frontend && npm run build` 或启动 Vite）",
            index_html,
        )
        return

    assets_dir = resolved / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend_assets")

    for entry in resolved.iterdir():
        if entry.is_file() and entry.name != "index.html":
            file_path = entry

            async def _serve_root_asset(_request: Request, _path: Path = file_path) -> FileResponse:
                return FileResponse(_path)

            app.add_api_route(f"/{entry.name}", _serve_root_asset, methods=["GET"], include_in_schema=False)

    async def _serve_spa_index(_request: Request) -> FileResponse:
        return FileResponse(index_html, headers={"Cache-Control": "no-cache"})

    for page_path in SPA_PAGE_ROUTES:
        app.add_api_route(page_path, _serve_spa_index, methods=["GET"], include_in_schema=False)

    logger.info("已挂载前端静态工作台: {} ({} 条显式页面路由)", resolved, len(SPA_PAGE_ROUTES))


def create_web_api_app(
    *,
    snapshot_path: Path | None = None,
    extra_cache_path: Path | None = None,
    mount_gateway: bool = False,
    mount_frontend: bool = False,
    embedded_in_langgraph: bool = False,
    frontend_dist_dir: Path | None = None,
) -> FastAPI:
    """构造控制面 FastAPI 应用（支持独立控制面模式与统一平台挂载模式；日常启动绝不从 YAML 覆盖数据库）。"""

    @asynccontextmanager
    async def web_api_lifespan(app: FastAPI):
        settings = get_settings()
        setup_logging(settings.log_level)
        eff_snapshot_path = snapshot_path or SNAPSHOT_PATH
        eff_extra_cache_path = extra_cache_path or EXTRA_CAPTURE_CACHE_PATH

        pool = await create_pg_pool(settings)
        redis_client = await create_redis_client(settings)
        embeddings = create_embeddings(settings)
        policy_engine = PolicyEngine(pool, redis_client)
        jobs = GovernanceJobManager()
        try:
            await ensure_tables(pool, settings.embedding_dim)
            await policy_engine.start_invalidation_listener()
            app.state.ctx = WebApiContext(
                settings=settings,
                pool=pool,
                redis=redis_client,
                embeddings=embeddings,
                policy_engine=policy_engine,
                jobs=jobs,
                snapshot_path=eff_snapshot_path,
                extra_cache_path=eff_extra_cache_path,
            )
            logger.info("Web API 控制面与追踪服务初始化完成")
            yield
        finally:
            await jobs.shutdown()
            await policy_engine.stop_invalidation_listener()
            await redis_client.aclose()
            await pool.close()
            logger.info("Web API 控制面连接资源已释放")

    gateway_http_app = None
    if mount_gateway:
        from backend.gateway.app import create_gateway_mcp

        gateway_http_app = create_gateway_mcp().http_app(path="/mcp", stateless_http=True)

    app_lifespan = (
        combine_lifespans(web_api_lifespan, gateway_http_app.lifespan)
        if gateway_http_app is not None
        else web_api_lifespan
    )

    app = FastAPI(
        title="MCP Management Platform",
        version="0.1.0",
        lifespan=app_lifespan,
    )

    # 挂载进 LangGraph Agent Server 时由 langgraph.json http.cors 统一提供全局 CORS，避免重复叠加
    if not embedded_in_langgraph:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=[
                "http://localhost:8000",
                "http://127.0.0.1:8000",
                "http://localhost:5173",
                "http://127.0.0.1:5173",
                "http://localhost:4173",
                "http://127.0.0.1:4173",
            ],
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )

    @app.exception_handler(JobConflictError)
    async def _handle_conflict(_request: Request, exc: JobConflictError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error_type": "JobConflictError",
                "message": str(exc),
                "detail": {"running_job_id": exc.running_job_id},
            },
        )

    @app.exception_handler(ReleaseConflictError)
    async def _handle_release_conflict(_request: Request, exc: ReleaseConflictError) -> JSONResponse:
        detail = (
            {"reasons": exc.reasons, "release_id": exc.release_id, "target_version": exc.target_version}
            if isinstance(exc, ReleaseGateBlockedError)
            else None
        )
        return JSONResponse(
            status_code=status.HTTP_409_CONFLICT,
            content={
                "error_type": type(exc).__name__,
                "message": str(exc),
                "detail": detail,
            },
        )

    @app.exception_handler(PostCommitSyncError)
    async def _handle_post_commit_sync_error(_request: Request, exc: PostCommitSyncError) -> JSONResponse:
        logger.error("PostgreSQL 已提交但 Redis 副本同步失败: {}", exc)
        return JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={
                "error_type": "PostCommitSyncError",
                "committed": True,
                "committed_result": exc.committed_result,
                "message": str(exc),
                "detail": exc.committed_result,
            },
        )

    @app.exception_handler(ValueError)
    async def _handle_value_error(request: Request, exc: ValueError) -> JSONResponse:
        if embedded_in_langgraph and not request.url.path.startswith("/api"):
            return JSONResponse(status_code=status.HTTP_400_BAD_REQUEST, content={"detail": str(exc)})
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"error_type": "ValueError", "message": str(exc), "detail": None},
        )

    @app.exception_handler(FileNotFoundError)
    async def _handle_not_found(_request: Request, exc: FileNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={"error_type": "FileNotFoundError", "message": str(exc), "detail": None},
        )

    @app.exception_handler(Exception)
    async def _handle_unhandled(request: Request, exc: Exception) -> JSONResponse:
        if embedded_in_langgraph and not request.url.path.startswith("/api"):
            raise exc
        logger.exception("Web API 未捕获异常: {}: {}", type(exc).__name__, exc)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"error_type": type(exc).__name__, "message": str(exc), "detail": None},
        )

    app.include_router(governance_router)
    app.include_router(chat_router)

    if gateway_http_app is not None:
        # 精确 ASGI 路由挂载：/mcp 零 307 重定向、完整保留 FastMCP JWT 鉴权且不遮蔽 LangGraph 路由
        app.router.routes.extend([
            Route("/mcp", endpoint=gateway_http_app, methods=["GET", "POST", "DELETE", "OPTIONS", "HEAD"]),
            Route("/health", endpoint=gateway_http_app, methods=["GET"]),
            Route("/v1/servers", endpoint=gateway_http_app, methods=["GET"]),
        ])

    if mount_frontend:
        _mount_frontend_spa(app, frontend_dist_dir or FRONTEND_DIST_DIR)

    return app


def create_unified_app() -> FastAPI:
    """构建供 langgraph.json 挂载的统一应用（控制面 API + FastMCP 网关 + 前端静态工作台）。"""
    return create_web_api_app(
        mount_gateway=True,
        mount_frontend=True,
        embedded_in_langgraph=True,
    )


def main() -> None:
    ensure_selector_event_loop_on_windows()
    settings = get_settings()
    setup_logging(settings.log_level)
    logger.info("启动 MCP 管理平台控制面 API: http://{}:{}", settings.web_api_host, settings.web_api_port)
    config = uvicorn.Config(
        create_web_api_app(),
        host=settings.web_api_host,
        port=settings.web_api_port,
        log_level=settings.log_level.lower(),
    )
    asyncio.run(uvicorn.Server(config).serve())


if __name__ == "__main__":
    main()
