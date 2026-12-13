"""控制面影子快照构建：增量向量化、候选快照落库、平台描述覆盖与历史快照清理。"""

from __future__ import annotations

import time
import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

import redis.asyncio as aioredis
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from pgvector import Vector
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from backend.control.onboarding import build_embedding_text, clean_roles, compute_tool_content_hash
from backend.control.registry import managed_control_deps
from backend.core.database import read_runtime_state_from_pg
from backend.core.schema import DEFAULT_SEED_INDEX_VERSION
from backend.core.server_registry import get_gateway_policy_config

SNAP_COLS = (
    "index_version", "tool_name", "server_name", "category", "require_approval",
    "description", "description_override", "effective_description",
    "raw_description", "raw_schema_hash", "input_schema", "schema_hash", "schema_version",
    "examples", "constraints", "cacheable", "cache_ttl_sec",
    "cache_entity_type", "cache_entity_arg", "cache_scope",
    "is_enabled", "target_roles", "change_type", "base_index_version",
    "embedding_model", "content_hash", "embedding",
)
SNAP_INSERT_SQL = (
    f"INSERT INTO tool_index_snapshot ({', '.join(SNAP_COLS)}, created_at) "
    f"VALUES ({', '.join(f'%({c})s' for c in SNAP_COLS)}, NOW()) "
    f"ON CONFLICT (index_version, tool_name) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in SNAP_COLS[2:])
    + ", created_at = NOW();"
)
REG_COLS = (
    "tool_name", "server_name", "category", "require_approval",
    "description", "description_override", "raw_description", "raw_schema_hash",
    "input_schema", "schema_hash", "schema_version", "examples", "constraints",
    "is_published", "is_enabled", "cacheable", "cache_ttl_sec",
    "cache_entity_type", "cache_entity_arg", "cache_scope", "content_hash", "embedding",
)
# 仅允许写入尚未正式发布过的隔离占位行（is_published=FALSE, is_enabled=FALSE, first_published_at IS NULL），
# 严禁覆盖已发布工具或曾经发布后退出正式集合的工具的运行配置
ISOLATED_REG_UPSERT_SQL = (
    f"INSERT INTO tool_registry ({', '.join(REG_COLS)}, updated_at) "
    f"VALUES ({', '.join('FALSE' if c in {'is_published', 'is_enabled'} else f'%({c})s' for c in REG_COLS)}, NOW()) "
    f"ON CONFLICT (tool_name) DO UPDATE SET "
    + ", ".join(
        f"{c} = EXCLUDED.{c}"
        for c in REG_COLS[1:]
        if c not in {"description_override", "is_published", "is_enabled"}
    )
    + ", is_published = FALSE, is_enabled = FALSE, updated_at = NOW() "
    + "WHERE tool_registry.is_published = FALSE AND tool_registry.first_published_at IS NULL;"
)


def generate_candidate_version(prefix: str = "cand") -> str:
    return f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


async def load_sync_baseline_rows(
    pool: AsyncConnectionPool, *, active_version: str, server_name: str
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """加载同步对比基线：当前正式快照生效行与指定服务在 tool_registry 中的全部历史记录。"""
    async with pool.connection() as conn:
        active_rows = {
            str(r["tool_name"]): dict(r)
            for r in await (await conn.execute("SELECT * FROM tool_index_snapshot WHERE index_version=%s AND change_type<>'disabled';", (active_version,))).fetchall()
        }
        registry_rows = {
            str(r["tool_name"]): dict(r)
            for r in await (await conn.execute("SELECT * FROM tool_registry WHERE server_name=%s;", (server_name,))).fetchall()
        }
    return active_rows, registry_rows


def build_snapshot_params(
    index_version: str,
    row: Mapping[str, Any],
    embedding_model: str,
    **overrides: Any,
) -> dict[str, Any]:
    merged = {**row, **overrides}
    raw_base = merged.get("base_index_version")
    clean_base = str(raw_base).strip() if raw_base and str(raw_base).strip() else None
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
        "target_roles": clean_roles(merged.get("target_roles")),
        "change_type": merged.get("change_type", "unchanged"),
        "base_index_version": clean_base,
        "embedding_model": embedding_model,
        "content_hash": merged["content_hash"],
        "embedding": merged["embedding"],
    }


async def clone_snapshot(
    conn: Any,
    *,
    src_version: str,
    dst_version: str,
    exclude_tools: Sequence[str],
    reset_change_type: bool = True,
    base_index_version: str | None = None,
) -> None:
    params: list[Any] = []
    select_exprs: list[str] = []
    for c in SNAP_COLS:
        if c == "index_version":
            select_exprs.append("%s")
            params.append(dst_version)
        elif c == "change_type" and reset_change_type:
            select_exprs.append("'unchanged'")
        elif c == "base_index_version":
            if base_index_version is not None:
                select_exprs.append("%s")
                params.append(base_index_version.strip() or None)
            else:
                select_exprs.append(c)
        else:
            select_exprs.append(c)
    params.extend([src_version, list(exclude_tools)])
    # 从正式基线开启新一轮候选（reset_change_type=True）时，严禁将上一正式版本中已下架的 disabled 行重置为 unchanged；
    # 直接仅克隆正式在架成员，保留旧正式快照自身不可变的历史 disabled 记录用于审计。
    where_extra = "AND change_type <> 'disabled' " if reset_change_type else ""
    await conn.execute(
        f"INSERT INTO tool_index_snapshot ({', '.join(SNAP_COLS)}, created_at) "
        f"SELECT {', '.join(select_exprs)}, NOW() FROM tool_index_snapshot "
        f"WHERE index_version = %s {where_extra}AND NOT (tool_name = ANY(%s::text[]));",
        tuple(params),
    )


async def embed_changed_tools(
    to_embed: Sequence[dict[str, Any]],
    *,
    embeddings: OpenAIEmbeddings,
    embedding_model: str,
) -> float:
    """对增量新增/变更的工具记录批量调用 Embedding 并就地回填 pgvector Vector，返回耗时（ms）。"""
    if not to_embed:
        return 0.0
    logger.info("检测到 {} 个新增/变更工具，调用 {} 增量向量化...", len(to_embed), embedding_model)
    t_emb = time.perf_counter()
    vectors = await embeddings.aembed_documents([r["emb_text"] for r in to_embed])
    for rec, vec in zip(to_embed, vectors):
        rec["embedding"] = Vector(vec)
    return round((time.perf_counter() - t_emb) * 1000, 2)


async def persist_candidate_snapshot(
    pool: AsyncConnectionPool,
    *,
    active_version: str,
    candidate_version: str,
    changed_records: Sequence[Mapping[str, Any]],
    missing_disabled: Sequence[str],
    active_rows: Mapping[str, Mapping[str, Any]],
    embedding_model: str,
) -> None:
    """原子克隆正式基线并写入变更工具至候选快照；仅对全新工具落 is_published=FALSE, is_enabled=FALSE 隔离记录。"""
    exclude = {r["tool_name"] for r in changed_records} | set(missing_disabled)
    async with pool.connection() as conn:
        async with conn.transaction():
            await clone_snapshot(
                conn,
                src_version=active_version,
                dst_version=candidate_version,
                exclude_tools=list(exclude),
                base_index_version=active_version,
            )
            for rec in changed_records:
                params = build_snapshot_params(
                    candidate_version, rec, embedding_model, base_index_version=active_version
                )
                await conn.execute(SNAP_INSERT_SQL, params)
                # 仅对尚未上线的全新工具落 is_published=FALSE, is_enabled=FALSE 隔离记录；绝不改已有在线工具
                if rec["prev_live"] is None:
                    await conn.execute(ISOLATED_REG_UPSERT_SQL, params)
            for name in missing_disabled:
                await conn.execute(
                    SNAP_INSERT_SQL,
                    build_snapshot_params(
                        candidate_version,
                        active_rows[name],
                        embedding_model,
                        is_enabled=False,
                        change_type="disabled",
                        base_index_version=active_version,
                    ),
                )


async def stage_description_override(
    tool_name: str,
    description_override: str | None,
    *,
    base_version: str | None = None,
    release_id: str | None = None,
    operator: str = "control_plane",
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
) -> dict[str, Any]:
    """设置/清除平台 description_override，仅重算该单工具向量并生成新影子快照（同批次保留正式基线并清除旧候选 PASS）。"""
    from backend.control.release_store import attach_override_candidate

    policy = get_gateway_policy_config()
    async with managed_control_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        settings, eff_pool, eff_redis, eff_emb
    ):
        assert eff_emb is not None
        active_ver = (await read_runtime_state_from_pg(eff_pool)).active_index_version
        source_ver = (base_version or "").strip() or active_ver
        if release_id and release_id.strip() and not (base_version and base_version.strip()):
            async with eff_pool.connection() as conn:
                rel_row = await (
                    await conn.execute(
                        "SELECT current_candidate_version, base_version FROM release_batch WHERE release_id = %s;",
                        (release_id.strip(),),
                    )
                ).fetchone()
                if rel_row is None:
                    raise ValueError(f"未找到发布批次: {release_id}")
                source_ver = str(rel_row.get("current_candidate_version") or rel_row["base_version"]).strip()
        async with eff_pool.connection() as conn:
            target = await (
                await conn.execute(
                    "SELECT * FROM tool_index_snapshot WHERE index_version = %s AND tool_name = %s;",
                    (source_ver, tool_name),
                )
            ).fetchone()
            if target is None:
                raise ValueError(f"在快照版本 {source_ver} 中未找到工具: {tool_name}")
            if target["change_type"] == "disabled":
                raise ValueError(
                    f"工具 {tool_name} 在快照版本 {source_ver} 中已下架 (change_type=disabled)，禁止通过描述重写恢复"
                )

            # 在候选快照上迭代调优描述时，必须校验源快照全量基线完整且等于当前正式版本，绝不伪造或补填基线
            if source_ver == active_ver:
                resolved_formal_base = active_ver
                reset_clone_change_type = True
            else:
                base_meta = await (
                    await conn.execute(
                        """
                        SELECT COUNT(*) FILTER (WHERE base_index_version IS NULL OR BTRIM(base_index_version) = '')::int AS missing_cnt,
                               ARRAY_AGG(DISTINCT BTRIM(base_index_version))
                                   FILTER (WHERE base_index_version IS NOT NULL AND BTRIM(base_index_version) <> '') AS bases
                        FROM tool_index_snapshot
                        WHERE index_version = %s;
                        """,
                        (source_ver,),
                    )
                ).fetchone()
                missing_cnt = int((base_meta or {}).get("missing_cnt") or 0)
                bases = list((base_meta or {}).get("bases") or [])
                if missing_cnt > 0 or not bases:
                    raise ValueError(
                        f"快照版本 {source_ver} 缺少明确的正式基线，禁止基于无基线快照继续重写，"
                        f"请基于当前正式版本 {active_ver} 重新构建"
                    )
                if len(bases) != 1:
                    raise ValueError(
                        f"快照版本 {source_ver} 存在多个不一致基线 {bases}，禁止继续重写"
                    )
                if bases[0] != active_ver:
                    raise ValueError(
                        f"快照版本 {source_ver} 基于旧正式版本 {bases[0]} 构建（当前正式版本为 {active_ver}），"
                        f"禁止继续重写，请基于当前正式版本重新构建"
                    )
                resolved_formal_base = bases[0]
                reset_clone_change_type = False

        cleaned_ovr = description_override.strip() if description_override and description_override.strip() else None
        eff_desc = cleaned_ovr or target["description"]
        emb_text = build_embedding_text(tool_name, target["category"], eff_desc, target["input_schema"], policy.stripped_fields)
        chash = compute_tool_content_hash(emb_text, settings.embedding_model)
        new_vec = Vector(await eff_emb.aembed_query(emb_text))
        cand_ver = generate_candidate_version("cand_ovr")
        next_type = "added" if (not reset_clone_change_type and target["change_type"] == "added") else "override_updated"

        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await clone_snapshot(
                    conn,
                    src_version=source_ver,
                    dst_version=cand_ver,
                    exclude_tools=[tool_name],
                    reset_change_type=reset_clone_change_type,
                    base_index_version=resolved_formal_base,
                )
                await conn.execute(
                    SNAP_INSERT_SQL,
                    build_snapshot_params(
                        cand_ver,
                        target,
                        settings.embedding_model,
                        description_override=cleaned_ovr,
                        effective_description=eff_desc,
                        change_type=next_type,
                        base_index_version=resolved_formal_base,
                        content_hash=chash,
                        embedding=new_vec,
                    ),
                )

        batch = await attach_override_candidate(
            eff_pool,
            release_id=release_id,
            source_version=source_ver,
            formal_base_version=resolved_formal_base,
            candidate_version=cand_ver,
            tool_name=tool_name,
            description_override=cleaned_ovr,
            effective_description=eff_desc,
            server_name=str(target["server_name"]),
            operator=operator,
        )

        return {
            "release_id": batch["release_id"],
            "base_version": source_ver,
            "formal_base_version": resolved_formal_base,
            "candidate_version": cand_ver,
            "tool_name": tool_name,
            "description_override": cleaned_ovr,
            "effective_description": eff_desc,
        }


async def prune_old_snapshots(pool: AsyncConnectionPool, *, protected: Sequence[str], keep_recent: int = 5) -> int:
    """在同一事务中与正式发布共用 gateway_runtime_state 行锁，保留受保护版本及最近 keep_recent 个已发布正式版/快照，清理其余旧快照。"""
    base_keep = {v for v in protected if v} | {DEFAULT_SEED_INDEX_VERSION}
    recent_limit = max(1, int(keep_recent))
    async with pool.connection() as conn:
        async with conn.transaction():
            keep = set(base_keep)
            # 与 commit_published_version 共用同一行锁，彻底阻止清理与正式发布并发交错误删
            state_row = await (
                await conn.execute(
                    "SELECT active_index_version, prev_index_version FROM gateway_runtime_state WHERE id = 1 FOR UPDATE;"
                )
            ).fetchone()
            if state_row:
                if state_row.get("active_index_version"):
                    keep.add(str(state_row["active_index_version"]))
                if state_row.get("prev_index_version"):
                    keep.add(str(state_row["prev_index_version"]))

            pub_rows = await (
                await conn.execute(
                    "SELECT index_version FROM published_index_version ORDER BY COALESCE(last_activated_at, promoted_at) DESC, promoted_at DESC;"
                )
            ).fetchall()
            pub_set = {str(r["index_version"]) for r in pub_rows}
            keep.update(str(r["index_version"]) for r in pub_rows[:recent_limit])
            pending_rows = await (
                await conn.execute(
                    "SELECT current_candidate_version FROM release_batch WHERE current_candidate_version IS NOT NULL AND status IN ('syncing', 'staged');"
                )
            ).fetchall()
            keep.update(str(r["current_candidate_version"]) for r in pending_rows)

            rows = await (
                await conn.execute(
                    "SELECT index_version FROM tool_index_snapshot GROUP BY index_version ORDER BY MAX(created_at) DESC;"
                )
            ).fetchall()
            unpub_rows = [str(r["index_version"]) for r in rows if str(r["index_version"]) not in pub_set]
            keep.update(unpub_rows[:recent_limit])
            stale = [str(r["index_version"]) for r in rows if str(r["index_version"]) not in keep]
            if not stale:
                return 0

            # 删除语句自身再次排除当前线上版、上一正式版、默认种子版与待处理批次候选作为数据库层兜底
            deleted_rows = await (
                await conn.execute(
                    """
                    DELETE FROM tool_index_snapshot s
                    WHERE s.index_version = ANY(%s::text[])
                      AND s.index_version <> %s
                      AND NOT EXISTS (
                          SELECT 1 FROM gateway_runtime_state g
                          WHERE g.id = 1
                            AND (g.active_index_version = s.index_version OR g.prev_index_version = s.index_version)
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM release_batch rb
                          WHERE rb.current_candidate_version = s.index_version
                            AND rb.status IN ('syncing', 'staged')
                      )
                    RETURNING s.index_version;
                    """,
                    (stale, DEFAULT_SEED_INDEX_VERSION),
                )
            ).fetchall()
            deleted_versions = sorted({str(r["index_version"]) for r in deleted_rows})
            if deleted_versions:
                await conn.execute(
                    "DELETE FROM published_index_version WHERE index_version = ANY(%s::text[]);",
                    (deleted_versions,),
                )
            return len(deleted_versions)
