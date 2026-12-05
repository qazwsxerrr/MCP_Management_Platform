"""下游 MCP 路由转发器：按 server_name 通过 fastmcp.Client 转发纯净 args 与带外 _meta。"""

from __future__ import annotations

import json
from typing import Any

import httpx2
from fastmcp import Client
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
from loguru import logger

from config.server_registry import MCPServerConfig


def _build_httpx_factory(timeout_sec: float):
    """基于 httpx2.AsyncClient 构造 FastMCP 兼容的客户端工厂。"""

    def factory(**kwargs: Any) -> httpx2.AsyncClient:
        kwargs.setdefault(
            "timeout",
            httpx2.Timeout(timeout_sec, read=max(timeout_sec, 60.0)),
        )
        return httpx2.AsyncClient(**kwargs)

    return factory


def _decode_call_tool_result(result: Any) -> Any:
    """提取 fastmcp Client.call_tool 的结构化返回数据。"""
    if getattr(result, "structured_content", None) is not None:
        return result.structured_content
    if getattr(result, "data", None) is not None:
        return result.data

    contents = getattr(result, "content", None) or []
    texts: list[str] = []
    for block in contents:
        text = getattr(block, "text", None)
        if text is not None:
            texts.append(text)
    if len(texts) == 1:
        try:
            return json.loads(texts[0])
        except json.JSONDecodeError:
            return {"text": texts[0]}
    return {"content": texts}


class DownstreamRouter:
    """无状态下游 MCP 路由器（支持 Streamable HTTP 默认协议与 SSE 兼容协议）。"""

    async def forward_call(
        self,
        *,
        server: MCPServerConfig,
        tool_name: str,
        clean_args: dict[str, Any],
        meta_context: dict[str, str],
    ) -> Any:
        """向目标下游 MCP 服务发起 tools/call，调用失败时直接向上抛出异常。"""
        headers = {
            "X-Tenant-Id": meta_context.get("tenant_id", ""),
            "X-User-Id": meta_context.get("user_id", ""),
            "X-Trace-Id": meta_context.get("trace_id", ""),
        }
        factory = _build_httpx_factory(server.timeout_sec)

        if server.transport == "sse":
            transport = SSETransport(
                url=server.url,
                headers=headers,
                httpx_client_factory=factory,
            )
        else:
            transport = StreamableHttpTransport(
                url=server.url,
                headers=headers,
                httpx_client_factory=factory,
            )

        logger.info(
            "路由转发下游 MCP: server={} transport={} url={} tool={}",
            server.server_name,
            server.transport,
            server.url,
            tool_name,
        )
        async with Client(transport, timeout=server.timeout_sec) as client:
            result = await client.call_tool(
                tool_name,
                clean_args,
                meta=meta_context,
                raise_on_error=True,
            )

        return _decode_call_tool_result(result)
