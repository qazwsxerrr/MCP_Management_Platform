"""初始化 PostgreSQL 表结构、同步下游 MCP 清单、批量调用在线 Embedding 并入库 tool_registry。

运行方式：
    .venv\\Scripts\\python.exe scripts\\seed_database.py
    .venv\\Scripts\\python.exe scripts\\seed_database.py --force
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from collections.abc import Collection
from pathlib import Path
from typing import Any

from loguru import logger
from pgvector import Vector
from psycopg.types.json import Jsonb

from config.database import (
    bump_registry_version,
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    ensure_selector_event_loop_on_windows,
)
from config.logging import setup_logging
from config.server_registry import get_gateway_policy_config, sync_servers_to_db
from config.settings import get_settings
from gateway.retriever import split_identifier
from scripts.generate_mock_tools import validate_tools

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "mock_tools_data.json"
EMBEDDING_TEXT_TEMPLATE_VERSION = "v2"


def build_embedding_text(
    tool_name: str,
    domain: str,
    description: str,
    input_schema: dict[str, Any],
    stripped_fields: Collection[str] = ("tenant_id", "user_id", "operator_id", "trace_id"),
) -> str:
    """构造精炼高信噪比的索引语义文本（聚焦工具名分词 + 域 + 核心描述 + 纯净业务参数名，不塞入 action 前缀与冗长参数说明）。"""
    stripped_set = set(stripped_fields)
    props = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
    param_names = [pname for pname in props if pname not in stripped_set]
    name_parts = " ".join(split_identifier(tool_name))
    params_text = ", ".join(param_names) if param_names else "none"
    return f"tool: {tool_name} ({name_parts}) | domain: {domain} | description: {description} | params: {params_text}"


def compute_tool_content_hash(embedding_text: str, embedding_model: str) -> str:
    """基于最终向量化文本、模板版本与 Embedding 模型名计算 SHA-256，防止改域/改模板/换模型漏重算。"""
    canonical = json.dumps(
        {
            "template_version": EMBEDDING_TEXT_TEMPLATE_VERSION,
            "embedding_model": embedding_model,
            "embedding_text": embedding_text,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def ensure_tables(pool, embedding_dim: int) -> None:
    """创建 pgvector 扩展及 mcp_server、tool_registry、call_log 三表与索引。"""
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
        f"""CREATE TABLE IF NOT EXISTS tool_registry (
            tool_name TEXT PRIMARY KEY,
            server_name TEXT NOT NULL REFERENCES mcp_server(server_name) ON DELETE CASCADE,
            domain TEXT NOT NULL,
            action TEXT NOT NULL DEFAULT 'read',
            description TEXT NOT NULL,
            input_schema JSONB NOT NULL,
            examples JSONB NOT NULL DEFAULT '[]'::jsonb,
            constraints JSONB NOT NULL DEFAULT '[]'::jsonb,
            roles TEXT[] NOT NULL DEFAULT ARRAY['common']::TEXT[],
            tenant_ids TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
            is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            schema_version TEXT NOT NULL DEFAULT '1.0.0',
            cacheable BOOLEAN NOT NULL DEFAULT FALSE,
            cache_ttl_sec INTEGER NOT NULL DEFAULT 0,
            content_hash TEXT NOT NULL,
            embedding vector({embedding_dim}) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );""",
        "CREATE INDEX IF NOT EXISTS idx_tool_registry_embedding_hnsw ON tool_registry USING hnsw (embedding vector_cosine_ops);",
        "CREATE INDEX IF NOT EXISTS idx_tool_registry_roles_gin ON tool_registry USING gin (roles);",
        "CREATE INDEX IF NOT EXISTS idx_tool_registry_server_enabled ON tool_registry (server_name, is_enabled);",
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
    ]
    async with pool.connection() as conn:
        async with conn.transaction():
            for stmt in ddl_statements:
                await conn.execute(stmt)
    logger.info("PostgreSQL 核心三表与索引校验/创建完成 (embedding_dim={})", embedding_dim)


def _meta_params(tool: dict[str, Any]) -> tuple[Any, ...]:
    return (
        tool["server_name"],
        tool["domain"],
        tool["action"],
        Jsonb(tool.get("examples", [])),
        Jsonb(tool.get("constraints", [])),
        tool.get("roles", ["common", "admin"]),
        tool.get("tenant_ids", []),
        bool(tool.get("is_enabled", True)),
        tool.get("schema_version", "1.0.0"),
        bool(tool.get("cacheable", False)),
        int(tool.get("cache_ttl_sec", 0)),
    )


async def seed_database(*, force: bool = False) -> dict[str, int]:
    """执行建表、下游注册表同步、100 工具批量向量化入库，并递增 Redis 注册表版本号。"""
    settings = get_settings()
    policy = get_gateway_policy_config()
    setup_logging(settings.log_level)
    if not DATA_PATH.exists():
        raise FileNotFoundError(f"未找到 Mock 工具数据文件 {DATA_PATH}，请先运行 scripts/generate_mock_tools.py")

    tools: list[dict[str, Any]] = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if not tools:
        raise ValueError("mock_tools_data.json 为空")
    validate_tools(tools)

    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    embeddings = create_embeddings(settings)
    try:
        await ensure_tables(pool, settings.embedding_dim)
        await sync_servers_to_db(pool)

        async with pool.connection() as conn:
            rows = await (await conn.execute("SELECT tool_name, content_hash FROM tool_registry;")).fetchall()
        existing_hashes = {r["tool_name"]: r["content_hash"] for r in rows}

        to_embed: list[tuple[dict[str, Any], str, str]] = []
        skipped: list[dict[str, Any]] = []
        for tool in tools:
            text = build_embedding_text(
                tool["tool_name"],
                tool["domain"],
                tool["description"],
                tool["input_schema"],
                policy.stripped_fields,
            )
            chash = compute_tool_content_hash(text, settings.embedding_model)
            if not force and existing_hashes.get(tool["tool_name"]) == chash:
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
                server_name, domain, action, examples, constraints, roles, tenant_ids,
                is_enabled, schema_version, cacheable, cache_ttl_sec, content_hash, embedding, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (tool_name) DO UPDATE SET
                description = EXCLUDED.description, input_schema = EXCLUDED.input_schema,
                server_name = EXCLUDED.server_name, domain = EXCLUDED.domain, action = EXCLUDED.action,
                examples = EXCLUDED.examples, constraints = EXCLUDED.constraints, roles = EXCLUDED.roles,
                tenant_ids = EXCLUDED.tenant_ids, is_enabled = EXCLUDED.is_enabled,
                schema_version = EXCLUDED.schema_version, cacheable = EXCLUDED.cacheable,
                cache_ttl_sec = EXCLUDED.cache_ttl_sec, content_hash = EXCLUDED.content_hash,
                embedding = EXCLUDED.embedding, updated_at = NOW();
        """
        update_meta_sql = """
            UPDATE tool_registry SET
                description = %s, input_schema = %s,
                server_name = %s, domain = %s, action = %s, examples = %s, constraints = %s,
                roles = %s, tenant_ids = %s, is_enabled = %s, schema_version = %s,
                cacheable = %s, cache_ttl_sec = %s, updated_at = NOW()
            WHERE tool_name = %s;
        """

        async with pool.connection() as conn:
            async with conn.transaction():
                for (tool, chash, _), vec in zip(to_embed, vectors):
                    await conn.execute(
                        upsert_sql,
                        (tool["tool_name"], tool["description"], Jsonb(tool["input_schema"]), *_meta_params(tool), chash, Vector(vec)),
                    )
                for tool in skipped:
                    await conn.execute(
                        update_meta_sql,
                        (tool["description"], Jsonb(tool["input_schema"]), *_meta_params(tool), tool["tool_name"]),
                    )
                cur = await conn.execute(
                    "UPDATE tool_registry SET is_enabled = FALSE, updated_at = NOW() "
                    "WHERE server_name = %s AND NOT (tool_name = ANY(%s::text[])) AND is_enabled = TRUE;",
                    ("mock_fleet", [t["tool_name"] for t in tools]),
                )
                retired = cur.rowcount

        registry_version = await bump_registry_version(redis_client)
        logger.info(
            "工具库入库完成: 总计 {} 个 | 新向量化 {} 个 | Hash 未变跳过 {} 个 | registry_version={}",
            len(tools),
            len(to_embed),
            len(skipped),
            registry_version,
        )
        return {
            "total": len(tools),
            "embedded": len(to_embed),
            "skipped": len(skipped),
            "retired": retired,
            "registry_version": registry_version,
        }
    finally:
        await redis_client.aclose()
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化 MCP 管理平台数据库并批量向量化入库")
    parser.add_argument("--force", action="store_true", help="强制重新计算全部工具的 Embedding")
    args = parser.parse_args()
    ensure_selector_event_loop_on_windows()
    print(f"[OK] seed_database 完成: {asyncio.run(seed_database(force=args.force))}")


if __name__ == "__main__":
    main()
