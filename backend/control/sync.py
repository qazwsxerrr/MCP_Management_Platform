"""控制面下游 MCP 同步与监听：tools/list 拉取、双 Hash 差异检测、list_changed 监听与定时轮询。"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import redis.asyncio as aioredis
from fastmcp import Client
from fastmcp.client.messages import MessageHandler
from fastmcp.utilities.json_schema import dereference_refs
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from psycopg_pool import AsyncConnectionPool

from backend.control.onboarding import (
    build_candidate_eval_cases,
    build_embedding_text,
    bump_schema_version,
    compute_raw_schema_hash,
    compute_schema_hash,
    compute_tool_content_hash,
    inspect_tool_quality,
    normalize_tool_metadata,
    rewrite_tool_description_offline,
)
from backend.control.registry import managed_control_deps
from backend.control.release_store import (
    complete_release_sync,
    create_release_batch,
    fail_release_stage,
)
from backend.control.snapshot import (
    clean_roles,
    embed_changed_tools,
    generate_candidate_version,
    persist_candidate_snapshot,
)
from backend.core.database import read_runtime_state_from_pg
from backend.core.server_registry import get_gateway_policy_config, get_server_by_name
from backend.gateway.cache import build_downstream_cache_config
from backend.gateway.retriever import get_synonyms_config, strip_reserved_schema_fields


def _schema_has_refs(schema: Any) -> bool:
    if not isinstance(schema, Mapping):
        return False
    if "$defs" in schema or "$ref" in schema or "definitions" in schema:
        return True
    return any(_schema_has_refs(v) for v in schema.values() if isinstance(v, Mapping))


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
    rewrite_llm: Any = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
) -> dict[str, Any]:
    """①②③ 拉取下游 tools/list → 3.7 质检重写与规范化 → 构建隔离影子快照并持久化 Release 批次。"""
    async with managed_control_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        settings, eff_pool, eff_redis, eff_emb
    ):
        assert eff_emb is not None
        server = await get_server_by_name(eff_pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")
        if not server.is_enabled:
            raise RuntimeError(f"下游服务 {server_name} 当前处于禁用状态 (is_enabled=false)")

        active_version = (await read_runtime_state_from_pg(eff_pool)).active_index_version
        if release_id and release_id.strip():
            eff_release_id = release_id.strip()
        else:
            batch = await create_release_batch(
                eff_pool,
                server_name=server.server_name,
                base_version=active_version,
                sync_job_id=sync_job_id,
                operator=operator,
            )
            eff_release_id = str(batch["release_id"])

        try:
            summary = await _execute_server_sync(
                server=server,
                active_version=active_version,
                release_id=eff_release_id,
                force=force,
                disable_missing=disable_missing,
                target_roles=target_roles,
                export_eval_path=export_eval_path,
                eval_set_name=eval_set_name,
                rewrite_llm=rewrite_llm,
                on_event=on_event,
                settings=settings,
                eff_pool=eff_pool,
                eff_emb=eff_emb,
            )
        except Exception as exc:
            await fail_release_stage(
                eff_pool, release_id=eff_release_id, stage="sync", error_message=f"{type(exc).__name__}: {exc}"
            )
            raise

        await complete_release_sync(eff_pool, release_id=eff_release_id, summary=summary)
        return summary


async def _execute_server_sync(
    *,
    server: Any,
    active_version: str,
    release_id: str,
    force: bool,
    disable_missing: bool,
    target_roles: Sequence[str] | None,
    export_eval_path: Path | None,
    eval_set_name: str | None,
    rewrite_llm: Any,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None,
    settings: Any,
    eff_pool: AsyncConnectionPool,
    eff_emb: OpenAIEmbeddings,
) -> dict[str, Any]:
    policy = get_gateway_policy_config()
    if True:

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
                "release_id": release_id,
                "base_version": active_version,
                "server_name": server.server_name, "url": server.url, "transport": server.transport,
                "list_changed_supported": list_changed_supported,
                "remote_total": len(remote_tools), "fetch_ms": fetch_ms,
            },
        )

        async with eff_pool.connection() as conn:
            active_rows = {
                r["tool_name"]: r
                for r in await (
                    await conn.execute(
                        "SELECT * FROM tool_index_snapshot WHERE index_version = %s AND change_type <> 'disabled';",
                        (active_version,),
                    )
                ).fetchall()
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
            roles = clean_roles(target_roles) if is_new else clean_roles((prev_live or {}).get("target_roles"))

            reuse_prev_chash = False
            quality_issues: list[str] = []
            llm_triggered = False
            llm_trace: dict[str, Any] | None = None
            applied_param_patches: dict[str, dict[str, Any]] = {}
            tool_eval_cases: list[dict[str, Any]] = []

            # 运行配置（审批/缓存/启停）归权威 tool_registry；已有工具优先读取 tool_registry 最新值，首次接入取安全默认
            runtime_src = prev_reg if prev_reg is not None else prev_live
            require_approval = bool(runtime_src["require_approval"]) if runtime_src is not None else False
            raw_schema_equiv = _is_raw_schema_equivalent(prev, raw_schema, raw_schema_hash)
            eff_raw_schema_hash = (
                str(prev["raw_schema_hash"])
                if (prev is not None and raw_schema_equiv and prev.get("raw_schema_hash"))
                else raw_schema_hash
            )
            raw_same = bool(prev and prev["raw_description"] == raw_desc and raw_schema_equiv)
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
            prev_eff_desc = ((prev.get("description_override") or "").strip() or prev["description"]) if prev else ""
            chash = (
                prev["content_hash"]
                if (reuse_prev_chash and prev is not None and eff_desc == prev_eff_desc)
                else compute_tool_content_hash(emb_text, settings.embedding_model)
            )
            was_published = bool(prev_reg is not None and prev_reg.get("first_published_at") is not None)
            live_runtime_enabled = (
                bool(prev_reg["is_enabled"])
                if prev_reg is not None
                else (True if prev_live is None else bool(prev_live["is_enabled"]))
            )
            rec: dict[str, Any] = {
                "tool_name": tname, "server_name": server.server_name,
                "category": category, "require_approval": require_approval, "description": tdesc, "description_override": desc_override,
                "effective_description": eff_desc, "raw_description": raw_desc, "raw_schema_hash": eff_raw_schema_hash,
                "input_schema": tschema, "schema_hash": new_shash, "schema_version": schema_version,
                "examples": (prev or {}).get("examples") or [], "constraints": tconstraints,
                "cacheable": cacheable, "cache_ttl_sec": cache_ttl_sec, "cache_entity_type": ce_type,
                "cache_entity_arg": ce_arg, "cache_scope": cache_scope,
                "is_enabled": live_runtime_enabled if (prev_live is not None or was_published) else True,
                "target_roles": roles, "content_hash": chash, "emb_text": emb_text, "prev_live": prev_live,
            }

            change_reasons: list[str] = []
            skip_reason: str | None = None
            if is_new:
                # 曾发布后下架的工具被下游重新提供时，绝不能跳过，必须走正常候选快照 -> 评测 -> 发布流程恢复
                same_iso = bool(
                    not force and not was_published and prev_reg
                    and prev_reg["raw_description"] == raw_desc
                    and _is_raw_schema_equivalent(prev_reg, raw_schema, raw_schema_hash)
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
                            ("reintroduced_tool" if was_published else "new_tool", True),
                            ("force_sync", force),
                            ("raw_description_changed", bool(prev_reg and prev_reg["raw_description"] != raw_desc)),
                            ("raw_schema_changed", bool(prev_reg and not _is_raw_schema_equivalent(prev_reg, raw_schema, raw_schema_hash))),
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
                    manual_disabled = not live_runtime_enabled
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
                    "isolated_registry_enabled": False if is_new else live_runtime_enabled,
                },
                "candidate_eval_cases": tool_eval_cases,
            }
            tool_details.append(detail)
            await _emit(
                on_event, "tool_processed", step=2,
                message=f"[{idx}/{remote_total}] {tname}: {status_badge} ({governance_mode}, embedding={embedding_action})",
                payload={"index": idx, "total": remote_total, "detail": detail},
            )

        missing_from_remote = sorted(
            n for n, r in active_rows.items()
            if r["server_name"] == server.server_name and r["change_type"] != "disabled" and n not in remote_names
        )
        missing_disabled = list(missing_from_remote) if disable_missing else []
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
        formal_tool_count = len(active_rows)

        if not changed_records and not missing_disabled:
            iso_none = {
                "candidate_version": None, "active_index_version_unchanged": active_version,
                "isolated_new_tools_count": 0, "isolated_new_tools_enabled_in_registry": False,
                "live_registry_untouched": True, "live_search_cache_untouched": True,
            }
            await _emit(
                on_event, "snapshot_staged", step=3,
                message=f"全部 {unchanged_count} 个工具无变化，跳过向量化与待发版本构建（0 LLM / 0 Embedding）",
                payload={"release_id": release_id, "candidate_version": None, "isolation_check": iso_none},
            )
            return {
                "release_id": release_id, "base_version": active_version, "server_name": server.server_name,
                "list_changed_supported": list_changed_supported, "active_index_version": active_version,
                "candidate_version": None, "remote_total": remote_total, "formal_tool_count": formal_tool_count,
                "candidate_tool_count": formal_tool_count, "fetch_ms": fetch_ms,
                "rewritten_offline": rewritten_count, "classified_offline": classified_count,
                "synced_embedded": 0, "reused_embeddings": 0, "unchanged_skipped": unchanged_count,
                "vectors_reused_total": unchanged_count,
                "embedding_model": settings.embedding_model, "embed_ms": 0.0,
                "added_tools": [], "updated_tools": [], "disabled_missing": 0,
                "disabled_missing_tools": [], "missing_from_remote_tools": missing_from_remote,
                "schema_bumped_tools": [],
                "generated_eval_cases": [], "exported_eval_path": None, "eval_set_name": None,
                "isolation_check": iso_none, "tool_details": tool_details,
            }

        embed_ms = await embed_changed_tools(
            to_embed,
            embeddings=eff_emb,
            embedding_model=settings.embedding_model,
        )
        await _emit(
            on_event, "embedding_done", step=3,
            message=f"增量向量化完成（新算 {len(to_embed)} 条，复用 {len(reused_changed)} 条，跳过未变 {unchanged_count} 条，耗时 {embed_ms}ms）",
            payload={"to_embed_count": len(to_embed), "reused_count": len(reused_changed), "skipped_count": unchanged_count, "embedding_model": settings.embedding_model, "embed_ms": embed_ms},
        )

        cand_ver = generate_candidate_version()
        await persist_candidate_snapshot(
            eff_pool,
            active_version=active_version,
            candidate_version=cand_ver,
            changed_records=changed_records,
            missing_disabled=missing_disabled,
            active_rows=active_rows,
            embedding_model=settings.embedding_model,
        )

        exported_path_str: str | None = None
        if export_eval_path is not None and generated_eval_cases:
            export_eval_path.parent.mkdir(parents=True, exist_ok=True)
            export_payload = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "release_id": release_id,
                "server_name": server.server_name,
                "candidate_version": cand_ver,
                "note": "离线 LLM 自动生成的冷启动候选测试题，请人工扫一眼确认/微调后传给 --extra-eval",
                "cases": generated_eval_cases,
            }
            export_eval_path.write_text(json.dumps(export_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            exported_path_str = str(export_eval_path)
            logger.info("已导出 {} 条冷启动候选评测题至 {}", len(generated_eval_cases), exported_path_str)

        candidate_tool_count = formal_tool_count + len(added_names) - len(missing_disabled)
        vectors_reused_total = max(0, candidate_tool_count - len(to_embed))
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
            message=f"待发版本 {cand_ver} 构建完成（候选 {candidate_tool_count} 个工具，线上 {active_version} 保持 {formal_tool_count} 个未受影响）",
            payload={"release_id": release_id, "candidate_version": cand_ver, "isolation_check": isolation_check, "exported_eval_path": exported_path_str},
        )

        summary = {
            "release_id": release_id, "base_version": active_version, "server_name": server.server_name,
            "list_changed_supported": list_changed_supported, "active_index_version": active_version,
            "candidate_version": cand_ver, "remote_total": remote_total, "formal_tool_count": formal_tool_count,
            "candidate_tool_count": candidate_tool_count, "fetch_ms": fetch_ms,
            "rewritten_offline": rewritten_count, "classified_offline": classified_count,
            "synced_embedded": len(to_embed), "reused_embeddings": len(reused_changed),
            "unchanged_skipped": unchanged_count, "vectors_reused_total": vectors_reused_total,
            "embedding_model": settings.embedding_model, "embed_ms": embed_ms,
            "added_tools": added_names, "updated_tools": updated_names,
            "disabled_missing": len(missing_disabled), "disabled_missing_tools": missing_disabled,
            "missing_from_remote_tools": missing_from_remote,
            "schema_bumped_tools": schema_bumped_names,
            "generated_eval_cases": generated_eval_cases,
            "exported_eval_path": exported_path_str,
            "eval_set_name": eval_set_name if exported_path_str else None,
            "isolation_check": isolation_check,
            "tool_details": tool_details,
        }
        logger.info("下游服务 {} 影子快照构建完成 (release={} active={} -> cand={})", server.server_name, release_id, active_version, cand_ver)
        return summary


class ToolListChangedHandler(MessageHandler):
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
    async with managed_control_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        settings, eff_pool, eff_redis, eff_emb
    ):
        server = await get_server_by_name(eff_pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")

        changed_event = asyncio.Event()
        handler = ToolListChangedHandler(changed_event, server.server_name)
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
