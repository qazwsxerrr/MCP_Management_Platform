"""PostgreSQL 核心表结构、正式版本状态迁移与显式初始化快照同步（纯基础设施层，不依赖上层业务模块）。"""

from __future__ import annotations

from typing import Any

import redis.asyncio as aioredis
from loguru import logger

from backend.core.database import (
    ACTIVE_INDEX_VERSION_KEY,
    PERM_VERSION_KEY,
    PREV_INDEX_VERSION_KEY,
    REGISTRY_VERSION_KEY,
    RuntimeVersionState,
    sync_runtime_state_to_redis,
)

DEFAULT_SEED_INDEX_VERSION = "v1_seed"


async def ensure_tables(pool, embedding_dim: int) -> None:
    """创建/校验 pgvector 扩展及平台权威核心表结构与索引（幂等，不清空或覆盖既有业务数据）。"""
    ddl_statements = [
        "CREATE EXTENSION IF NOT EXISTS vector;",
        """CREATE TABLE IF NOT EXISTS mcp_server (
            server_name TEXT PRIMARY KEY,
            display_name TEXT NOT NULL DEFAULT '',
            transport TEXT NOT NULL DEFAULT 'streamable-http',
            url TEXT NOT NULL,
            is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            timeout_sec DOUBLE PRECISION NOT NULL DEFAULT 30.0,
            description TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );""",
        "ALTER TABLE mcp_server DROP COLUMN IF EXISTS source_type;",
        f"""CREATE TABLE IF NOT EXISTS tool_registry (
            tool_name TEXT PRIMARY KEY,
            server_name TEXT NOT NULL REFERENCES mcp_server(server_name) ON DELETE CASCADE,
            category TEXT NOT NULL,
            require_approval BOOLEAN NOT NULL DEFAULT FALSE,
            description TEXT NOT NULL,
            description_override TEXT,
            raw_description TEXT,
            raw_schema_hash TEXT,
            input_schema JSONB NOT NULL,
            schema_hash TEXT,
            examples JSONB NOT NULL DEFAULT '[]'::jsonb,
            constraints JSONB NOT NULL DEFAULT '[]'::jsonb,
            tenant_ids TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
            is_published BOOLEAN NOT NULL DEFAULT FALSE,
            first_published_at TIMESTAMPTZ,
            is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            schema_version TEXT NOT NULL DEFAULT '1.0.0',
            cacheable BOOLEAN NOT NULL DEFAULT FALSE,
            cache_ttl_sec INTEGER NOT NULL DEFAULT 0,
            cache_entity_type TEXT,
            cache_entity_arg TEXT,
            cache_scope TEXT NOT NULL DEFAULT 'private',
            content_hash TEXT NOT NULL,
            embedding vector({embedding_dim}) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );""",
        "ALTER TABLE tool_registry DROP COLUMN IF EXISTS source_type;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS description_override TEXT;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS raw_description TEXT;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS raw_schema_hash TEXT;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS schema_hash TEXT;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS cache_entity_type TEXT;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS cache_entity_arg TEXT;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS cache_scope TEXT NOT NULL DEFAULT 'private';",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS require_approval BOOLEAN NOT NULL DEFAULT FALSE;",
        "ALTER TABLE tool_registry ALTER COLUMN require_approval SET DEFAULT FALSE;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS is_published BOOLEAN NOT NULL DEFAULT FALSE;",
        "ALTER TABLE tool_registry ADD COLUMN IF NOT EXISTS first_published_at TIMESTAMPTZ;",
        "UPDATE tool_registry SET first_published_at = COALESCE(created_at, NOW()) WHERE is_published = TRUE AND first_published_at IS NULL;",
        "ALTER TABLE tool_registry DROP COLUMN IF EXISTS action;",
        "ALTER TABLE tool_registry DROP COLUMN IF EXISTS roles;",
        "CREATE INDEX IF NOT EXISTS idx_tool_registry_embedding_hnsw ON tool_registry USING hnsw (embedding vector_cosine_ops);",
        "CREATE INDEX IF NOT EXISTS idx_tool_registry_server_enabled ON tool_registry (server_name, is_enabled);",
        "CREATE INDEX IF NOT EXISTS idx_tool_registry_published_enabled ON tool_registry (is_published, is_enabled);",
        f"""CREATE TABLE IF NOT EXISTS tool_index_snapshot (
            index_version TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            server_name TEXT NOT NULL REFERENCES mcp_server(server_name) ON DELETE RESTRICT,
            category TEXT NOT NULL,
            require_approval BOOLEAN NOT NULL DEFAULT FALSE,
            description TEXT NOT NULL,
            description_override TEXT,
            effective_description TEXT NOT NULL,
            raw_description TEXT,
            raw_schema_hash TEXT,
            input_schema JSONB NOT NULL,
            schema_hash TEXT NOT NULL,
            schema_version TEXT NOT NULL,
            examples JSONB NOT NULL DEFAULT '[]'::jsonb,
            constraints JSONB NOT NULL DEFAULT '[]'::jsonb,
            cacheable BOOLEAN NOT NULL DEFAULT FALSE,
            cache_ttl_sec INTEGER NOT NULL DEFAULT 0,
            cache_entity_type TEXT,
            cache_entity_arg TEXT,
            cache_scope TEXT NOT NULL DEFAULT 'private',
            is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            target_roles TEXT[] NOT NULL DEFAULT ARRAY['admin']::TEXT[],
            change_type TEXT NOT NULL DEFAULT 'unchanged',
            base_index_version TEXT,
            embedding_model TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            embedding vector({embedding_dim}) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (index_version, tool_name)
        );""",
        "ALTER TABLE tool_index_snapshot DROP COLUMN IF EXISTS source_type;",
        "ALTER TABLE tool_index_snapshot ADD COLUMN IF NOT EXISTS require_approval BOOLEAN NOT NULL DEFAULT FALSE;",
        "ALTER TABLE tool_index_snapshot ALTER COLUMN require_approval SET DEFAULT FALSE;",
        "ALTER TABLE tool_index_snapshot ADD COLUMN IF NOT EXISTS base_index_version TEXT;",
        "ALTER TABLE tool_index_snapshot DROP COLUMN IF EXISTS action;",
        """DO $$
        DECLARE
            c_name TEXT;
            c_deltype CHAR;
        BEGIN
            SELECT conname, confdeltype INTO c_name, c_deltype
            FROM pg_constraint
            WHERE conrelid = 'tool_index_snapshot'::regclass
              AND contype = 'f'
              AND confrelid = 'mcp_server'::regclass
            LIMIT 1;
            IF c_name IS NOT NULL AND c_deltype <> 'r' THEN
                EXECUTE format('ALTER TABLE tool_index_snapshot DROP CONSTRAINT %I', c_name);
                ALTER TABLE tool_index_snapshot
                    ADD CONSTRAINT tool_index_snapshot_server_name_fkey
                    FOREIGN KEY (server_name) REFERENCES mcp_server(server_name) ON DELETE RESTRICT;
            END IF;
        END $$;""",
        "CREATE INDEX IF NOT EXISTS idx_tool_index_snapshot_ver_enabled ON tool_index_snapshot (index_version, is_enabled);",
        "CREATE INDEX IF NOT EXISTS idx_tool_index_snapshot_embedding_hnsw ON tool_index_snapshot USING hnsw (embedding vector_cosine_ops);",
        """CREATE TABLE IF NOT EXISTS gateway_runtime_state (
            id SMALLINT PRIMARY KEY DEFAULT 1 CHECK (id = 1),
            active_index_version TEXT NOT NULL,
            prev_index_version TEXT,
            registry_version BIGINT NOT NULL DEFAULT 1 CHECK (registry_version >= 1),
            perm_version BIGINT NOT NULL DEFAULT 1 CHECK (perm_version >= 1),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );""",
        """CREATE TABLE IF NOT EXISTS published_index_version (
            index_version TEXT PRIMARY KEY,
            previous_version TEXT,
            commit_action TEXT NOT NULL CHECK (commit_action IN ('seed', 'promote', 'rollback')),
            release_id TEXT,
            promoted_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_activated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            tool_count INTEGER NOT NULL DEFAULT 0,
            notes TEXT NOT NULL DEFAULT ''
        );""",
        """CREATE TABLE IF NOT EXISTS release_batch (
            release_id TEXT PRIMARY KEY,
            server_name TEXT NOT NULL,
            base_version TEXT NOT NULL,
            current_candidate_version TEXT,
            status TEXT NOT NULL CHECK (status IN ('syncing', 'no_change', 'staged', 'published', 'failed')),
            sync_job_id TEXT,
            eval_job_id TEXT,
            diff_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            eval_cases JSONB NOT NULL DEFAULT '[]'::jsonb,
            eligible_eval_run_id TEXT,
            last_error TEXT,
            operator TEXT NOT NULL DEFAULT 'control_plane',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            published_at TIMESTAMPTZ
        );""",
        "CREATE INDEX IF NOT EXISTS idx_release_batch_created ON release_batch (created_at DESC);",
        "CREATE INDEX IF NOT EXISTS idx_release_batch_cand ON release_batch (current_candidate_version) WHERE current_candidate_version IS NOT NULL;",
        """CREATE TABLE IF NOT EXISTS release_eval_run (
            eval_run_id TEXT PRIMARY KEY,
            release_id TEXT REFERENCES release_batch(release_id) ON DELETE CASCADE,
            run_kind TEXT NOT NULL CHECK (run_kind IN ('candidate_gate', 'formal_baseline', 'debug_sample')),
            index_version TEXT NOT NULL,
            baseline_version TEXT,
            baseline_eval_run_id TEXT,
            is_release_eligible BOOLEAN NOT NULL DEFAULT FALSE,
            retrieval_config JSONB NOT NULL DEFAULT '{}'::jsonb,
            eval_cases_hash TEXT NOT NULL DEFAULT '',
            eval_cases JSONB NOT NULL DEFAULT '[]'::jsonb,
            summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            gate JSONB NOT NULL DEFAULT '{}'::jsonb,
            results JSONB NOT NULL DEFAULT '[]'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );""",
        "CREATE INDEX IF NOT EXISTS idx_release_eval_run_rel ON release_eval_run (release_id, created_at DESC);",
        "CREATE INDEX IF NOT EXISTS idx_release_eval_run_ver ON release_eval_run (index_version, created_at DESC);",
        "ALTER TABLE published_index_version ADD COLUMN IF NOT EXISTS baseline_eval_run_id TEXT REFERENCES release_eval_run(eval_run_id) ON DELETE SET NULL;",
        """CREATE TABLE IF NOT EXISTS jwt_revocation (
            jti TEXT PRIMARY KEY,
            expires_at TIMESTAMPTZ NOT NULL,
            revoked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            reason TEXT NOT NULL DEFAULT ''
        );""",
        "CREATE INDEX IF NOT EXISTS idx_jwt_revocation_expires_at ON jwt_revocation (expires_at);",
        """CREATE TABLE IF NOT EXISTS call_log (
            id BIGSERIAL PRIMARY KEY,
            trace_id TEXT NOT NULL,
            tenant_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            user_roles TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
            stage TEXT NOT NULL,
            tool_name TEXT,
            server_name TEXT,
            request_payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            response_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            status TEXT NOT NULL,
            error_message TEXT,
            latency_ms DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );""",
        "CREATE INDEX IF NOT EXISTS idx_call_log_trace_id ON call_log (trace_id);",
        "CREATE INDEX IF NOT EXISTS idx_call_log_created_at ON call_log (created_at DESC);",
        """CREATE TABLE IF NOT EXISTS policy (
            id BIGSERIAL PRIMARY KEY,
            subject_type TEXT NOT NULL CHECK (subject_type IN ('platform', 'role', 'user')),
            subject_id TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            effect TEXT NOT NULL CHECK (effect IN ('allow', 'deny')),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (subject_type, subject_id, tool_name)
        );""",
        "ALTER TABLE policy DROP COLUMN IF EXISTS param_rules;",
        "CREATE INDEX IF NOT EXISTS idx_policy_subject ON policy (subject_type, subject_id);",
    ]
    async with pool.connection() as conn:
        for stmt in ddl_statements:
            async with conn.transaction():
                await conn.execute(stmt)
    logger.info("PostgreSQL 核心权威表（含 runtime_state / published_index_version / jwt_revocation）校验/创建完成 (embedding_dim={})", embedding_dim)


async def bootstrap_runtime_state_from_verified_db(
    pool,
    redis_client: aioredis.Redis,
    *,
    verified_active_version: str | None = None,
) -> dict[str, Any]:
    """首次在既有开发库建立 PostgreSQL 持久运行版本状态（严格核验，禁止按时间猜测或覆盖既有记录）。"""
    async with pool.connection() as conn:
        existing = await (
            await conn.execute(
                "SELECT active_index_version, prev_index_version, registry_version, perm_version "
                "FROM gateway_runtime_state WHERE id = 1;"
            )
        ).fetchone()
    if existing is not None:
        state = RuntimeVersionState(
            active_index_version=str(existing["active_index_version"]).strip(),
            prev_index_version=(
                str(existing["prev_index_version"]).strip()
                if existing.get("prev_index_version") and str(existing["prev_index_version"]).strip()
                else None
            ),
            registry_version=int(existing["registry_version"]),
            perm_version=int(existing["perm_version"]),
        )
        return {"already_initialized": True, "state": state}

    redis_vals = await redis_client.mget(
        ACTIVE_INDEX_VERSION_KEY,
        PREV_INDEX_VERSION_KEY,
        REGISTRY_VERSION_KEY,
        PERM_VERSION_KEY,
    )
    redis_active = str(redis_vals[0]).strip() if redis_vals[0] and str(redis_vals[0]).strip() else None
    redis_prev = str(redis_vals[1]).strip() if redis_vals[1] and str(redis_vals[1]).strip() else None
    redis_reg = int(redis_vals[2]) if redis_vals[2] and str(redis_vals[2]).strip().isdigit() else 1
    redis_perm = int(redis_vals[3]) if redis_vals[3] and str(redis_vals[3]).strip().isdigit() else 1

    active_ver = (verified_active_version or "").strip() or (redis_active or "")
    if not active_ver:
        raise RuntimeError(
            "无法建立 gateway_runtime_state：未传入 verified_active_version 且 Redis 缺少 mcp:active_index_version，禁止猜测正式版本。"
        )
    if verified_active_version and redis_active and verified_active_version.strip() != redis_active:
        raise RuntimeError(
            f"正式版本核验冲突：指定版本 {verified_active_version} 与 Redis 当前指针 {redis_active} 不一致。"
        )

    async with pool.connection() as conn:
        async with conn.transaction():
            snap_cnt_row = await (
                await conn.execute(
                    "SELECT COUNT(*)::int AS cnt FROM tool_index_snapshot WHERE index_version = %s AND change_type <> 'disabled';",
                    (active_ver,),
                )
            ).fetchone()
            tool_count = int(snap_cnt_row["cnt"]) if snap_cnt_row else 0
            if tool_count <= 0:
                raise RuntimeError(f"tool_index_snapshot 中不存在有效正式快照: {active_ver}")

            # 仅当 prev_index_version 真实存在于 tool_index_snapshot 且不等于 active_ver 时才保留，否则置 NULL
            valid_prev: str | None = None
            discarded_dangling_prev: str | None = None
            if redis_prev and redis_prev != active_ver:
                prev_cnt_row = await (
                    await conn.execute(
                        "SELECT COUNT(*)::int AS cnt FROM tool_index_snapshot WHERE index_version = %s;",
                        (redis_prev,),
                    )
                ).fetchone()
                if prev_cnt_row and int(prev_cnt_row["cnt"]) > 0:
                    valid_prev = redis_prev
                else:
                    discarded_dangling_prev = redis_prev

            # 将当前正式快照中的工具标记为 is_published = TRUE（不修改其 is_enabled / require_approval / cacheable）
            pub_cur = await conn.execute(
                """
                UPDATE tool_registry
                SET is_published = TRUE,
                    first_published_at = COALESCE(first_published_at, created_at, NOW()),
                    updated_at = NOW()
                WHERE tool_name IN (
                    SELECT tool_name FROM tool_index_snapshot
                    WHERE index_version = %s AND change_type <> 'disabled'
                )
                  AND (is_published = FALSE OR first_published_at IS NULL);
                """,
                (active_ver,),
            )
            unpub_cur = await conn.execute(
                """
                UPDATE tool_registry
                SET is_published = FALSE, updated_at = NOW()
                WHERE tool_name NOT IN (
                    SELECT tool_name FROM tool_index_snapshot
                    WHERE index_version = %s AND change_type <> 'disabled'
                )
                  AND is_published = TRUE;
                """,
                (active_ver,),
            )

            init_reg = max(1, redis_reg)
            init_perm = max(1, redis_perm)
            await conn.execute(
                """
                INSERT INTO gateway_runtime_state (
                    id, active_index_version, prev_index_version, registry_version, perm_version, updated_at
                )
                VALUES (1, %s, %s, %s, %s, NOW());
                """,
                (active_ver, valid_prev, init_reg, init_perm),
            )
            await conn.execute(
                """
                INSERT INTO published_index_version (
                    index_version, previous_version, commit_action, promoted_at, last_activated_at, tool_count, notes
                )
                VALUES (%s, %s, %s, NOW(), NOW(), %s, %s)
                ON CONFLICT (index_version) DO UPDATE SET
                    last_activated_at = NOW(),
                    tool_count = EXCLUDED.tool_count;
                """,
                (
                    active_ver,
                    valid_prev,
                    "seed" if active_ver == DEFAULT_SEED_INDEX_VERSION else "promote",
                    tool_count,
                    "Phase 2 bootstrap from verified active state",
                ),
            )
            if valid_prev:
                prev_cnt = await (
                    await conn.execute(
                        "SELECT COUNT(*)::int AS cnt FROM tool_index_snapshot WHERE index_version = %s AND change_type <> 'disabled';",
                        (valid_prev,),
                    )
                ).fetchone()
                await conn.execute(
                    """
                    INSERT INTO published_index_version (
                        index_version, previous_version, commit_action, promoted_at, last_activated_at, tool_count, notes
                    )
                    VALUES (%s, NULL, 'promote', NOW(), NOW(), %s, %s)
                    ON CONFLICT (index_version) DO NOTHING;
                    """,
                    (valid_prev, int(prev_cnt["cnt"]) if prev_cnt else 0, "Phase 2 bootstrap previous version"),
                )

    state = RuntimeVersionState(
        active_index_version=active_ver,
        prev_index_version=valid_prev,
        registry_version=init_reg,
        perm_version=init_perm,
    )
    await sync_runtime_state_to_redis(redis_client, state, allow_equal=True, allow_rebuild=True)
    logger.info(
        "已从核验后的开发库建立 PostgreSQL 持久版本状态: active={}, prev={}, reg={}, perm={}, marked_published={}, discarded_dangling_prev={}",
        state.active_index_version,
        state.prev_index_version,
        state.registry_version,
        state.perm_version,
        pub_cur.rowcount,
        discarded_dangling_prev,
    )
    return {
        "already_initialized": False,
        "state": state,
        "tool_count": tool_count,
        "marked_published": int(pub_cur.rowcount or 0),
        "marked_unpublished": int(unpub_cur.rowcount or 0),
        "discarded_dangling_prev": discarded_dangling_prev,
    }


async def sync_active_snapshot_from_registry(
    pool,
    *,
    index_version: str = DEFAULT_SEED_INDEX_VERSION,
    embedding_model: str,
) -> int:
    """从 tool_registry 当前正式记录全量同步一份显式初始化基线快照至 tool_index_snapshot。"""
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (index_version,))
            cur = await conn.execute(
                """
                INSERT INTO tool_index_snapshot (
                    index_version, tool_name, server_name, category, require_approval,
                    description, description_override, effective_description,
                    raw_description, raw_schema_hash,
                    input_schema, schema_hash, schema_version,
                    examples, constraints,
                    cacheable, cache_ttl_sec, cache_entity_type, cache_entity_arg, cache_scope,
                    is_enabled, target_roles, change_type, base_index_version,
                    embedding_model, content_hash, embedding, created_at
                )
                SELECT
                    %s, tool_name, server_name, category, require_approval,
                    description, description_override,
                    COALESCE(NULLIF(BTRIM(description_override), ''), description),
                    COALESCE(raw_description, description), raw_schema_hash,
                    input_schema, COALESCE(schema_hash, ''), schema_version,
                    examples, constraints,
                    cacheable, cache_ttl_sec, cache_entity_type, cache_entity_arg, cache_scope,
                    is_enabled,
                    COALESCE(
                        (SELECT ARRAY_AGG(p.subject_id ORDER BY p.subject_id) FROM policy p
                         WHERE p.subject_type = 'role' AND p.effect = 'allow' AND p.tool_name = tool_registry.tool_name),
                        ARRAY['admin']::TEXT[]
                    ),
                    'unchanged',
                    NULL,
                    %s, content_hash, embedding, NOW()
                FROM tool_registry
                WHERE is_published = TRUE AND is_enabled = TRUE;
                """,
                (index_version, embedding_model),
            )
            return int(cur.rowcount or 0)
