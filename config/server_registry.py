"""下游 MCP 服务清单加载与 PostgreSQL mcp_server 表同步。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from loguru import logger
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from config.settings import get_settings


class GatewayPolicyConfig(BaseModel):
    """网关基础检索与 Schema 精简参数。"""

    default_top_k: int = 5
    max_top_k: int = 10
    min_score: float = 0.60
    schema_desc_max_len: int = 80
    inline_enum_max_items: int = 10
    stripped_fields: list[str] = Field(
        default_factory=lambda: [
            "tenant_id",
            "user_id",
            "operator_id",
            "trace_id",
        ]
    )


class MCPServerConfig(BaseModel):
    """单个下游 MCP 服务定义。"""

    server_name: str
    display_name: str = ""
    transport: Literal["streamable-http", "sse"] = "streamable-http"
    url: str
    is_enabled: bool = True
    timeout_sec: float = 30.0
    description: str = ""


class MCPServersFileConfig(BaseModel):
    """mcp_servers.yaml 根节点模型。"""

    gateway: GatewayPolicyConfig = Field(default_factory=GatewayPolicyConfig)
    servers: list[MCPServerConfig] = Field(default_factory=list)


def load_mcp_servers_config(path: Path | None = None) -> MCPServersFileConfig:
    """读取并校验 YAML 清单；文件缺失或格式错误直接抛异常。"""
    cfg_path = path or get_settings().mcp_servers_config_path
    if not cfg_path.exists():
        raise FileNotFoundError(f"下游 MCP 配置文件不存在: {cfg_path}")

    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"下游 MCP 配置文件根节点必须为映射对象: {cfg_path}")
    return MCPServersFileConfig.model_validate(raw)


@lru_cache(maxsize=1)
def get_gateway_policy_config() -> GatewayPolicyConfig:
    """获取网关基础参数配置。"""
    return load_mcp_servers_config().gateway


async def sync_servers_to_db(
    pool: AsyncConnectionPool,
    config: MCPServersFileConfig | None = None,
) -> list[MCPServerConfig]:
    """将 YAML 清单同步写入 PostgreSQL mcp_server 表（存在则更新）。"""
    cfg = config or load_mcp_servers_config()
    upsert_sql = """
        INSERT INTO mcp_server (
            server_name,
            display_name,
            transport,
            url,
            is_enabled,
            timeout_sec,
            description,
            updated_at
        )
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
                for srv in cfg.servers:
                    await cur.execute(
                        upsert_sql,
                        (
                            srv.server_name,
                            srv.display_name or srv.server_name,
                            srv.transport,
                            srv.url,
                            srv.is_enabled,
                            srv.timeout_sec,
                            srv.description,
                        ),
                    )
    logger.info("已同步 {} 个下游 MCP 服务至 PostgreSQL mcp_server 表", len(cfg.servers))
    return cfg.servers


async def list_registered_servers(pool: AsyncConnectionPool) -> list[dict]:
    """从 PostgreSQL 读取全部已注册下游 MCP 服务及其启用/工具数量状态。"""
    query = """
        SELECT
            s.server_name,
            s.display_name,
            s.transport,
            s.url,
            s.is_enabled,
            s.timeout_sec,
            s.description,
            COUNT(t.tool_name) AS total_tools,
            COUNT(t.tool_name) FILTER (WHERE t.is_enabled) AS enabled_tools
        FROM mcp_server s
        LEFT JOIN tool_registry t ON t.server_name = s.server_name
        GROUP BY
            s.server_name,
            s.display_name,
            s.transport,
            s.url,
            s.is_enabled,
            s.timeout_sec,
            s.description
        ORDER BY s.server_name;
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(query)
            rows = await cur.fetchall()
            cols = [desc.name for desc in cur.description]
    return [dict(zip(cols, row)) for row in rows]


async def get_server_by_name(pool: AsyncConnectionPool, server_name: str) -> MCPServerConfig | None:
    """按 server_name 从 PostgreSQL 读取下游 MCP 服务配置。"""
    query = """
        SELECT server_name, display_name, transport, url, is_enabled, timeout_sec, description
        FROM mcp_server
        WHERE server_name = %s;
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(query, (server_name,))
            row = await cur.fetchone()
    if row is None:
        return None
    return MCPServerConfig(
        server_name=row[0],
        display_name=row[1] or row[0],
        transport=row[2],
        url=row[3],
        is_enabled=row[4],
        timeout_sec=float(row[5]),
        description=row[6] or "",
    )
