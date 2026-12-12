"""对话测试台辅助查询路由（身份可见性预览 & PG call_log 三层缓存/耗时追踪；对话流与审批由 LangGraph Agent Server 托管）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from psycopg_pool import AsyncConnectionPool

from backend.control.api.schemas import IdentityPreviewRequest
from backend.core.database import get_runtime_state
from backend.gateway.auth import DEFAULT_TENANT_ID, TEST_USER_PROFILES

router = APIRouter(prefix="/api/chat", tags=["chat"])


def format_call_log_row(row: dict[str, Any]) -> dict[str, Any]:
    """将 PG call_log 单行映射为统一的可观测追踪结构（含三层缓存标签与分段耗时）。"""
    stage = str(row.get("stage") or "")
    rs = row.get("response_summary") if isinstance(row.get("response_summary"), dict) else {}
    req = row.get("request_payload") if isinstance(row.get("request_payload"), dict) else {}
    created_at = row.get("created_at")
    return {
        "call_log_id": int(row["id"]),
        "trace_id": str(row.get("trace_id") or ""),
        "user_id": str(row.get("user_id") or ""),
        "user_roles": list(row.get("user_roles") or []),
        "stage": stage,
        "tool_name": row.get("tool_name"),
        "server_name": row.get("server_name"),
        "status": str(row.get("status") or ""),
        "error_message": row.get("error_message"),
        "latency_ms": float(row.get("latency_ms") or 0.0),
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "cache_layers": {
            "meta_cache_hit": rs.get("meta_cache_hit") if stage in {"describe", "call"} else None,
            "search_cache_hit": rs.get("cache_hit") if stage == "search" else None,
            "result_cache_hit": rs.get("result_cache_hit") if stage == "call" else None,
            "invalidated_tags": list(rs.get("invalidated_tags") or []) if stage == "call" else [],
        },
        "timings_ms": rs.get("timings_ms") if stage == "search" else None,
        "request_payload": req,
        "response_summary": {k: v for k, v in rs.items() if k != "diagnostics"},
        "diagnostics": rs.get("diagnostics") if stage == "search" else None,
    }


async def fetch_call_logs_by_trace(
    pool: AsyncConnectionPool,
    trace_id: str,
    *,
    after_id: int = 0,
) -> list[dict[str, Any]]:
    async with pool.connection() as conn:
        rows = await (
            await conn.execute(
                """
                SELECT id, trace_id, user_id, user_roles, stage, tool_name, server_name,
                       request_payload, response_summary, status, error_message, latency_ms, created_at
                FROM call_log
                WHERE trace_id = %s AND id > %s
                ORDER BY id ASC;
                """,
                (trace_id, after_id),
            )
        ).fetchall()
    return [format_call_log_row(r) for r in rows]


@router.post("/identity/preview")
async def preview_identity(req: IdentityPreviewRequest, request: Request) -> dict[str, Any]:
    """按 user_id 与 roles 计算当前生效版本下的真实可见工具域与工具数。"""
    ctx = request.app.state.ctx
    clean_roles = [r.strip() for r in req.roles if r.strip()] or ["common"]
    user_id = req.user_id.strip() or "u_common"

    state = await get_runtime_state(ctx.pool, ctx.redis)
    active_ver = state.active_index_version
    reg_ver = str(state.registry_version)
    perm_ver = str(state.perm_version)
    effective = await ctx.policy_engine.resolve_permissions(
        user_id=user_id, roles=clean_roles, tenant_id=DEFAULT_TENANT_ID, runtime_state=state
    )

    categories: list[dict[str, Any]] = []
    if effective.visible_tools:
        async with ctx.pool.connection() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT s_idx.category, COUNT(*)::int AS tool_count
                    FROM tool_index_snapshot s_idx
                    JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                    JOIN mcp_server ms ON ms.server_name = t.server_name
                    WHERE s_idx.index_version = %s
                      AND s_idx.change_type <> 'disabled'
                      AND t.is_published = TRUE
                      AND t.is_enabled = TRUE
                      AND ms.is_enabled = TRUE
                      AND s_idx.tool_name = ANY(%s::text[])
                    GROUP BY s_idx.category
                    ORDER BY s_idx.category;
                    """,
                    (active_ver, list(effective.visible_tools)),
                )
            ).fetchall()
        categories = [{"category": str(r["category"]), "tool_count": int(r["tool_count"])} for r in rows]

    return {
        "user_id": user_id,
        "roles": clean_roles,
        "active_index_version": active_ver,
        "registry_version": reg_ver,
        "perm_version": perm_ver,
        "visible_tools_count": sum(c["tool_count"] for c in categories),
        "visible_categories_count": len(categories),
        "visible_tools_hash": effective.visible_tools_hash,
        "categories": categories,
        "role_presets": {
            name: {"user_id": info["user_id"], "roles": list(info["roles"])}
            for name, info in TEST_USER_PROFILES.items()
        },
    }


@router.get("/traces/{trace_id}")
async def get_trace_logs(trace_id: str, request: Request) -> dict[str, Any]:
    ctx = request.app.state.ctx
    steps = await fetch_call_logs_by_trace(ctx.pool, trace_id)
    return {"trace_id": trace_id, "count": len(steps), "steps": steps}
