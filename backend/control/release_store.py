"""控制面 Release 批次与评测记录持久化、题集合并及发布资格校验（轻量无 N+1）。"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from backend.core.database import RuntimeVersionState, read_runtime_state_from_pg
from backend.core.server_registry import load_mcp_servers_config
from backend.core.settings import Settings, get_settings
from backend.gateway.auth import DEFAULT_TENANT_ID


def _ser(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    return {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in row.items()}


def strip_nested_summary_fields(summary: Mapping[str, Any] | None) -> dict[str, Any]:
    """剥离历史摘要中可能残留的嵌套 baseline_summary，确保评测摘要只保留当前版本自身指标。"""
    if not isinstance(summary, Mapping):
        return {}
    return {k: v for k, v in summary.items() if k != "baseline_summary"}


def _ser_eval_run(row: Mapping[str, Any] | None) -> dict[str, Any] | None:
    out = _ser(row)
    if out is None:
        return None
    if isinstance(out.get("summary"), Mapping):
        out["summary"] = strip_nested_summary_fields(out["summary"])
    if "baseline_summary" in out:
        raw_base = out["baseline_summary"]
        out["baseline_summary"] = strip_nested_summary_fields(raw_base) if isinstance(raw_base, Mapping) else None
    return out


async def get_release_batch(pool: AsyncConnectionPool, release_id: str, *, conn: Any = None) -> dict[str, Any] | None:
    row = await _fetch(pool, "SELECT * FROM release_batch WHERE release_id = %s;", (release_id.strip(),), conn=conn)
    return dict(row) if row is not None else None


async def list_added_tools_for_snapshot(pool: AsyncConnectionPool, index_version: str) -> list[str]:
    rows = await _fetch(
        pool,
        "SELECT tool_name FROM tool_index_snapshot WHERE index_version=%s AND change_type='added' AND is_enabled=TRUE ORDER BY tool_name;",
        (index_version,), many=True,
    )
    return [str(r["tool_name"]) for r in rows]


async def find_recorded_release(
    pool: AsyncConnectionPool, *, server_name: str, base_version: str, fingerprint: str, include_no_change: bool = False
) -> str | None:
    statuses = ["staged", "no_change"] if include_no_change else ["staged"]
    row = await _fetch(
        pool,
        "SELECT release_id FROM release_batch WHERE server_name=%s AND base_version=%s "
        "AND diff_summary->>'discovery_fingerprint'=%s AND status=ANY(%s::text[]) ORDER BY created_at DESC LIMIT 1;",
        (server_name, base_version, fingerprint, statuses),
    )
    return str(row["release_id"]) if row is not None else None


def _new_id(prefix: str) -> str:
    return f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


generate_eval_run_id = lambda prefix="eval": _new_id(prefix)  # noqa: E731


async def _fetch(pool: AsyncConnectionPool, sql: str, params: tuple[Any, ...] = (), *, conn: Any = None, many: bool = False) -> Any:
    if conn is not None:
        cur = await conn.execute(sql, params)
        return await (cur.fetchall() if many else cur.fetchone())
    async with pool.connection() as c:
        cur = await c.execute(sql, params)
        return await (cur.fetchall() if many else cur.fetchone())


async def _exec_tx(pool: AsyncConnectionPool, sql: str, params: tuple[Any, ...] = (), *, returning: bool = False) -> Any:
    async with pool.connection() as conn:
        async with conn.transaction():
            cur = await conn.execute(sql, params)
            return await cur.fetchone() if returning else None


def build_retrieval_config_snapshot(settings: Settings | None = None, *, policy_overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    cfg = settings or get_settings()
    clean = {k: v for k, v in (policy_overrides or {}).items() if v is not None}
    base = load_mcp_servers_config().gateway
    eff = base.model_copy(update=clean) if clean else base
    return {"embedding_model": cfg.embedding_model, "rerank_model": cfg.rerank_model, "use_cache": False, "policy": eff.model_dump(mode="json"), "policy_overrides": clean}


def retrieval_configs_match(recorded: Mapping[str, Any] | None, current: Mapping[str, Any]) -> bool:
    return isinstance(recorded, Mapping) and not recorded.get("policy_overrides") and all(
        recorded.get(k) == current.get(k) for k in ("embedding_model", "rerank_model", "policy")
    )


def normalize_eval_case(raw: Mapping[str, Any]) -> dict[str, Any]:
    kind = str(raw.get("kind") or "positive").strip() or "positive"
    roles = list(dict.fromkeys(str(r).strip() for r in (raw.get("roles") or ("admin" if kind == "positive" else "common",)) if str(r).strip())) or ["admin"]
    out: dict[str, Any] = {
        "id": str(raw.get("id") or "").strip(), "kind": kind, "query": str(raw.get("query") or "").strip(),
        "tenant_id": str(raw.get("tenant_id") or DEFAULT_TENANT_ID).strip() or DEFAULT_TENANT_ID, "roles": roles,
        "expected_tools": list(dict.fromkeys(str(t).strip() for t in (raw.get("expected_tools") or ()) if str(t).strip())),
        "forbidden_tools": list(dict.fromkeys(str(t).strip() for t in (raw.get("forbidden_tools") or ()) if str(t).strip())),
        "expected_empty": bool(raw.get("expected_empty", kind == "out_of_scope")),
    }
    if isinstance(raw.get("search_args"), Mapping):
        sa = raw["search_args"]
        out["search_args"] = {"task": str(sa.get("task") or ""), "entity": str(sa.get("entity") or ""), "action": str(sa.get("action") or "any"), "category": sa.get("category")}
    for k in ("source", "trace_id", "skipped_llm_search"):
        if raw.get(k) is not None:
            out[k] = bool(raw[k]) if k == "skipped_llm_search" else str(raw[k])
    return out


def merge_eval_cases(inherited: Sequence[Mapping[str, Any]], batch_cases: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for raw in inherited:
        n = normalize_eval_case(raw)
        if n["id"]:
            merged[n["id"]] = n
    for raw in batch_cases:
        n = normalize_eval_case(raw)
        if not n["id"]:
            continue
        prev = merged.get(n["id"])
        if prev and "search_args" not in n and prev.get("query") == n["query"] and "search_args" in prev:
            for k in ("search_args", "source", "skipped_llm_search"):
                if k in prev:
                    n[k] = prev[k]
        merged[n["id"]] = n
    return list(merged.values())


def compute_eval_cases_hash(cases: Sequence[Mapping[str, Any]]) -> str:
    keys = ("id", "kind", "query", "tenant_id", "roles", "expected_tools", "forbidden_tools", "expected_empty")
    canonical = [{k: normalize_eval_case(c)[k] for k in keys} for c in cases]
    return hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def evaluate_release_eligibility(
    *, batch: Mapping[str, Any], target_version: str, current_state: RuntimeVersionState,
    eligible_eval: Mapping[str, Any] | None, active_baseline: Mapping[str, Any] | None,
    current_retrieval_cfg: Mapping[str, Any], running_job_ids: Collection[str] = (),
) -> tuple[bool, list[str]]:
    """唯一权威发布资格校验（供发布事务与列表/详情查询共用）。"""
    status, cand, base_ver = str(batch.get("status") or ""), batch.get("current_candidate_version"), str(batch.get("base_version") or "").strip()
    if status == "published":
        return False, [f"发布批次 {batch['release_id']} 已正式发布，禁止重复发布"]
    if status == "no_change":
        return False, ["本批次下游同步无工具变化，未生成可发布的候选版本"]
    if status == "syncing":
        return False, ["本批次同步任务仍在执行中" if batch.get("sync_job_id") in running_job_ids else "本批次同步任务已中断，未生成有效候选，请重新同步"]
    if status == "failed":
        err = batch.get("last_error")
        return False, [f"本批次执行异常未完成{f' ({err})' if err else ''}，禁止发布"]
    if batch.get("eval_job_id"):
        return False, ["本批次发布前评测正在执行中" if batch["eval_job_id"] in running_job_ids else "本批次评测任务已中断，不得视作通过，请重新执行全量评测"]
    if not cand or cand != target_version:
        return False, [f"目标版本 {target_version} 不是批次当前候选 ({cand or '无'})，禁止发布已被替代的旧候选"]

    reasons: list[str] = []
    if base_ver != current_state.active_index_version:
        reasons.append(f"批次基线已过期：基于 {base_ver}，当前正式版本为 {current_state.active_index_version}，请重新同步构建")
    if not batch.get("eligible_eval_run_id") or eligible_eval is None:
        return False, [*reasons, f"当前候选 {target_version} 尚未通过完整正式发布前评测（旧候选 PASS 或抽样调试不可替代）"]
    if eligible_eval.get("release_id") != batch["release_id"] or eligible_eval.get("index_version") != target_version:
        reasons.append("评测记录与当前批次或候选版本不匹配")
    if eligible_eval.get("run_kind") != "candidate_gate" or not bool(eligible_eval.get("is_release_eligible")):
        reasons.append("该评测属于抽样、临时调参或非完整正式评测，不可用于发布")
    if (eligible_eval.get("gate") or {}).get("decision") != "PASS":
        reasons.append(f"评测结论为 {(eligible_eval.get('gate') or {}).get('decision') or 'UNKNOWN'}，未通过发布门禁")
    if eligible_eval.get("baseline_version") != current_state.active_index_version:
        reasons.append(f"评测基线版本 {eligible_eval.get('baseline_version')} 与当前正式版本 {current_state.active_index_version} 不一致")
    if active_baseline is None:
        reasons.append(f"当前正式版本 {current_state.active_index_version} 缺少绑定基线评测，禁止跳过基线比较发布")
    else:
        if eligible_eval.get("baseline_eval_run_id") != active_baseline["eval_run_id"]:
            reasons.append("当前正式版本的绑定基线已更新，请重新评测")
        expected = merge_eval_cases(active_baseline.get("eval_cases") or (), batch.get("eval_cases") or ())
        if eligible_eval.get("eval_cases_hash") and compute_eval_cases_hash(expected) != eligible_eval["eval_cases_hash"]:
            reasons.append("本批次评测题集在评测通过后发生变更，请重新执行完整评测")
    if not retrieval_configs_match(eligible_eval.get("retrieval_config"), current_retrieval_cfg):
        reasons.append("当前检索配置（模型或策略参数）与评测时不一致，请重新评测")
    return not reasons, reasons


async def resolve_and_verify_release_in_tx(
    conn: Any, *, pool: AsyncConnectionPool, current_state: RuntimeVersionState,
    target_version: str | None, release_id: str | None, settings: Settings | None = None,
) -> tuple[dict[str, Any] | None, str, bool, list[str], dict[str, Any] | None]:
    """发布事务内串行锁定 release_batch 并执行门禁复核。"""
    rid, raw_target = (release_id or "").strip() or None, (target_version or "").strip()
    if rid:
        row = await _fetch(pool, "SELECT * FROM release_batch WHERE release_id = %s FOR UPDATE;", (rid,), conn=conn)
        if row is None:
            return None, raw_target, False, [f"未找到发布批次: {rid}"], None
        batch = dict(row)
        resolved = raw_target or str(batch.get("current_candidate_version") or "").strip()
    else:
        resolved = raw_target
        batch = await find_release_by_candidate(pool, resolved, conn=conn, for_update=True) if (resolved and resolved != current_state.active_index_version) else None
    if batch is None:
        return None, resolved, False, [f"候选版本 {resolved} 未关联活跃发布批次（或已被新候选替代），禁止绕过门禁直接发布"], None
    erow = await _fetch(pool, "SELECT * FROM release_eval_run WHERE eval_run_id = %s;", (batch["eligible_eval_run_id"],), conn=conn) if batch.get("eligible_eval_run_id") else None
    active_base = await get_formal_baseline(pool, current_state.active_index_version, conn=conn, include_results=False)
    ok, reasons = evaluate_release_eligibility(
        batch=batch, target_version=resolved, current_state=current_state,
        eligible_eval=dict(erow) if erow else None, active_baseline=active_base,
        current_retrieval_cfg=build_retrieval_config_snapshot(settings),
    )
    return batch, resolved, ok, reasons, dict(erow) if erow else None


async def create_release_batch(
    pool: AsyncConnectionPool, *, server_name: str, base_version: str, sync_job_id: str | None = None,
    operator: str = "control_plane", discovery_fingerprint: str | None = None,
) -> dict[str, Any]:
    diff = {"discovery_fingerprint": discovery_fingerprint} if discovery_fingerprint else {}
    row = await _exec_tx(
        pool,
        "INSERT INTO release_batch (release_id, server_name, base_version, status, sync_job_id, operator, diff_summary) "
        "VALUES (%s, %s, %s, 'syncing', %s, %s, %s) RETURNING *;",
        (_new_id("rel"), server_name, base_version, sync_job_id, operator, Jsonb(diff)), returning=True,
    )
    return dict(row)


async def set_release_fingerprint(pool: AsyncConnectionPool, *, release_id: str, fingerprint: str) -> None:
    await _exec_tx(
        pool,
        "UPDATE release_batch SET diff_summary = COALESCE(diff_summary, '{}'::jsonb) || jsonb_build_object('discovery_fingerprint', %s::text) WHERE release_id = %s;",
        (fingerprint, release_id),
    )


async def complete_release_sync(pool: AsyncConnectionPool, *, release_id: str, summary: Mapping[str, Any]) -> None:
    cand = summary.get("candidate_version")
    if not cand:
        await _exec_tx(pool, "DELETE FROM release_batch WHERE release_id=%s AND status='syncing';", (release_id,))
        return
    cases = [normalize_eval_case(c) for c in (summary.get("generated_eval_cases") or ())]
    diff = {k: v for k, v in summary.items() if k != "generated_eval_cases"}
    await _exec_tx(
        pool,
        "UPDATE release_batch SET current_candidate_version=%s, status='staged', sync_job_id=NULL, diff_summary=%s, eval_cases=%s, eligible_eval_run_id=NULL, last_error=NULL WHERE release_id=%s;",
        (cand, Jsonb(diff), Jsonb(cases), release_id),
    )


async def fail_release_stage(pool: AsyncConnectionPool, *, release_id: str, stage: str, error_message: str) -> None:
    sql = (
        "UPDATE release_batch SET status='failed', sync_job_id=NULL, eligible_eval_run_id=NULL, last_error=%s WHERE release_id=%s AND status<>'published';"
        if stage == "sync"
        else "UPDATE release_batch SET eval_job_id=NULL, eligible_eval_run_id=NULL, last_error=%s WHERE release_id=%s AND status<>'published';"
    )
    await _exec_tx(pool, sql, (error_message, release_id))


async def set_release_eval_job(pool: AsyncConnectionPool, *, release_id: str, eval_job_id: str | None) -> None:
    await _exec_tx(pool, "UPDATE release_batch SET eval_job_id=%s, last_error=NULL WHERE release_id=%s AND status<>'published';", (eval_job_id, release_id))


async def update_release_eval_cases(pool: AsyncConnectionPool, *, release_id: str, cases: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    norm = [normalize_eval_case(c) for c in cases]
    new_hash = compute_eval_cases_hash(norm)
    async with pool.connection() as conn:
        async with conn.transaction():
            row = await _fetch(pool, "SELECT * FROM release_batch WHERE release_id=%s FOR UPDATE;", (release_id,), conn=conn)
            if row is None:
                raise ValueError(f"未找到发布批次: {release_id}")
            if row["status"] == "published":
                raise ValueError(f"发布批次 {release_id} 已正式发布，禁止修改题集")
            changed = compute_eval_cases_hash(row.get("eval_cases") or ()) != new_hash
            updated = await (await conn.execute(
                "UPDATE release_batch SET eval_cases=%s, eligible_eval_run_id=CASE WHEN %s THEN NULL ELSE eligible_eval_run_id END WHERE release_id=%s RETURNING *;",
                (Jsonb(norm), changed, release_id),
            )).fetchone()
    return dict(updated)


async def attach_override_candidate(
    pool: AsyncConnectionPool, *, release_id: str | None, source_version: str, formal_base_version: str,
    candidate_version: str, tool_name: str, description_override: str | None, effective_description: str,
    server_name: str, operator: str = "control_plane",
) -> dict[str, Any]:
    async with pool.connection() as conn:
        async with conn.transaction():
            batch: dict[str, Any] | None = None
            if release_id and release_id.strip():
                row = await _fetch(pool, "SELECT * FROM release_batch WHERE release_id=%s FOR UPDATE;", (release_id.strip(),), conn=conn)
                if row is None:
                    raise ValueError(f"未找到发布批次: {release_id}")
                if row["status"] == "published" or row["base_version"] != formal_base_version:
                    raise ValueError(f"发布批次 {release_id} 已发布或基线 ({row['base_version']}) 与当前正式版本 ({formal_base_version}) 不一致")
                batch = dict(row)
            elif source_version != formal_base_version:
                batch = await find_release_by_candidate(pool, source_version, conn=conn, for_update=True)
                if batch and batch["status"] != "staged":
                    batch = None

            if batch is None:
                diff = {"server_name": server_name, "active_index_version": formal_base_version, "candidate_version": candidate_version, "added_tools": [], "updated_tools": [tool_name], "disabled_missing": 0, "synced_embedded": 1, "tool_details": []}
                row = await (await conn.execute(
                    "INSERT INTO release_batch (release_id, server_name, base_version, current_candidate_version, status, diff_summary, operator) VALUES (%s,%s,%s,%s,'staged',%s,%s) RETURNING *;",
                    (_new_id("rel"), server_name, formal_base_version, candidate_version, Jsonb(diff), operator),
                )).fetchone()
            else:
                diff = dict(batch.get("diff_summary") or {})
                diff["candidate_version"] = candidate_version
                for item in diff.get("tool_details") or ():
                    if isinstance(item, dict) and item.get("tool_name") == tool_name:
                        item.update({"description_override": description_override, "effective_description": effective_description})
                row = await (await conn.execute(
                    "UPDATE release_batch SET current_candidate_version=%s, status='staged', diff_summary=%s, eligible_eval_run_id=NULL, last_error=NULL WHERE release_id=%s RETURNING *;",
                    (candidate_version, Jsonb(diff), batch["release_id"]),
                )).fetchone()
    return dict(row)


async def save_eval_run(pool: AsyncConnectionPool, *, eval_run: Mapping[str, Any], bind_formal_version: str | None = None) -> dict[str, Any]:
    run_id, rid, kind, eligible = str(eval_run["eval_run_id"]), eval_run.get("release_id"), str(eval_run["run_kind"]), bool(eval_run.get("is_release_eligible"))
    clean_summary = strip_nested_summary_fields(eval_run.get("summary"))
    async with pool.connection() as conn:
        async with conn.transaction():
            inserted = await (await conn.execute(
                """INSERT INTO release_eval_run (eval_run_id, release_id, run_kind, index_version, baseline_version,
                   baseline_eval_run_id, is_release_eligible, retrieval_config, eval_cases_hash, eval_cases, summary, gate, results)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING *;""",
                (run_id, rid, kind, str(eval_run["index_version"]), eval_run.get("baseline_version"), eval_run.get("baseline_eval_run_id"),
                 eligible, Jsonb(dict(eval_run.get("retrieval_config") or {})), str(eval_run.get("eval_cases_hash") or ""),
                 Jsonb(list(eval_run.get("eval_cases") or ())), Jsonb(clean_summary),
                 Jsonb(dict(eval_run.get("gate") or {})), Jsonb(list(eval_run.get("results") or ()))),
            )).fetchone()
            if bind_formal_version and kind == "formal_baseline":
                cur = await conn.execute("UPDATE published_index_version SET baseline_eval_run_id=%s WHERE index_version=%s;", (run_id, bind_formal_version))
                if cur.rowcount == 0:
                    raise ValueError(f"published_index_version 中不存在正式版本: {bind_formal_version}")
            if rid:
                b = await _fetch(pool, "SELECT current_candidate_version, status, eligible_eval_run_id FROM release_batch WHERE release_id=%s FOR UPDATE;", (rid,), conn=conn)
                if b and b["status"] != "published":
                    next_elig = (run_id if eligible else None) if (kind == "candidate_gate" and b["current_candidate_version"] == eval_run["index_version"]) else b["eligible_eval_run_id"]
                    await conn.execute("UPDATE release_batch SET eval_job_id=NULL, eligible_eval_run_id=%s, last_error=NULL WHERE release_id=%s;", (next_elig, rid))
    return _ser_eval_run(inserted) or {}


async def get_formal_baseline(pool: AsyncConnectionPool, index_version: str, *, conn: Any = None, include_results: bool = True) -> dict[str, Any] | None:
    res_col = ", e.results" if include_results else ""
    row = await _fetch(
        pool,
        f"""SELECT p.index_version, p.tool_count, p.release_id AS published_release_id, p.last_activated_at,
                   e.eval_run_id, e.retrieval_config, e.eval_cases_hash, e.eval_cases, e.summary, e.gate, e.created_at{res_col}
            FROM published_index_version p JOIN release_eval_run e ON e.eval_run_id = p.baseline_eval_run_id
            WHERE p.index_version = %s;""",
        (index_version,), conn=conn,
    )
    return _ser_eval_run(row)


async def list_formal_baselines(pool: AsyncConnectionPool) -> list[dict[str, Any]]:
    rows = await _fetch(
        pool,
        """SELECT p.index_version, p.previous_version, p.release_id, p.tool_count, e.eval_run_id,
                  (e.eval_run_id IS NOT NULL) AS has_baseline, e.summary, e.retrieval_config,
                  COALESCE(e.created_at, p.last_activated_at) AS updated_at
           FROM published_index_version p LEFT JOIN release_eval_run e ON e.eval_run_id = p.baseline_eval_run_id
           ORDER BY p.last_activated_at DESC;""",
        many=True,
    )
    return [_ser_eval_run(r) for r in rows]  # type: ignore[misc]


async def find_release_by_candidate(pool: AsyncConnectionPool, candidate_version: str, *, conn: Any = None, for_update: bool = False) -> dict[str, Any] | None:
    sql = "SELECT * FROM release_batch WHERE current_candidate_version=%s ORDER BY created_at DESC LIMIT 1" + (" FOR UPDATE;" if for_update else ";")
    row = await _fetch(pool, sql, (candidate_version,), conn=conn)
    return dict(row) if row is not None else None


def _derive_batch_view(
    row: Mapping[str, Any], *, state: RuntimeVersionState, eligible_eval: Mapping[str, Any] | None,
    latest_eval: Mapping[str, Any] | None, active_baseline: Mapping[str, Any] | None,
    current_cfg: Mapping[str, Any], running_job_ids: Collection[str], include_heavy: bool,
) -> dict[str, Any]:
    can_promote, block_reasons = evaluate_release_eligibility(
        batch=row, target_version=str(row.get("current_candidate_version") or ""), current_state=state,
        eligible_eval=eligible_eval, active_baseline=active_baseline, current_retrieval_cfg=current_cfg, running_job_ids=running_job_ids,
    )
    sync_running = bool(row.get("sync_job_id") and row["sync_job_id"] in running_job_ids)
    eval_running = bool(row.get("eval_job_id") and row["eval_job_id"] in running_job_ids)
    out = _ser(row) or {}
    diff = dict(out.get("diff_summary") or {})
    if not include_heavy:
        diff.pop("tool_details", None)
    eval_cases = list(out.pop("eval_cases", None) or ())
    out.update({
        "diff_summary": diff, "eval_cases_count": len(eval_cases),
        "is_baseline_stale": bool(out["status"] != "published" and out["base_version"] != state.active_index_version),
        "interrupted_stage": "sync" if (out["status"] == "syncing" and not sync_running) else "eval" if (out.get("eval_job_id") and not eval_running) else None,
        "sync_running": sync_running, "eval_running": eval_running,
        "sync_job_id": out["sync_job_id"] if sync_running else None, "eval_job_id": out["eval_job_id"] if eval_running else None,
        "can_promote": can_promote, "block_reasons": block_reasons,
        "active_index_version": state.active_index_version, "latest_eval": latest_eval,
    })
    if include_heavy:
        out["eval_cases"] = eval_cases
    return out


_EVAL_META_SELECT = (
    "e.eval_run_id, e.release_id, e.run_kind, e.index_version, e.baseline_version, "
    "e.baseline_eval_run_id, e.is_release_eligible, e.retrieval_config, e.eval_cases_hash, "
    "e.summary, e.gate, e.created_at, base_e.summary AS baseline_summary"
)
_EVAL_JOIN = "FROM release_eval_run e LEFT JOIN release_eval_run base_e ON base_e.eval_run_id = e.baseline_eval_run_id"


async def list_release_batches(pool: AsyncConnectionPool, *, limit: int = 30, server_name: str | None = None, running_job_ids: Collection[str] = (), settings: Settings | None = None) -> list[dict[str, Any]]:
    has_srv = bool(server_name and server_name.strip())
    where = "WHERE b.status <> 'no_change' AND b.server_name = %s" if has_srv else "WHERE b.status <> 'no_change'"
    params = tuple(([server_name.strip()] if has_srv else []) + [max(1, min(200, int(limit)))])
    cfg = build_retrieval_config_snapshot(settings)
    async with pool.connection() as conn:
        state = await read_runtime_state_from_pg(pool, conn=conn)
        active_base = await get_formal_baseline(pool, state.active_index_version, conn=conn, include_results=False)
        rows = await _fetch(
            pool,
            f"""SELECT b.*,
                       (SELECT row_to_json(t) FROM (SELECT {_EVAL_META_SELECT} {_EVAL_JOIN} WHERE e.release_id=b.release_id ORDER BY e.created_at DESC LIMIT 1) t) AS latest_eval_json,
                       (SELECT row_to_json(t) FROM (SELECT {_EVAL_META_SELECT} {_EVAL_JOIN} WHERE e.eval_run_id=b.eligible_eval_run_id) t) AS eligible_eval_json
                FROM release_batch b {where} ORDER BY b.created_at DESC LIMIT %s;""",
            params, conn=conn, many=True,
        )
    return [
        _derive_batch_view(
            {k: v for k, v in r.items() if k not in ("latest_eval_json", "eligible_eval_json")},
            state=state, eligible_eval=_ser_eval_run(r.get("eligible_eval_json")), latest_eval=_ser_eval_run(r.get("latest_eval_json")),
            active_baseline=active_base, current_cfg=cfg, running_job_ids=running_job_ids, include_heavy=False,
        )
        for r in rows
    ]


async def get_release_batch_detail(pool: AsyncConnectionPool, release_id: str, *, running_job_ids: Collection[str] = (), settings: Settings | None = None) -> dict[str, Any] | None:
    cfg = build_retrieval_config_snapshot(settings)
    async with pool.connection() as conn:
        row = await _fetch(pool, "SELECT * FROM release_batch WHERE release_id=%s;", (release_id,), conn=conn)
        if row is None:
            return None
        state = await read_runtime_state_from_pg(pool, conn=conn)
        active_base = await get_formal_baseline(pool, state.active_index_version, conn=conn, include_results=False)
        eval_rows = await _fetch(pool, f"SELECT {_EVAL_META_SELECT} {_EVAL_JOIN} WHERE e.release_id=%s ORDER BY e.created_at DESC;", (release_id,), conn=conn, many=True)
        latest_full = (
            _ser_eval_run(await _fetch(pool, f"SELECT e.*, base_e.summary AS baseline_summary {_EVAL_JOIN} WHERE e.eval_run_id=%s;", (eval_rows[0]["eval_run_id"],), conn=conn))
            if eval_rows else None
        )
        if latest_full:
            latest_full.pop("eval_cases", None)
    eval_list = [_ser_eval_run(r) for r in eval_rows]
    eligible_eval = next((e for e in eval_list if e and e["eval_run_id"] == row.get("eligible_eval_run_id")), None)
    detail = _derive_batch_view(row, state=state, eligible_eval=eligible_eval, latest_eval=latest_full, active_baseline=active_base, current_cfg=cfg, running_job_ids=running_job_ids, include_heavy=True)
    detail["eval_runs"] = eval_list
    detail["active_baseline"] = {k: v for k, v in active_base.items() if k != "eval_cases"} if active_base else None
    return detail
