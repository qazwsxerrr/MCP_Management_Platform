"""MCP 导入与热更新治理台路由（系统状态、服务/工具/快照、评测集与基线、步骤 ①~⑤、运行日志）。"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import FileResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent

from backend.control.api.jobs import EventEmitFn, GovernanceJob
from backend.control.api.routes_chat import format_call_log_row
from backend.control.api.schemas import (
    BaselineRefreshRequest,
    EvalSetSaveRequest,
    GateRequest,
    OverrideRequest,
    PromoteRequest,
    RollbackRequest,
    ServerUpsertRequest,
    SetToolApprovalRequest,
    SyncRequest,
    ToggleToolRequest,
)
from backend.control.evaluation.retrieval import run_release_gate
from backend.control.registry import (
    delete_server_in_yaml_and_db,
    set_tool_require_approval,
    toggle_tool_enabled,
    upsert_server_in_yaml_and_db,
)
from backend.control.release import promote_index_version, rollback_index_version
from backend.control.snapshot import stage_description_override
from backend.control.sync import stage_server_sync
from backend.core.database import (
    get_active_index_version,
    get_perm_version,
    get_prev_index_version,
    get_registry_version,
)
from backend.core.server_registry import MCPServerConfig, list_registered_servers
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


@router.get("/system/status")
async def system_status(request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    pg_ok, redis_ok, gw_ok = False, False, False
    errors: dict[str, str] = {}

    try:
        async with ctx.pool.connection() as conn:
            await conn.execute("SELECT 1;")
        pg_ok = True
    except Exception as exc:
        errors["postgres"] = f"{type(exc).__name__}: {exc}"

    active_ver: str | None = None
    prev_ver: str | None = None
    reg_ver: str | None = None
    perm_ver: str | None = None
    try:
        redis_ok = bool(await ctx.redis.ping())
        reg_ver = await get_registry_version(ctx.redis)
        perm_ver = await get_perm_version(ctx.redis)
        prev_ver = await get_prev_index_version(ctx.redis)
        try:
            active_ver = await get_active_index_version(ctx.redis)
        except RuntimeError as exc:
            errors["active_index_version"] = str(exc)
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
        "status": "ok" if (pg_ok and redis_ok) else "degraded",
        "active_index_version": active_ver,
        "prev_index_version": prev_ver,
        "registry_version": reg_ver,
        "perm_version": perm_ver,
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
    }


@router.get("/servers")
async def get_servers(request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    servers = await list_registered_servers(ctx.pool)
    active_ver = await get_active_index_version(ctx.redis)
    reg_ver = await get_registry_version(ctx.redis)
    perm_ver = await get_perm_version(ctx.redis)
    return {
        "count": len(servers),
        "active_index_version": active_ver,
        "registry_version": reg_ver,
        "perm_version": perm_ver,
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
    saved = await upsert_server_in_yaml_and_db(ctx.pool, cfg, config_path=ctx.servers_config_path)
    return {"server": saved.model_dump(mode="json")}


@router.delete("/servers/{server_name}")
async def delete_server(server_name: str, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    return await delete_server_in_yaml_and_db(ctx.pool, server_name, config_path=ctx.servers_config_path)


_POLICY_ROLES_SQL = (
    "COALESCE(("
    "SELECT ARRAY_AGG(p.subject_id ORDER BY p.subject_id) FROM policy p "
    "WHERE p.subject_type = 'role' AND p.effect = 'allow' AND p.tool_name = tool_registry.tool_name"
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
        clauses.append("index_version = %s")
        params.append(target_ver)
        base_sql = """
            SELECT tool_name, server_name, category, require_approval,
                   description, description_override, effective_description,
                   raw_description, schema_version, is_enabled, target_roles AS roles,
                   change_type, cache_scope, cacheable, cache_ttl_sec, created_at AS updated_at
            FROM tool_index_snapshot
        """
    else:
        target_ver = None
        base_sql = f"""
            SELECT tool_name, server_name, category, require_approval,
                   description, description_override,
                   COALESCE(NULLIF(BTRIM(description_override), ''), description) AS effective_description,
                   raw_description, schema_version, is_enabled, {_POLICY_ROLES_SQL} AS roles,
                   NULL::text AS change_type, cache_scope, cacheable, cache_ttl_sec, updated_at
            FROM tool_registry
        """

    if server_name:
        clauses.append("server_name = %s")
        params.append(server_name.strip())
    if category:
        clauses.append("category = %s")
        params.append(category.strip())
    if require_approval is not None:
        clauses.append("require_approval = %s")
        params.append(require_approval)
    if is_enabled is not None:
        clauses.append("is_enabled = %s")
        params.append(is_enabled)
    if search and search.strip():
        kw = f"%{search.strip()}%"
        clauses.append("(tool_name ILIKE %s OR description ILIKE %s OR COALESCE(description_override, '') ILIKE %s)")
        params.extend([kw, kw, kw])

    where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"{base_sql}{where_sql} ORDER BY server_name, category, tool_name;"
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
                    """
                    SELECT index_version, tool_name, server_name, category, require_approval,
                           description, description_override, effective_description,
                           raw_description, raw_schema_hash, input_schema, schema_hash, schema_version,
                           examples, constraints, target_roles AS roles, is_enabled, change_type,
                           cache_scope, cacheable, cache_ttl_sec, cache_entity_type, cache_entity_arg,
                           embedding_model, content_hash, created_at AS updated_at
                    FROM tool_index_snapshot
                    WHERE index_version = %s AND tool_name = %s;
                    """,
                    (index_version.strip(), tool_name),
                )
            ).fetchone()
        else:
            row = await (
                await conn.execute(
                    f"""
                    SELECT NULL::text AS index_version, tool_name, server_name, category, require_approval,
                           description, description_override,
                           COALESCE(NULLIF(BTRIM(description_override), ''), description) AS effective_description,
                           raw_description, raw_schema_hash, input_schema, schema_hash, schema_version,
                           examples, constraints, {_POLICY_ROLES_SQL} AS roles, is_enabled, NULL::text AS change_type,
                           cache_scope, cacheable, cache_ttl_sec, cache_entity_type, cache_entity_arg,
                           NULL::text AS embedding_model, content_hash, updated_at
                    FROM tool_registry
                    WHERE tool_name = %s;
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
    active_ver = await get_active_index_version(ctx.redis)
    prev_ver = await get_prev_index_version(ctx.redis)
    async with ctx.pool.connection() as conn:
        rows = await (
            await conn.execute(
                """
                SELECT index_version,
                       MAX(created_at) AS created_at,
                       COUNT(*)::int AS total_tools,
                       COUNT(*) FILTER (WHERE is_enabled)::int AS enabled_tools,
                       COUNT(*) FILTER (WHERE change_type = 'added')::int AS added_count,
                       COUNT(*) FILTER (WHERE change_type IN ('updated', 'override_updated'))::int AS updated_count,
                       COUNT(*) FILTER (WHERE change_type = 'disabled')::int AS disabled_count,
                       ARRAY_AGG(DISTINCT server_name ORDER BY server_name) AS servers
                FROM tool_index_snapshot
                GROUP BY index_version
                ORDER BY MAX(created_at) DESC;
                """
            )
        ).fetchall()
    snapshots = [
        {
            **r,
            "created_at": r["created_at"].isoformat() if hasattr(r.get("created_at"), "isoformat") else r.get("created_at"),
            "is_active": r["index_version"] == active_ver,
            "is_previous": r["index_version"] == prev_ver,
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
    active_ver = await get_active_index_version(ctx.redis)
    if target == active_ver:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="不能删除当前线上运行中的版本快照")
    async with ctx.pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (target,))
            deleted_rows = cur.rowcount
    if deleted_rows == 0:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"未找到快照版本: {target}")
    prev_ver = await get_prev_index_version(ctx.redis)
    if prev_ver == target:
        await ctx.redis.delete("mcp:prev_index_version")
    return {"index_version": target, "deleted_rows": deleted_rows, "deleted": True}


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
    active_ver = await get_active_index_version(ctx.redis)
    baselines: list[dict[str, Any]] = []
    if _BASELINES_DIR.exists():
        for path in sorted(_BASELINES_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            try:
                doc = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("summary"), dict) or not isinstance(doc.get("results"), list):
                continue
            baselines.append({
                "name": path.stem,
                "path": _to_rel_display(path),
                "mode": doc.get("mode") or "replay",
                "index_version": doc.get("index_version"),
                "updated_at": datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat(),
                "summary": doc["summary"],
            })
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

    job = ctx.jobs.start_job(
        job_type="sync",
        target=srv_name,
        runner=_runner,
        exclusive_key=f"sync:{srv_name}",
    )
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

    out_path = (_CACHE_DIR / "llm_replay_eval.json").resolve()

    async def _runner(emit: EventEmitFn) -> dict[str, Any]:
        report = await run_release_gate(
            index_version=req.candidate_version.strip(),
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
            on_event=emit,
        )
        if report.get("baseline_path"):
            report["baseline_path"] = _to_rel_display(Path(report["baseline_path"]))
        if report.get("snapshot_path"):
            report["snapshot_path"] = _to_rel_display(Path(report["snapshot_path"]))
        return report

    job = ctx.jobs.start_job(
        job_type="gate",
        target=req.candidate_version.strip(),
        runner=_runner,
    )
    return job.to_summary(include_result=False)


@router.post("/governance/override")
async def apply_description_override(req: OverrideRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    return await stage_description_override(
        req.tool_name.strip(),
        req.description_override,
        base_version=req.base_version,
        pool=ctx.pool,
        redis_client=ctx.redis,
        embeddings=ctx.embeddings,
    )


@router.post("/governance/promote")
async def promote_version(req: PromoteRequest, request: Request) -> dict[str, Any]:
    ctx = _get_state(request)
    res = await promote_index_version(
        req.target_version.strip(),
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
