"""连接任意已注册下游 MCP 服务，拉取 tools/list 并按 content_hash 增量向量化同步至 tool_registry。

运行方式：
    .venv\\Scripts\\python.exe scripts\\sync_mcp_server.py --server mock_fleet
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

import httpx2
from fastmcp import Client
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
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
from config.server_registry import get_server_by_name, sync_servers_to_db
from config.settings import get_settings
from scripts.seed_database import build_embedding_text, compute_tool_content_hash, ensure_tables


def _make_httpx_factory(timeout_sec: float):
    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        kwargs.setdefault("timeout", httpx2.Timeout(timeout_sec, read=max(timeout_sec, 60.0)))
        return httpx2.AsyncClient(**kwargs)

    return factory


_LEADING_VERBS = frozenset(
    {
        "get",
        "list",
        "fetch",
        "query",
        "search",
        "find",
        "read",
        "check",
        "verify",
        "create",
        "add",
        "update",
        "edit",
        "set",
        "modify",
        "delete",
        "remove",
        "drop",
        "run",
        "exec",
        "execute",
        "send",
        "post",
        "put",
        "patch",
    }
)
_DELETE_VERBS = frozenset({"delete", "drop", "revoke", "purge", "remove", "cancel", "withdraw"})
_WRITE_VERBS = frozenset(
    {
        "create",
        "add",
        "update",
        "edit",
        "modify",
        "set",
        "lock",
        "release",
        "deduct",
        "refund",
        "issue",
        "send",
        "assign",
        "adjust",
        "trigger",
        "publish",
        "toggle",
        "schedule",
        "freeze",
        "append",
        "execute",
        "exec",
        "run",
        "request",
        "post",
        "put",
        "patch",
    }
)


def _infer_domain_and_action(tool_name: str, server_name: str) -> tuple[str, str]:
    parts = [p for p in tool_name.split("_") if p]
    head = parts[0].lower() if parts else ""
    tail = parts[-1].lower() if parts else ""

    if len(parts) >= 2 and head not in _LEADING_VERBS:
        domain = head
    else:
        domain = server_name

    if tail in _DELETE_VERBS or head in _DELETE_VERBS:
        action = "delete"
    elif tail in _WRITE_VERBS or head in _WRITE_VERBS:
        action = "write"
    else:
        action = "read"
    return domain, action


async def sync_mcp_server(
    server_name: str,
    *,
    force: bool = False,
    disable_missing: bool = False,
) -> dict[str, int]:
    """拉取目标下游 MCP 服务的 tools/list 并增量同步至 PostgreSQL。"""
    settings = get_settings()
    setup_logging(settings.log_level)

    pool = await create_pg_pool(settings)
    emb_client = create_embedding_client(settings)
    try:
        await ensure_tables(pool, settings.embedding_dim)
        await sync_servers_to_db(pool)

        server = await get_server_by_name(pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")
        if not server.is_enabled:
            raise RuntimeError(f"下游服务 {server_name} 当前处于禁用状态 (is_enabled=false)")

        factory = _make_httpx_factory(server.timeout_sec)
        if server.transport == "sse":
            transport = SSETransport(url=server.url, httpx_client_factory=factory)
        else:
            transport = StreamableHttpTransport(url=server.url, httpx_client_factory=factory)

        async with Client(transport, timeout=server.timeout_sec) as client:
            remote_tools = await client.list_tools()

        logger.info("从下游服务 {} ({}) 拉取到 {} 个工具", server.server_name, server.url, len(remote_tools))

        existing: dict[str, dict[str, Any]] = {}
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT tool_name, content_hash, domain, action, roles FROM tool_registry WHERE server_name = %s;",
                    (server.server_name,),
                )
                for row in await cur.fetchall():
                    existing[row[0]] = {
                        "content_hash": row[1],
                        "domain": row[2],
                        "action": row[3],
                        "roles": row[4],
                    }

        to_embed: list[tuple[str, str, str, str, dict[str, Any], str, list[str], str]] = []
        skipped = 0
        remote_names: set[str] = set()

        for tool in remote_tools:
            tname = tool.name
            remote_names.add(tname)
            tdesc = tool.description or tname
            # MCP SDK v2 使用 input_schema
            tschema = getattr(tool, "input_schema", None) or {"type": "object", "properties": {}}
            chash = compute_tool_content_hash(tname, tdesc, tschema)

            prev = existing.get(tname)
            if not force and prev and prev["content_hash"] == chash:
                skipped += 1
                continue

            inferred_domain, inferred_action = _infer_domain_and_action(tname, server.server_name)
            domain = prev["domain"] if prev else inferred_domain
            action = prev["action"] if prev else inferred_action
            # 新接入的未知工具遵循最小权限原则，默认仅对 admin 可见，待审核后再按需开放给业务角色
            roles = prev["roles"] if prev else ["admin"]
            emb_text = build_embedding_text(tname, domain, action, tdesc, tschema)
            to_embed.append((tname, domain, action, tdesc, tschema, chash, roles, emb_text))

        vectors: list[list[float]] = []
        if to_embed:
            logger.info("检测到 {} 个新增/变更工具，调用 {} 增量向量化...", len(to_embed), settings.embedding_model)
            vectors = await emb_client.embed_texts([item[7] for item in to_embed])

        upsert_sql = """
            INSERT INTO tool_registry (
                tool_name, server_name, domain, action, description,
                input_schema, roles, is_enabled, content_hash, embedding, updated_at
            )
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, TRUE, %s, %s, NOW())
            ON CONFLICT (tool_name) DO UPDATE SET
                server_name = EXCLUDED.server_name,
                domain = EXCLUDED.domain,
                action = EXCLUDED.action,
                description = EXCLUDED.description,
                input_schema = EXCLUDED.input_schema,
                content_hash = EXCLUDED.content_hash,
                embedding = EXCLUDED.embedding,
                updated_at = NOW();
        """

        disabled = 0
        async with pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    for (tname, domain, action, tdesc, tschema, chash, roles, _), vec in zip(to_embed, vectors):
                        await cur.execute(
                            upsert_sql,
                            (
                                tname,
                                server.server_name,
                                domain,
                                action,
                                tdesc,
                                json.dumps(tschema, ensure_ascii=False),
                                roles,
                                chash,
                                Vector(vec),
                            ),
                        )

                    if disable_missing:
                        stale = set(existing.keys()) - remote_names
                        if stale:
                            await cur.execute(
                                "UPDATE tool_registry SET is_enabled = FALSE, updated_at = NOW() WHERE server_name = %s AND tool_name = ANY(%s);",
                                (server.server_name, list(stale)),
                            )
                            disabled = len(stale)

        summary = {
            "remote_total": len(remote_tools),
            "synced_embedded": len(to_embed),
            "unchanged_skipped": skipped,
            "disabled_missing": disabled,
        }
        logger.info("下游服务 {} 增量同步完成: {}", server.server_name, summary)
        return summary
    finally:
        await emb_client.aclose()
        await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="拉取已注册下游 MCP 服务的 tools/list 并增量同步入库")
    parser.add_argument("--server", required=True, help="mcp_server 表中的 server_name（如 mock_fleet）")
    parser.add_argument("--force", action="store_true", help="忽略 content_hash 强制重算全部向量")
    parser.add_argument("--disable-missing", action="store_true", help="将下游已下线工具标记为 is_enabled=false")
    args = parser.parse_args()

    ensure_selector_event_loop_on_windows()
    result = asyncio.run(
        sync_mcp_server(
            args.server,
            force=args.force,
            disable_missing=args.disable_missing,
        )
    )
    print(f"[OK] sync_mcp_server 完成: {result}")


if __name__ == "__main__":
    main()
