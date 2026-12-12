"""3.4 热更新与 MCP 纳入/重纳入核心流水线（影子快照构建、覆盖描述调优、原子放行、秒级回滚、快通道启停、下游监听）。"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import redis.asyncio as aioredis
from fastmcp import Client
from fastmcp.client.messages import MessageHandler
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from pgvector import Vector
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from backend.core.database import (
    bump_perm_version,
    bump_registry_version,
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    get_active_index_version,
    get_prev_index_version,
    set_active_index_version,
)
from backend.core.logging import setup_logging
from backend.core.server_registry import get_gateway_policy_config, get_server_by_name, sync_servers_to_db
from backend.core.settings import Settings, get_settings
from backend.gateway.cache import build_downstream_cache_config
from backend.gateway.onboarding import (
    build_candidate_eval_cases,
    bump_schema_version,
    compute_raw_schema_hash,
    compute_schema_hash,
    inspect_tool_quality,
    normalize_tool_metadata,
    rewrite_tool_description_offline,
)
from backend.gateway.retriever import get_synonyms_config, strip_reserved_schema_fields
from backend.core.schema import DEFAULT_SEED_INDEX_VERSION, ensure_tables
from backend.gateway.onboarding import build_embedding_text, compute_tool_content_hash

__all__ = [
    "bump_schema_version",
    "compute_schema_hash",
    "generate_candidate_version",
    "promote_index_version",
    "rollback_index_version",
    "stage_description_override",
    "stage_server_sync",
    "toggle_tool_enabled",
    "watch_mcp_server",
]

_SNAP_COLS = (
    "index_version", "tool_name", "server_name", "category", "require_approval",
    "description", "description_override", "effective_description",
    "raw_description", "raw_schema_hash", "input_schema", "schema_hash", "schema_version",
    "examples", "constraints", "cacheable", "cache_ttl_sec",
    "cache_entity_type", "cache_entity_arg", "cache_scope",
    "is_enabled", "target_roles", "change_type", "embedding_model", "content_hash", "embedding",
)
_SNAP_INSERT_SQL = (
    f"INSERT INTO tool_index_snapshot ({', '.join(_SNAP_COLS)}, created_at) "
    f"VALUES ({', '.join(f'%({c})s' for c in _SNAP_COLS)}, NOW()) "
    f"ON CONFLICT (index_version, tool_name) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _SNAP_COLS[2:])
    + ", created_at = NOW();"
)
_REG_COLS = (
    "tool_name", "server_name", "category", "require_approval",
    "description", "description_override", "raw_description", "raw_schema_hash",
    "input_schema", "schema_hash", "schema_version", "examples", "constraints",
    "is_enabled", "cacheable", "cache_ttl_sec",
    "cache_entity_type", "cache_entity_arg", "cache_scope", "content_hash", "embedding",
)
_ISOLATED_REG_UPSERT_SQL = (
    f"INSERT INTO tool_registry ({', '.join(_REG_COLS)}, updated_at) "
    f"VALUES ({', '.join('FALSE' if c == 'is_enabled' else f'%({c})s' for c in _REG_COLS)}, NOW()) "
    f"ON CONFLICT (tool_name) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _REG_COLS[1:] if c != "description_override")
    + ", updated_at = NOW();"
)
_PROMOTE_REG_SQL = (
    f"INSERT INTO tool_registry ({', '.join(_REG_COLS)}, updated_at) "
    f"SELECT {', '.join(_REG_COLS)}, NOW() "
    f"FROM tool_index_snapshot WHERE index_version = %s "
    f"ON CONFLICT (tool_name) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _REG_COLS[1:])
    + ", updated_at = NOW();"
)


def generate_candidate_version(prefix: str = "cand") -> str:
    return f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def _clean_roles(roles: Sequence[str] | None, *, default: Sequence[str] = ("admin",)) -> list[str]:
    return list(dict.fromkeys(str(r).strip() for r in (roles or ()) if str(r).strip())) or list(default)


async def _emit(
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None,
    event: str,
    *,
    step: int | None = None,
    message: str = "",
    payload: dict[str, Any] | None = None,
) -> None:
    if on_event is None:
        return
    res = on_event({
        "event": event,
        "step": step,
        "message": message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "payload": payload or {},
    })
    if inspect.isawaitable(res):
        await res


@asynccontextmanager
async def _managed_deps(
    *,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
    need_embeddings: bool = False,
):
    settings = get_settings()
    setup_logging(settings.log_level)
    eff_pool = pool or await create_pg_pool(settings)
    eff_redis = redis_client or await create_redis_client(settings)
    eff_emb = embeddings if (embeddings is not None or not need_embeddings) else create_embeddings(settings)
    try:
        yield settings, eff_pool, eff_redis, eff_emb
    finally:
        if redis_client is None:
            await eff_redis.aclose()
        if pool is None:
            await eff_pool.close()


def _snap_params(index_version: str, row: dict[str, Any], embedding_model: str, **overrides: Any) -> dict[str, Any]:
    merged = {**row, **overrides}
    return {
        "index_version": index_version,
        "tool_name": merged["tool_name"],
        "server_name": merged["server_name"],
        "category": merged["category"],
        "require_approval": bool(merged.get("require_approval", False)),
        "description": merged["description"],
        "description_override": merged.get("description_override"),
        "effective_description": merged["effective_description"],
        "raw_description": merged.get("raw_description"),
        "raw_schema_hash": merged.get("raw_schema_hash"),
        "input_schema": Jsonb(merged["input_schema"]),
        "schema_hash": merged["schema_hash"],
        "schema_version": merged["schema_version"],
        "examples": Jsonb(merged.get("examples") or []),
        "constraints": Jsonb(merged.get("constraints") or []),
        "cacheable": bool(merged.get("cacheable", False)),
        "cache_ttl_sec": int(merged.get("cache_ttl_sec") or 0),
        "cache_entity_type": merged.get("cache_entity_type"),
        "cache_entity_arg": merged.get("cache_entity_arg"),
        "cache_scope": merged.get("cache_scope") or "private",
        "is_enabled": bool(merged.get("is_enabled", True)),
        "target_roles": _clean_roles(merged.get("target_roles")),
        "change_type": merged.get("change_type", "unchanged"),
        "embedding_model": embedding_model,
        "content_hash": merged["content_hash"],
        "embedding": merged["embedding"],
    }


async def _clone_snapshot(
    conn: Any,
    *,
    src_version: str,
    dst_version: str,
    exclude_tools: Sequence[str],
    reset_change_type: bool = True,
) -> None:
    select_cols = ", ".join(
        "%s" if c == "index_version" else ("'unchanged'" if (reset_change_type and c == "change_type") else c)
        for c in _SNAP_COLS
    )
    await conn.execute(
        f"INSERT INTO tool_index_snapshot ({', '.join(_SNAP_COLS)}, created_at) "
        f"SELECT {select_cols}, NOW() FROM tool_index_snapshot "
        f"WHERE index_version = %s AND NOT (tool_name = ANY(%s::text[]));",
        (dst_version, src_version, list(exclude_tools)),
    )


async def stage_server_sync(
    server_name: str,
    *,
    force: bool = False,
    disable_missing: bool = False,
    target_roles: Sequence[str] | None = None,
    export_eval_path: Path | None = None,
    rewrite_llm: Any = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
) -> dict[str, Any]:
    """①②③ 拉取下游 tools/list → 3.7 质检重写与规范化 → 构建隔离影子快照（不修改线上 active 与已有线上行）。"""
    policy = get_gateway_policy_config()
    async with _managed_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        settings, eff_pool, eff_redis, eff_emb
    ):
        assert eff_emb is not None
        await ensure_tables(eff_pool, settings.embedding_dim)
        await sync_servers_to_db(eff_pool)

        server = await get_server_by_name(eff_pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")
        if not server.is_enabled:
            raise RuntimeError(f"下游服务 {server_name} 当前处于禁用状态 (is_enabled=false)")

        t_fetch = time.perf_counter()
        async with Client(
            server.build_transport(), timeout=server.timeout_sec, cache=build_downstream_cache_config()
        ) as client:
            tools_cap = getattr(getattr(getattr(client, "initialize_result", None), "capabilities", None), "tools", None)
            list_changed_supported = bool(getattr(tools_cap, "listChanged", False))
            remote_tools = await client.list_tools()
        fetch_ms = round((time.perf_counter() - t_fetch) * 1000, 2)

        logger.info(
            "从下游服务 {} ({}, listChanged={}) 拉取到 {} 个工具",
            server.server_name, server.url, list_changed_supported, len(remote_tools),
        )
        await _emit(
            on_event, "downstream_fetched", step=1,
            message=f"已拉取 {len(remote_tools)} 个工具（耗时 {fetch_ms}ms，listChanged={list_changed_supported}）",
            payload={
                "server_name": server.server_name, "url": server.url, "transport": server.transport,
                "list_changed_supported": list_changed_supported,
                "remote_total": len(remote_tools), "fetch_ms": fetch_ms,
            },
        )
        active_version = await get_active_index_version(eff_redis)

        async with eff_pool.connection() as conn:
            active_rows = {
                r["tool_name"]: r
                for r in await (await conn.execute("SELECT * FROM tool_index_snapshot WHERE index_version = %s;", (active_version,))).fetchall()
            }
            registry_rows = {
                r["tool_name"]: r
                for r in await (await conn.execute("SELECT * FROM tool_registry WHERE server_name = %s;", (server.server_name,))).fetchall()
            }

        synonyms = get_synonyms_config()
        llm_client, rewritten_count, classified_count, unchanged_count = rewrite_llm, 0, 0, 0
        to_embed, reused_changed, added_names, updated_names, schema_bumped_names = [], [], [], [], []
        generated_eval_cases: list[dict[str, Any]] = []
        tool_details: list[dict[str, Any]] = []
        remote_names: set[str] = set()
        remote_total = len(remote_tools)

        for idx, tool in enumerate(remote_tools, 1):
            tname = tool.name
            remote_names.add(tname)
            raw_desc = tool.description or ""
            raw_schema = getattr(tool, "input_schema", None) or {"type": "object", "properties": {}}
            raw_schema_hash = compute_raw_schema_hash(raw_schema)
            raw_props = set((raw_schema.get("properties") or {}).keys()) if isinstance(raw_schema, dict) else set()
            raw_req = set(raw_schema.get("required") or []) if isinstance(raw_schema, dict) else set()
            stripped_reserved = sorted((raw_props | raw_req) & set(policy.stripped_fields))

            prev_live, prev_reg = active_rows.get(tname), registry_rows.get(tname)
            prev = prev_live or prev_reg
            is_new = prev_live is None

            raw_ovr = (prev_reg or {}).get("description_override") or (prev_live or {}).get("description_override")
            desc_override = raw_ovr.strip() if isinstance(raw_ovr, str) and raw_ovr.strip() else None
            roles = _clean_roles(target_roles) if is_new else _clean_roles((prev_live or {}).get("target_roles"))

            reuse_prev_chash = False
            quality_issues: list[str] = []
            llm_triggered = False
            llm_trace: dict[str, Any] | None = None
            applied_param_patches: dict[str, dict[str, Any]] = {}
            tool_eval_cases: list[dict[str, Any]] = []

            # 审批策略：已有工具保留平台配置；首次接入默认 False，仅显式配置审批的工具拦截
            require_approval = bool(prev["require_approval"]) if prev is not None else False
            raw_same = bool(prev and prev["raw_description"] == raw_desc and prev["raw_schema_hash"] == raw_schema_hash)
            if raw_same and not force:
                governance_mode = "reused_cached_rewrite"
                category = prev["category"]
                tdesc, tschema, tconstraints = prev["description"], prev["input_schema"], prev["constraints"] or []
                reuse_prev_chash = True
            else:
                clean_qc = strip_reserved_schema_fields(raw_schema, policy.stripped_fields)
                quality_issues = inspect_tool_quality(raw_desc, clean_qc)
                governance_mode = "rewrite_and_classify" if quality_issues else "classify_only_keep_raw"
                await _emit(
                    on_event, "tool_llm_start", step=2,
                    message=f"[{idx}/{remote_total}] 正在调用离线 LLM 处理 {tname} ({governance_mode})",
                    payload={"index": idx, "total": remote_total, "tool_name": tname, "governance_mode": governance_mode, "quality_issues": quality_issues},
                )
                trace_buf: dict[str, Any] = {}
                llm_out = await rewrite_tool_description_offline(
                    tool_name=tname,
                    raw_description=raw_desc,
                    clean_schema=clean_qc,
                    server_name=server.server_name,
                    known_categories=synonyms.known_categories,
                    examples=(prev or {}).get("examples") or (),
                    issues=quality_issues,
                    llm=llm_client,
                    settings=settings,
                    trace_out=trace_buf,
                )
                llm_triggered = True
                llm_trace = trace_buf
                category = llm_out.category
                rewritten = llm_out if quality_issues else None
                if quality_issues:
                    rewritten_count += 1
                else:
                    classified_count += 1
                if llm_out.eval_queries:
                    tool_eval_cases = build_candidate_eval_cases(tool_name=tname, queries=llm_out.eval_queries, roles=roles)
                    generated_eval_cases.extend(tool_eval_cases)
                norm = normalize_tool_metadata(
                    tool_name=tname, raw_description=raw_desc, raw_input_schema=raw_schema,
                    stripped_fields=policy.stripped_fields, rewritten=rewritten,
                    existing_constraints=prev["constraints"] if prev else (),
                )
                tdesc, tschema, tconstraints = norm["description"], norm["input_schema"], norm["constraints"]
                stripped_reserved = norm["stripped_reserved_fields"]
                applied_param_patches = norm["applied_param_patches"]
            cacheable = bool(prev["cacheable"]) if prev else False
            cache_ttl_sec = int(prev["cache_ttl_sec"]) if prev else 0
            cache_scope = (prev.get("cache_scope") if prev else None) or "private"
            ce_type, ce_arg = (prev.get("cache_entity_type"), prev.get("cache_entity_arg")) if prev else (None, None)

            eff_desc = desc_override or tdesc
            new_shash = compute_schema_hash(tschema, policy.stripped_fields)
            prev_shash, prev_sver = ((prev.get("schema_hash") or ""), (prev.get("schema_version") or "")) if prev else ("", "")
            schema_bumped = bool(prev and prev_shash and prev_shash != new_shash)
            if prev is None:
                schema_version = bump_schema_version(None, new_shash)
            elif schema_bumped:
                schema_version = bump_schema_version(prev_sver, new_shash)
                schema_bumped_names.append(tname)
            else:
                schema_version = prev_sver or bump_schema_version(None, new_shash)

            emb_text = build_embedding_text(tname, category, eff_desc, tschema, policy.stripped_fields)
            prev_eff_desc = ((prev.get("description_override") or "").strip() or prev["description"]) if prev else ""
            chash = (
                prev["content_hash"]
                if (reuse_prev_chash and prev is not None and eff_desc == prev_eff_desc)
                else compute_tool_content_hash(emb_text, settings.embedding_model)
            )
            rec: dict[str, Any] = {
                "tool_name": tname, "server_name": server.server_name,
                "category": category, "require_approval": require_approval, "description": tdesc, "description_override": desc_override,
                "effective_description": eff_desc, "raw_description": raw_desc, "raw_schema_hash": raw_schema_hash,
                "input_schema": tschema, "schema_hash": new_shash, "schema_version": schema_version,
                "examples": (prev or {}).get("examples") or [], "constraints": tconstraints,
                "cacheable": cacheable, "cache_ttl_sec": cache_ttl_sec, "cache_entity_type": ce_type,
                "cache_entity_arg": ce_arg, "cache_scope": cache_scope,
                "is_enabled": True if prev_live is None else bool(prev_live["is_enabled"]),
                "target_roles": roles, "content_hash": chash, "emb_text": emb_text, "prev_live": prev_live,
            }

            change_reasons: list[str] = []
            skip_reason: str | None = None
            if is_new:
                same_iso = bool(
                    not force and prev_reg
                    and prev_reg["raw_description"] == raw_desc and prev_reg["raw_schema_hash"] == raw_schema_hash
                    and prev_reg["content_hash"] == chash and (prev_reg.get("schema_hash") or "") == new_shash
                    and target_roles is None
                )
                if same_iso:
                    unchanged_count += 1
                    change_type, status_badge, skip_reason, embedding_action = "unchanged", "unchanged", "unchanged_isolated_staging", "skipped"
                else:
                    change_type, status_badge = "added", "added"
                    change_reasons = [
                        label for label, cond in (
                            ("new_tool", True),
                            ("force_sync", force),
                            ("raw_description_changed", bool(prev_reg and prev_reg["raw_description"] != raw_desc)),
                            ("raw_schema_changed", bool(prev_reg and prev_reg["raw_schema_hash"] != raw_schema_hash)),
                            ("roles_changed", bool(prev_reg and target_roles is not None)),
                        ) if cond
                    ]
                    rec["change_type"] = "added"
                    added_names.append(tname)
                    if not force and prev_reg and prev_reg["content_hash"] == chash:
                        rec["embedding"] = prev_reg["embedding"]
                        reused_changed.append(rec)
                        embedding_action = "reused"
                    else:
                        to_embed.append(rec)
                        embedding_action = "embedded"
            else:
                assert prev_live is not None
                change_reasons = [
                    label for label, cond in (
                        ("force_sync", force),
                        ("schema_version_bumped", schema_bumped),
                        ("schema_hash_changed", (prev_live.get("schema_hash") or "") != new_shash),
                        ("content_hash_changed", prev_live["content_hash"] != chash),
                        ("category_changed", prev_live["category"] != category),
                        ("require_approval_changed", bool(prev_live["require_approval"]) != require_approval),
                        ("effective_description_changed", prev_live["effective_description"] != eff_desc),
                        ("description_changed", prev_live["description"] != tdesc),
                        ("raw_description_changed", prev_live["raw_description"] != raw_desc),
                        ("raw_schema_hash_changed", prev_live["raw_schema_hash"] != raw_schema_hash),
                        ("constraints_changed", (prev_live.get("constraints") or []) != tconstraints),
                    ) if cond
                ]
                if not change_reasons:
                    unchanged_count += 1
                    change_type, embedding_action = "unchanged", "skipped"
                    manual_disabled = not bool(prev_live["is_enabled"])
                    status_badge = "disabled_manual" if manual_disabled else "unchanged"
                    skip_reason = "manual_disabled_preserved" if manual_disabled else "unchanged_live_dual_hash"
                else:
                    change_type, status_badge = "updated", "updated"
                    rec["change_type"] = "updated"
                    updated_names.append(tname)
                    if not force and prev_live["content_hash"] == chash:
                        rec["embedding"] = prev_live["embedding"]
                        reused_changed.append(rec)
                        embedding_action = "reused"
                    else:
                        to_embed.append(rec)
                        embedding_action = "embedded"

            detail = {
                "tool_name": tname, "server_name": server.server_name,
                "change_type": change_type, "status_badge": status_badge, "change_reasons": change_reasons,
                "skip_reason": skip_reason, "embedding_action": embedding_action,
                "schema_version": schema_version, "schema_bumped": schema_bumped, "target_roles": roles,
                "governance_mode": governance_mode, "quality_issues": quality_issues,
                "llm_triggered": llm_triggered, "llm_trace": llm_trace,
                "raw_description": raw_desc, "description": tdesc, "description_override": desc_override,
                "effective_description": eff_desc, "constraints": list(tconstraints),
                "category": category, "require_approval": require_approval, "applied_param_patches": applied_param_patches,
                "security_normalization": {
                    "stripped_reserved_fields": stripped_reserved, "cache_scope": cache_scope,
                    "cacheable": cacheable, "cache_ttl_sec": cache_ttl_sec,
                    "isolated_registry_enabled": False if is_new else bool(prev_live["is_enabled"]),
                },
                "candidate_eval_cases": tool_eval_cases,
            }
            tool_details.append(detail)
            await _emit(
                on_event, "tool_processed", step=2,
                message=f"[{idx}/{remote_total}] {tname}: {status_badge} ({governance_mode}, embedding={embedding_action})",
                payload={"index": idx, "total": remote_total, "detail": detail},
            )

        missing_disabled = (
            sorted(
                n for n, r in active_rows.items()
                if r["server_name"] == server.server_name and bool(r["is_enabled"]) and n not in remote_names
            )
            if disable_missing
            else []
        )
        for name in missing_disabled:
            old_row = active_rows[name]
            miss_detail = {
                "tool_name": name, "server_name": server.server_name,
                "change_type": "disabled", "status_badge": "disabled_missing",
                "change_reasons": ["missing_from_remote"], "governance_mode": "disabled_missing",
                "category": old_row.get("category") or "", "require_approval": bool(old_row.get("require_approval", False)),
                "description": old_row.get("description") or "",
            }
            tool_details.append(miss_detail)
            await _emit(
                on_event, "tool_processed", step=2,
                message=f"下游已移除工具 {name}，在待发版本中标记禁用",
                payload={"index": remote_total, "total": remote_total, "detail": miss_detail},
            )

        changed_records = [*to_embed, *reused_changed]

        if not changed_records and not missing_disabled:
            iso_none = {
                "candidate_version": None, "active_index_version_unchanged": active_version,
                "isolated_new_tools_count": 0, "isolated_new_tools_enabled_in_registry": False,
                "live_registry_untouched": True, "live_search_cache_untouched": True,
            }
            await _emit(
                on_event, "snapshot_staged", step=3,
                message=f"全部 {unchanged_count} 个工具无变化，跳过向量化与待发版本构建（0 LLM / 0 Embedding）",
                payload={"candidate_version": None, "isolation_check": iso_none},
            )
            return {
                "server_name": server.server_name,
                "list_changed_supported": list_changed_supported, "active_index_version": active_version,
                "candidate_version": None, "remote_total": remote_total, "fetch_ms": fetch_ms,
                "rewritten_offline": rewritten_count, "classified_offline": classified_count,
                "synced_embedded": 0, "reused_embeddings": 0, "unchanged_skipped": unchanged_count,
                "embedding_model": settings.embedding_model, "embed_ms": 0.0,
                "added_tools": [], "updated_tools": [], "disabled_missing": 0,
                "disabled_missing_tools": [], "schema_bumped_tools": [],
                "generated_eval_cases": [], "exported_eval_path": None,
                "isolation_check": iso_none, "tool_details": tool_details,
            }

        embed_ms = 0.0
        if to_embed:
            logger.info("检测到 {} 个新增/变更工具，调用 {} 增量向量化...", len(to_embed), settings.embedding_model)
            t_emb = time.perf_counter()
            for rec, vec in zip(to_embed, await eff_emb.aembed_documents([r["emb_text"] for r in to_embed])):
                rec["embedding"] = Vector(vec)
            embed_ms = round((time.perf_counter() - t_emb) * 1000, 2)
        await _emit(
            on_event, "embedding_done", step=3,
            message=f"增量向量化完成（新算 {len(to_embed)} 条，复用 {len(reused_changed)} 条，耗时 {embed_ms}ms）",
            payload={"to_embed_count": len(to_embed), "reused_count": len(reused_changed), "skipped_count": unchanged_count, "embedding_model": settings.embedding_model, "embed_ms": embed_ms},
        )

        cand_ver = generate_candidate_version()
        exclude = {r["tool_name"] for r in changed_records} | set(missing_disabled)

        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await _clone_snapshot(conn, src_version=active_version, dst_version=cand_ver, exclude_tools=list(exclude))
                for rec in changed_records:
                    params = _snap_params(cand_ver, rec, settings.embedding_model)
                    await conn.execute(_SNAP_INSERT_SQL, params)
                    # 仅对尚未上线的全新工具落 is_enabled=FALSE 隔离记录；绝不改已有在线工具的 tool_registry 行
                    if rec["prev_live"] is None:
                        await conn.execute(_ISOLATED_REG_UPSERT_SQL, params)
                for name in missing_disabled:
                    await conn.execute(
                        _SNAP_INSERT_SQL,
                        _snap_params(cand_ver, active_rows[name], settings.embedding_model, is_enabled=False, change_type="disabled"),
                    )

        exported_path_str: str | None = None
        if export_eval_path is not None and generated_eval_cases:
            export_eval_path.parent.mkdir(parents=True, exist_ok=True)
            export_payload = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "server_name": server.server_name,
                "candidate_version": cand_ver,
                "note": "离线 LLM 自动生成的冷启动候选测试题，请人工扫一眼确认/微调后传给 --extra-eval",
                "cases": generated_eval_cases,
            }
            export_eval_path.write_text(json.dumps(export_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            exported_path_str = str(export_eval_path)
            logger.info("已导出 {} 条冷启动候选评测题至 {}", len(generated_eval_cases), exported_path_str)

        isolation_check = {
            "candidate_version": cand_ver,
            "active_index_version_unchanged": active_version,
            "isolated_new_tools_count": len(added_names),
            "isolated_new_tools_enabled_in_registry": False,
            "live_registry_untouched": True,
            "live_search_cache_untouched": True,
        }
        await _emit(
            on_event, "snapshot_staged", step=3,
            message=f"待发版本 {cand_ver} 构建完成（线上 {active_version} 未受影响）",
            payload={"candidate_version": cand_ver, "isolation_check": isolation_check, "exported_eval_path": exported_path_str},
        )

        summary = {
            "server_name": server.server_name,
            "list_changed_supported": list_changed_supported, "active_index_version": active_version,
            "candidate_version": cand_ver, "remote_total": remote_total, "fetch_ms": fetch_ms,
            "rewritten_offline": rewritten_count, "classified_offline": classified_count,
            "synced_embedded": len(to_embed), "reused_embeddings": len(reused_changed),
            "unchanged_skipped": unchanged_count, "embedding_model": settings.embedding_model, "embed_ms": embed_ms,
            "added_tools": added_names, "updated_tools": updated_names,
            "disabled_missing": len(missing_disabled), "disabled_missing_tools": missing_disabled,
            "schema_bumped_tools": schema_bumped_names,
            "generated_eval_cases": generated_eval_cases,
            "exported_eval_path": exported_path_str,
            "isolation_check": isolation_check,
            "tool_details": tool_details,
        }
        logger.info("下游服务 {} 影子快照构建完成 (active={} -> cand={})", server.server_name, active_version, cand_ver)
        return summary


async def stage_description_override(
    tool_name: str,
    description_override: str | None,
    *,
    base_version: str | None = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
) -> dict[str, Any]:
    """设置/清除平台 description_override，仅重算该单工具向量并生成新影子快照（不污染线上）。"""
    policy = get_gateway_policy_config()
    async with _managed_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        settings, eff_pool, eff_redis, eff_emb
    ):
        assert eff_emb is not None
        source_ver = (base_version or "").strip() or await get_active_index_version(eff_redis)
        async with eff_pool.connection() as conn:
            target = await (
                await conn.execute(
                    "SELECT * FROM tool_index_snapshot WHERE index_version = %s AND tool_name = %s;",
                    (source_ver, tool_name),
                )
            ).fetchone()
        if target is None:
            raise ValueError(f"在快照版本 {source_ver} 中未找到工具: {tool_name}")

        cleaned_ovr = description_override.strip() if description_override and description_override.strip() else None
        eff_desc = cleaned_ovr or target["description"]
        emb_text = build_embedding_text(tool_name, target["category"], eff_desc, target["input_schema"], policy.stripped_fields)
        chash = compute_tool_content_hash(emb_text, settings.embedding_model)
        new_vec = Vector(await eff_emb.aembed_query(emb_text))
        cand_ver = generate_candidate_version("cand_ovr")
        next_type = "added" if target["change_type"] == "added" else "override_updated"

        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await _clone_snapshot(
                    conn, src_version=source_ver, dst_version=cand_ver, exclude_tools=[tool_name], reset_change_type=False
                )
                await conn.execute(
                    _SNAP_INSERT_SQL,
                    _snap_params(
                        cand_ver, target, settings.embedding_model,
                        description_override=cleaned_ovr, effective_description=eff_desc,
                        change_type=next_type, content_hash=chash, embedding=new_vec,
                    ),
                )

        return {
            "base_version": source_ver, "candidate_version": cand_ver, "tool_name": tool_name,
            "description_override": cleaned_ovr, "effective_description": eff_desc,
        }


async def _apply_snapshot_to_registry(
    pool: AsyncConnectionPool, *, target_version: str
) -> tuple[int, list[str], int, int]:
    """在单事务内直接由 PG 将目标快照原子同步到 tool_registry，并对账该版本精确角色 policy。"""
    async with pool.connection() as conn:
        meta_rows = await (
            await conn.execute(
                "SELECT tool_name, is_enabled, change_type FROM tool_index_snapshot WHERE index_version = %s;",
                (target_version,),
            )
        ).fetchall()
        if not meta_rows:
            raise ValueError(f"tool_index_snapshot 中不存在版本: {target_version}")

        enabled_names = [r["tool_name"] for r in meta_rows if bool(r["is_enabled"])]
        newly_enabled = [r["tool_name"] for r in meta_rows if r["change_type"] == "added" and bool(r["is_enabled"])]
        async with conn.transaction():
            await conn.execute(_PROMOTE_REG_SQL, (target_version,))
            del_cur = await conn.execute(
                "DELETE FROM policy p "
                "WHERE p.subject_type = 'role' AND p.effect = 'allow' "
                "AND p.tool_name <> '*' AND p.tool_name NOT LIKE '%%:*' "
                "AND NOT EXISTS ("
                "SELECT 1 FROM tool_index_snapshot s "
                "WHERE s.index_version = %s AND s.tool_name = p.tool_name AND p.subject_id = ANY(s.target_roles)"
                ");",
                (target_version,),
            )
            ins_cur = await conn.execute(
                "INSERT INTO policy (subject_type, subject_id, tool_name, effect, updated_at) "
                "SELECT 'role', role_id, s.tool_name, 'allow', NOW() "
                "FROM tool_index_snapshot s, UNNEST(s.target_roles) AS role_id "
                "WHERE s.index_version = %s AND s.is_enabled = TRUE AND role_id <> 'admin' "
                "ON CONFLICT (subject_type, subject_id, tool_name) DO UPDATE "
                "SET effect = 'allow', updated_at = NOW() WHERE policy.effect <> 'allow';",
                (target_version,),
            )
            if enabled_names:
                await conn.execute(
                    "UPDATE tool_registry SET is_enabled = FALSE, updated_at = NOW() "
                    "WHERE is_enabled = TRUE AND NOT (tool_name = ANY(%s::text[]));",
                    (enabled_names,),
                )
            else:
                await conn.execute("UPDATE tool_registry SET is_enabled = FALSE, updated_at = NOW() WHERE is_enabled = TRUE;")
        return len(meta_rows), newly_enabled, int(ins_cur.rowcount or 0), int(del_cur.rowcount or 0)


async def _prune_old_snapshots(pool: AsyncConnectionPool, *, protected: Sequence[str], keep_recent: int = 5) -> int:
    keep = {v for v in protected if v} | {DEFAULT_SEED_INDEX_VERSION}
    async with pool.connection() as conn:
        rows = await (
            await conn.execute(
                "SELECT index_version FROM tool_index_snapshot GROUP BY index_version ORDER BY MAX(created_at) DESC;"
            )
        ).fetchall()
        keep.update(str(r["index_version"]) for r in rows[: max(1, keep_recent)])
        stale = [str(r["index_version"]) for r in rows if str(r["index_version"]) not in keep]
        if stale:
            async with conn.transaction():
                await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);", (stale,))
        return len(stale)


async def promote_index_version(
    target_version: str,
    *,
    keep_recent_versions: int = 5,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """⑤ 原子放行影子版本到数据面：同步 tool_registry + 对账 policy + 切版本指针 + 递增版本号。"""
    async with _managed_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        total, newly_enabled, pol_upserted, pol_deleted = await _apply_snapshot_to_registry(
            eff_pool, target_version=target_version
        )
        prev_ver, new_ver = await set_active_index_version(eff_redis, target_version, record_previous=True)
        reg_ver = await bump_registry_version(eff_redis)
        perm_ver = await bump_perm_version(eff_redis) if (pol_upserted + pol_deleted) > 0 else None
        pruned = await _prune_old_snapshots(eff_pool, protected=[new_ver, prev_ver or ""], keep_recent=keep_recent_versions)
        return {
            "previous_version": prev_ver, "active_index_version": new_ver, "promoted_tools": total,
            "newly_enabled_tools": newly_enabled, "policies_upserted": pol_upserted, "policies_deleted": pol_deleted,
            "registry_version": reg_ver, "perm_version": perm_ver, "pruned_old_versions": pruned,
        }


async def rollback_index_version(
    target_version: str | None = None,
    *,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """秒级无损回滚到指定（或上一）历史版本：零重算 Embedding，完整还原向量/描述/Schema/policy。"""
    async with _managed_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        resolved = (target_version or "").strip() or (await get_prev_index_version(eff_redis) or "")
        if not resolved:
            raise ValueError("未指定回滚目标版本，且 Redis 中无 mcp:prev_index_version 记录")
        total, _, pol_upserted, pol_deleted = await _apply_snapshot_to_registry(eff_pool, target_version=resolved)
        prev_ver, new_ver = await set_active_index_version(eff_redis, resolved, record_previous=True)
        reg_ver = await bump_registry_version(eff_redis)
        perm_ver = await bump_perm_version(eff_redis) if (pol_upserted + pol_deleted) > 0 else None
        return {
            "rolled_back_from": prev_ver, "active_index_version": new_ver,
            "restored_tools": total, "policies_upserted": pol_upserted, "policies_deleted": pol_deleted,
            "registry_version": reg_ver, "perm_version": perm_ver,
        }


async def toggle_tool_enabled(
    tool_name: str,
    *,
    enabled: bool,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：启停指定工具并递增 registry_version，无需重算向量。"""
    async with _managed_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        active_ver = await get_active_index_version(eff_redis)
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "UPDATE tool_registry SET is_enabled = %s, updated_at = NOW() WHERE tool_name = %s;",
                    (bool(enabled), tool_name),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"tool_registry 中不存在工具: {tool_name}")
                await conn.execute(
                    "UPDATE tool_index_snapshot SET is_enabled = %s WHERE index_version = %s AND tool_name = %s;",
                    (bool(enabled), active_ver, tool_name),
                )
        reg_ver = await bump_registry_version(eff_redis)
        return {
            "tool_name": tool_name, "is_enabled": bool(enabled),
            "active_index_version": active_ver, "registry_version": reg_ver,
        }


async def set_tool_require_approval(
    tool_name: str,
    *,
    require_approval: bool,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：显式开启/关闭指定工具的人工审批并同步当前生效快照，无需重算向量。"""
    async with _managed_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        active_ver = await get_active_index_version(eff_redis)
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "UPDATE tool_registry SET require_approval = %s, updated_at = NOW() WHERE tool_name = %s;",
                    (bool(require_approval), tool_name),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"tool_registry 中不存在工具: {tool_name}")
                await conn.execute(
                    "UPDATE tool_index_snapshot SET require_approval = %s WHERE index_version = %s AND tool_name = %s;",
                    (bool(require_approval), active_ver, tool_name),
                )
        reg_ver = await bump_registry_version(eff_redis)
        return {
            "tool_name": tool_name,
            "require_approval": bool(require_approval),
            "active_index_version": active_ver,
            "registry_version": reg_ver,
        }


class _ToolListChangedHandler(MessageHandler):
    """复用 FastMCP 原生 MessageHandler 捕获下游 notifications/tools/list_changed 通知。"""

    def __init__(self, event: asyncio.Event, server_name: str) -> None:
        self._event = event
        self._server_name = server_name
        self.notification_count = 0

    async def on_tool_list_changed(self, message: Any) -> None:
        self.notification_count += 1
        logger.info("收到下游服务 {} 的 list_changed 通知 (#{}), 唤醒同步", self._server_name, self.notification_count)
        self._event.set()


async def watch_mcp_server(
    server_name: str,
    *,
    poll_interval_sec: float = 60.0,
    disable_missing: bool = False,
    target_roles: Sequence[str] | None = None,
    max_cycles: int | None = None,
    on_staged: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    rewrite_llm: Any = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
) -> list[dict[str, Any]]:
    """3.4 下游同步三件套：MessageHandler 监听 list_changed + 定时轮询 tools/list + 双 hash 跳过。"""
    async with _managed_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        settings, eff_pool, eff_redis, eff_emb
    ):
        await ensure_tables(eff_pool, settings.embedding_dim)
        await sync_servers_to_db(eff_pool)
        server = await get_server_by_name(eff_pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")

        changed_event = asyncio.Event()
        handler = _ToolListChangedHandler(changed_event, server.server_name)
        results: list[dict[str, Any]] = []

        async with Client(
            server.build_transport(), timeout=server.timeout_sec, message_handler=handler, cache=build_downstream_cache_config()
        ):
            cycle = 0
            while max_cycles is None or cycle < max_cycles:
                cycle += 1
                changed_event.clear()
                summary = await stage_server_sync(
                    server.server_name, disable_missing=disable_missing, target_roles=target_roles,
                    rewrite_llm=rewrite_llm, pool=eff_pool, redis_client=eff_redis, embeddings=eff_emb,
                )
                summary.update({"watch_cycle": cycle, "list_changed_notifications": handler.notification_count})
                results.append(summary)
                if summary.get("candidate_version") and on_staged is not None:
                    cb = on_staged(summary)
                    if inspect.isawaitable(cb):
                        await cb
                if max_cycles is not None and cycle >= max_cycles:
                    break
                try:
                    await asyncio.wait_for(changed_event.wait(), timeout=max(0.1, float(poll_interval_sec)))
                except TimeoutError:
                    pass
        return results
