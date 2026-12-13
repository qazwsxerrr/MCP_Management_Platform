"""控制面下游 MCP 同步与监听：tools/list 拉取、双 Hash 差异检测、官方 list_changed 订阅与定时轮询。"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from functools import partial
import hashlib
import inspect
import json
from pathlib import Path
import time
from typing import TYPE_CHECKING, Any
import uuid

import redis.asyncio as aioredis
from fastmcp import Client
from fastmcp.client.messages import MessageHandler
from fastmcp.utilities.json_schema import dereference_refs
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from mcp.client.subscriptions import ListenNotSupportedError, SubscriptionLost
from psycopg_pool import AsyncConnectionPool

from backend.control.onboarding import (
    build_candidate_eval_cases, build_embedding_text, bump_schema_version,
    compute_raw_schema_hash, compute_schema_hash, compute_tool_content_hash,
    inspect_tool_quality, normalize_tool_metadata, rewrite_tool_description_offline,
)
from backend.control.registry import managed_control_deps
from backend.control.release_store import complete_release_sync, create_release_batch, fail_release_stage
from backend.control.snapshot import clean_roles, embed_changed_tools, generate_candidate_version, persist_candidate_snapshot
from backend.core.database import read_runtime_state_from_pg
from backend.core.server_registry import (
    GatewayPolicyConfig, MCPServerConfig, get_gateway_policy_config, get_server_by_name, list_registered_servers,
)
from backend.core.settings import Settings
from backend.gateway.cache import build_downstream_cache_config
from backend.gateway.retriever import get_synonyms_config, strip_reserved_schema_fields

if TYPE_CHECKING:
    from backend.control.api.jobs import GovernanceJobManager


def _supports_list_changed(client: Client) -> bool:
    caps = client.server_capabilities
    return bool(caps and caps.tools and caps.tools.list_changed)


def compute_discovery_fingerprint(
    *, active_version: str, server_name: str, remote_tools: Sequence[Any], disable_missing: bool = False
) -> str:
    """计算下游工具清单在当前正式基线下的确定性指纹（供手动同步与自动发现共用去重）。"""
    canonical = sorted(
        (str(t.name), str(t.description or ""), compute_raw_schema_hash(getattr(t, "input_schema", None) or {"type": "object", "properties": {}}))
        for t in remote_tools
    )
    payload = json.dumps(
        {"active_version": active_version, "server_name": server_name, "disable_missing": bool(disable_missing), "tools": canonical},
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def _schema_has_refs(schema: Any) -> bool:
    return isinstance(schema, Mapping) and (
        "$defs" in schema or "$ref" in schema or "definitions" in schema
        or any(_schema_has_refs(v) for v in schema.values() if isinstance(v, Mapping))
    )


def _is_raw_schema_equivalent(prev: Mapping[str, Any] | None, raw_schema: Mapping[str, Any], raw_schema_hash: str) -> bool:
    """兼容 FastMCP 传输时展开 $defs/$ref 的等价 Schema，避免未变工具误判更新。"""
    if prev is None:
        return False
    if prev.get("raw_schema_hash") == raw_schema_hash:
        return True
    prev_schema = prev.get("input_schema")
    if isinstance(prev_schema, Mapping) and (_schema_has_refs(prev_schema) or _schema_has_refs(raw_schema)):
        try:
            return compute_raw_schema_hash(dereference_refs(copy.deepcopy(dict(prev_schema)))) == compute_raw_schema_hash(
                dereference_refs(copy.deepcopy(dict(raw_schema)))
            )
        except Exception:
            return False
    return False


def _is_raw_unchanged(prev: Mapping[str, Any] | None, raw_desc: str, raw_schema: Mapping[str, Any], raw_schema_hash: str) -> bool:
    return bool(prev is not None and prev["raw_description"] == raw_desc and _is_raw_schema_equivalent(prev, raw_schema, raw_schema_hash))


def _is_live_tool_unchanged(
    tool: Any, active_rows: Mapping[str, Any], registry_rows: Mapping[str, Any], policy: GatewayPolicyConfig, settings: Settings
) -> bool:
    """判断单个远端工具相对当前正式快照是否完全未变（不在正式快照的新工具恒返回 False）。"""
    prev_live = active_rows.get(tool.name)
    if prev_live is None:
        return False
    raw_desc = tool.description or ""
    raw_schema = getattr(tool, "input_schema", None) or {"type": "object", "properties": {}}
    if not _is_raw_unchanged(prev_live, raw_desc, raw_schema, compute_raw_schema_hash(raw_schema)):
        return False
    prev_reg = registry_rows.get(tool.name)
    raw_ovr = (prev_reg or {}).get("description_override") or prev_live.get("description_override")
    eff_desc = (raw_ovr.strip() if isinstance(raw_ovr, str) and raw_ovr.strip() else None) or prev_live["description"]
    prev_eff = (prev_live.get("description_override") or "").strip() or prev_live["description"]
    new_shash = compute_schema_hash(prev_live["input_schema"], policy.stripped_fields)
    chash = (
        prev_live["content_hash"]
        if eff_desc == prev_eff
        else compute_tool_content_hash(build_embedding_text(tool.name, prev_live["category"], eff_desc, prev_live["input_schema"], policy.stripped_fields), settings.embedding_model)
    )
    return (prev_live.get("schema_hash") or "") == new_shash and prev_live["content_hash"] == chash and prev_live["effective_description"] == eff_desc


async def _emit(
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None,
    event: str, *, step: int | None = None, message: str = "", payload: dict[str, Any] | None = None,
) -> None:
    if on_event is None:
        return
    res = on_event({"event": event, "step": step, "message": message, "timestamp": datetime.now(timezone.utc).isoformat(), "payload": payload or {}})
    if inspect.isawaitable(res):
        await res


async def _find_recorded_release(
    pool: AsyncConnectionPool, *, server_name: str, base_version: str, fingerprint: str, include_no_change: bool = False
) -> str | None:
    statuses = ["staged", "no_change"] if include_no_change else ["staged"]
    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT release_id FROM release_batch WHERE server_name = %s AND base_version = %s "
                "AND diff_summary->>'discovery_fingerprint' = %s AND status = ANY(%s::text[]) ORDER BY created_at DESC LIMIT 1;",
                (server_name, base_version, fingerprint, statuses),
            )
        ).fetchone()
    return str(row["release_id"]) if row is not None else None


async def stage_server_sync(
    server_name: str,
    *,
    force: bool = False,
    disable_missing: bool = False,
    target_roles: Sequence[str] | None = None,
    export_eval_path: Path | None = None,
    eval_set_name: str | None = None,
    release_id: str | None = None,
    sync_job_id: str | None = None,
    operator: str = "control_plane",
    skip_if_unchanged_or_staged: bool = False,
    rewrite_llm: Any = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    downstream_client: Client | None = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
) -> dict[str, Any]:
    """①②③ 拉取下游 tools/list → 3.7 质检重写与规范化 → 构建隔离影子快照并持久化 Release 批次。"""
    policy = get_gateway_policy_config()
    async with managed_control_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        settings, eff_pool, _, eff_emb
    ):
        assert eff_emb is not None
        server = await get_server_by_name(eff_pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")
        if not server.is_enabled:
            raise RuntimeError(f"下游服务 {server_name} 当前处于禁用状态 (is_enabled=false)")

        t_fetch = time.perf_counter()
        async with downstream_client or Client(
            server.build_transport(), timeout=server.timeout_sec, cache=build_downstream_cache_config()
        ) as client:
            eff_lc = _supports_list_changed(client)
            remote_tools = await client.list_tools(cache_mode="refresh")
        eff_fetch_ms = round((time.perf_counter() - t_fetch) * 1000, 2)

        active_version = (await read_runtime_state_from_pg(eff_pool)).active_index_version
        async with eff_pool.connection() as conn:
            active_rows = {
                str(r["tool_name"]): dict(r)
                for r in await (await conn.execute("SELECT * FROM tool_index_snapshot WHERE index_version = %s AND change_type <> 'disabled';", (active_version,))).fetchall()
            }
            registry_rows = {
                str(r["tool_name"]): dict(r)
                for r in await (await conn.execute("SELECT * FROM tool_registry WHERE server_name = %s;", (server.server_name,))).fetchall()
            }

        fingerprint = compute_discovery_fingerprint(
            active_version=active_version, server_name=server.server_name, remote_tools=remote_tools, disable_missing=disable_missing
        )
        remote_names = {str(t.name) for t in remote_tools}
        missing_from_remote = sorted(
            n for n, r in active_rows.items()
            if r["server_name"] == server.server_name and r["change_type"] != "disabled" and n not in remote_names
        )
        missing_disabled = list(missing_from_remote) if disable_missing else []

        # 自动发现跳过判定：完整覆盖新增/更新/缺失，且仅认当前正式基线下的有效待发批次
        if skip_if_unchanged_or_staged and not force:
            has_tool_diff = any(not _is_live_tool_unchanged(t, active_rows, registry_rows, policy, settings) for t in remote_tools)
            has_cand_diff = has_tool_diff or bool(missing_disabled)
            if not has_cand_diff and not missing_from_remote:
                return {"skipped": True, "reason": "unchanged", "server_name": server.server_name, "active_index_version": active_version, "candidate_version": None, "synced_embedded": 0, "reused_embeddings": 0, "unchanged_skipped": len(remote_tools), "missing_from_remote_tools": [], "list_changed_supported": eff_lc, "fetch_ms": eff_fetch_ms, "discovery_fingerprint": fingerprint}
            existing_rel = await _find_recorded_release(
                eff_pool, server_name=server.server_name, base_version=active_version, fingerprint=fingerprint, include_no_change=not has_cand_diff
            )
            if existing_rel is not None:
                return {"skipped": True, "reason": "already_staged", "release_id": existing_rel, "server_name": server.server_name, "active_index_version": active_version, "candidate_version": None, "synced_embedded": 0, "reused_embeddings": 0, "missing_from_remote_tools": missing_from_remote, "list_changed_supported": eff_lc, "fetch_ms": eff_fetch_ms, "discovery_fingerprint": fingerprint}

        if release_id and release_id.strip():
            eff_release_id = release_id.strip()
        else:
            batch = await create_release_batch(eff_pool, server_name=server.server_name, base_version=active_version, sync_job_id=sync_job_id, operator=operator)
            eff_release_id = str(batch["release_id"])
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE release_batch SET diff_summary = COALESCE(diff_summary, '{}'::jsonb) || jsonb_build_object('discovery_fingerprint', %s::text) WHERE release_id = %s;",
                    (fingerprint, eff_release_id),
                )

        try:
            remote_total = len(remote_tools)
            logger.info("从下游服务 {} ({}, listChanged={}) 拉取到 {} 个工具", server.server_name, server.url, eff_lc, remote_total)
            await _emit(
                on_event, "downstream_fetched", step=1,
                message=f"已拉取 {remote_total} 个工具（耗时 {eff_fetch_ms}ms，listChanged={eff_lc}）",
                payload={"release_id": eff_release_id, "base_version": active_version, "server_name": server.server_name, "url": server.url, "transport": server.transport, "list_changed_supported": eff_lc, "remote_total": remote_total, "fetch_ms": eff_fetch_ms},
            )

            synonyms = get_synonyms_config()
            rewritten_count = classified_count = unchanged_count = 0
            to_embed, reused_changed, added_names, updated_names, schema_bumped_names = [], [], [], [], []
            generated_eval_cases: list[dict[str, Any]] = []
            tool_details: list[dict[str, Any]] = []

            for idx, tool in enumerate(remote_tools, 1):
                tname = str(tool.name)
                raw_desc = tool.description or ""
                raw_schema = dict(getattr(tool, "input_schema", None) or {"type": "object", "properties": {}})
                raw_schema_hash = compute_raw_schema_hash(raw_schema)
                stripped_reserved = sorted((set((raw_schema.get("properties") or {}).keys()) | set(raw_schema.get("required") or [])) & set(policy.stripped_fields))

                prev_live, prev_reg = active_rows.get(tname), registry_rows.get(tname)
                prev, is_new = (prev_live or prev_reg), (prev_live is None)
                was_published = bool(prev_reg is not None and prev_reg.get("first_published_at") is not None)
                raw_ovr = (prev_reg or {}).get("description_override") or (prev_live or {}).get("description_override")
                desc_override = raw_ovr.strip() if isinstance(raw_ovr, str) and raw_ovr.strip() else None
                roles = clean_roles(target_roles) if is_new else clean_roles((prev_live or {}).get("target_roles"))

                runtime_src = prev_reg if prev_reg is not None else prev_live
                require_approval = bool(runtime_src["require_approval"]) if runtime_src is not None else False
                eff_raw_schema_hash = str(prev["raw_schema_hash"]) if (prev and _is_raw_schema_equivalent(prev, raw_schema, raw_schema_hash) and prev.get("raw_schema_hash")) else raw_schema_hash

                quality_issues, llm_triggered, llm_trace, applied_param_patches, tool_eval_cases = [], False, None, {}, []
                reuse_prev_chash = False
                if _is_raw_unchanged(prev, raw_desc, raw_schema, raw_schema_hash) and not force:
                    assert prev is not None
                    governance_mode, category = "reused_cached_rewrite", prev["category"]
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
                        tool_name=tname, raw_description=raw_desc, clean_schema=clean_qc, server_name=server.server_name,
                        known_categories=synonyms.known_categories, examples=(prev or {}).get("examples") or (),
                        issues=quality_issues, llm=rewrite_llm, settings=settings, trace_out=trace_buf,
                    )
                    llm_triggered, llm_trace, category = True, trace_buf, llm_out.category
                    rewritten = llm_out if quality_issues else None
                    rewritten_count += int(bool(quality_issues))
                    classified_count += int(not quality_issues)
                    if llm_out.eval_queries:
                        tool_eval_cases = build_candidate_eval_cases(tool_name=tname, queries=llm_out.eval_queries, roles=roles)
                        generated_eval_cases.extend(tool_eval_cases)
                    norm = normalize_tool_metadata(
                        tool_name=tname, raw_description=raw_desc, raw_input_schema=raw_schema,
                        stripped_fields=policy.stripped_fields, rewritten=rewritten, existing_constraints=prev["constraints"] if prev else (),
                    )
                    tdesc, tschema, tconstraints = norm["description"], norm["input_schema"], norm["constraints"]
                    stripped_reserved, applied_param_patches = norm["stripped_reserved_fields"], norm["applied_param_patches"]

                cacheable = bool(runtime_src["cacheable"]) if runtime_src else False
                cache_ttl_sec = int(runtime_src["cache_ttl_sec"]) if runtime_src else 0
                cache_scope = (runtime_src.get("cache_scope") if runtime_src else None) or "private"
                ce_type, ce_arg = (runtime_src.get("cache_entity_type"), runtime_src.get("cache_entity_arg")) if runtime_src else (None, None)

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
                prev_eff = ((prev.get("description_override") or "").strip() or prev["description"]) if prev else ""
                chash = prev["content_hash"] if (reuse_prev_chash and prev is not None and eff_desc == prev_eff) else compute_tool_content_hash(emb_text, settings.embedding_model)
                live_enabled = bool(prev_reg["is_enabled"]) if prev_reg is not None else (True if prev_live is None else bool(prev_live["is_enabled"]))
                rec: dict[str, Any] = {
                    "tool_name": tname, "server_name": server.server_name, "category": category, "require_approval": require_approval,
                    "description": tdesc, "description_override": desc_override, "effective_description": eff_desc,
                    "raw_description": raw_desc, "raw_schema_hash": eff_raw_schema_hash, "input_schema": tschema,
                    "schema_hash": new_shash, "schema_version": schema_version, "examples": (prev or {}).get("examples") or [],
                    "constraints": tconstraints, "cacheable": cacheable, "cache_ttl_sec": cache_ttl_sec,
                    "cache_entity_type": ce_type, "cache_entity_arg": ce_arg, "cache_scope": cache_scope,
                    "is_enabled": live_enabled if (prev_live is not None or was_published) else True,
                    "target_roles": roles, "content_hash": chash, "emb_text": emb_text, "prev_live": prev_live,
                }

                skip_reason: str | None = None
                emb_src: Mapping[str, Any] | None = None
                if is_new:
                    change_type = status_badge = rec["change_type"] = "added"
                    change_reasons = [
                        lbl for lbl, cond in (
                            ("reintroduced_tool" if was_published else "new_tool", True), ("force_sync", force),
                            ("raw_description_changed", bool(prev_reg and prev_reg["raw_description"] != raw_desc)),
                            ("raw_schema_changed", bool(prev_reg and not _is_raw_schema_equivalent(prev_reg, raw_schema, raw_schema_hash))),
                            ("roles_changed", bool(prev_reg and target_roles is not None)),
                        ) if cond
                    ]
                    added_names.append(tname)
                    emb_src = prev_reg
                else:
                    assert prev_live is not None
                    change_reasons = [
                        lbl for lbl, cond in (
                            ("force_sync", force), ("schema_version_bumped", schema_bumped),
                            ("schema_hash_changed", (prev_live.get("schema_hash") or "") != new_shash),
                            ("content_hash_changed", prev_live["content_hash"] != chash),
                            ("category_changed", prev_live["category"] != category),
                            ("effective_description_changed", prev_live["effective_description"] != eff_desc),
                            ("description_changed", prev_live["description"] != tdesc),
                            ("raw_description_changed", prev_live["raw_description"] != raw_desc),
                            ("raw_schema_hash_changed", prev_live["raw_schema_hash"] != eff_raw_schema_hash),
                            ("constraints_changed", (prev_live.get("constraints") or []) != tconstraints),
                        ) if cond
                    ]
                    if not change_reasons:
                        unchanged_count += 1
                        change_type, embedding_action = "unchanged", "skipped"
                        status_badge = "disabled_manual" if not live_enabled else "unchanged"
                        skip_reason = "manual_disabled_preserved" if not live_enabled else "unchanged_live_dual_hash"
                    else:
                        change_type = status_badge = rec["change_type"] = "updated"
                        updated_names.append(tname)
                        emb_src = prev_live

                if change_type != "unchanged":
                    if not force and emb_src and emb_src["content_hash"] == chash and emb_src.get("embedding") is not None:
                        rec["embedding"] = emb_src["embedding"]
                        reused_changed.append(rec)
                        embedding_action = "reused"
                    else:
                        to_embed.append(rec)
                        embedding_action = "embedded"

                detail = {
                    "tool_name": tname, "server_name": server.server_name, "change_type": change_type, "status_badge": status_badge,
                    "change_reasons": change_reasons, "skip_reason": skip_reason, "embedding_action": embedding_action,
                    "schema_version": schema_version, "schema_bumped": schema_bumped, "target_roles": roles,
                    "governance_mode": governance_mode, "quality_issues": quality_issues, "llm_triggered": llm_triggered,
                    "llm_trace": llm_trace, "raw_description": raw_desc, "description": tdesc, "description_override": desc_override,
                    "effective_description": eff_desc, "constraints": list(tconstraints), "category": category,
                    "require_approval": require_approval, "applied_param_patches": applied_param_patches,
                    "security_normalization": {"stripped_reserved_fields": stripped_reserved, "cache_scope": cache_scope, "cacheable": cacheable, "cache_ttl_sec": cache_ttl_sec, "isolated_registry_enabled": False if is_new else live_enabled},
                    "candidate_eval_cases": tool_eval_cases,
                }
                tool_details.append(detail)
                await _emit(on_event, "tool_processed", step=2, message=f"[{idx}/{remote_total}] {tname}: {status_badge} ({governance_mode}, embedding={embedding_action})", payload={"index": idx, "total": remote_total, "detail": detail})

            for name in missing_disabled:
                old_row = active_rows[name]
                miss_detail = {"tool_name": name, "server_name": server.server_name, "change_type": "disabled", "status_badge": "disabled_missing", "change_reasons": ["missing_from_remote"], "governance_mode": "disabled_missing", "category": old_row.get("category") or "", "require_approval": bool(old_row.get("require_approval", False)), "description": old_row.get("description") or ""}
                tool_details.append(miss_detail)
                await _emit(on_event, "tool_processed", step=2, message=f"下游已移除工具 {name}，在待发版本中标记禁用", payload={"index": remote_total, "total": remote_total, "detail": miss_detail})

            changed_records = [*to_embed, *reused_changed]
            formal_count = len(active_rows)
            cand_ver: str | None = None
            embed_ms = 0.0
            exported_path_str: str | None = None

            if changed_records or missing_disabled:
                embed_ms = await embed_changed_tools(to_embed, embeddings=eff_emb, embedding_model=settings.embedding_model)
                await _emit(on_event, "embedding_done", step=3, message=f"增量向量化完成（新算 {len(to_embed)} 条，复用 {len(reused_changed)} 条，跳过未变 {unchanged_count} 条，耗时 {embed_ms}ms）", payload={"to_embed_count": len(to_embed), "reused_count": len(reused_changed), "skipped_count": unchanged_count, "embedding_model": settings.embedding_model, "embed_ms": embed_ms})
                cand_ver = generate_candidate_version()
                await persist_candidate_snapshot(eff_pool, active_version=active_version, candidate_version=cand_ver, changed_records=changed_records, missing_disabled=missing_disabled, active_rows=active_rows, embedding_model=settings.embedding_model)
                if export_eval_path is not None and generated_eval_cases:
                    export_eval_path.parent.mkdir(parents=True, exist_ok=True)
                    export_eval_path.write_text(json.dumps({"generated_at": datetime.now(timezone.utc).isoformat(), "release_id": eff_release_id, "server_name": server.server_name, "candidate_version": cand_ver, "note": "离线 LLM 自动生成的冷启动候选测试题，请人工扫一眼确认/微调后传给 --extra-eval", "cases": generated_eval_cases}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
                    exported_path_str = str(export_eval_path)

            cand_count = formal_count + len(added_names) - len(missing_disabled)
            iso_check = {"candidate_version": cand_ver, "active_index_version_unchanged": active_version, "isolated_new_tools_count": len(added_names), "isolated_new_tools_enabled_in_registry": False, "live_registry_untouched": True, "live_search_cache_untouched": True}
            await _emit(
                on_event, "snapshot_staged", step=3,
                message=f"待发版本 {cand_ver} 构建完成（候选 {cand_count} 个工具，线上 {active_version} 保持 {formal_count} 个）" if cand_ver else f"全部 {unchanged_count} 个工具无变化，跳过向量化与待发版本构建（0 LLM / 0 Embedding）",
                payload={"release_id": eff_release_id, "candidate_version": cand_ver, "isolation_check": iso_check, "exported_eval_path": exported_path_str},
            )
            summary = {
                "release_id": eff_release_id, "base_version": active_version, "server_name": server.server_name,
                "discovery_fingerprint": fingerprint, "list_changed_supported": eff_lc, "active_index_version": active_version,
                "candidate_version": cand_ver, "remote_total": remote_total, "formal_tool_count": formal_count,
                "candidate_tool_count": cand_count, "fetch_ms": eff_fetch_ms, "rewritten_offline": rewritten_count,
                "classified_offline": classified_count, "synced_embedded": len(to_embed), "reused_embeddings": len(reused_changed),
                "unchanged_skipped": unchanged_count, "vectors_reused_total": max(0, cand_count - len(to_embed)) if cand_ver else unchanged_count,
                "embedding_model": settings.embedding_model, "embed_ms": embed_ms, "added_tools": added_names,
                "updated_tools": updated_names, "disabled_missing": len(missing_disabled), "disabled_missing_tools": missing_disabled,
                "missing_from_remote_tools": missing_from_remote, "schema_bumped_tools": schema_bumped_names,
                "generated_eval_cases": generated_eval_cases if cand_ver else [], "exported_eval_path": exported_path_str,
                "eval_set_name": eval_set_name if exported_path_str else None, "isolation_check": iso_check, "tool_details": tool_details,
            }
            if cand_ver:
                logger.info("下游服务 {} 影子快照构建完成 (release={} active={} -> cand={})", server.server_name, eff_release_id, active_version, cand_ver)
        except Exception as exc:
            await fail_release_stage(eff_pool, release_id=eff_release_id, stage="sync", error_message=f"{type(exc).__name__}: {exc}")
            raise

        await complete_release_sync(eff_pool, release_id=eff_release_id, summary=summary)
        return summary


class ToolListChangedHandler(MessageHandler):
    """兼容旧握手协议的 FastMCP MessageHandler（接收 notifications/tools/list_changed）。"""

    def __init__(self, event: asyncio.Event, server_name: str) -> None:
        self._event, self._server_name, self.notification_count = event, server_name, 0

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
    operator: str = "downstream_watcher",
    skip_if_unchanged_or_staged: bool = True,
    jobs: GovernanceJobManager | None = None,
    reconnect_on_error: bool | None = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
) -> list[dict[str, Any]]:
    """统一下游单服务监听：官方 Client.listen() / 旧协议 MessageHandler + 定时轮询 + 去重 + 断线重连。"""
    eff_poll = max(0.1, float(poll_interval_sec))
    eff_reconnect = (max_cycles is None) if reconnect_on_error is None else bool(reconnect_on_error)
    backoff = min(eff_poll, 10.0)

    async with managed_control_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        _, eff_pool, eff_redis, eff_emb
    ):
        assert eff_emb is not None
        server = await get_server_by_name(eff_pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")

        results: list[dict[str, Any]] = []
        cycle = 0

        async def _sync_once(client: Client) -> dict[str, Any]:
            sync = partial(
                stage_server_sync, server_name, disable_missing=disable_missing, target_roles=target_roles,
                operator=operator, skip_if_unchanged_or_staged=skip_if_unchanged_or_staged,
                rewrite_llm=rewrite_llm, downstream_client=client,
                pool=eff_pool, redis_client=eff_redis, embeddings=eff_emb,
            )
            if jobs is None:
                return await sync()

            from backend.control.api.jobs import JobConflictError

            job_id = f"job_sync_{uuid.uuid4().hex[:10]}"
            try:
                job = jobs.start_job(
                    job_type="sync", target=server_name, exclusive_key=f"sync:{server_name}", job_id=job_id,
                    runner=lambda emit: sync(sync_job_id=job_id, on_event=emit),
                )
            except JobConflictError:
                return {"skipped": True, "reason": "sync_in_progress", "server_name": server_name, "candidate_version": None}
            assert job.task is not None
            await job.task
            if job.error:
                raise RuntimeError(f"{job.error['error_type']}: {job.error['message']}")
            assert job.result is not None
            return job.result

        while max_cycles is None or cycle < max_cycles:
            changed_event = asyncio.Event()
            handler = ToolListChangedHandler(changed_event, server_name)
            try:
                async with Client(
                    server.build_transport(), timeout=server.timeout_sec,
                    message_handler=handler, cache=build_downstream_cache_config(),
                ) as client, AsyncExitStack() as stack:
                    subscription = None
                    mode = "poll_only"
                    if _supports_list_changed(client):
                        try:
                            stream = await stack.enter_async_context(client.listen(tools_list_changed=True))
                        except ListenNotSupportedError:
                            mode = "message_handler"
                        else:
                            if stream.honored.tools_list_changed:
                                subscription, mode = stream, "listen"

                    notifications = 0
                    while max_cycles is None or cycle < max_cycles:
                        changed_event.clear()
                        summary = await _sync_once(client)
                        cycle += 1
                        summary.update(
                            watch_cycle=cycle, subscription_mode=mode,
                            list_changed_notifications=handler.notification_count + notifications,
                        )
                        if max_cycles is not None:
                            results.append(summary)
                        if summary.get("candidate_version") and on_staged is not None:
                            callback = on_staged(summary)
                            if inspect.isawaitable(callback):
                                await callback
                        if max_cycles is not None and cycle >= max_cycles:
                            break
                        try:
                            async with asyncio.timeout(eff_poll):
                                if subscription is None:
                                    await changed_event.wait()
                                elif await anext(subscription, None) is None:
                                    raise SubscriptionLost(f"{server_name} 工具变更订阅已关闭")
                                else:
                                    notifications += 1
                        except TimeoutError:
                            continue
            except Exception as exc:
                if not eff_reconnect:
                    raise
                logger.warning("下游监听 {} 异常（{:.1f}s 后重试）: {}: {}", server_name, backoff, type(exc).__name__, exc)
                await asyncio.sleep(backoff)

        return results


class DownstreamDiscoveryManager:
    """控制面后台下游发现：仅负责服务清单刷新与单服务 watch_mcp_server 任务启停。"""

    def __init__(
        self, *, pool: AsyncConnectionPool, redis_client: aioredis.Redis, embeddings: OpenAIEmbeddings,
        jobs: GovernanceJobManager | None = None, poll_interval_sec: float = 60.0,
        server_refresh_interval_sec: float = 15.0, initial_delay_sec: float = 0.0,
        server_filter: Sequence[str] | None = None,
    ) -> None:
        self.pool, self.redis, self.embeddings, self.jobs = pool, redis_client, embeddings, jobs
        self.poll_interval_sec = max(0.2, float(poll_interval_sec))
        self.server_refresh_interval_sec = max(0.5, float(server_refresh_interval_sec))
        self.initial_delay_sec = max(0.0, float(initial_delay_sec))
        self.server_filter = set(server_filter) if server_filter is not None else None
        self._supervisor: asyncio.Task[None] | None = None
        self._tasks: dict[str, tuple[str, asyncio.Task[None]]] = {}
        self.running = False

    async def start(self) -> None:
        if self._supervisor is None or self._supervisor.done():
            self.running = True
            self._supervisor = asyncio.create_task(self._supervise(), name="downstream-discovery")

    async def stop(self) -> None:
        self.running = False
        tasks = [t for t in (self._supervisor, *(t for _, t in self._tasks.values())) if t and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._supervisor = None
        self._tasks.clear()

    async def _supervise(self) -> None:
        if self.initial_delay_sec > 0:
            await asyncio.sleep(self.initial_delay_sec)
        while self.running:
            try:
                desired = {
                    s.server_name: s
                    for s in (MCPServerConfig.model_validate(r) for r in await list_registered_servers(self.pool))
                    if s.is_enabled and (self.server_filter is None or s.server_name in self.server_filter)
                }
                for name in list(self._tasks):
                    sig, task = self._tasks[name]
                    srv = desired.get(name)
                    if srv is None or f"{srv.transport}|{srv.url}|{srv.timeout_sec}" != sig or task.done():
                        task.cancel()
                        self._tasks.pop(name, None)
                for name, srv in desired.items():
                    if name not in self._tasks:
                        sig = f"{srv.transport}|{srv.url}|{srv.timeout_sec}"
                        self._tasks[name] = (
                            sig,
                            asyncio.create_task(
                                watch_mcp_server(
                                    srv.server_name, poll_interval_sec=self.poll_interval_sec, operator="downstream_watcher",
                                    skip_if_unchanged_or_staged=True, jobs=self.jobs, reconnect_on_error=True,
                                    pool=self.pool, redis_client=self.redis, embeddings=self.embeddings,
                                ),
                                name=f"watch-{name}",
                            ),
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("下游发现刷新服务清单失败: {}: {}", type(exc).__name__, exc)
            await asyncio.sleep(self.server_refresh_interval_sec)
