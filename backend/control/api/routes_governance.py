"""MCP 导入与热更新治理台路由（系统状态、服务/工具/快照、评测集与基线、步骤 ①~⑤、运行日志）。"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent

from backend.control.api.jobs import EventEmitFn, GovernanceJob, JobConflictError
from backend.control.api.routes_chat import format_call_log_row
from backend.control.api.schemas import (
    BaselineRefreshRequest,
    EvalSetSaveRequest,
    GateRequest,
    OverrideRequest,
    PromoteRequest,
    ReleaseEvalCasesUpdateRequest,
    RollbackRequest,
    ServerUpsertRequest,
    SetToolApprovalRequest,
    SyncRequest,
    ToggleToolRequest,
)
from backend.control.evaluation.retrieval import run_formal_baseline_eval, run_release_gate
from backend.control.registry import (
    delete_server_in_db,
    set_tool_require_approval,
    toggle_tool_enabled,
    upsert_server_in_db,
)
from backend.control.release import promote_index_version, rollback_index_version
from backend.control.release_store import (
    create_release_batch,
    find_release_by_candidate,
    get_release_batch_detail,
    list_formal_baselines,
    list_release_batches,
    update_release_eval_cases,
)
from backend.control.snapshot import stage_description_override
from backend.control.sync import stage_server_sync
from backend.core.database import (
    read_runtime_state_from_pg,
    read_runtime_state_from_redis,
)
from backend.core.server_registry import MCPServerConfig, get_server_by_name, list_registered_servers
from backend.core.settings import MOCK_FIXTURES_DIR, PROJECT_ROOT

router = APIRouter(prefix="/api", tags=["governance"])

_SAFE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$")
_CACHE_DIR = (PROJECT_ROOT / ".cache").resolve()
_DATA_DIR = MOCK_FIXTURES_DIR.resolve()
_EVAL_SETS_DIR = (_CACHE_DIR / "eval_sets").resolve()
_BASELINES_DIR = (_CACHE_DIR / "baselines").resolve()


def _get_state(request: Request) -> Any:
    return request.app.state.ctx


def _sanitize_stem(raw_name: str, *, field_label: str = "name") -> str:
    stem = raw_name.strip()
    if stem.endswith(".json"):
        stem = stem[:-5]
    if not stem or "/" in stem or "\\" in stem or ".." in stem or not _SAFE_NAME_RE.match(stem):
        raise ValueError(f"{field_label} 格式非法（禁止路径穿越与特殊字符）: {raw_name}")
    return stem


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _resolve_readable_file(raw_path: str) -> Path:
    candidate = Path(raw_path.strip())
    if not candidate.is_absolute():
        candidate = PROJECT_ROOT / candidate
    resolved = candidate.resolve()
    if not (_is_within(resolved, _CACHE_DIR) or _is_within(resolved, _DATA_DIR)):
        raise ValueError(f"仅允许读取 .cache/ 或 mock_fleet/fixtures/ 目录下的文件: {raw_path}")
    if not resolved.exists() or not resolved.is_file():
        raise FileNotFoundError(f"文件不存在: {raw_path}")
    return resolved


def _resolve_eval_set_file(name: str, *, must_exist: bool = True) -> tuple[str, Path]:
    stem = _sanitize_stem(name, field_label="eval_set_name")
    path = (_EVAL_SETS_DIR / f"{stem}.json").resolve()
    if must_exist and not path.exists():
        raise FileNotFoundError(f"未找到评测集: {name}")
    return stem, path


def _to_rel_display(path: Path) -> str:
    try:
        return path.resolve().relative_to(PROJECT_ROOT).as_posix()
    except ValueError:
        return str(path)


def _gateway_health_url(mcp_url: str) -> str:
    stripped = mcp_url.rstrip("/")
    if stripped.endswith("/mcp"):
        return stripped[:-4] + "/health"
    return stripped + "/health"


def _require_job(job_id: str, request: Request) -> GovernanceJob:
    job = _get_state(request).jobs.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"未找到任务: {job_id}")
    return job


# -------------------- 系统状态、服务、工具、快照 --------------------


@router.get("/health")
async def control_health(request: Request) -> JSONResponse:
    """控制面自身健康检查（不依赖数据面网关存活）。"""
    ctx, errors = _get_state(request), {}
    pg_ok = redis_ok = False
    try:
        async with ctx.pool.connection() as conn:
            await conn.execute("SELECT 1;")
        pg_ok = True
    except Exception as exc:
        errors["postgres"] = f"{type(exc).__name__}: {exc}"
    try:
        redis_ok = bool(await ctx.redis.ping())
    except Exception as exc:
        errors["redis"] = f"{type(exc).__name__}: {exc}"
    ok = pg_ok and redis_ok
    return JSONResponse({"status": "ok" if ok else "degraded", "plane": "control", "dependencies": {"postgres": pg_ok, "redis": redis_ok}, "downstream_watcher_running": bool(ctx.downstream_watcher and ctx.downstream_watcher.running), "errors": errors}, status_code=200 if ok else 503)


@router.get("/system/status")
async def system_status(request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    pg_ok, redis_ok, gw_ok = False, False, False
    errors: dict[str, str] = {}

    active_ver: str | None = None
    prev_ver: str | None = None
    reg_ver: str | None = None
    perm_ver: str | None = None
    pg_state = None

    try:
        async with ctx.pool.connection() as conn:
            await conn.execute("SELECT 1;")
        pg_ok = True
        try:
            pg_state = await read_runtime_state_from_pg(ctx.pool)
            active_ver = pg_state.active_index_version
            prev_ver = pg_state.prev_index_version
            reg_ver = str(pg_state.registry_version)
            perm_ver = str(pg_state.perm_version)
        except RuntimeError as exc:
            errors["active_index_version"] = str(exc)
    except Exception as exc:
        errors["postgres"] = f"{type(exc).__name__}: {exc}"

    redis_state = None
    mirror_in_sync = False
    try:
        redis_ok = bool(await ctx.redis.ping())
        if redis_ok:
            redis_state = await read_runtime_state_from_redis(ctx.redis)
            if pg_ok and pg_state is not None:
                if redis_state is None:
                    errors["redis_mirror"] = "Redis 运行版本副本缺失或损坏，与 PostgreSQL 权威状态不一致"
                elif redis_state != pg_state:
                    errors["redis_mirror"] = (
                        f"Redis 副本与 PostgreSQL 权威状态不一致: "
                        f"PG(active={pg_state.active_index_version}, reg={pg_state.registry_version}, perm={pg_state.perm_version}) != "
                        f"Redis(active={redis_state.active_index_version}, reg={redis_state.registry_version}, perm={redis_state.perm_version})"
                    )
                else:
                    mirror_in_sync = True
    except Exception as exc:
        errors["redis"] = f"{type(exc).__name__}: {exc}"

    gw_health = _gateway_health_url(ctx.settings.gateway_mcp_url)
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            resp = await client.get(gw_health)
            gw_ok = resp.status_code == 200
            if not gw_ok:
                errors["gateway"] = f"HTTP {resp.status_code}"
    except Exception as exc:
        errors["gateway"] = f"{type(exc).__name__}: {exc}"

    return {
        "status": "ok" if (pg_ok and redis_ok and mirror_in_sync) else "degraded",
        "active_index_version": active_ver,
        "prev_index_version": prev_ver,
        "registry_version": reg_ver,
        "perm_version": perm_ver,
        "mirror_in_sync": mirror_in_sync,
        "redis_mirror": redis_state.to_dict() if redis_state is not None else None,
        "dependencies": {"postgres": pg_ok, "redis": redis_ok, "gateway": gw_ok},
        "errors": errors,
        "models": {
            "llm_model": ctx.settings.llm_model,
            "fallback_llm_model": ctx.settings.fallback_llm_model or None,
            "embedding_model": ctx.settings.embedding_model,
            "rerank_model": ctx.settings.rerank_model,
        },
        "snapshot_ready": ctx.snapshot_path.exists(),
        "snapshot_path": _to_rel_display(ctx.snapshot_path),
        "gateway_mcp_url": ctx.settings.gateway_mcp_url,
        "downstream_watcher_running": bool(ctx.downstream_watcher and ctx.downstream_watcher.running),
    }


@router.get("/servers")
async def get_servers(request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    servers = await list_registered_servers(ctx.pool)
    state = await read_runtime_state_from_pg(ctx.pool)
    return {
        "count": len(servers),
        "active_index_version": state.active_index_version,
        "registry_version": str(state.registry_version),
        "perm_version": str(state.perm_version),
        "servers": servers,
    }


@router.put("/servers/{server_name}")
async def upsert_server(server_name: str, req: ServerUpsertRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    cfg = MCPServerConfig(
        server_name=server_name,
        display_name=req.display_name,
        transport=req.transport,
        url=req.url,
        is_enabled=req.is_enabled,
        timeout_sec=req.timeout_sec,
        description=req.description,
    )
    saved = await upsert_server_in_db(ctx.pool, cfg, redis_client=ctx.redis)
    return {"server": saved.model_dump(mode="json")}


@router.delete("/servers/{server_name}")
async def delete_server(server_name: str, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    return await delete_server_in_db(ctx.pool, server_name, redis_client=ctx.redis)


def _policy_roles_sql(table_alias: str) -> str:
    return (
        "COALESCE(("
        "SELECT ARRAY_AGG(p.subject_id ORDER BY p.subject_id) FROM policy p "
        f"WHERE p.subject_type = 'role' AND p.effect = 'allow' AND p.tool_name = {table_alias}.tool_name"
        "), ARRAY['admin']::TEXT[])"
    )


@router.get("/tools")
async def list_tools(
    request: Request,
    server_name: str | None = Query(default=None),
    category: str | None = Query(default=None),
    require_approval: bool | None = Query(default=None),
    is_enabled: bool | None = Query(default=None),
    search: str | None = Query(default=None),
    index_version: str | None = Query(default=None),
) -> dict[str, Any]:
    ctx = _get_state(request)
    clauses: list[str] = []
    params: list[Any] = []

    if index_version and index_version.strip():
        target_ver = index_version.strip()
        clauses.append("s.index_version = %s")
        params.append(target_ver)
        base_sql = f"""
            SELECT s.tool_name, s.server_name, s.category,
                   CASE WHEN t.first_published_at IS NOT NULL THEN t.require_approval ELSE s.require_approval END AS require_approval,
                   s.description, s.description_override, s.effective_description,
                   s.raw_description, s.schema_version,
                   CASE
                       WHEN s.change_type = 'disabled' THEN FALSE
                       WHEN t.first_published_at IS NOT NULL THEN t.is_enabled
                       ELSE s.is_enabled
                   END AS is_enabled,
                   COALESCE(t.is_published, FALSE) AS is_published,
                   CASE WHEN t.first_published_at IS NOT NULL THEN {_policy_roles_sql('s')} ELSE s.target_roles END AS roles,
                   s.change_type,
                   CASE WHEN t.first_published_at IS NOT NULL THEN t.cache_scope ELSE s.cache_scope END AS cache_scope,
                   CASE WHEN t.first_published_at IS NOT NULL THEN t.cacheable ELSE s.cacheable END AS cacheable,
                   CASE WHEN t.first_published_at IS NOT NULL THEN t.cache_ttl_sec ELSE s.cache_ttl_sec END AS cache_ttl_sec,
                   s.created_at AS updated_at
            FROM tool_index_snapshot s
            LEFT JOIN tool_registry t ON t.tool_name = s.tool_name
        """
        col_prefix = "s."
        approval_expr = "CASE WHEN t.first_published_at IS NOT NULL THEN t.require_approval ELSE s.require_approval END"
        enabled_expr = "CASE WHEN s.change_type = 'disabled' THEN FALSE WHEN t.first_published_at IS NOT NULL THEN t.is_enabled ELSE s.is_enabled END"
    else:
        target_ver = None
        base_sql = f"""
            SELECT t.tool_name, t.server_name, t.category, t.require_approval,
                   t.description, t.description_override,
                   COALESCE(NULLIF(BTRIM(t.description_override), ''), t.description) AS effective_description,
                   t.raw_description, t.schema_version, t.is_enabled, t.is_published,
                   {_policy_roles_sql('t')} AS roles,
                   NULL::text AS change_type, t.cache_scope, t.cacheable, t.cache_ttl_sec, t.updated_at
            FROM tool_registry t
        """
        col_prefix = "t."
        approval_expr = "t.require_approval"
        enabled_expr = "t.is_enabled"

    if server_name:
        clauses.append(f"{col_prefix}server_name = %s")
        params.append(server_name.strip())
    if category:
        clauses.append(f"{col_prefix}category = %s")
        params.append(category.strip())
    if require_approval is not None:
        clauses.append(f"{approval_expr} = %s")
        params.append(require_approval)
    if is_enabled is not None:
        clauses.append(f"{enabled_expr} = %s")
        params.append(is_enabled)
    if search and search.strip():
        kw = f"%{search.strip()}%"
        clauses.append(
            f"({col_prefix}tool_name ILIKE %s OR {col_prefix}description ILIKE %s OR COALESCE({col_prefix}description_override, '') ILIKE %s)"
        )
        params.extend([kw, kw, kw])

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"{base_sql}{where_sql} ORDER BY {col_prefix}server_name, {col_prefix}category, {col_prefix}tool_name;"
    async with ctx.pool.connection() as conn:
        rows = await (await conn.execute(sql, tuple(params))).fetchall()

    items = [
        {
            **r,
            "updated_at": r["updated_at"].isoformat() if hasattr(r.get("updated_at"), "isoformat") else r.get("updated_at"),
        }
        for r in rows
    ]
    return {"index_version": target_ver, "count": len(items), "tools": items}


@router.get("/tools/{tool_name}")
async def get_tool_detail(
    tool_name: str,
    request: Request,
    index_version: str | None = Query(default=None),
) -> dict[str, Any]:
    ctx = _get_state(request)
    async with ctx.pool.connection() as conn:
        if index_version and index_version.strip():
            row = await (
                await conn.execute(
                    f"""
                    SELECT s.index_version, s.tool_name, s.server_name, s.category,
                           CASE WHEN t.first_published_at IS NOT NULL THEN t.require_approval ELSE s.require_approval END AS require_approval,
                           s.description, s.description_override, s.effective_description,
                           s.raw_description, s.raw_schema_hash, s.input_schema, s.schema_hash, s.schema_version,
                           s.examples, s.constraints,
                           CASE WHEN t.first_published_at IS NOT NULL THEN {_policy_roles_sql('s')} ELSE s.target_roles END AS roles,
                           CASE
                               WHEN s.change_type = 'disabled' THEN FALSE
                               WHEN t.first_published_at IS NOT NULL THEN t.is_enabled
                               ELSE s.is_enabled
                           END AS is_enabled,
                           COALESCE(t.is_published, FALSE) AS is_published,
                           s.change_type,
                           CASE WHEN t.first_published_at IS NOT NULL THEN t.cache_scope ELSE s.cache_scope END AS cache_scope,
                           CASE WHEN t.first_published_at IS NOT NULL THEN t.cacheable ELSE s.cacheable END AS cacheable,
                           CASE WHEN t.first_published_at IS NOT NULL THEN t.cache_ttl_sec ELSE s.cache_ttl_sec END AS cache_ttl_sec,
                           CASE WHEN t.first_published_at IS NOT NULL THEN t.cache_entity_type ELSE s.cache_entity_type END AS cache_entity_type,
                           CASE WHEN t.first_published_at IS NOT NULL THEN t.cache_entity_arg ELSE s.cache_entity_arg END AS cache_entity_arg,
                           s.embedding_model, s.content_hash, s.created_at AS updated_at
                    FROM tool_index_snapshot s
                    LEFT JOIN tool_registry t ON t.tool_name = s.tool_name
                    WHERE s.index_version = %s AND s.tool_name = %s;
                    """,
                    (index_version.strip(), tool_name),
                )
            ).fetchone()
        else:
            row = await (
                await conn.execute(
                    f"""
                    SELECT NULL::text AS index_version, t.tool_name, t.server_name, t.category, t.require_approval,
                           t.description, t.description_override,
                           COALESCE(NULLIF(BTRIM(t.description_override), ''), t.description) AS effective_description,
                           t.raw_description, t.raw_schema_hash, t.input_schema, t.schema_hash, t.schema_version,
                           t.examples, t.constraints, {_policy_roles_sql('t')} AS roles,
                           t.is_enabled, t.is_published, NULL::text AS change_type,
                           t.cache_scope, t.cacheable, t.cache_ttl_sec, t.cache_entity_type, t.cache_entity_arg,
                           NULL::text AS embedding_model, t.content_hash, t.updated_at
                    FROM tool_registry t
                    WHERE t.tool_name = %s;
                    """,
                    (tool_name,),
                )
            ).fetchone()
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"未找到工具: {tool_name}")
    return {
        **row,
        "updated_at": row["updated_at"].isoformat() if hasattr(row.get("updated_at"), "isoformat") else row.get("updated_at"),
    }


@router.get("/snapshots")
async def list_snapshots(request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    state = await read_runtime_state_from_pg(ctx.pool)
    active_ver = state.active_index_version
    prev_ver = state.prev_index_version
    async with ctx.pool.connection() as conn:
        rows = await (
            await conn.execute(
                """
                SELECT s.index_version,
                       MAX(s.created_at) AS created_at,
                       COUNT(*)::int AS total_tools,
                       COUNT(*) FILTER (WHERE s.change_type <> 'disabled' AND s.is_enabled)::int AS enabled_tools,
                       COUNT(*) FILTER (WHERE s.change_type = 'added')::int AS added_count,
                       COUNT(*) FILTER (WHERE s.change_type IN ('updated', 'override_updated'))::int AS updated_count,
                       COUNT(*) FILTER (WHERE s.change_type = 'disabled')::int AS disabled_count,
                       MAX(s.base_index_version) AS base_index_version,
                       ARRAY_AGG(DISTINCT s.server_name ORDER BY s.server_name) AS servers,
                       (p.index_version IS NOT NULL) AS is_published,
                       p.release_id AS published_release_id,
                       p.baseline_eval_run_id AS baseline_eval_run_id,
                       EXISTS (
                           SELECT 1 FROM release_batch rb
                           WHERE rb.current_candidate_version = s.index_version
                             AND rb.status IN ('syncing', 'staged')
                       ) AS is_pending_candidate
                FROM tool_index_snapshot s
                LEFT JOIN published_index_version p ON p.index_version = s.index_version
                GROUP BY s.index_version, p.index_version, p.release_id, p.baseline_eval_run_id
                ORDER BY MAX(s.created_at) DESC;
                """
            )
        ).fetchall()
    snapshots = [
        {
            **r,
            "created_at": r["created_at"].isoformat() if hasattr(r.get("created_at"), "isoformat") else r.get("created_at"),
            "is_active": r["index_version"] == active_ver,
            "is_previous": r["index_version"] == prev_ver,
            "is_published": bool(r["is_published"]),
            "has_baseline": bool(r.get("baseline_eval_run_id")),
            "is_pending_candidate": bool(r.get("is_pending_candidate")),
        }
        for r in rows
    ]
    return {
        "active_index_version": active_ver,
        "prev_index_version": prev_ver,
        "count": len(snapshots),
        "snapshots": snapshots,
    }


@router.delete("/snapshots/{index_version}")
async def delete_snapshot(index_version: str, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    target = index_version.strip()
    async with ctx.pool.connection() as conn:
        async with conn.transaction():
            state = await read_runtime_state_from_pg(ctx.pool, conn=conn, for_update=True)
            if target == state.active_index_version:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="不能删除当前线上运行中的版本快照")
            if state.prev_index_version and target == state.prev_index_version:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="不能删除上一正式回滚版本快照")
            pub_row = await (
                await conn.execute(
                    "SELECT index_version FROM published_index_version WHERE index_version = %s;",
                    (target,),
                )
            ).fetchone()
            if pub_row is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="不能删除曾正式发布的可回滚历史快照",
                )
            pending_rel = await (
                await conn.execute(
                    "SELECT release_id FROM release_batch WHERE current_candidate_version = %s AND status IN ('syncing', 'staged') LIMIT 1;",
                    (target,),
                )
            ).fetchone()
            if pending_rel is not None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"不能删除待处理发布批次 ({pending_rel['release_id']}) 的当前候选快照",
                )
            cur = await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (target,))
            deleted_rows = int(cur.rowcount or 0)
    if deleted_rows == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"未找到快照版本: {target}")
    return {"index_version": target, "deleted_rows": deleted_rows, "deleted": True}


# -------------------- Release 发布批次 --------------------


@router.get("/releases")
async def get_releases(
    request: Request,
    limit: int = Query(default=30, ge=1, le=200),
    server_name: str | None = Query(default=None),
) -> dict[str, Any]:
    ctx = _get_state(request)
    state = await read_runtime_state_from_pg(ctx.pool)
    releases = await list_release_batches(
        ctx.pool,
        limit=limit,
        server_name=server_name,
        running_job_ids=ctx.jobs.running_job_ids(),
        settings=ctx.settings,
    )
    return {"active_index_version": state.active_index_version, "count": len(releases), "releases": releases}


@router.get("/releases/{release_id}")
async def get_release_detail(release_id: str, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    detail = await get_release_batch_detail(
        ctx.pool, release_id.strip(), running_job_ids=ctx.jobs.running_job_ids(), settings=ctx.settings
    )
    if detail is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"未找到发布批次: {release_id}")
    return detail


@router.put("/releases/{release_id}/eval-cases")
async def save_release_eval_cases(
    release_id: str,
    req: ReleaseEvalCasesUpdateRequest,
    request: Request,
) -> dict[str, Any]:
    ctx = _get_state(request)
    await update_release_eval_cases(
        ctx.pool,
        release_id=release_id.strip(),
        cases=[c.model_dump(mode="json") for c in req.cases],
    )
    detail = await get_release_batch_detail(
        ctx.pool, release_id.strip(), running_job_ids=ctx.jobs.running_job_ids(), settings=ctx.settings
    )
    assert detail is not None
    return detail


@router.post("/releases/{release_id}/promote")
async def promote_release_endpoint(
    release_id: str,
    req: PromoteRequest,
    request: Request,
) -> dict[str, Any]:
    ctx = _get_state(request)
    res = await promote_index_version(
        req.target_version.strip() if req.target_version and req.target_version.strip() else None,
        release_id=release_id.strip(),
        expected_active_version=req.expected_active_version,
        notes=req.notes,
        keep_recent_versions=req.keep_recent_versions,
        pool=ctx.pool,
        redis_client=ctx.redis,
    )
    ctx.policy_engine.invalidate_local_cache()
    return res


# -------------------- 候选评测集与基线管理 --------------------


@router.get("/eval/sets")
async def list_eval_sets() -> dict[str, Any]:
    files = sorted(_EVAL_SETS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if _EVAL_SETS_DIR.exists() else []
    sets: list[dict[str, Any]] = []
    for path in files:
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        cases = doc.get("cases") if isinstance(doc, dict) else (doc if isinstance(doc, list) else [])
        if not isinstance(cases, list):
            continue
        sets.append({
            "name": path.stem,
            "path": _to_rel_display(path),
            "server_name": doc.get("server_name") if isinstance(doc, dict) else None,
            "candidate_version": doc.get("candidate_version") if isinstance(doc, dict) else None,
            "case_count": len(cases),
            "updated_at": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(),
        })
    return {"count": len(sets), "sets": sets}


@router.get("/eval/sets/{name}")
async def get_eval_set(name: str) -> dict[str, Any]:
    stem, path = _resolve_eval_set_file(name, must_exist=True)
    doc = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(doc, list):
        return {"name": stem, "path": _to_rel_display(path), "server_name": None, "candidate_version": None, "note": "", "cases": doc}
    return {
        "name": stem,
        "path": _to_rel_display(path),
        "server_name": doc.get("server_name"),
        "candidate_version": doc.get("candidate_version"),
        "note": doc.get("note") or "",
        "generated_at": doc.get("generated_at"),
        "cases": doc.get("cases") or [],
    }


@router.put("/eval/sets/{name}")
async def save_eval_set(name: str, req: EvalSetSaveRequest) -> dict[str, Any]:
    stem, path = _resolve_eval_set_file(name, must_exist=False)
    _EVAL_SETS_DIR.mkdir(parents=True, exist_ok=True)
    payload = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "server_name": req.server_name,
        "candidate_version": req.candidate_version,
        "note": req.note or "人工确认后的冷启动评测集（可直接传给 --extra-eval）",
        "cases": [c.model_dump(mode="json") for c in req.cases],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "name": stem,
        "path": _to_rel_display(path),
        "case_count": len(req.cases),
        "saved": True,
    }


@router.get("/eval/sets/{name}/download")
async def download_eval_set(name: str) -> FileResponse:
    stem, path = _resolve_eval_set_file(name, must_exist=True)
    return FileResponse(path=path, media_type="application/json", filename=f"{stem}.json")


@router.delete("/eval/sets/{name}")
async def delete_eval_set(name: str) -> dict[str, Any]:
    stem, path = _resolve_eval_set_file(name, must_exist=True)
    path.unlink()
    return {"name": stem, "deleted": True}


@router.get("/eval/baselines")
async def list_baselines(request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    active_ver = (await read_runtime_state_from_pg(ctx.pool)).active_index_version
    baselines = await list_formal_baselines(ctx.pool)
    return {
        "active_index_version": active_ver,
        "snapshot_ready": ctx.snapshot_path.exists(),
        "count": len(baselines),
        "baselines": baselines,
    }


@router.post("/eval/baselines/refresh", status_code=status.HTTP_202_ACCEPTED)
async def refresh_baseline(req: BaselineRefreshRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    stem = _sanitize_stem(req.baseline_name, field_label="baseline_name")
    target_path = (_BASELINES_DIR / f"{stem}.json").resolve()
    _BASELINES_DIR.mkdir(parents=True, exist_ok=True)

    async def _runner(emit: EventEmitFn) -> dict[str, Any]:
        if req.limit is None:
            report = await run_formal_baseline_eval(
                snapshot_path=ctx.snapshot_path,
                save_baseline_path=target_path,
                concurrency=req.concurrency,
                on_event=emit,
                pool=ctx.pool,
            )
        else:
            report = await run_release_gate(
                index_version=None,
                save_baseline_path=target_path,
                snapshot_path=ctx.snapshot_path,
                extra_cache_path=ctx.extra_cache_path,
                limit=req.limit,
                concurrency=req.concurrency,
                output_path=target_path,
                min_cases_per_new_tool=0,
                on_event=emit,
                pool=ctx.pool,
            )
        return {**report, "saved_baseline_path": _to_rel_display(target_path), "baseline_name": stem}

    job = ctx.jobs.start_job(
        job_type="baseline_refresh",
        target=stem,
        runner=_runner,
        exclusive_key=f"baseline:{stem}",
    )
    return job.to_summary(include_result=False)


# -------------------- 步骤 ①~⑤ 治理流水线与快捷运维 --------------------


@router.post("/governance/sync", status_code=status.HTTP_202_ACCEPTED)
async def start_sync_job(req: SyncRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    srv_name = req.server_name.strip()
    server = await get_server_by_name(ctx.pool, srv_name)
    if server is None:
        raise ValueError(f"未在 mcp_server 表中找到下游服务: {srv_name}")
    if not server.is_enabled:
        raise ValueError(f"下游服务 {srv_name} 当前处于禁用状态 (is_enabled=false)")

    active_ver = (await read_runtime_state_from_pg(ctx.pool)).active_index_version
    job_id = f"job_sync_{uuid.uuid4().hex[:10]}"
    batch = await create_release_batch(
        ctx.pool, server_name=srv_name, base_version=active_ver, sync_job_id=job_id, operator="web_api"
    )
    release_id = str(batch["release_id"])

    eval_stem = (
        _sanitize_stem(req.eval_set_name, field_label="eval_set_name")
        if req.eval_set_name and req.eval_set_name.strip()
        else f"candidate_{srv_name}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}"
    )
    export_path = (_EVAL_SETS_DIR / f"{eval_stem}.json").resolve()

    async def _runner(emit: EventEmitFn) -> dict[str, Any]:
        summary = await stage_server_sync(
            srv_name,
            force=req.force,
            disable_missing=req.disable_missing,
            target_roles=req.roles,
            export_eval_path=export_path,
            eval_set_name=eval_stem,
            release_id=release_id,
            sync_job_id=job_id,
            operator="web_api",
            on_event=emit,
            pool=ctx.pool,
            redis_client=ctx.redis,
            embeddings=ctx.embeddings,
        )
        if summary.get("exported_eval_path"):
            summary["exported_eval_path"] = _to_rel_display(Path(summary["exported_eval_path"]))
            summary["eval_set_name"] = eval_stem
        else:
            summary["eval_set_name"] = None
        return summary

    try:
        job = ctx.jobs.start_job(
            job_type="sync",
            target=srv_name,
            runner=_runner,
            exclusive_key=f"sync:{srv_name}",
            release_id=release_id,
            job_id=job_id,
        )
    except JobConflictError:
        async with ctx.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM release_batch WHERE release_id = %s;", (release_id,))
        raise
    return job.to_summary(include_result=False)


@router.post("/governance/gate", status_code=status.HTTP_202_ACCEPTED)
async def start_gate_job(req: GateRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    baseline_file = _resolve_readable_file(req.baseline_path) if req.baseline_path and req.baseline_path.strip() else None
    extra_file: Path | None = None
    if req.extra_eval_set_name and req.extra_eval_set_name.strip():
        _, extra_file = _resolve_eval_set_file(req.extra_eval_set_name, must_exist=True)
    elif req.extra_eval_path and req.extra_eval_path.strip():
        extra_file = _resolve_readable_file(req.extra_eval_path)

    resolved_release_id = req.release_id.strip() if req.release_id and req.release_id.strip() else None
    resolved_cand = req.candidate_version.strip() if req.candidate_version and req.candidate_version.strip() else None
    if not resolved_release_id and not resolved_cand:
        raise ValueError("release_id 与 candidate_version 不能同时为空")
    if resolved_cand and not resolved_release_id:
        found = await find_release_by_candidate(ctx.pool, resolved_cand)
        if found:
            resolved_release_id = str(found["release_id"])

    out_path = (_CACHE_DIR / "llm_replay_eval.json").resolve()
    job_id = f"job_gate_{uuid.uuid4().hex[:10]}"

    async def _runner(emit: EventEmitFn) -> dict[str, Any]:
        report = await run_release_gate(
            index_version=resolved_cand,
            release_id=resolved_release_id,
            baseline_path=baseline_file,
            extra_eval_path=extra_file,
            snapshot_path=ctx.snapshot_path,
            extra_cache_path=ctx.extra_cache_path,
            limit=req.limit,
            concurrency=req.concurrency,
            policy_overrides=req.policy_overrides,
            output_path=out_path,
            min_cases_per_new_tool=req.min_cases_per_new_tool,
            max_mrr_drop=req.max_mrr_drop,
            job_id=job_id,
            on_event=emit,
            pool=ctx.pool,
        )
        if report.get("snapshot_path"):
            report["snapshot_path"] = _to_rel_display(Path(report["snapshot_path"]))
        return report

    job = ctx.jobs.start_job(
        job_type="gate",
        target=resolved_cand or resolved_release_id or "",
        runner=_runner,
        exclusive_key=f"gate:{resolved_release_id}" if resolved_release_id else None,
        release_id=resolved_release_id,
        job_id=job_id,
    )
    return job.to_summary(include_result=False)


@router.post("/governance/override")
async def apply_description_override(req: OverrideRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    return await stage_description_override(
        req.tool_name.strip(),
        req.description_override,
        base_version=req.base_version,
        release_id=req.release_id,
        operator="web_api",
        pool=ctx.pool,
        redis_client=ctx.redis,
        embeddings=ctx.embeddings,
    )


@router.post("/governance/promote")
async def promote_version(req: PromoteRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    res = await promote_index_version(
        req.target_version.strip() if req.target_version and req.target_version.strip() else None,
        release_id=req.release_id.strip() if req.release_id and req.release_id.strip() else None,
        expected_active_version=req.expected_active_version,
        notes=req.notes,
        keep_recent_versions=req.keep_recent_versions,
        pool=ctx.pool,
        redis_client=ctx.redis,
    )
    ctx.policy_engine.invalidate_local_cache()
    return res


@router.post("/governance/rollback")
async def rollback_version(req: RollbackRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    res = await rollback_index_version(
        req.target_version,
        expected_active_version=req.expected_active_version,
        pool=ctx.pool,
        redis_client=ctx.redis,
    )
    ctx.policy_engine.invalidate_local_cache()
    return res


@router.post("/tools/{tool_name}/toggle")
async def toggle_tool(tool_name: str, req: ToggleToolRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    res = await toggle_tool_enabled(
        tool_name,
        enabled=req.enabled,
        pool=ctx.pool,
        redis_client=ctx.redis,
    )
    ctx.policy_engine.invalidate_local_cache()
    return res


@router.post("/tools/{tool_name}/approval")
async def set_tool_approval(tool_name: str, req: SetToolApprovalRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    return await set_tool_require_approval(
        tool_name,
        require_approval=req.require_approval,
        pool=ctx.pool,
        redis_client=ctx.redis,
    )


# -------------------- 异步任务与运行日志 --------------------


@router.get("/jobs")
async def list_jobs(request: Request, limit: int = Query(default=50, ge=1, le=200)) -> dict[str, Any]:
    jobs = _get_state(request).jobs.list_jobs(limit=limit)
    return {"count": len(jobs), "jobs": jobs}


@router.get("/jobs/{job_id}")
async def get_job(job: GovernanceJob = Depends(_require_job)) -> dict[str, Any]:
    return job.to_summary(include_result=True)


@router.get("/jobs/{job_id}/events", response_class=EventSourceResponse)
async def stream_job_events(
    request: Request,
    job: GovernanceJob = Depends(_require_job),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
    after_seq: int = Query(default=0, ge=0),
) -> AsyncIterator[ServerSentEvent]:
    start_seq = after_seq
    if last_event_id and last_event_id.isdigit():
        start_seq = max(start_seq, int(last_event_id))
    async for ev in _get_state(request).jobs.iter_events(job.job_id, after_seq=start_seq):
        yield ServerSentEvent(id=str(ev["seq"]), event=ev["event"], data=ev)


@router.get("/logs/calls")
async def list_call_logs(
    request: Request,
    stage: str | None = Query(default=None),
    tool_name: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    trace_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
) -> dict[str, Any]:
    ctx = _get_state(request)
    clauses: list[str] = []
    params: list[Any] = []
    if stage:
        clauses.append("stage = %s")
        params.append(stage.strip())
    if tool_name:
        clauses.append("tool_name = %s")
        params.append(tool_name.strip())
    if status_filter:
        clauses.append("status = %s")
        params.append(status_filter.strip())
    if trace_id:
        clauses.append("trace_id = %s")
        params.append(trace_id.strip())
    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(limit)
    sql = f"""
        SELECT id, trace_id, user_id, user_roles, stage, tool_name, server_name,
               request_payload, response_summary, status, error_message, latency_ms, created_at
        FROM call_log
        {where_sql}
        ORDER BY id DESC
        LIMIT %s;
    """
    async with ctx.pool.connection() as conn:
        rows = await (await conn.execute(sql, tuple(params))).fetchall()
    items = [format_call_log_row(r) for r in rows]
    return {"count": len(items), "logs": items}
