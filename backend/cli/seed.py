"""显式初始化 PostgreSQL 表结构、从静态 YAML 导入种子服务、批量调用在线 Embedding 并入库 tool_registry。

说明：仅用于空库显式初始化；当 PostgreSQL `gateway_runtime_state` 已存在时默认拒绝覆盖已有开发数据。

运行方式：
    .venv\\Scripts\\python.exe -m backend.cli.seed
    .venv\\Scripts\\python.exe -m backend.cli.seed --force --allow-reset
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Collection
from typing import Any

from loguru import logger
from pgvector import Vector
from psycopg.types.json import Jsonb

from backend.control.onboarding import (
    build_embedding_text,
    compute_raw_schema_hash,
    compute_schema_hash,
    compute_tool_content_hash,
)
from backend.control.registry import import_servers_from_yaml
from backend.core.database import (
    RuntimeVersionState,
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    ensure_selector_event_loop_on_windows,
    sync_runtime_state_to_redis,
)
from backend.core.logging import setup_logging
from backend.core.schema import DEFAULT_SEED_INDEX_VERSION, ensure_tables, sync_active_snapshot_from_registry
from backend.core.server_registry import get_gateway_policy_config
from backend.core.settings import MOCK_FIXTURES_DIR, get_settings
from backend.gateway.auth import ensure_dev_keypair
from mock_fleet.generator import validate_tools

DATA_PATH = MOCK_FIXTURES_DIR / "mock_tools_data.json"
ALLOWED_SEED_ROLES = frozenset({"common", "analyst", "admin"})


async def seed_default_policies(pool, tools: list[dict[str, Any]]) -> int:
    """幂等写入 3 个预设角色（common / analyst / admin）的工具开放策略，并清理多余角色与平台行。"""
    rows: list[tuple[str, str, str, str]] = [
        ("role", "admin", "*", "allow"),
    ]
    for tool in tools:
        tname = tool["tool_name"]
        for role in tool.get("roles") or []:
            role_name = str(role).strip()
            if role_name in ("common", "analyst"):
                rows.append(("role", role_name, tname, "allow"))

    upsert_policy_sql = """
        INSERT INTO policy (subject_type, subject_id, tool_name, effect, updated_at)
        VALUES (%s, %s, %s, %s, NOW())
        ON CONFLICT (subject_type, subject_id, tool_name) DO UPDATE SET
            effect = EXCLUDED.effect,
            updated_at = NOW();
    """
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                "DELETE FROM policy WHERE subject_type = 'platform' OR (subject_type = 'role' AND NOT (subject_id = ANY(%s::text[])));",
                (sorted(ALLOWED_SEED_ROLES),),
            )
            for stype, sid, tname, effect in rows:
                await conn.execute(upsert_policy_sql, (stype, sid, tname, effect))
    logger.info("已同步 {} 条角色开放策略至 policy 表 (roles={})", len(rows), sorted(ALLOWED_SEED_ROLES))
    return len(rows)


def _meta_params(tool: dict[str, Any], stripped_fields: Collection[str]) -> tuple[Any, ...]:
    return (
        tool["server_name"],
        tool["category"],
        bool(tool.get("require_approval", False)),
        tool.get("raw_description", tool["description"]),
        compute_raw_schema_hash(tool["input_schema"]),
        compute_schema_hash(tool["input_schema"], stripped_fields),
        Jsonb(tool.get("examples", [])),
        Jsonb(tool.get("constraints", [])),
        tool.get("tenant_ids", []),
        bool(tool.get("is_enabled", True)),
        tool.get("schema_version", "1.0.0"),
        bool(tool.get("cacheable", False)),
        int(tool.get("cache_ttl_sec", 0)),
        tool.get("cache_entity_type"),
        tool.get("cache_entity_arg"),
        tool.get("cache_scope", "private"),
    )


def ensure_configured_dev_jwt_keypair() -> bool:
    """显式初始化本地开发 JWT RSA 密钥对（不依赖控制面先启动，网关仅负责验签）。"""
    settings = get_settings()
    if settings.jwt_jwks_uri.strip() or settings.jwt_public_key.strip():
        return False
    if settings.jwt_private_key_path.strip() and settings.jwt_public_key_path.strip():
        ensure_dev_keypair(
            settings.resolve_project_path(settings.jwt_private_key_path.strip()),
            settings.resolve_project_path(settings.jwt_public_key_path.strip()),
        )
        return True
    return False


async def seed_database(*, force: bool = False, allow_reset: bool = False) -> dict[str, Any]:
    """显式初始化空库：建表、准备本地开发 JWT 密钥、导入静态种子服务、100 工具批量向量化入库并写入 PG 权威版本状态。"""
    settings = get_settings()
    policy = get_gateway_policy_config()
    setup_logging(settings.log_level)
    ensure_configured_dev_jwt_keypair()
    if not DATA_PATH.exists():
        raise FileNotFoundError(f"未找到 Mock 工具数据文件 {DATA_PATH}，请先运行 python -m mock_fleet.generator")

    tools: list[dict[str, Any]] = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if not tools:
        raise ValueError("mock_tools_data.json 为空")
    validate_tools(tools)

    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    embeddings = create_embeddings(settings)
    try:
        await ensure_tables(pool, settings.embedding_dim)
        async with pool.connection() as conn:
            existing_state = await (
                await conn.execute(
                    "SELECT active_index_version, registry_version, perm_version FROM gateway_runtime_state WHERE id = 1;"
                )
            ).fetchone()
        if existing_state is not None and not allow_reset:
            raise RuntimeError(
                f"PostgreSQL 已有正式版本状态 (active={existing_state['active_index_version']}, "
                f"reg={existing_state['registry_version']}, perm={existing_state['perm_version']})，"
                f"禁止通过 seed 重置已有开发数据；如确需重置请显式传入 --allow-reset。"
            )

        await import_servers_from_yaml(pool, overwrite=allow_reset)

        async with pool.connection() as conn:
            rows = await (
                await conn.execute("SELECT tool_name, content_hash, description_override FROM tool_registry;")
            ).fetchall()
        existing_by_name = {r["tool_name"]: r for r in rows}

        to_embed: list[tuple[dict[str, Any], str, str]] = []
        skipped: list[dict[str, Any]] = []
        for tool in tools:
            prev = existing_by_name.get(tool["tool_name"])
            override = (prev["description_override"] or "").strip() if prev and prev.get("description_override") else ""
            effective_desc = override or tool["description"]
            text = build_embedding_text(
                tool["tool_name"],
                tool["category"],
                effective_desc,
                tool["input_schema"],
                policy.stripped_fields,
            )
            chash = compute_tool_content_hash(text, settings.embedding_model)
            if not force and prev and prev["content_hash"] == chash:
                skipped.append(tool)
            else:
                to_embed.append((tool, chash, text))

        vectors: list[list[float]] = []
        if to_embed:
            logger.info("开始调用在线 Embedding ({}) 向量化 {} 个工具...", settings.embedding_model, len(to_embed))
            vectors = await embeddings.aembed_documents([item[2] for item in to_embed])

        upsert_sql = """
            INSERT INTO tool_registry (
                tool_name, description, input_schema,
                server_name, category, require_approval, raw_description, raw_schema_hash, schema_hash,
                examples, constraints, tenant_ids,
                is_enabled, schema_version, cacheable, cache_ttl_sec,
                cache_entity_type, cache_entity_arg, cache_scope, is_published, first_published_at, content_hash, embedding, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE, NOW(), %s, %s, NOW())
            ON CONFLICT (tool_name) DO UPDATE SET
                description = EXCLUDED.description, input_schema = EXCLUDED.input_schema,
                server_name = EXCLUDED.server_name,
                category = EXCLUDED.category, require_approval = EXCLUDED.require_approval,
                raw_description = EXCLUDED.raw_description, raw_schema_hash = EXCLUDED.raw_schema_hash,
                schema_hash = EXCLUDED.schema_hash,
                examples = EXCLUDED.examples, constraints = EXCLUDED.constraints,
                tenant_ids = EXCLUDED.tenant_ids, is_published = TRUE,
                first_published_at = COALESCE(tool_registry.first_published_at, NOW()),
                is_enabled = EXCLUDED.is_enabled,
                schema_version = EXCLUDED.schema_version, cacheable = EXCLUDED.cacheable,
                cache_ttl_sec = EXCLUDED.cache_ttl_sec, cache_entity_type = EXCLUDED.cache_entity_type,
                cache_entity_arg = EXCLUDED.cache_entity_arg, cache_scope = EXCLUDED.cache_scope,
                content_hash = EXCLUDED.content_hash, embedding = EXCLUDED.embedding, updated_at = NOW();
        """
        update_meta_sql = """
            UPDATE tool_registry SET
                description = %s, input_schema = %s,
                server_name = %s, category = %s, require_approval = %s,
                raw_description = %s, raw_schema_hash = %s, schema_hash = %s,
                examples = %s, constraints = %s,
                tenant_ids = %s, is_enabled = %s, schema_version = %s,
                cacheable = %s, cache_ttl_sec = %s,
                cache_entity_type = %s, cache_entity_arg = %s, cache_scope = %s,
                is_published = TRUE,
                first_published_at = COALESCE(first_published_at, NOW()),
                updated_at = NOW()
            WHERE tool_name = %s;
        """

        async with pool.connection() as conn:
            async with conn.transaction():
                for (tool, chash, _), vec in zip(to_embed, vectors):
                    await conn.execute(
                        upsert_sql,
                        (
                            tool["tool_name"],
                            tool["description"],
                            Jsonb(tool["input_schema"]),
                            *_meta_params(tool, policy.stripped_fields),
                            chash,
                            Vector(vec),
                        ),
                    )
                for tool in skipped:
                    await conn.execute(
                        update_meta_sql,
                        (
                            tool["description"],
                            Jsonb(tool["input_schema"]),
                            *_meta_params(tool, policy.stripped_fields),
                            tool["tool_name"],
                        ),
                    )
                cur = await conn.execute(
                    "UPDATE tool_registry SET is_published = FALSE, updated_at = NOW() "
                    "WHERE server_name = %s AND NOT (tool_name = ANY(%s::text[])) AND is_published = TRUE;",
                    ("mock_fleet", [t["tool_name"] for t in tools]),
                )
                retired = cur.rowcount

        policy_count = await seed_default_policies(pool, tools)
        snapshot_rows = await sync_active_snapshot_from_registry(
            pool,
            index_version=DEFAULT_SEED_INDEX_VERSION,
            embedding_model=settings.embedding_model,
        )

        async with pool.connection() as conn:
            async with conn.transaction():
                state_row = await (
                    await conn.execute(
                        """
                        INSERT INTO gateway_runtime_state (
                            id, active_index_version, prev_index_version, registry_version, perm_version, updated_at
                        )
                        VALUES (1, %s, NULL, 1, 1, NOW())
                        ON CONFLICT (id) DO UPDATE SET
                            active_index_version = EXCLUDED.active_index_version,
                            prev_index_version = NULL,
                            registry_version = gateway_runtime_state.registry_version + 1,
                            perm_version = gateway_runtime_state.perm_version + 1,
                            updated_at = NOW()
                        RETURNING active_index_version, prev_index_version, registry_version, perm_version;
                        """,
                        (DEFAULT_SEED_INDEX_VERSION,),
                    )
                ).fetchone()
                assert state_row is not None
                await conn.execute(
                    """
                    INSERT INTO published_index_version (
                        index_version, previous_version, commit_action, promoted_at, last_activated_at, tool_count, notes
                    )
                    VALUES (%s, NULL, 'seed', NOW(), NOW(), %s, 'Explicit CLI seed')
                    ON CONFLICT (index_version) DO UPDATE SET
                        last_activated_at = NOW(),
                        tool_count = EXCLUDED.tool_count;
                    """,
                    (DEFAULT_SEED_INDEX_VERSION, snapshot_rows),
                )

        new_state = RuntimeVersionState(
            active_index_version=str(state_row["active_index_version"]),
            prev_index_version=None,
            registry_version=int(state_row["registry_version"]),
            perm_version=int(state_row["perm_version"]),
        )
        await sync_runtime_state_to_redis(
            redis_client,
            new_state,
            notify_policy=True,
            notify_runtime=True,
            event_type="seed",
            allow_equal=True,
            allow_rebuild=True,
        )
        logger.info(
            "工具库显式初始化完成: 总计 {} 个 | 新向量化 {} 个 | Hash 未变跳过 {} 个 | snapshot={}({}) | policies={} | registry_version={} | perm_version={}",
            len(tools),
            len(to_embed),
            len(skipped),
            DEFAULT_SEED_INDEX_VERSION,
            snapshot_rows,
            policy_count,
            new_state.registry_version,
            new_state.perm_version,
        )
        return {
            "total": len(tools),
            "embedded": len(to_embed),
            "skipped": len(skipped),
            "retired": retired,
            "snapshot_rows": snapshot_rows,
            "active_index_version": new_state.active_index_version,
            "policies": policy_count,
            "registry_version": new_state.registry_version,
            "perm_version": new_state.perm_version,
        }
    finally:
        await redis_client.aclose()
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="显式初始化 MCP 管理平台数据库、本地开发 JWT 密钥并批量向量化入库")
    parser.add_argument("--force", action="store_true", help="强制重新计算全部工具的 Embedding")
    parser.add_argument("--allow-reset", action="store_true", help="显式允许覆盖已初始化的数据库状态")
    parser.add_argument("--keys-only", action="store_true", help="仅显式准备本地开发 JWT RSA 密钥对（不改数据库）")
    args = parser.parse_args()
    if args.keys_only:
        created = ensure_configured_dev_jwt_keypair()
        print(f"[OK] ensure_configured_dev_jwt_keypair 完成: prepared={created}")
        return
    ensure_selector_event_loop_on_windows()
    print(f"[OK] seed_database 完成: {asyncio.run(seed_database(force=args.force, allow_reset=args.allow_reset))}")


if __name__ == "__main__":
    main()
