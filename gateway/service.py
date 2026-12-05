"""网关核心编排服务：串联 search_tools / describe_tool / call_tool 并落库全链路 call_log。"""

from __future__ import annotations

import json
import time
from typing import Any

import redis.asyncio as aioredis
from loguru import logger
from psycopg_pool import AsyncConnectionPool

from config.database import EmbeddingClient
from config.server_registry import GatewayPolicyConfig, MCPServerConfig
from gateway.retriever import RequestIdentity, ToolRetriever
from gateway.router import DownstreamRouter
from gateway.validator import validate_and_prepare_call


class GatewayService:
    """无状态网关业务编排核心。"""

    def __init__(
        self,
        *,
        pool: AsyncConnectionPool,
        redis_client: aioredis.Redis,
        embedding_client: EmbeddingClient,
        policy: GatewayPolicyConfig,
    ) -> None:
        self.pool = pool
        self.redis = redis_client
        self.embedding_client = embedding_client
        self.policy = policy
        self.retriever = ToolRetriever(pool, embedding_client, policy)
        self.router = DownstreamRouter()

    async def write_call_log(
        self,
        *,
        identity: RequestIdentity,
        stage: str,
        tool_name: str | None,
        server_name: str | None,
        request_payload: dict[str, Any],
        response_summary: dict[str, Any],
        status: str,
        error_message: str | None,
        latency_ms: float,
    ) -> None:
        """将 search / describe / call 全链路记录真实落库至 PostgreSQL call_log 表。"""
        sql = """
            INSERT INTO call_log (
                trace_id, tenant_id, user_id, user_roles,
                stage, tool_name, server_name,
                request_payload, response_summary,
                status, error_message, latency_ms
            )
            VALUES (
                %s, %s, %s, %s,
                %s, %s, %s,
                %s::jsonb, %s::jsonb,
                %s, %s, %s
            );
        """
        async with self.pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    await cur.execute(
                        sql,
                        (
                            identity.trace_id,
                            identity.tenant_id,
                            identity.user_id,
                            list(identity.user_roles),
                            stage,
                            tool_name,
                            server_name,
                            json.dumps(request_payload, ensure_ascii=False, default=str),
                            json.dumps(response_summary, ensure_ascii=False, default=str),
                            status,
                            error_message,
                            round(latency_ms, 2),
                        ),
                    )

    async def handle_search_tools(
        self,
        *,
        task: str,
        entity: str,
        action: str = "any",
        category: str | None = None,
        top_k: int | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        req_payload = {
            "task": task,
            "entity": entity,
            "action": action,
            "category": category,
            "top_k": top_k,
        }
        try:
            result = await self.retriever.search_tools(
                task=task,
                entity=entity,
                action=action,
                category=category,
                top_k=top_k,
                identity=identity,
            )
            matched_tools = [
                item["tool_name"]
                for items in result.get("grouped_tools", {}).values()
                for item in items
            ]
            await self.write_call_log(
                identity=identity,
                stage="search",
                tool_name=None,
                server_name=None,
                request_payload=req_payload,
                response_summary={
                    "empty_recall": result.get("empty_recall", False),
                    "total_matched": result.get("total_matched", 0),
                    "matched_tools": matched_tools,
                },
                status="ok",
                error_message=None,
                latency_ms=(time.perf_counter() - start) * 1000,
            )
            return result
        except Exception as exc:
            await self.write_call_log(
                identity=identity,
                stage="search",
                tool_name=None,
                server_name=None,
                request_payload=req_payload,
                response_summary={},
                status="error",
                error_message=f"{type(exc).__name__}: {exc}",
                latency_ms=(time.perf_counter() - start) * 1000,
            )
            raise

    async def handle_describe_tool(
        self,
        *,
        tool_name: str,
        sections: list[str] | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        start = time.perf_counter()
        req_payload = {"tool_name": tool_name, "sections": sections}
        result, status = await self.retriever.describe_tool(
            tool_name=tool_name,
            sections=sections,
            identity=identity,
        )
        await self.write_call_log(
            identity=identity,
            stage="describe",
            tool_name=tool_name,
            server_name=result.get("server_name"),
            request_payload=req_payload,
            response_summary={
                "ok": result.get("ok", False),
                "returned_sections": list(result.get("sections", {}).keys()),
            },
            status=status,
            error_message=None if status == "ok" else result.get("message"),
            latency_ms=(time.perf_counter() - start) * 1000,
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
        req_payload = {
            "tool_name": tool_name,
            "args": args or {},
            "schema_version": schema_version,
        }

        # 1. 可见性与启用状态校验（防止模型绕过 search_tools 直接幻觉调用无权或已下线工具）
        rec, deny_reason = await self.retriever.get_visible_tool_record(tool_name, identity)
        if rec is None:
            status = deny_reason or "not_found"
            err_msg = (
                f"工具 {tool_name} 不存在"
                if status == "not_found"
                else f"工具 {tool_name} 已被禁用或当前角色无权调用 ({status})"
            )
            resp = {
                "trace_id": identity.trace_id,
                "ok": False,
                "error_type": status,
                "tool_name": tool_name,
                "message": err_msg,
            }
            await self.write_call_log(
                identity=identity,
                stage="call",
                tool_name=tool_name,
                server_name=None,
                request_payload=req_payload,
                response_summary={"ok": False, "error_type": status},
                status=status,
                error_message=err_msg,
                latency_ms=(time.perf_counter() - start) * 1000,
            )
            return resp

        server_name = rec["server_name"]

        # 2. 参数 2020-12 Schema 校验 + 保留字段净化 + 带外 _meta 构造
        outcome = validate_and_prepare_call(
            tool_name=tool_name,
            input_schema=rec["input_schema"],
            current_schema_version=rec["schema_version"],
            raw_args=args,
            expected_schema_version=schema_version,
            identity=identity,
        )
        if not outcome.valid:
            err_payload = dict(outcome.error_payload or {})
            err_payload["trace_id"] = identity.trace_id
            err_type = str(err_payload.get("error_type", "validation_error"))
            await self.write_call_log(
                identity=identity,
                stage="call",
                tool_name=tool_name,
                server_name=server_name,
                request_payload=req_payload,
                response_summary={
                    "ok": False,
                    "error_type": err_type,
                    "errors": err_payload.get("errors", []),
                },
                status=err_type,
                error_message=str(err_payload.get("hint") or err_type),
                latency_ms=(time.perf_counter() - start) * 1000,
            )
            return err_payload

        # 3. 按注册表真实转发至下游 MCP 服务
        server_cfg = MCPServerConfig(
            server_name=server_name,
            transport=rec["transport"],
            url=rec["url"],
            is_enabled=rec["server_enabled"],
            timeout_sec=float(rec["timeout_sec"]),
        )
        try:
            downstream_data = await self.router.forward_call(
                server=server_cfg,
                tool_name=tool_name,
                clean_args=outcome.clean_args,
                meta_context=outcome.meta_context,
            )
            elapsed_ms = (time.perf_counter() - start) * 1000
            response = {
                "trace_id": identity.trace_id,
                "ok": True,
                "tool_name": tool_name,
                "server_name": server_name,
                "schema_version": rec["schema_version"],
                "data": downstream_data,
            }
            await self.write_call_log(
                identity=identity,
                stage="call",
                tool_name=tool_name,
                server_name=server_name,
                request_payload={
                    "tool_name": tool_name,
                    "clean_args": outcome.clean_args,
                    "stripped_reserved_fields": outcome.stripped_reserved_fields,
                },
                response_summary={
                    "ok": True,
                    "has_runtime_audit": isinstance(downstream_data, dict)
                    and "_runtime_audit" in downstream_data,
                },
                status="ok",
                error_message=None,
                latency_ms=elapsed_ms,
            )
            return response
        except Exception as exc:
            elapsed_ms = (time.perf_counter() - start) * 1000
            logger.error("下游 MCP 调用失败: server={} tool={} err={}", server_name, tool_name, exc)
            await self.write_call_log(
                identity=identity,
                stage="call",
                tool_name=tool_name,
                server_name=server_name,
                request_payload={"tool_name": tool_name, "clean_args": outcome.clean_args},
                response_summary={"ok": False},
                status="error",
                error_message=f"{type(exc).__name__}: {exc}",
                latency_ms=elapsed_ms,
            )
            raise
