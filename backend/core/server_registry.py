"""下游 MCP 公共连接类型、静态策略读取与只读路由查询（写入管理归 backend.control.registry）。"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import yaml
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
from psycopg_pool import AsyncConnectionPool
from pydantic import BaseModel, Field

from backend.core.settings import get_settings


def resolve_transport_url(url: str) -> str:
    """按 DOWNSTREAM_ENDPOINT_OVERRIDES（精确 host:port 映射）解析容器内直连地址，不改 PG 权威 URL。"""
    raw = get_settings().downstream_endpoint_overrides.strip()
    if not raw:
        return url
    overrides = {s.strip().lower(): d.strip() for item in raw.split(",") if "=" in item for s, d in [item.split("=", 1)] if s.strip() and d.strip()}
    parts = urlsplit(url)
    target = overrides.get(parts.netloc.lower())
    return urlunsplit((parts.scheme, target, parts.path, parts.query, parts.fragment)) if target else url


class GatewayPolicyConfig(BaseModel):
    """网关四阶段检索、重排、缓存与 Schema 精简策略参数。"""

    default_top_k: int = Field(5, ge=1, le=20)
    dense_top_k: int = Field(20, ge=1, le=100)
    bm25_top_k: int = Field(20, ge=1, le=100)
    rrf_k: int = Field(60, ge=1)
    rrf_dense_weight: float = Field(1.0, ge=0.0)
    rrf_bm25_weight: float = Field(1.0, ge=0.0)
    rrf_top_n: int = Field(10, ge=1, le=50)
    min_rerank_score: float = Field(0.10, ge=0.0, le=1.0)
    relative_cutoff_ratio: float = Field(0.15, ge=0.0, le=1.0)
    category_match_bonus: float = Field(0.25, ge=0.0, le=2.0)
    enable_mmr: bool = True
    mmr_lambda: float = Field(0.85, ge=0.0, le=1.0)
    meta_cache_ttl_sec: int = Field(60, ge=0)
    search_cache_ttl_sec: int = Field(60, ge=0)
    enable_result_cache: bool = True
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
        return cls(url=resolve_transport_url(self.url), headers=headers)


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


async def list_registered_servers(pool: AsyncConnectionPool, *, conn: Any | None = None) -> list[dict]:
    """读取全部已注册下游 MCP 服务及正式已发布工具数量统计（只读，可复用既有事务连接）。"""
    sql = """
        SELECT s.server_name, s.display_name, s.transport, s.url, s.is_enabled, s.timeout_sec, s.description,
               COUNT(t.tool_name) FILTER (WHERE t.is_published)::int AS total_tools,
               COUNT(t.tool_name) FILTER (WHERE t.is_published AND t.is_enabled)::int AS enabled_tools
        FROM mcp_server s
        LEFT JOIN tool_registry t ON t.server_name = s.server_name
        GROUP BY s.server_name
        ORDER BY s.server_name;
    """
    if conn is not None:
        return list(await (await conn.execute(sql)).fetchall())
    async with pool.connection() as pooled_conn:
        return list(await (await pooled_conn.execute(sql)).fetchall())


async def get_server_by_name(pool: AsyncConnectionPool, server_name: str) -> MCPServerConfig | None:
    """按 server_name 读取下游 MCP 服务配置（只读）。"""
    sql = """
        SELECT server_name, display_name, transport, url, is_enabled, timeout_sec, description
        FROM mcp_server WHERE server_name = %s;
    """
    async with pool.connection() as conn:
        row = await (await conn.execute(sql, (server_name,))).fetchone()
    return MCPServerConfig.model_validate(row) if row else None
