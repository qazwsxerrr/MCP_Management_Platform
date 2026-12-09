"""下游 MCP 服务清单加载、Transport 构造与 PostgreSQL mcp_server 表同步。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
from loguru import logger
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from config.settings import get_settings


class GatewayPolicyConfig(BaseModel):
    """网关四阶段检索、重排、缓存与 Schema 精简策略参数。"""

    default_top_k: int = Field(5, ge=1, le=20)
    dense_top_k: int = Field(20, ge=1, le=100)
    bm25_top_k: int = Field(20, ge=1, le=100)
    rrf_k: int = Field(60, ge=1)
    rrf_dense_weight: float = Field(1.0, ge=0.0)
    rrf_bm25_weight: float = Field(1.0, ge=0.0)
    rrf_top_n: int = Field(15, ge=1, le=50)
    min_rerank_score: float = Field(0.010, ge=0.0, le=1.0)
    relative_cutoff_ratio: float = Field(0.05, ge=0.0, le=1.0)
    action_match_bonus: float = Field(0.03, ge=0.0, le=0.5)
    category_match_bonus: float = Field(0.03, ge=0.0, le=0.5)
    enable_mmr: bool = True
    mmr_lambda: float = Field(0.85, ge=0.0, le=1.0)
    search_cache_ttl_sec: int = Field(60, ge=0)
    schema_desc_max_len: int = Field(80, ge=20)
    inline_enum_max_items: int = Field(10, ge=1)
    stripped_fields: list[str] = Field(
        default_factory=lambda: ["tenant_id", "user_id", "operator_id", "trace_id"]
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

    def build_transport(
        self, headers: dict[str, str] | None = None
    ) -> SSETransport | StreamableHttpTransport:
        """按配置的传输协议构造 FastMCP 客户端 Transport（唯一构造点）。"""
        cls = SSETransport if self.transport == "sse" else StreamableHttpTransport
        return cls(url=self.url, headers=headers)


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
    return load_mcp_servers_config().gateway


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
                        (s.server_name, s.display_name or s.server_name, s.transport, s.url, s.is_enabled, s.timeout_sec, s.description),
                    )
    logger.info("已同步 {} 个下游 MCP 服务至 PostgreSQL mcp_server 表", len(cfg.servers))
    return cfg.servers


async def list_registered_servers(pool: AsyncConnectionPool) -> list[dict]:
    """读取全部已注册下游 MCP 服务及工具数量统计。"""
    sql = """
        SELECT s.server_name, s.display_name, s.transport, s.url, s.is_enabled, s.timeout_sec, s.description,
               COUNT(t.tool_name) AS total_tools,
               COUNT(t.tool_name) FILTER (WHERE t.is_enabled) AS enabled_tools
        FROM mcp_server s
        LEFT JOIN tool_registry t ON t.server_name = s.server_name
        GROUP BY s.server_name
        ORDER BY s.server_name;
    """
    async with pool.connection() as conn:
        return list(await (await conn.execute(sql)).fetchall())


async def get_server_by_name(pool: AsyncConnectionPool, server_name: str) -> MCPServerConfig | None:
    """按 server_name 读取下游 MCP 服务配置。"""
    sql = """
        SELECT server_name, display_name, transport, url, is_enabled, timeout_sec, description
        FROM mcp_server WHERE server_name = %s;
    """
    async with pool.connection() as conn:
        row = await (await conn.execute(sql, (server_name,))).fetchone()
    return MCPServerConfig.model_validate(row) if row else None
