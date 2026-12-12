"""控制面服务注册与运行配置写入（MCP 服务管理、工具启停与审批开关快通道）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
import re
from typing import Any

import redis.asyncio as aioredis
import yaml
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from psycopg_pool import AsyncConnectionPool

from backend.core.database import (
    bump_registry_version,
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    get_active_index_version,
)
from backend.core.logging import setup_logging
from backend.core.server_registry import (
    MCPServerConfig,
    MCPServersFileConfig,
    get_gateway_policy_config,
    load_mcp_servers_config,
)
from backend.core.settings import get_settings

_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")


@asynccontextmanager
async def managed_control_deps(
    *,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
    need_embeddings: bool = False,
):
    """控制面任务公共基础设施上下文：复用外部连接池/客户端，或在独立调用时按需创建并释放。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    eff_pool = pool or await create_pg_pool(settings)
    eff_redis = redis_client or await create_redis_client(settings)
    eff_emb = embeddings if (embeddings is not None or not need_embeddings) else create_embeddings(settings)
    try:
        yield settings, eff_pool, eff_redis, eff_emb
    finally:
        if redis_client is None:
            await eff_redis.aclose()
        if pool is None:
            await eff_pool.close()


async def sync_servers_to_db(
    pool: AsyncConnectionPool,
    config: MCPServersFileConfig | None = None,
) -> list[MCPServerConfig]:
    """将 YAML 清单同步写入 PostgreSQL mcp_server 表。"""
    cfg = config or load_mcp_servers_config()
    sql = """
        INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
        ON CONFLICT (server_name) DO UPDATE SET
            display_name = EXCLUDED.display_name,
            transport = EXCLUDED.transport,
            url = EXCLUDED.url,
            is_enabled = EXCLUDED.is_enabled,
            timeout_sec = EXCLUDED.timeout_sec,
            description = EXCLUDED.description,
            updated_at = NOW();
    """
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                for s in cfg.servers:
                    await cur.execute(
                        sql,
                        (
                            s.server_name,
                            s.display_name or s.server_name,
                            s.transport,
                            s.url,
                            s.is_enabled,
                            s.timeout_sec,
                            s.description,
                        ),
                    )
    logger.info("已同步 {} 个下游 MCP 服务至 PostgreSQL mcp_server 表", len(cfg.servers))
    return cfg.servers


async def upsert_server_in_yaml_and_db(
    pool: AsyncConnectionPool,
    server: MCPServerConfig,
    *,
    config_path: Path | None = None,
) -> MCPServerConfig:
    """校验并新增/更新下游 MCP 服务：写回 mcp_servers.yaml 并同步至 PG mcp_server 表。"""
    name = server.server_name.strip()
    url = server.url.strip()
    if not _SERVER_NAME_RE.match(name):
        raise ValueError(f"server_name 格式非法: {server.server_name}")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError(f"下游 MCP URL 必须以 http:// 或 https:// 开头: {server.url}")
    if server.timeout_sec <= 0:
        raise ValueError(f"timeout_sec 必须大于 0: {server.timeout_sec}")
    clean = server.model_copy(
        update={
            "server_name": name,
            "display_name": (server.display_name or "").strip() or name,
            "url": url,
            "description": (server.description or "").strip(),
        }
    )

    cfg_path = config_path or get_settings().mcp_servers_config_path
    current = load_mcp_servers_config(cfg_path)
    servers = [clean if s.server_name == name else s for s in current.servers]
    if all(s.server_name != name for s in servers):
        servers.append(clean)

    updated = MCPServersFileConfig(gateway=current.gateway, servers=servers)
    cfg_path.write_text(
        yaml.safe_dump(updated.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    get_gateway_policy_config.cache_clear()
    await sync_servers_to_db(pool, updated)
    return clean


async def delete_server_in_yaml_and_db(
    pool: AsyncConnectionPool,
    server_name: str,
    *,
    config_path: Path | None = None,
) -> dict[str, Any]:
    """注销未承载线上启用工具的下游 MCP 服务：同步清理 YAML、隔离态 tool_registry 与 mcp_server 表。"""
    name = server_name.strip()
    if not _SERVER_NAME_RE.match(name):
        raise ValueError(f"server_name 格式非法: {server_name}")

    async with pool.connection() as conn:
        row = await (
            await conn.execute(
                "SELECT COUNT(*) FILTER (WHERE is_enabled)::int AS enabled_cnt FROM tool_registry WHERE server_name = %s;",
                (name,),
            )
        ).fetchone()
        if row and int(row["enabled_cnt"]) > 0:
            raise ValueError(f"服务 {name} 仍有 {row['enabled_cnt']} 个线上已启用工具，请先停用或回滚后再注销")

        async with conn.transaction():
            await conn.execute(
                "DELETE FROM policy WHERE tool_name IN (SELECT tool_name FROM tool_registry WHERE server_name = %s);",
                (name,),
            )
            await conn.execute("DELETE FROM tool_registry WHERE server_name = %s;", (name,))
            cur = await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (name,))
            deleted_db = cur.rowcount

    cfg_path = config_path or get_settings().mcp_servers_config_path
    current = load_mcp_servers_config(cfg_path)
    remaining = [s for s in current.servers if s.server_name != name]
    deleted_yaml = len(current.servers) - len(remaining)
    if deleted_yaml > 0:
        updated = MCPServersFileConfig(gateway=current.gateway, servers=remaining)
        cfg_path.write_text(
            yaml.safe_dump(updated.model_dump(mode="json"), allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        get_gateway_policy_config.cache_clear()

    if deleted_db == 0 and deleted_yaml == 0:
        raise FileNotFoundError(f"未找到服务: {name}")
    return {"server_name": name, "deleted": True}


async def toggle_tool_enabled(
    tool_name: str,
    *,
    enabled: bool,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：启停指定工具并递增 registry_version，无需重算向量。"""
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        active_ver = await get_active_index_version(eff_redis)
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "UPDATE tool_registry SET is_enabled = %s, updated_at = NOW() WHERE tool_name = %s;",
                    (bool(enabled), tool_name),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"tool_registry 中不存在工具: {tool_name}")
                await conn.execute(
                    "UPDATE tool_index_snapshot SET is_enabled = %s WHERE index_version = %s AND tool_name = %s;",
                    (bool(enabled), active_ver, tool_name),
                )
        reg_ver = await bump_registry_version(eff_redis)
        return {
            "tool_name": tool_name,
            "is_enabled": bool(enabled),
            "active_index_version": active_ver,
            "registry_version": reg_ver,
        }


async def set_tool_require_approval(
    tool_name: str,
    *,
    require_approval: bool,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：显式开启/关闭指定工具的人工审批并同步当前生效快照，无需重算向量。"""
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        active_ver = await get_active_index_version(eff_redis)
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                cur = await conn.execute(
                    "UPDATE tool_registry SET require_approval = %s, updated_at = NOW() WHERE tool_name = %s;",
                    (bool(require_approval), tool_name),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"tool_registry 中不存在工具: {tool_name}")
                await conn.execute(
                    "UPDATE tool_index_snapshot SET require_approval = %s WHERE index_version = %s AND tool_name = %s;",
                    (bool(require_approval), active_ver, tool_name),
                )
        reg_ver = await bump_registry_version(eff_redis)
        return {
            "tool_name": tool_name,
            "require_approval": bool(require_approval),
            "active_index_version": active_ver,
            "registry_version": reg_ver,
        }
