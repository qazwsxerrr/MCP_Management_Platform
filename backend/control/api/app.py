"""MCP 管理平台控制面 FastAPI 应用工厂与启动入口（与数据面 FastMCP 网关完全解耦、独立生命周期）。

支持两种控制面运行形态：
1. 完整控制面模式（默认配合 langgraph.json 挂载）：通过 backend/control/api/unified_app.py 托管
   前端静态页、控制面 API (/api/*)、后台下游变更发现与 LangGraph Agent Server (/threads, /runs, /assistants, /ok)；
   不再同进程挂载 FastMCP 数据面网关，停止控制面不影响独立网关继续对外提供 /mcp、/health、/v1/servers；
2. 纯管理 API 独立模式：`.venv\\Scripts\\python.exe -m backend.control.api.app`（默认 127.0.0.1:8005）。
"""

from __future__ import annotations

import argparse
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
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from psycopg_pool import AsyncConnectionPool

from backend.control.api.jobs import GovernanceJobManager, JobConflictError
from backend.control.api.routes_chat import router as chat_router
from backend.control.api.routes_governance import router as governance_router
from backend.control.evaluation.retrieval import EVAL_PATH, EXTRA_CAPTURE_CACHE_PATH, SNAPSHOT_PATH
from backend.control.release import ReleaseConflictError, ReleaseGateBlockedError
from backend.control.sync import DownstreamDiscoveryManager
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
    eval_dataset_path: Path = EVAL_PATH
    downstream_watcher: DownstreamDiscoveryManager | None = None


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
    eval_dataset_path: Path | None = None,
    mount_frontend: bool = False,
    embedded_in_langgraph: bool = False,
    frontend_dist_dir: Path | None = None,
    enable_downstream_watcher: bool = False,
) -> FastAPI:
    """构造独立控制面 FastAPI 应用（绝不合并网关生命周期，日常启动绝不从 YAML 覆盖数据库）。"""

    @asynccontextmanager
    async def web_api_lifespan(app: FastAPI):
        settings = get_settings()
        setup_logging(settings.log_level)
        eff_snapshot_path = snapshot_path or SNAPSHOT_PATH
        eff_extra_cache_path = extra_cache_path or EXTRA_CAPTURE_CACHE_PATH
        eff_eval_dataset_path = eval_dataset_path or EVAL_PATH

        pool = await create_pg_pool(settings)
        redis_client = await create_redis_client(settings)
        embeddings = create_embeddings(settings)
        policy_engine = PolicyEngine(pool, redis_client)
        jobs = GovernanceJobManager()
        watcher: DownstreamDiscoveryManager | None = None
        try:
            await ensure_tables(pool, settings.embedding_dim)
            await policy_engine.start_invalidation_listener()
            if enable_downstream_watcher and settings.downstream_watch_enabled:
                watcher = DownstreamDiscoveryManager(
                    pool=pool,
                    redis_client=redis_client,
                    embeddings=embeddings,
                    jobs=jobs,
                    poll_interval_sec=settings.downstream_watch_poll_interval_sec,
                    initial_delay_sec=2.0,
                )
                await watcher.start()
            app.state.ctx = WebApiContext(
                settings=settings,
                pool=pool,
                redis=redis_client,
                embeddings=embeddings,
                policy_engine=policy_engine,
                jobs=jobs,
                snapshot_path=eff_snapshot_path,
                extra_cache_path=eff_extra_cache_path,
                eval_dataset_path=eff_eval_dataset_path,
                downstream_watcher=watcher,
            )
            logger.info("Web API 控制面与追踪服务初始化完成 (downstream_watcher={})", watcher is not None)
            yield
        finally:
            if watcher is not None:
                await watcher.stop()
            await jobs.shutdown()
            await policy_engine.stop_invalidation_listener()
            await redis_client.aclose()
            await pool.close()
            logger.info("Web API 控制面连接资源已释放")

    app = FastAPI(
        title="MCP Management Platform Control Plane",
        version="0.1.0",
        lifespan=web_api_lifespan,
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

    if mount_frontend:
        _mount_frontend_spa(app, frontend_dist_dir or FRONTEND_DIST_DIR)

    return app


def create_control_app() -> FastAPI:
    """构建供 langgraph.json 挂载的独立控制面应用（控制面 API + 下游发现 + 前端静态工作台，不含数据面网关）。"""
    return create_web_api_app(
        mount_frontend=True,
        embedded_in_langgraph=True,
        enable_downstream_watcher=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="独立启动 MCP 管理平台控制面 API")
    parser.add_argument("--host", default=None, help="监听地址（默认读取 WEB_API_HOST）")
    parser.add_argument("--port", type=int, default=None, help="监听端口（默认读取 WEB_API_PORT）")
    parser.add_argument("--no-watch", action="store_true", help="关闭控制面后台下游变更自动发现")
    args = parser.parse_args()

    ensure_selector_event_loop_on_windows()
    settings = get_settings()
    setup_logging(settings.log_level)
    bind_host = args.host or settings.web_api_host
    bind_port = args.port or settings.web_api_port
    logger.info("启动 MCP 管理平台独立控制面 API: http://{}:{}", bind_host, bind_port)
    config = uvicorn.Config(
        create_web_api_app(enable_downstream_watcher=not args.no_watch),
        host=bind_host,
        port=bind_port,
        log_level=settings.log_level.lower(),
    )
    asyncio.run(uvicorn.Server(config).serve())


if __name__ == "__main__":
    main()
