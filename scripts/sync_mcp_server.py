"""连接任意已注册下游 MCP 服务，拉取 tools/list 并按 content_hash 增量向量化同步至 tool_registry。

运行方式：
    .venv\\Scripts\\python.exe scripts\\sync_mcp_server.py --server mock_fleet
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Any

from fastmcp import Client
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
from config.server_registry import get_gateway_policy_config, get_server_by_name, sync_servers_to_db
from config.settings import get_settings
from scripts.seed_database import build_embedding_text, compute_tool_content_hash, ensure_tables

_LEADING_VERBS = frozenset({
    "get", "list", "fetch", "query", "search", "find", "read", "check", "verify",
    "create", "add", "update", "edit", "set", "modify", "delete", "remove", "drop",
    "run", "exec", "execute", "send", "post", "put", "patch",
})
_DELETE_VERBS = frozenset({"delete", "drop", "revoke", "purge", "remove", "cancel", "withdraw"})
_WRITE_VERBS = frozenset({
    "create", "add", "update", "edit", "modify", "set", "lock", "release", "deduct",
    "refund", "issue", "send", "assign", "adjust", "trigger", "publish", "toggle",
    "schedule", "freeze", "append", "execute", "exec", "run", "request", "post", "put", "patch",
})


def _infer_domain_and_action(tool_name: str, server_name: str) -> tuple[str, str]:
    parts = [p for p in tool_name.split("_") if p]
    head = parts[0].lower() if parts else ""
    tail = parts[-1].lower() if parts else ""
    domain = head if len(parts) >= 2 and head not in _LEADING_VERBS else server_name
    if tail in _DELETE_VERBS or head in _DELETE_VERBS:
        return domain, "delete"
    if tail in _WRITE_VERBS or head in _WRITE_VERBS:
        return domain, "write"
    return domain, "read"


async def sync_mcp_server(server_name: str, *, force: bool = False, disable_missing: bool = False) -> dict[str, int]:
    """拉取目标下游 MCP 服务的 tools/list 并增量同步至 PostgreSQL，同时递增 Redis 注册表版本号。"""
    settings = get_settings()
    policy = get_gateway_policy_config()
    setup_logging(settings.log_level)

    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    embeddings = create_embeddings(settings)
    try:
        await ensure_tables(pool, settings.embedding_dim)
        await sync_servers_to_db(pool)

        server = await get_server_by_name(pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")
        if not server.is_enabled:
            raise RuntimeError(f"下游服务 {server_name} 当前处于禁用状态 (is_enabled=false)")

        async with Client(server.build_transport(), timeout=server.timeout_sec) as client:
            remote_tools = await client.list_tools()
        logger.info("从下游服务 {} ({}) 拉取到 {} 个工具", server.server_name, server.url, len(remote_tools))

        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT tool_name, content_hash, domain, action, roles FROM tool_registry WHERE server_name = %s;",
                    (server.server_name,),
                )
            ).fetchall()
        existing = {r["tool_name"]: r for r in rows}

        to_embed: list[tuple[str, str, str, str, dict[str, Any], str, list[str], str]] = []
        unchanged: list[tuple[str, str, dict[str, Any]]] = []
        remote_names: set[str] = set()

        for tool in remote_tools:
            tname = tool.name
            remote_names.add(tname)
            tdesc = tool.description or tname
            tschema = getattr(tool, "input_schema", None) or {"type": "object", "properties": {}}

            prev = existing.get(tname)
            inferred_domain, inferred_action = _infer_domain_and_action(tname, server.server_name)
            domain = prev["domain"] if prev else inferred_domain
            action = prev["action"] if prev else inferred_action
            roles = prev["roles"] if prev else ["admin"]  # 新接入未知工具最小权限默认仅 admin 可见

            emb_text = build_embedding_text(tname, domain, tdesc, tschema, policy.stripped_fields)
            chash = compute_tool_content_hash(emb_text, settings.embedding_model)
            if not force and prev and prev["content_hash"] == chash:
                unchanged.append((tname, tdesc, tschema))
                continue

            to_embed.append((tname, domain, action, tdesc, tschema, chash, roles, emb_text))

        vectors: list[list[float]] = []
        if to_embed:
            logger.info("检测到 {} 个新增/变更工具，调用 {} 增量向量化...", len(to_embed), settings.embedding_model)
            vectors = await embeddings.aembed_documents([item[7] for item in to_embed])

        upsert_sql = """
            INSERT INTO tool_registry (
                tool_name, server_name, domain, action, description,
                input_schema, roles, is_enabled, content_hash, embedding, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE, %s, %s, NOW())
            ON CONFLICT (tool_name) DO UPDATE SET
                server_name = EXCLUDED.server_name, domain = EXCLUDED.domain, action = EXCLUDED.action,
                description = EXCLUDED.description, input_schema = EXCLUDED.input_schema,
                content_hash = EXCLUDED.content_hash, embedding = EXCLUDED.embedding, updated_at = NOW();
        """
        refresh_schema_sql = """
            UPDATE tool_registry SET description = %s, input_schema = %s, updated_at = NOW()
            WHERE tool_name = %s;
        """

        disabled = 0
        async with pool.connection() as conn:
            async with conn.transaction():
                for (tname, domain, action, tdesc, tschema, chash, roles, _), vec in zip(to_embed, vectors):
                    await conn.execute(upsert_sql, (tname, server.server_name, domain, action, tdesc, Jsonb(tschema), roles, chash, Vector(vec)))
                for tname, tdesc, tschema in unchanged:
                    await conn.execute(refresh_schema_sql, (tdesc, Jsonb(tschema), tname))
                if disable_missing:
                    stale = set(existing) - remote_names
                    if stale:
                        await conn.execute(
                            "UPDATE tool_registry SET is_enabled = FALSE, updated_at = NOW() WHERE server_name = %s AND tool_name = ANY(%s);",
                            (server.server_name, list(stale)),
                        )
                        disabled = len(stale)

        registry_version = await bump_registry_version(redis_client)
        summary = {
            "remote_total": len(remote_tools),
            "synced_embedded": len(to_embed),
            "unchanged_skipped": len(unchanged),
            "disabled_missing": disabled,
            "registry_version": registry_version,
        }
        logger.info("下游服务 {} 增量同步完成: {}", server.server_name, summary)
        return summary
    finally:
        await redis_client.aclose()
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="拉取已注册下游 MCP 服务的 tools/list 并增量同步入库")
    parser.add_argument("--server", required=True, help="mcp_server 表中的 server_name（如 mock_fleet）")
    parser.add_argument("--force", action="store_true", help="忽略 content_hash 强制重算全部向量")
    parser.add_argument("--disable-missing", action="store_true", help="将下游已下线工具标记为 is_enabled=false")
    args = parser.parse_args()
    ensure_selector_event_loop_on_windows()
    result = asyncio.run(sync_mcp_server(args.server, force=args.force, disable_missing=args.disable_missing))
    print(f"[OK] sync_mcp_server 完成: {result}")


if __name__ == "__main__":
    main()
