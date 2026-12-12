"""PostgreSQL 核心表结构与基线快照同步（纯基础设施层，不依赖上层业务模块）。"""

from __future__ import annotations

from loguru import logger

DEFAULT_SEED_INDEX_VERSION = "v1_seed"


async def ensure_tables(pool, embedding_dim: int) -> None:
    """创建 pgvector 扩展及 mcp_server、tool_registry、tool_index_snapshot、call_log、policy 五表与索引。"""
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
        "ALTER TABLE tool_registry DROP COLUMN IF EXISTS action;",
        "ALTER TABLE tool_registry DROP COLUMN IF EXISTS roles;",
        "CREATE INDEX IF NOT EXISTS idx_tool_registry_embedding_hnsw ON tool_registry USING hnsw (embedding vector_cosine_ops);",
        "CREATE INDEX IF NOT EXISTS idx_tool_registry_server_enabled ON tool_registry (server_name, is_enabled);",
        f"""CREATE TABLE IF NOT EXISTS tool_index_snapshot (
            index_version TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            server_name TEXT NOT NULL REFERENCES mcp_server(server_name) ON DELETE CASCADE,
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
            embedding_model TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            embedding vector({embedding_dim}) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (index_version, tool_name)
        );""",
        "ALTER TABLE tool_index_snapshot DROP COLUMN IF EXISTS source_type;",
        "ALTER TABLE tool_index_snapshot ADD COLUMN IF NOT EXISTS require_approval BOOLEAN NOT NULL DEFAULT FALSE;",
        "ALTER TABLE tool_index_snapshot ALTER COLUMN require_approval SET DEFAULT FALSE;",
        "ALTER TABLE tool_index_snapshot DROP COLUMN IF EXISTS action;",
        "CREATE INDEX IF NOT EXISTS idx_tool_index_snapshot_ver_enabled ON tool_index_snapshot (index_version, is_enabled);",
        "CREATE INDEX IF NOT EXISTS idx_tool_index_snapshot_embedding_hnsw ON tool_index_snapshot USING hnsw (embedding vector_cosine_ops);",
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
        async with conn.transaction():
            for stmt in ddl_statements:
                await conn.execute(stmt)
    logger.info("PostgreSQL 核心五表（含 tool_index_snapshot）与索引校验/创建完成 (embedding_dim={})", embedding_dim)


async def sync_active_snapshot_from_registry(
    pool,
    *,
    index_version: str = DEFAULT_SEED_INDEX_VERSION,
    embedding_model: str,
) -> int:
    """从 tool_registry 当前生效记录全量同步一份基线快照至 tool_index_snapshot。"""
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
                    is_enabled, target_roles, change_type,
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
                    %s, content_hash, embedding, NOW()
                FROM tool_registry
                WHERE is_enabled = TRUE;
                """,
                (index_version, embedding_model),
            )
            return int(cur.rowcount or 0)
