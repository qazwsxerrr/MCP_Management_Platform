"""无状态 FastMCP 网关入口（127.0.0.1:8000/mcp + /health + /v1/servers）。

运行方式：
    .venv\\Scripts\\python.exe -m backend.gateway.app
"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.dependencies import CurrentAccessToken, CurrentContext, CurrentHeaders, Depends
from fastmcp.server.auth import AccessToken
from fastmcp.server.context import Context
from fastmcp.tools import Tool
from loguru import logger
from pydantic import BeforeValidator
from starlette.requests import Request
from starlette.responses import JSONResponse

from backend.core.database import (
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    ensure_selector_event_loop_on_windows,
)
from backend.core.logging import set_trace_id, setup_logging
from backend.core.server_registry import get_gateway_policy_config
from backend.core.settings import get_settings
from backend.gateway.auth import DEFAULT_TENANT_ID, build_jwt_verifier
from backend.gateway.hot_reload import GatewayRuntimeReloader
from backend.gateway.policy import PolicyEngine
from backend.gateway.retriever import ActionFilter, DescribeSection, RequestIdentity
from backend.gateway.service import GatewayService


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


def _current_identity(
    access_token: AccessToken = CurrentAccessToken(),
    headers: dict[str, str] = CurrentHeaders(),
) -> RequestIdentity:
    """FastMCP 原生依赖：从已验签 JWT 提取可信身份，仅从 Header 读取 trace_id。"""
    claims = access_token.claims or {}
    lowered = {k.lower(): v for k, v in headers.items()}
    roles = tuple(str(r).strip() for r in (claims.get("roles") or []) if str(r).strip())
    trace_id = (lowered.get("x-trace-id") or "").strip() or f"tr_{uuid.uuid4().hex[:12]}"
    set_trace_id(trace_id)
    return RequestIdentity(
        tenant_id=str(claims.get("tenant_id") or DEFAULT_TENANT_ID).strip(),
        user_id=str(claims.get("sub") or access_token.subject or "").strip(),
        user_roles=roles,
        trace_id=trace_id,
        jti=str(claims.get("jti") or "").strip(),
    )


def _current_service(ctx: Context = CurrentContext()) -> GatewayService:
    """FastMCP 原生依赖：直接从 lifespan_context 获取网关服务实例。"""
    return ctx.lifespan_context["service"]


async def search_tools_endpoint(
    task: str,
    entity: str,
    action: ActionFilter = "any",
    category: str | None = None,
    identity: RequestIdentity = Depends(_current_identity),
    service: GatewayService = Depends(_current_service),
) -> dict[str, Any]:
    """按通用任务能力意图检索当前用户权限可见的下游 MCP 工具，经混合召回与交叉重排后按能力域分组返回精简 Schema。
    在需要外部资料、用户资源、媒体处理或系统操作，且当前对话尚未获取目标工具定义时调用；
    打招呼、常识问答或纯文本处理无需调用。

    Args:
        task: 抽象的通用能力动作描述，只描述“做什么类型的操作”（如“读取网页正文”“检索仓库代码”“搜索公开图片”“查看数据表结构”）；必须剥离具体业务参数值（如具体搜索关键词、文件名、网址、地名、人名、服务名、ID、日期数字），只保留核心能力词，具体值留到 call_tool 传入
        entity: 抽象的操作对象类别（如“网页”“本地文件”“代码仓库”“数据表”“日历”“地图地点”），不要填具体实例名称（如不要填“咖啡店”“山间湖泊”“guide.md”“search-api”）
        action: 预期动作类型意图线索，可选 read / write / delete / any（仅作检索重排语义提示，不做硬过滤）
        category: 可选业务域/主题线索（仅辅助召回与排序，不做硬过滤；不确定时留空，空召回时会返回当前可见的 available_categories）
    """
    return await service.handle_search_tools(
        task=task, entity=entity, action=action, category=category, identity=identity
    )


def get_search_tools_openai_tool() -> dict[str, Any]:
    """直接从数据面真实 search_tools 定义导出 OpenAI Function Calling 工具规范（零启动副作用，避免评测漂移）。"""
    tool = Tool.from_function(search_tools_endpoint, name="search_tools")
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description or "",
            "parameters": tool.parameters,
        },
    }


def create_gateway_mcp(
    *,
    reconcile_interval_sec: float | None = None,
    enable_pubsub: bool = True,
) -> FastMCP:
    """构建无状态 FastMCP 网关实例（独立管理 PG/Redis 连接池、本地正式配置视图、推送监听与定期全量核对）。"""
    active_service: GatewayService | None = None
    active_reloader: GatewayRuntimeReloader | None = None

    @asynccontextmanager
    async def gateway_lifespan(_server: FastMCP):
        nonlocal active_service, active_reloader
        settings = get_settings()
        setup_logging(settings.log_level)
        policy_cfg = get_gateway_policy_config()
        eff_reconcile = (
            settings.gateway_reconcile_interval_sec
            if reconcile_interval_sec is None
            else float(reconcile_interval_sec)
        )

        pool = await create_pg_pool(settings)
        redis_client = await create_redis_client(settings)
        reranker = create_reranker(settings)
        policy_engine = PolicyEngine(pool, redis_client)
        reloader: GatewayRuntimeReloader | None = None
        try:
            service = GatewayService(
                pool=pool,
                redis_client=redis_client,
                embeddings=create_embeddings(settings),
                reranker=reranker,
                policy=policy_cfg,
                policy_engine=policy_engine,
                require_published_view=True,
            )
            reloader = GatewayRuntimeReloader(
                pool=pool,
                redis_client=redis_client,
                policy=policy_cfg,
                policy_engine=policy_engine,
                synonyms=service.retriever.synonyms,
                reconcile_interval_sec=eff_reconcile,
                enable_pubsub=enable_pubsub,
            )
            # 独立启动先从 PostgreSQL 校验并装载有效正式快照、确认订阅后再暴露服务
            initial_view = await reloader.start()
            service.attach_view_provider(lambda: reloader.current_view)
            active_service = service
            active_reloader = reloader
            logger.info(
                "MCP 无状态网关生命周期初始化完成 (active={}, reg={}, perm={}, published_tools={}, reconcile={}s, rerank_model={})",
                initial_view.state.active_index_version,
                initial_view.state.registry_version,
                initial_view.state.perm_version,
                len(initial_view.tools),
                eff_reconcile,
                settings.rerank_model,
            )
            yield {"service": active_service, "reloader": active_reloader}
        finally:
            active_service = None
            active_reloader = None
            if reloader is not None:
                await reloader.stop()
            await reranker.aclose()
            await redis_client.aclose()
            await pool.close()
            logger.info("MCP 无状态网关连接资源已全部释放")

    verifier = build_jwt_verifier(
        get_settings(),
        pool_getter=lambda: active_service.pool if active_service is not None else None,
        redis_getter=lambda: active_service.redis if active_service is not None else None,
    )
    mcp = FastMCP(
        name="mcp-management-gateway",
        instructions=(
            "面向多来源工具的无状态 MCP 管理网关：对外仅暴露 search_tools、describe_tool、call_tool 三个固定工具。"
            "需要访问外部资料、文件、代码、知识库、日历等能力且尚未获取对应 Schema 时调用 search_tools；"
            "需要完整枚举、示例或约束时调用 describe_tool；最终通过 call_tool 传入纯净业务参数执行。"
        ),
        auth=verifier,
        lifespan=gateway_lifespan,
    )

    mcp.tool(name="search_tools")(search_tools_endpoint)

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

    @mcp.resource("gateway://tools/approval", mime_type="application/json")
    async def tool_approval_metadata(
        identity: RequestIdentity = Depends(_current_identity),
        service: GatewayService = Depends(_current_service),
    ) -> str:
        """当前身份可见工具的权威审批元数据（server_name / category / require_approval）。"""
        return json.dumps(await service.handle_list_approval_metadata(identity), ensure_ascii=False)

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

        view = active_reloader.current_view if active_reloader is not None else None
        if view is None:
            errors["config"] = "网关尚未装载有效正式配置视图"
        sync_status = active_reloader.sync_channel_status() if active_reloader is not None else {"healthy": False, "last_error": "reloader_uninitialized"}
        sync_ok = bool(sync_status["healthy"])
        if not sync_ok:
            errors["sync_channel"] = sync_status.get("last_error") or "配置同步通道异常"

        all_ok = pg_ok and redis_ok and (view is not None) and sync_ok
        return JSONResponse(
            {
                "status": "ok" if all_ok else "degraded", "gateway": "mcp-management-gateway", "mode": "stateless_http",
                "dependencies": {"postgres": pg_ok, "redis": redis_ok}, "sync_channel": sync_status,
                "runtime_state": view.state.to_dict() if view is not None else None,
                "published_tool_count": len(view.tools) if view is not None else 0, "errors": errors,
            },
            status_code=200 if all_ok else 503,
        )

    @mcp.custom_route("/v1/servers", methods=["GET"])
    async def list_servers(_request: Request) -> JSONResponse:
        if active_service is None or active_reloader is None or active_reloader.current_view is None:
            raise RuntimeError("网关正式配置视图尚未就绪")
        servers = list(active_reloader.current_view.servers.values())
        return JSONResponse({"count": len(servers), "servers": servers})

    return mcp


async def serve(host: str | None = None, port: int | None = None, *, reconcile_interval_sec: float | None = None, enable_pubsub: bool = True) -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    bind_host, bind_port = host or settings.gateway_host, port or settings.gateway_port
    logger.info("启动无状态 MCP 网关: http://{}:{}/mcp (stateless_http=True)", bind_host, bind_port)
    await create_gateway_mcp(reconcile_interval_sec=reconcile_interval_sec, enable_pubsub=enable_pubsub).run_http_async(
        transport="http", host=bind_host, port=bind_port, path="/mcp", stateless_http=True, show_banner=False
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="独立启动无状态 FastMCP 数据面网关")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--reconcile-interval", type=float, default=None)
    parser.add_argument("--no-pubsub", action="store_true")
    args = parser.parse_args()
    ensure_selector_event_loop_on_windows()
    asyncio.run(serve(host=args.host, port=args.port, reconcile_interval_sec=args.reconcile_interval, enable_pubsub=not args.no_pubsub))


if __name__ == "__main__":
    main()
