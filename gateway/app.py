"""无状态 FastMCP 网关入口（127.0.0.1:8000/mcp + /health + /v1/servers）。

运行方式：
    .venv\\Scripts\\python.exe -m gateway.app
"""

from __future__ import annotations

import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.dependencies import CurrentContext, CurrentHeaders, Depends
from fastmcp.server.context import Context
from loguru import logger
from pydantic import BeforeValidator
from starlette.requests import Request
from starlette.responses import JSONResponse

from config.database import (
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    ensure_selector_event_loop_on_windows,
)
from config.logging import set_trace_id, setup_logging
from config.server_registry import list_registered_servers, load_mcp_servers_config, sync_servers_to_db
from config.settings import get_settings
from gateway.retriever import ActionFilter, DescribeSection, RequestIdentity
from gateway.service import GatewayService
from scripts.seed_database import ensure_tables


def _coerce_describe_sections(value: Any) -> Any:
    """兼容部分模型将 describe_tool.sections 序列化为 JSON 字符串或逗号分隔字符串。"""
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text.lower() == "null":
        return None
    if text.startswith("[") or text.startswith('"'):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return value
        if isinstance(parsed, str):
            text = parsed.strip()
            return [text] if text else None
        return parsed
    return [part.strip() for part in text.split(",") if part.strip()]


DescribeSectionsParam = Annotated[list[DescribeSection] | None, BeforeValidator(_coerce_describe_sections)]


def _current_identity(headers: dict[str, str] = CurrentHeaders()) -> RequestIdentity:
    """FastMCP 原生依赖：从当前 HTTP Header 提取身份与 trace_id 并绑定日志上下文。"""
    lowered = {k.lower(): v for k, v in headers.items()}
    roles = tuple(r.strip() for r in (lowered.get("x-user-roles") or "common").split(",") if r.strip()) or ("common",)
    trace_id = (lowered.get("x-trace-id") or "").strip() or f"tr_{uuid.uuid4().hex[:12]}"
    set_trace_id(trace_id)
    return RequestIdentity(
        tenant_id=(lowered.get("x-tenant-id") or "default_tenant").strip(),
        user_id=(lowered.get("x-user-id") or "anonymous").strip(),
        user_roles=roles,
        trace_id=trace_id,
    )


def _current_service(ctx: Context = CurrentContext()) -> GatewayService:
    """FastMCP 原生依赖：直接从 lifespan_context 获取网关服务实例。"""
    return ctx.lifespan_context["service"]


def create_gateway_mcp() -> FastMCP:
    """构建无状态 FastMCP 网关实例。"""
    active_service: GatewayService | None = None

    @asynccontextmanager
    async def gateway_lifespan(_server: FastMCP):
        nonlocal active_service
        settings = get_settings()
        setup_logging(settings.log_level)
        servers_cfg = load_mcp_servers_config()

        pool = await create_pg_pool(settings)
        redis_client = await create_redis_client(settings)
        reranker = create_reranker(settings)
        try:
            await ensure_tables(pool, settings.embedding_dim)
            await sync_servers_to_db(pool, servers_cfg)
            active_service = GatewayService(
                pool=pool,
                redis_client=redis_client,
                embeddings=create_embeddings(settings),
                reranker=reranker,
                policy=servers_cfg.gateway,
            )
            logger.info("MCP 无状态网关生命周期初始化完成 (rerank_model={})", settings.rerank_model)
            yield {"service": active_service}
        finally:
            active_service = None
            await reranker.aclose()
            await redis_client.aclose()
            await pool.close()
            logger.info("MCP 无状态网关连接资源已全部释放")

    mcp = FastMCP(
        name="mcp-management-gateway",
        instructions=(
            "面向多来源工具的无状态 MCP 管理网关：对外仅暴露 search_tools、describe_tool、call_tool 三个固定工具。"
            "需要访问外部资料、文件、代码、知识库、日历等能力且尚未获取对应 Schema 时调用 search_tools；"
            "需要完整枚举、示例或约束时调用 describe_tool；最终通过 call_tool 传入纯净业务参数执行。"
        ),
        lifespan=gateway_lifespan,
    )

    @mcp.tool(name="search_tools")
    async def search_tools(
        task: str,
        entity: str,
        action: ActionFilter = "any",
        category: str | None = None,
        identity: RequestIdentity = Depends(_current_identity),
        service: GatewayService = Depends(_current_service),
    ) -> dict[str, Any]:
        """按任务意图检索当前用户权限可见的下游 MCP 工具，经混合召回与交叉重排后按能力域分组返回精简 Schema。
        在需要外部资料、用户资源、媒体处理或系统操作，且当前对话尚未获取目标工具定义时调用；
        打招呼、常识问答或纯文本处理无需调用。

        Args:
            task: 要完成的任务描述（如“读取网页正文”或“检索仓库代码”）
            entity: 操作核心对象（如“网页”、“本地文件”、“代码仓库”、“日历事件”）
            action: 预期动作类型提示，可选 read / write / delete / any（仅作温和排序加权，不做硬过滤）
            category: 可选能力域/主题线索（仅辅助召回与排序，不做硬过滤；不确定时留空，空召回时会返回当前可见的 available_domains）
        """
        return await service.handle_search_tools(
            task=task, entity=entity, action=action, category=category, identity=identity
        )

    @mcp.tool(name="describe_tool")
    async def describe_tool(
        tool_name: str,
        sections: DescribeSectionsParam = None,
        identity: RequestIdentity = Depends(_current_identity),
        service: GatewayService = Depends(_current_service),
    ) -> dict[str, Any]:
        """按需展开指定工具的枚举值、约束说明、完整 JSON Schema 或调用示例（仅在精简 Schema 信息不足时调用）。

        Args:
            tool_name: 目标工具名称
            sections: 需要展开的段落列表，可选 schema / enums / examples / constraints；省略时默认仅返回 enums 与 constraints
        """
        return await service.handle_describe_tool(tool_name=tool_name, sections=sections, identity=identity)

    @mcp.tool(name="call_tool")
    async def call_tool(
        tool_name: str,
        args: dict[str, Any] | str | None = None,
        schema_version: str | None = None,
        identity: RequestIdentity = Depends(_current_identity),
        service: GatewayService = Depends(_current_service),
    ) -> dict[str, Any]:
        """校验业务参数并通过网关注入带外上下文，将调用路由转发至对应下游 MCP 服务执行。

        Args:
            tool_name: 通过 search_tools 召回的目标工具名称
            args: 纯净业务参数 JSON 对象（无参工具可省略；无需填写 tenant_id / user_id / operator_id / trace_id，由网关自动带外透传）
            schema_version: 可选，用于校验工具 Schema 版本一致性
        """
        return await service.handle_call_tool(
            tool_name=tool_name, args=args, schema_version=schema_version, identity=identity
        )

    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> JSONResponse:
        if active_service is None:
            raise RuntimeError("网关基础设施尚未初始化")
        pg_ok, redis_ok, errors = False, False, {}
        try:
            async with active_service.pool.connection() as conn:
                await conn.execute("SELECT 1;")
            pg_ok = True
        except Exception as exc:
            errors["postgres"] = f"{type(exc).__name__}: {exc}"
        try:
            redis_ok = bool(await active_service.redis.ping())
        except Exception as exc:
            errors["redis"] = f"{type(exc).__name__}: {exc}"

        all_ok = pg_ok and redis_ok
        return JSONResponse(
            {
                "status": "ok" if all_ok else "degraded",
                "gateway": "mcp-management-gateway",
                "mode": "stateless_http",
                "dependencies": {"postgres": pg_ok, "redis": redis_ok},
                "errors": errors,
            },
            status_code=200 if all_ok else 503,
        )

    @mcp.custom_route("/v1/servers", methods=["GET"])
    async def list_servers(_request: Request) -> JSONResponse:
        if active_service is None:
            raise RuntimeError("网关基础设施尚未初始化")
        servers = await list_registered_servers(active_service.pool)
        return JSONResponse({"count": len(servers), "servers": servers})

    return mcp


async def serve(host: str | None = None, port: int | None = None) -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    bind_host, bind_port = host or settings.gateway_host, port or settings.gateway_port
    logger.info("启动无状态 MCP 网关: http://{}:{}/mcp (stateless_http=True)", bind_host, bind_port)
    await create_gateway_mcp().run_http_async(
        transport="http", host=bind_host, port=bind_port, path="/mcp", stateless_http=True, show_banner=False
    )


def main() -> None:
    ensure_selector_event_loop_on_windows()
    asyncio.run(serve())


if __name__ == "__main__":
    main()
