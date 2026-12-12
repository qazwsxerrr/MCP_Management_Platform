"""下游 MCP 路由转发：按 server 配置通过 fastmcp.Client 转发纯净 args 与带外 _meta。"""

from __future__ import annotations

import json
from typing import Any

from fastmcp import Client
from loguru import logger

from backend.core.server_registry import MCPServerConfig


def _extract_result_payload(result: Any) -> Any:
    """优先使用 FastMCP 原生反序列化的 data，仅在纯文本老下游时回退解析 content。"""
    if result.data is not None:
        return result.data
    texts = [b.text for b in (result.content or []) if getattr(b, "text", None) is not None]
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except json.JSONDecodeError:
            return {"text": texts[0]}
    return {"content": texts}


async def forward_tool_call(
    *,
    server: MCPServerConfig,
    tool_name: str,
    clean_args: dict[str, Any],
    meta_context: dict[str, str],
) -> Any:
    """向目标下游 MCP 服务发起 tools/call，调用失败直接向上抛出异常。"""
    headers = {
        "X-Tenant-Id": meta_context.get("tenant_id", ""),
        "X-User-Id": meta_context.get("user_id", ""),
        "X-Trace-Id": meta_context.get("trace_id", ""),
    }
    logger.info(
        "路由转发下游 MCP: server={} transport={} url={} tool={}",
        server.server_name,
        server.transport,
        server.url,
        tool_name,
    )
    async with Client(server.build_transport(headers=headers), timeout=server.timeout_sec) as client:
        result = await client.call_tool(tool_name, clean_args, meta=meta_context, raise_on_error=True)
    return _extract_result_payload(result)
