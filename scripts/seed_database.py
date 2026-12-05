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
import sys
from pathlib import Path
from typing import Any

from loguru import logger
from pgvector import Vector

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.database import (
    create_embedding_client,
    create_pg_pool,
    ensure_selector_event_loop_on_windows,
)
from config.logging import setup_logging
from config.server_registry import sync_servers_to_db
from config.settings import get_settings

DATA_PATH = PROJECT_ROOT / "data" / "mock_tools_data.json"


def compute_tool_content_hash(tool_name: str, description: str, input_schema: dict[str, Any]) -> str:
    """计算工具元数据规范化 SHA-256 哈希，用于增量同步与避免重复向量化。"""
    canonical = json.dumps(
        {
            "tool_name": tool_name,
            "description": description,
            "input_schema": input_schema,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_embedding_text(
    tool_name: str,
    domain: str,
    action: str,
    description: str,
    input_schema: dict[str, Any],
) -> str:
    """构造用于向量召回的富语义文本（工具名分词 + 域 + 动作 + 描述 + 参数摘要）。"""
    tokenized_name = tool_name.replace("_", " ")
    props = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
    param_parts = []
    for pname, pdef in props.items():
        pdesc = pdef.get("description", "") if isinstance(pdef, dict) else ""
        param_parts.append(f"{pname}: {pdesc[:60]}")
    params_text = "; ".join(param_parts)
    return (
        f"tool: {tool_name} ({tokenized_name}) | "
        f"domain: {domain} | action: {action} | "
        f"description: {description} | params: {params_text}"
    )


async def ensure_tables(pool, embedding_dim: int) -> None:
    """创建 pgvector 扩展及 mcp_server、tool_registry、call_log 三表与索引。"""
    ddl_statements = [
        "CREATE EXTENSION IF NOT EXISTS vector;",
        """
        CREATE TABLE IF NOT EXISTS mcp_server (
            server_name TEXT PRIMARY KEY,
            display_name TEXT NOT NULL DEFAULT '',
            transport TEXT NOT NULL DEFAULT 'streamable-http',
            url TEXT NOT NULL,
            is_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            timeout_sec DOUBLE PRECISION NOT NULL DEFAULT 30.0,
            description TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        """,
        f"""
        CREATE TABLE IF NOT EXISTS tool_registry (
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
        );
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_tool_registry_embedding_hnsw
        ON tool_registry USING hnsw (embedding vector_cosine_ops);
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_tool_registry_roles_gin
        ON tool_registry USING gin (roles);
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_tool_registry_server_enabled
        ON tool_registry (server_name, is_enabled);
        """,
        """
        CREATE TABLE IF NOT EXISTS call_log (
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
        );
        """,
        "CREATE INDEX IF NOT EXISTS idx_call_log_trace_id ON call_log (trace_id);",
        "CREATE INDEX IF NOT EXISTS idx_call_log_created_at ON call_log (created_at DESC);",
    ]
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                for stmt in ddl_statements:
                    await cur.execute(stmt)
    logger.info("PostgreSQL 核心三表与索引校验/创建完成 (embedding_dim={})", embedding_dim)


async def seed_database(*, force: bool = False) -> dict[str, int]:
    """执行建表、下游注册表同步与 100 工具批量向量化入库。"""
    settings = get_settings()
    setup_logging(settings.log_level)

    if not DATA_PATH.exists():
        raise FileNotFoundError(
            f"未找到 Mock 工具数据文件 {DATA_PATH}，请先运行 scripts/generate_mock_tools.py"
        )

    tools: list[dict[str, Any]] = json.loads(DATA_PATH.read_text(encoding="utf-8"))
    if not tools:
        raise ValueError("mock_tools_data.json 为空")

    pool = await create_pg_pool(settings)
    emb_client = create_embedding_client(settings)
    try:
        await ensure_tables(pool, settings.embedding_dim)
        await sync_servers_to_db(pool)

        # 读取现有 content_hash 以跳过未变更工具的重复 Embedding
        existing_hashes: dict[str, str] = {}
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("SELECT tool_name, content_hash FROM tool_registry;")
                for name, chash in await cur.fetchall():
                    existing_hashes[name] = chash

        to_embed: list[tuple[dict[str, Any], str, str]] = []
        skipped_metadata_only: list[tuple[dict[str, Any], str]] = []

        for tool in tools:
            chash = compute_tool_content_hash(
                tool["tool_name"],
                tool["description"],
                tool["input_schema"],
            )
            if not force and existing_hashes.get(tool["tool_name"]) == chash:
                skipped_metadata_only.append((tool, chash))
            else:
                text = build_embedding_text(
                    tool["tool_name"],
                    tool["domain"],
                    tool["action"],
                    tool["description"],
                    tool["input_schema"],
                )
                to_embed.append((tool, chash, text))

        vectors: list[list[float]] = []
        if to_embed:
            logger.info(
                "开始调用在线 Embedding ({}) 向量化 {} 个工具...",
                settings.embedding_model,
                len(to_embed),
            )
            vectors = await emb_client.embed_texts([item[2] for item in to_embed])

        upsert_with_vec_sql = """
            INSERT INTO tool_registry (
                tool_name, server_name, domain, action, description,
                input_schema, examples, constraints, roles, tenant_ids,
                is_enabled, schema_version, cacheable, cache_ttl_sec,
                content_hash, embedding, updated_at
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s::jsonb, %s::jsonb, %s::jsonb, %s, %s,
                %s, %s, %s, %s,
                %s, %s, NOW()
            )
            ON CONFLICT (tool_name) DO UPDATE SET
                server_name = EXCLUDED.server_name,
                domain = EXCLUDED.domain,
                action = EXCLUDED.action,
                description = EXCLUDED.description,
                input_schema = EXCLUDED.input_schema,
                examples = EXCLUDED.examples,
                constraints = EXCLUDED.constraints,
                roles = EXCLUDED.roles,
                tenant_ids = EXCLUDED.tenant_ids,
                is_enabled = EXCLUDED.is_enabled,
                schema_version = EXCLUDED.schema_version,
                cacheable = EXCLUDED.cacheable,
                cache_ttl_sec = EXCLUDED.cache_ttl_sec,
                content_hash = EXCLUDED.content_hash,
                embedding = EXCLUDED.embedding,
                updated_at = NOW();
        """

        update_meta_sql = """
            UPDATE tool_registry
            SET
                server_name = %s,
                domain = %s,
                action = %s,
                examples = %s::jsonb,
                constraints = %s::jsonb,
                roles = %s,
                tenant_ids = %s,
                is_enabled = %s,
                schema_version = %s,
                cacheable = %s,
                cache_ttl_sec = %s,
                updated_at = NOW()
            WHERE tool_name = %s;
        """

        async with pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    for (tool, chash, _), vec in zip(to_embed, vectors):
                        await cur.execute(
                            upsert_with_vec_sql,
                            (
                                tool["tool_name"],
                                tool["server_name"],
                                tool["domain"],
                                tool["action"],
                                tool["description"],
                                json.dumps(tool["input_schema"], ensure_ascii=False),
                                json.dumps(tool.get("examples", []), ensure_ascii=False),
                                json.dumps(tool.get("constraints", []), ensure_ascii=False),
                                tool.get("roles", ["common", "admin"]),
                                tool.get("tenant_ids", []),
                                bool(tool.get("is_enabled", True)),
                                tool.get("schema_version", "1.0.0"),
                                bool(tool.get("cacheable", False)),
                                int(tool.get("cache_ttl_sec", 0)),
                                chash,
                                Vector(vec),
                            ),
                        )

                    for tool, _ in skipped_metadata_only:
                        await cur.execute(
                            update_meta_sql,
                            (
                                tool["server_name"],
                                tool["domain"],
                                tool["action"],
                                json.dumps(tool.get("examples", []), ensure_ascii=False),
                                json.dumps(tool.get("constraints", []), ensure_ascii=False),
                                tool.get("roles", ["common", "admin"]),
                                tool.get("tenant_ids", []),
                                bool(tool.get("is_enabled", True)),
                                tool.get("schema_version", "1.0.0"),
                                bool(tool.get("cacheable", False)),
                                int(tool.get("cache_ttl_sec", 0)),
                                tool["tool_name"],
                            ),
                        )

        logger.info(
            "工具库入库完成: 总计 {} 个 | 新向量化 {} 个 | Hash 未变跳过向量化 {} 个",
            len(tools),
            len(to_embed),
            len(skipped_metadata_only),
        )
        return {
            "total": len(tools),
            "embedded": len(to_embed),
            "skipped": len(skipped_metadata_only),
        }
    finally:
        await emb_client.aclose()
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化 MCP 管理平台数据库并批量向量化入库")
    parser.add_argument("--force", action="store_true", help="强制重新计算全部工具的 Embedding")
    args = parser.parse_args()

    ensure_selector_event_loop_on_windows()
    result = asyncio.run(seed_database(force=args.force))
    print(f"[OK] seed_database 完成: {result}")


if __name__ == "__main__":
    main()
