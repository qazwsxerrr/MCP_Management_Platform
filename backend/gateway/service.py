"""网关核心编排服务：串联 search_tools / describe_tool / call_tool 并统一落库 call_log。"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import redis.asyncio as aioredis
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from backend.core.server_registry import GatewayPolicyConfig, MCPServerConfig
from backend.gateway.cache import ResultCacheManager
from backend.gateway.policy import PolicyEngine
from backend.gateway.reranker import RerankerClient
from backend.gateway.retriever import ActionFilter, DescribeSection, RequestIdentity, ToolRetriever
from backend.gateway.router import forward_tool_call
from backend.gateway.validator import validate_and_prepare_call

if TYPE_CHECKING:
    from backend.gateway.hot_reload import PublishedConfigView

_INSERT_CALL_LOG_SQL = """
    INSERT INTO call_log (
        trace_id, tenant_id, user_id, user_roles,
        stage, tool_name, server_name,
        request_payload, response_summary,
        status, error_message, latency_ms
    )
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
"""


class GatewayService:
    """无状态网关业务编排核心。"""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool,
        redis_client: aioredis.Redis,
        embeddings: OpenAIEmbeddings,
        reranker: RerankerClient,
        policy: GatewayPolicyConfig,
        policy_engine: PolicyEngine,
        view_provider: Callable[[], PublishedConfigView | None] | None = None,
        require_published_view: bool = False,
    ) -> None:
        self.pool = pool
        self.redis = redis_client
        self.reranker = reranker
        self.policy = policy
        self.policy_engine = policy_engine
        self._view_provider = view_provider
        self.result_cache = ResultCacheManager(redis_client, enabled=policy.enable_result_cache)
        self.retriever = ToolRetriever(
            pool,
            redis_client,
            embeddings,
            reranker,
            policy,
            policy_engine,
            view_provider=view_provider,
            require_published_view=require_published_view,
        )

    def attach_view_provider(self, view_provider: Callable[[], PublishedConfigView | None] | None) -> None:
        self._view_provider = view_provider
        self.retriever.set_view_provider(view_provider)

    async def _log_call(
        self,
        identity: RequestIdentity,
        stage: str,
        start: float,
        *,
        request_payload: dict[str, Any],
        response_summary: dict[str, Any],
        status: str,
        tool_name: str | None = None,
        server_name: str | None = None,
        error_message: str | None = None,
    ) -> None:
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    _INSERT_CALL_LOG_SQL,
                    (
                        identity.trace_id,
                        identity.tenant_id,
                        identity.user_id,
                        list(identity.user_roles),
                        stage,
                        tool_name,
                        server_name,
                        Jsonb(request_payload),
                        Jsonb(response_summary),
                        status,
                        error_message,
                        round((time.perf_counter() - start) * 1000, 2),
                    ),
                )

    async def handle_search_tools(
        self,
        *,
        task: str,
        entity: str,
        action: ActionFilter = "any",
        category: str | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        req = {"task": task, "entity": entity, "action": action, "category": category}
        try:
            exec_res = await self.retriever.search_tools(
                task=task,
                entity=entity,
                action=action,
                category=category,
                identity=identity,
            )
            payload = exec_res.payload
            matched = [i["tool_name"] for items in payload.get("grouped_tools", {}).values() for i in items]
            await self._log_call(
                identity,
                "search",
                start,
                request_payload=req,
                response_summary={
                    "empty_recall": payload.get("empty_recall", False),
                    "total_matched": payload.get("total_matched", 0),
                    "matched_tools": matched,
                    "cache_hit": exec_res.cache_hit,
                    "timings_ms": exec_res.timings_ms,
                    "diagnostics": exec_res.diagnostics,
                },
                status="ok",
            )
            return payload
        except Exception as exc:
            await self._log_call(
                identity,
                "search",
                start,
                request_payload=req,
                response_summary={},
                status="error",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

    async def handle_describe_tool(
        self,
        *,
        tool_name: str,
        sections: list[DescribeSection] | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        result, status, server_name, meta_cache_hit = await self.retriever.describe_tool(
            tool_name=tool_name, sections=sections, identity=identity
        )
        await self._log_call(
            identity,
            "describe",
            start,
            tool_name=tool_name,
            server_name=server_name,
            request_payload={"tool_name": tool_name, "sections": sections},
            response_summary={
                "ok": result.get("ok", False),
                "returned_sections": list(result.get("sections", {}).keys()),
                "meta_cache_hit": meta_cache_hit,
            },
            status=status,
            error_message=None if status == "ok" else result.get("message"),
        )
        return result

    async def handle_call_tool(
        self,
        *,
        tool_name: str,
        args: dict[str, Any] | str | None = None,
        schema_version: str | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        req = {"tool_name": tool_name, "args": args if args is not None else {}, "schema_version": schema_version}

        rec, deny_reason, meta_cache_hit = await self.retriever.get_visible_tool_record(tool_name, identity)
        if rec is None:
            status = deny_reason or "not_found"
            msg = f"工具 {tool_name} 不存在" if status == "not_found" else f"工具 {tool_name} 已被禁用或当前角色无权调用 ({status})"
            await self._log_call(
                identity,
                "call",
                start,
                tool_name=tool_name,
                request_payload=req,
                response_summary={"ok": False, "error_type": status, "meta_cache_hit": meta_cache_hit},
                status=status,
                error_message=msg,
            )
            return {"trace_id": identity.trace_id, "ok": False, "error_type": status, "tool_name": tool_name, "message": msg}

        server_name = rec["server_name"]
        outcome = validate_and_prepare_call(
            tool_name=tool_name,
            input_schema=rec["input_schema"],
            current_schema_version=rec["schema_version"],
            raw_args=args,
            expected_schema_version=schema_version,
            identity=identity,
            stripped_fields=self.policy.stripped_fields,
        )
        if not outcome.valid:
            err = {**(outcome.error_payload or {}), "trace_id": identity.trace_id}
            err_type = str(err.get("error_type", "validation_error"))
            await self._log_call(
                identity,
                "call",
                start,
                tool_name=tool_name,
                server_name=server_name,
                request_payload=req,
                response_summary={
                    "ok": False,
                    "error_type": err_type,
                    "errors": err.get("errors", []),
                    "meta_cache_hit": meta_cache_hit,
                },
                status=err_type,
                error_message=str(err.get("hint") or err_type),
            )
            return err

        # 第③层结果缓存：仅对白名单 cacheable 工具在参数校验后查询
        cacheable_hit_allowed = self.result_cache.is_cacheable(rec)
        result_key: str | None = None
        if cacheable_hit_allowed:
            result_key = self.result_cache.build_key(
                tenant_id=identity.tenant_id,
                user_id=identity.user_id,
                tool_name=tool_name,
                schema_version=rec["schema_version"],
                clean_args=outcome.clean_args,
                server_url=rec["url"],
            )
            hit, cached_data = await self.result_cache.get(result_key)
            if hit:
                logger.info("call_tool 结果缓存命中: tool={} user={}", tool_name, identity.user_id)
                await self._log_call(
                    identity,
                    "call",
                    start,
                    tool_name=tool_name,
                    server_name=server_name,
                    request_payload={
                        "tool_name": tool_name,
                        "clean_args": outcome.clean_args,
                        "stripped_reserved_fields": outcome.stripped_reserved_fields,
                    },
                    response_summary={
                        "ok": True,
                        "meta_cache_hit": meta_cache_hit,
                        "result_cache_hit": True,
                        "invalidated_tags": [],
                        "has_runtime_audit": isinstance(cached_data, dict) and "_runtime_audit" in cached_data,
                    },
                    status="ok",
                )
                return {
                    "trace_id": identity.trace_id,
                    "ok": True,
                    "tool_name": tool_name,
                    "schema_version": rec["schema_version"],
                    "data": cached_data,
                }

        server_cfg = MCPServerConfig(
            server_name=server_name,
            transport=rec["transport"],
            url=rec["url"],
            is_enabled=rec["server_enabled"],
            timeout_sec=float(rec["timeout_sec"]),
        )
        try:
            downstream_data = await forward_tool_call(
                server=server_cfg, tool_name=tool_name, clean_args=outcome.clean_args, meta_context=outcome.meta_context
            )
        except Exception as exc:
            logger.error("下游 MCP 调用失败: server={} tool={} err={}", server_name, tool_name, exc)
            await self._log_call(
                identity,
                "call",
                start,
                tool_name=tool_name,
                server_name=server_name,
                request_payload={"tool_name": tool_name, "clean_args": outcome.clean_args},
                response_summary={"ok": False, "meta_cache_hit": meta_cache_hit, "result_cache_hit": False},
                status="error",
                error_message=f"{type(exc).__name__}: {exc}",
            )
            raise

        invalidated_tags: list[str] = []
        if cacheable_hit_allowed and result_key is not None:
            tag = self.result_cache.extract_entity_tag(
                tenant_id=identity.tenant_id, rec=rec, clean_args=outcome.clean_args
            )
            await self.result_cache.set(
                key=result_key,
                payload=downstream_data,
                ttl_sec=int(rec["cache_ttl_sec"]),
                tag_key=tag[1] if tag else None,
            )
        else:
            invalidated_tags = await self.result_cache.invalidate_entity(
                tenant_id=identity.tenant_id, rec=rec, clean_args=outcome.clean_args
            )

        response: dict[str, Any] = {
            "trace_id": identity.trace_id,
            "ok": True,
            "tool_name": tool_name,
            "schema_version": rec["schema_version"],
            "data": downstream_data,
        }
        try:
            await self._log_call(
                identity,
                "call",
                start,
                tool_name=tool_name,
                server_name=server_name,
                request_payload={
                    "tool_name": tool_name,
                    "clean_args": outcome.clean_args,
                    "stripped_reserved_fields": outcome.stripped_reserved_fields,
                },
                response_summary={
                    "ok": True,
                    "meta_cache_hit": meta_cache_hit,
                    "result_cache_hit": False,
                    "invalidated_tags": invalidated_tags,
                    "has_runtime_audit": isinstance(downstream_data, dict) and "_runtime_audit" in downstream_data,
                },
                status="ok",
            )
        except Exception as log_exc:
            logger.exception(
                "下游调用已成功但写入 call_log 失败（避免误导调用方重试写操作）: server={} tool={} trace={}",
                server_name,
                tool_name,
                identity.trace_id,
            )
            response["audit_log_error"] = f"{type(log_exc).__name__}: {log_exc}"

        return response

    async def handle_list_approval_metadata(self, identity: RequestIdentity) -> dict[str, dict[str, Any]]:
        """返回当前身份在正式版本下可见且启用工具的权威审批元数据（供 Agent 侧 HITL 使用）。"""
        published_view = await self.retriever.resolve_published_view()
        effective = self.policy_engine.resolve_permissions_from_published(
            state=published_view.state,
            enabled_tools=published_view.enabled_tools_for_tenant(identity.tenant_id),
            policies=published_view.policies,
            user_id=identity.user_id,
            roles=identity.user_roles,
            tenant_id=identity.tenant_id,
        )
        if not effective.visible_tools:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for tool_name in sorted(effective.visible_tools):
            rec = published_view.tools.get(tool_name)
            if rec and rec["is_published"] and rec["tool_enabled"] and rec["server_enabled"]:
                out[tool_name] = {
                    "server_name": str(rec["server_name"]),
                    "category": str(rec["category"]),
                    "require_approval": bool(rec["require_approval"]),
                }
        return out
