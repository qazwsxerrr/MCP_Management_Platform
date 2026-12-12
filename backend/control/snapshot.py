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

from backend.control.onboarding import build_embedding_text, compute_tool_content_hash
from backend.control.registry import managed_control_deps
from backend.core.database import get_active_index_version
from backend.core.schema import DEFAULT_SEED_INDEX_VERSION
from backend.core.server_registry import get_gateway_policy_config

SNAP_COLS = (
    "index_version", "tool_name", "server_name", "category", "require_approval",
    "description", "description_override", "effective_description",
    "raw_description", "raw_schema_hash", "input_schema", "schema_hash", "schema_version",
    "examples", "constraints", "cacheable", "cache_ttl_sec",
    "cache_entity_type", "cache_entity_arg", "cache_scope",
    "is_enabled", "target_roles", "change_type", "embedding_model", "content_hash", "embedding",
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
    "is_enabled", "cacheable", "cache_ttl_sec",
    "cache_entity_type", "cache_entity_arg", "cache_scope", "content_hash", "embedding",
)
ISOLATED_REG_UPSERT_SQL = (
    f"INSERT INTO tool_registry ({', '.join(REG_COLS)}, updated_at) "
    f"VALUES ({', '.join('FALSE' if c == 'is_enabled' else f'%({c})s' for c in REG_COLS)}, NOW()) "
    f"ON CONFLICT (tool_name) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in REG_COLS[1:] if c != "description_override")
    + ", updated_at = NOW();"
)


def generate_candidate_version(prefix: str = "cand") -> str:
    return f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"


def clean_roles(roles: Sequence[str] | None, *, default: Sequence[str] = ("admin",)) -> list[str]:
    return list(dict.fromkeys(str(r).strip() for r in (roles or ()) if str(r).strip())) or list(default)


def build_snapshot_params(
    index_version: str,
    row: Mapping[str, Any],
    embedding_model: str,
    **overrides: Any,
) -> dict[str, Any]:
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
        "target_roles": clean_roles(merged.get("target_roles")),
        "change_type": merged.get("change_type", "unchanged"),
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
) -> None:
    select_cols = ", ".join(
        "%s" if c == "index_version" else ("'unchanged'" if (reset_change_type and c == "change_type") else c)
        for c in SNAP_COLS
    )
    await conn.execute(
        f"INSERT INTO tool_index_snapshot ({', '.join(SNAP_COLS)}, created_at) "
        f"SELECT {select_cols}, NOW() FROM tool_index_snapshot "
        f"WHERE index_version = %s AND NOT (tool_name = ANY(%s::text[]));",
        (dst_version, src_version, list(exclude_tools)),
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
    """原子克隆正式基线并写入变更工具至候选快照；仅对全新工具落 is_enabled=FALSE 隔离记录。"""
    exclude = {r["tool_name"] for r in changed_records} | set(missing_disabled)
    async with pool.connection() as conn:
        async with conn.transaction():
            await clone_snapshot(conn, src_version=active_version, dst_version=candidate_version, exclude_tools=list(exclude))
            for rec in changed_records:
                params = build_snapshot_params(candidate_version, rec, embedding_model)
                await conn.execute(SNAP_INSERT_SQL, params)
                # 仅对尚未上线的全新工具落 is_enabled=FALSE 隔离记录；绝不改已有在线工具的 tool_registry 行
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
                    ),
                )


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
    async with managed_control_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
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
                await clone_snapshot(
                    conn, src_version=source_ver, dst_version=cand_ver, exclude_tools=[tool_name], reset_change_type=False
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
                        content_hash=chash,
                        embedding=new_vec,
                    ),
                )

        return {
            "base_version": source_ver,
            "candidate_version": cand_ver,
            "tool_name": tool_name,
            "description_override": cleaned_ovr,
            "effective_description": eff_desc,
        }


async def prune_old_snapshots(pool: AsyncConnectionPool, *, protected: Sequence[str], keep_recent: int = 5) -> int:
    """保留受保护版本与最近 N 份快照，清理过期影子快照记录。"""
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
