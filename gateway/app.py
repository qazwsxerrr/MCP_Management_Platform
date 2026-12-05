"""无状态 FastMCP 网关入口（127.0.0.1:8000/mcp + /health + /v1/servers）。

安全边界说明：
- 当前仅监听本机 127.0.0.1，通过 HTTP Header（X-Tenant-Id / X-User-Id / X-User-Roles / X-Trace-Id）
  传递身份与单轮 Trace；生产上线鉴权时切换为 Authorization: Bearer <JWT> 解析。

运行方式：
    .venv\\Scripts\\python.exe -m gateway.app
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers
from loguru import logger
from starlette.requests import Request
from starlette.responses import JSONResponse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.database import (
    create_embedding_client,
    create_pg_pool,
    create_redis_client,
    ensure_selector_event_loop_on_windows,
)
from config.logging import set_trace_id, setup_logging
from config.server_registry import (
    list_registered_servers,
    load_mcp_servers_config,
    sync_servers_to_db,
)
from config.settings import get_settings
from gateway.retriever import RequestIdentity
from gateway.service import GatewayService
from scripts.seed_database import ensure_tables


class _GatewayRuntime:
    """持有网关基础设施连接池与服务编排单例（在 lifespan 内管理启停）。"""

    def __init__(self) -> None:
        self.service: GatewayService | None = None

    def require_service(self) -> GatewayService:
        if self.service is None:
            raise RuntimeError("网关基础设施尚未初始化（lifespan 未启动）")
        return self.service


def _extract_identity_from_headers() -> RequestIdentity:
    """从当前 HTTP 请求头提取身份与 trace_id，并绑定至 loguru contextvars。"""
    headers = get_http_headers(include_all=True)
    lowered = {k.lower(): v for k, v in headers.items()}

    tenant_id = (lowered.get("x-tenant-id") or "default_tenant").strip()
    user_id = (lowered.get("x-user-id") or "anonymous").strip()
    raw_roles = (lowered.get("x-user-roles") or "common").strip()
    roles = tuple(r.strip() for r in raw_roles.split(",") if r.strip()) or ("common",)

    trace_id = (lowered.get("x-trace-id") or "").strip()
    if not trace_id:
        trace_id = f"tr_{uuid.uuid4().hex[:12]}"

    set_trace_id(trace_id)
    return RequestIdentity(
        tenant_id=tenant_id,
        user_id=user_id,
        user_roles=roles,
        trace_id=trace_id,
    )


def create_gateway_mcp() -> FastMCP:
    """构建无状态 FastMCP 网关实例（stateless_http=True 需传给 run_http_async 或 http_app）。"""
    runtime = _GatewayRuntime()

    @asynccontextmanager
    async def gateway_lifespan(_server: FastMCP):
        settings = get_settings()
        setup_logging(settings.log_level)
        servers_cfg = load_mcp_servers_config()

        pool = await create_pg_pool(settings)
        redis_client = await create_redis_client(settings)
        embedding_client = create_embedding_client(settings)
        try:
            await ensure_tables(pool, settings.embedding_dim)
            await sync_servers_to_db(pool, servers_cfg)
            runtime.service = GatewayService(
                pool=pool,
                redis_client=redis_client,
                embedding_client=embedding_client,
                policy=servers_cfg.gateway,
            )
            logger.info("MCP 无状态网关生命周期初始化完成")
            yield {"service": runtime.service}
        finally:
            runtime.service = None
            await embedding_client.aclose()
            await redis_client.aclose()
            await pool.close()
            logger.info("MCP 无状态网关连接资源已全部释放")

    mcp = FastMCP(
        name="mcp-management-gateway",
        instructions=(
            "企业级无状态 MCP 管理网关：对外仅暴露 search_tools、describe_tool、call_tool 三个固定工具。"
            "仅在需要调用企业后端能力且尚未获取对应工具 Schema 时调用 search_tools；"
            "需要完整枚举、示例或约束时调用 describe_tool；最终通过 call_tool 传入纯净业务参数执行。"
        ),
        lifespan=gateway_lifespan,
    )

    @mcp.tool(name="search_tools")
    async def search_tools(
        task: str,
        entity: str,
        action: str = "any",
        category: str | None = None,
        top_k: int | None = None,
    ) -> dict[str, Any]:
        """按业务意图检索当前用户权限可见的下游 MCP 工具，按业务域分组返回精简 Schema。

        Args:
            task: 要完成的业务任务描述（如“查询订单干线物流进度”）
            entity: 操作核心对象（如“订单”、“库存”、“资金账户”）
            action: 动作类型过滤，可选 read / write / delete / any
            category: 可选业务域过滤（不确定时留空；空召回时会返回当前可见的 available_domains）
            top_k: 返回工具数量上限（默认 5，最大 10）
        """
        identity = _extract_identity_from_headers()
        service = runtime.require_service()
        return await service.handle_search_tools(
            task=task,
            entity=entity,
            action=action,
            category=category,
            top_k=top_k,
            identity=identity,
        )

    @mcp.tool(name="describe_tool")
    async def describe_tool(
        tool_name: str,
        sections: list[str] | None = None,
    ) -> dict[str, Any]:
        """按需展开指定工具的完整 JSON Schema、超长枚举值、调用示例或安全约束（非必经步骤）。

        Args:
            tool_name: 目标工具名称
            sections: 需要展开的段落列表，可选 enums / schema / examples / constraints
        """
        identity = _extract_identity_from_headers()
        service = runtime.require_service()
        return await service.handle_describe_tool(
            tool_name=tool_name,
            sections=sections,
            identity=identity,
        )

    @mcp.tool(name="call_tool")
    async def call_tool(
        tool_name: str,
        args: dict[str, Any],
        schema_version: str | None = None,
    ) -> dict[str, Any]:
        """校验业务参数并通过网关注入带外上下文，将调用路由转发至对应下游 MCP 服务执行。

        Args:
            tool_name: 通过 search_tools 召回的目标工具名称
            args: 纯净业务参数字典（无需填写 tenant_id / user_id / trace_id，由网关自动带外透传）
            schema_version: 可选，用于校验工具 Schema 版本一致性
        """
        identity = _extract_identity_from_headers()
        service = runtime.require_service()
        return await service.handle_call_tool(
            tool_name=tool_name,
            args=args,
            schema_version=schema_version,
            identity=identity,
        )

    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> JSONResponse:
        service = runtime.require_service()
        pg_ok = False
        redis_ok = False
        errors: dict[str, str] = {}

        try:
            async with service.pool.connection() as conn:
                async with conn.cursor() as cur:
                    await cur.execute("SELECT 1;")
                    await cur.fetchone()
            pg_ok = True
        except Exception as exc:
            errors["postgres"] = f"{type(exc).__name__}: {exc}"

        try:
            redis_ok = bool(await service.redis.ping())
        except Exception as exc:
            errors["redis"] = f"{type(exc).__name__}: {exc}"

        all_ok = pg_ok and redis_ok
        return JSONResponse(
            {
                "status": "ok" if all_ok else "degraded",
                "gateway": "mcp-management-gateway",
                "mode": "stateless_http",
                "dependencies": {
                    "postgres": pg_ok,
                    "redis": redis_ok,
                },
                "errors": errors,
            },
            status_code=200 if all_ok else 503,
        )

    @mcp.custom_route("/v1/servers", methods=["GET"])
    async def list_servers(_request: Request) -> JSONResponse:
        service = runtime.require_service()
        servers = await list_registered_servers(service.pool)
        return JSONResponse(
            {
                "count": len(servers),
                "servers": servers,
            }
        )

    return mcp


async def serve(host: str | None = None, port: int | None = None) -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    bind_host = host or settings.gateway_host
    bind_port = port or settings.gateway_port
    mcp = create_gateway_mcp()
    logger.info(
        "启动无状态 MCP 网关: http://{}:{}/mcp (stateless_http=True)",
        bind_host,
        bind_port,
    )
    await mcp.run_http_async(
        transport="http",
        host=bind_host,
        port=bind_port,
        path="/mcp",
        stateless_http=True,
        show_banner=False,
    )


def main() -> None:
    ensure_selector_event_loop_on_windows()
    asyncio.run(serve())


if __name__ == "__main__":
    main()
