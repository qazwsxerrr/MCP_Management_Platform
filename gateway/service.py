"""网关核心编排服务：串联 search_tools / describe_tool / call_tool 并统一落库 call_log。"""

from __future__ import annotations

import time
from typing import Any

import redis.asyncio as aioredis
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from config.server_registry import GatewayPolicyConfig, MCPServerConfig
from gateway.retriever import ActionFilter, DescribeSection, RequestIdentity, ToolRetriever
from gateway.router import forward_tool_call
from gateway.validator import validate_and_prepare_call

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
        policy: GatewayPolicyConfig,
    ) -> None:
        self.pool = pool
        self.redis = redis_client
        self.policy = policy
        self.retriever = ToolRetriever(pool, embeddings, policy)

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
        top_k: int | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        req = {"task": task, "entity": entity, "action": action, "category": category, "top_k": top_k}
        try:
            result = await self.retriever.search_tools(
                task=task, entity=entity, action=action, category=category, top_k=top_k, identity=identity
            )
            matched = [i["tool_name"] for items in result.get("grouped_tools", {}).values() for i in items]
            await self._log_call(
                identity, "search", start,
                request_payload=req,
                response_summary={"empty_recall": result.get("empty_recall", False), "total_matched": result.get("total_matched", 0), "matched_tools": matched},
                status="ok",
            )
            return result
        except Exception as exc:
            await self._log_call(
                identity, "search", start,
                request_payload=req, response_summary={}, status="error", error_message=f"{type(exc).__name__}: {exc}",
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
        result, status = await self.retriever.describe_tool(tool_name=tool_name, sections=sections, identity=identity)
        await self._log_call(
            identity, "describe", start,
            tool_name=tool_name,
            server_name=result.get("server_name"),
            request_payload={"tool_name": tool_name, "sections": sections},
            response_summary={"ok": result.get("ok", False), "returned_sections": list(result.get("sections", {}).keys())},
            status=status,
            error_message=None if status == "ok" else result.get("message"),
        )
        return result

    async def handle_call_tool(
        self,
        *,
        tool_name: str,
        args: dict[str, Any] | None = None,
        schema_version: str | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        req = {"tool_name": tool_name, "args": args or {}, "schema_version": schema_version}

        rec, deny_reason = await self.retriever.get_visible_tool_record(tool_name, identity)
        if rec is None:
            status = deny_reason or "not_found"
            msg = f"工具 {tool_name} 不存在" if status == "not_found" else f"工具 {tool_name} 已被禁用或当前角色无权调用 ({status})"
            await self._log_call(
                identity, "call", start,
                tool_name=tool_name, request_payload=req, response_summary={"ok": False, "error_type": status},
                status=status, error_message=msg,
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
                identity, "call", start,
                tool_name=tool_name, server_name=server_name, request_payload=req,
                response_summary={"ok": False, "error_type": err_type, "errors": err.get("errors", [])},
                status=err_type, error_message=str(err.get("hint") or err_type),
            )
            return err

        server_cfg = MCPServerConfig(
            server_name=server_name, transport=rec["transport"], url=rec["url"],
            is_enabled=rec["server_enabled"], timeout_sec=float(rec["timeout_sec"]),
        )
        try:
            downstream_data = await forward_tool_call(
                server=server_cfg, tool_name=tool_name, clean_args=outcome.clean_args, meta_context=outcome.meta_context
            )
            await self._log_call(
                identity, "call", start,
                tool_name=tool_name, server_name=server_name,
                request_payload={"tool_name": tool_name, "clean_args": outcome.clean_args, "stripped_reserved_fields": outcome.stripped_reserved_fields},
                response_summary={"ok": True, "has_runtime_audit": isinstance(downstream_data, dict) and "_runtime_audit" in downstream_data},
                status="ok",
            )
            return {
                "trace_id": identity.trace_id, "ok": True, "tool_name": tool_name,
                "server_name": server_name, "schema_version": rec["schema_version"], "data": downstream_data,
            }
        except Exception as exc:
            logger.error("下游 MCP 调用失败: server={} tool={} err={}", server_name, tool_name, exc)
            await self._log_call(
                identity, "call", start,
                tool_name=tool_name, server_name=server_name,
                request_payload={"tool_name": tool_name, "clean_args": outcome.clean_args},
                response_summary={"ok": False}, status="error", error_message=f"{type(exc).__name__}: {exc}",
            )
            raise
