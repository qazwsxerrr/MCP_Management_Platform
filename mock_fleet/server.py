"""基于 FastMCP 的 100 工具下游 Mock MCP 服务（127.0.0.1:8002/mcp）。

核心职责：
1. 从 mock_fleet/fixtures/mock_tools_data.json 动态挂载 100 个保留真实 JSON Schema 的 Tool；
2. 异步模拟 50~200ms 下游业务延迟；
3. 从 MCP 带外 request_context.meta 读取网关注入的 tenant_id / user_id / trace_id（保持业务入参纯净），
   并在响应的 _runtime_audit 字段中回显供全链路审计验证。

运行方式：
    .venv\\Scripts\\python.exe -m mock_fleet.server
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Sequence
import json
import os
import random
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_context, get_http_headers
from fastmcp.tools import Tool, ToolResult
from loguru import logger
from starlette.requests import Request
from starlette.responses import JSONResponse

from backend.core.logging import setup_logging

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
DATA_PATH = FIXTURES_DIR / "mock_tools_data.json"


def _extract_meta_dict() -> dict[str, Any]:
    """从 FastMCP 请求上下文安全读取带外 _meta 字段。"""
    try:
        ctx = get_context()
        rc = ctx.request_context
        meta = rc.meta if rc is not None else None
        if meta is None:
            return {}
        if hasattr(meta, "model_dump"):
            return meta.model_dump(exclude_none=True)
        if isinstance(meta, dict):
            return dict(meta)
        return {}
    except Exception:
        return {}


def _extract_audit_headers() -> dict[str, str]:
    """读取下游收到的身份/追踪 HTTP Header（仅用于审计核对）。"""
    try:
        headers = get_http_headers(include_all=True)
        lowered = {k.lower(): v for k, v in headers.items()}
        return {
            "x-tenant-id": lowered.get("x-tenant-id", ""),
            "x-user-id": lowered.get("x-user-id", ""),
            "x-trace-id": lowered.get("x-trace-id", ""),
        }
    except Exception:
        return {}


def _generate_mock_payload(tool: "MockFleetTool", arguments: dict[str, Any]) -> dict[str, Any]:
    """固定夹具与入参回显；不访问实际文件、数据库或第三方账户。"""
    payload = deepcopy(tool.mock_response)
    if tool.mock_behavior == "large_result":
        # 显式的大结果样本，留给网关结果治理与上下文预算测试。
        payload["rows"] = [{"row_id": i, "detail": "mock-export-" * 100} for i in range(200)]
    payload.update({
        "mock": True,
        "source_profile": tool.source_profile,
        "category": tool.category,
        "tool_name": tool.name,
        "echo_arguments": deepcopy(arguments),
    })
    return payload


class MockFleetTool(Tool):
    """继承 fastmcp.tools.Tool 动态托管单个 Mock 工具，保留完整 2020-12 JSON Schema。"""

    category: str
    source_profile: str
    mock_behavior: str
    mock_response: dict[str, Any]

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        delay_sec = 0.75 if self.mock_behavior == "slow" else random.uniform(0.05, 0.20)
        await asyncio.sleep(delay_sec)

        if self.mock_behavior == "error":
            raise RuntimeError("MOCK_DOWNSTREAM_UNAVAILABLE: 显式下游故障夹具")

        raw_meta = _extract_meta_dict()
        audit_headers = _extract_audit_headers()
        meta_context = {
            "tenant_id": raw_meta.get("tenant_id"),
            "user_id": raw_meta.get("user_id"),
            "trace_id": raw_meta.get("trace_id"),
        }

        payload = _generate_mock_payload(self, arguments)
        elapsed_ms = round((time.perf_counter() - start) * 1000, 2)
        payload["_runtime_audit"] = {
            "server_name": "mock_fleet",
            "tool_name": self.name,
            "simulated_latency_ms": elapsed_ms,
            "meta_context": meta_context,
            "header_context": audit_headers,
            "received_arg_keys": sorted(arguments.keys()),
        }
        return ToolResult(structured_content=payload)


def create_mock_mcp_server(
    data_path: Path | None = None,
    extra_data_paths: Sequence[Path] = (),
) -> FastMCP:
    """构建挂载 Mock 工具的 FastMCP 服务实例（支持附加工具 JSON 文件）。"""
    source = data_path or DATA_PATH
    if not source.exists():
        raise FileNotFoundError(f"未找到 Mock 工具定义文件: {source}，请先运行 python -m mock_fleet.generator")

    tool_defs: list[dict[str, Any]] = list(json.loads(source.read_text(encoding="utf-8")))
    for extra in extra_data_paths:
        if not extra.exists():
            raise FileNotFoundError(f"未找到附加 Mock 工具定义文件: {extra}")
        tool_defs.extend(json.loads(extra.read_text(encoding="utf-8")))

    mcp = FastMCP(
        name="mcp-mock-fleet",
        instructions="多来源 MCP 验证数据；所有结果为测试夹具，无真实副作用",
    )

    for item in tool_defs:
        category = item.get("category") or item.get("domain", "")
        tool = MockFleetTool(
            name=item["tool_name"],
            description=item["description"],
            parameters=item["input_schema"],
            category=category,
            source_profile=item["source_profile"],
            mock_behavior=item["mock_behavior"],
            mock_response=item["mock_response"],
            meta={
                "mock": True,
                "source_profile": item["source_profile"],
                "category": category,
            },
        )
        mcp.add_tool(tool)

    @mcp.custom_route("/health", methods=["GET"])
    async def health_check(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "server": "mock_fleet",
                "tool_count": len(tool_defs),
            }
        )

    logger.info("Mock MCP 舰队已加载 {} 个动态工具", len(tool_defs))
    return mcp


async def serve(
    host: str = "127.0.0.1",
    port: int = 8002,
    data_path: Path | None = None,
    extra_data_paths: Sequence[Path] = (),
) -> None:
    setup_logging(os.getenv("LOG_LEVEL", "INFO"))
    mcp = create_mock_mcp_server(data_path=data_path, extra_data_paths=extra_data_paths)
    logger.info("启动下游 Mock MCP 服务: http://{}:{}/mcp (stateless_http=True)", host, port)
    await mcp.run_http_async(
        transport="http",
        host=host,
        port=port,
        path="/mcp",
        stateless_http=True,
        show_banner=False,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="启动下游 Mock FastMCP 服务")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8002, help="监听端口（默认 8002）")
    parser.add_argument("--data", type=Path, default=None, help="主工具清单 JSON 路径（默认 mock_fleet/fixtures/mock_tools_data.json）")
    parser.add_argument(
        "--extra-data",
        dest="extra_data",
        action="append",
        type=Path,
        default=[],
        help="附加工具清单 JSON 路径，可多次传入（如 --extra-data mock_fleet/fixtures/mock_tools_additional_20.json）",
    )
    args = parser.parse_args()
    asyncio.run(
        serve(
            host=args.host,
            port=args.port,
            data_path=args.data,
            extra_data_paths=args.extra_data,
        )
    )


if __name__ == "__main__":
    main()
