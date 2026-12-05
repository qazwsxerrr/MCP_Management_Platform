"""基于 FastMCP 的 100 工具下游 Mock MCP 服务（127.0.0.1:8002/mcp）。

核心职责：
1. 从 data/mock_tools_data.json 动态挂载 100 个保留真实 JSON Schema 的 Tool；
2. 异步模拟 50~200ms 下游业务延迟；
3. 从 MCP 带外 request_context.meta 读取网关注入的 tenant_id / user_id / trace_id（保持业务入参纯净），
   并在响应的 _runtime_audit 字段中回显供全链路审计验证。

运行方式：
    .venv\\Scripts\\python.exe -m mock_fleet.mock_mcp_server
"""

from __future__ import annotations

import asyncio
import json
import random
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.dependencies import get_context, get_http_headers
from fastmcp.tools import Tool, ToolResult
from loguru import logger
from starlette.requests import Request
from starlette.responses import JSONResponse

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.logging import setup_logging
from config.settings import get_settings

DATA_PATH = PROJECT_ROOT / "data" / "mock_tools_data.json"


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


def _generate_business_payload(tool_name: str, domain: str, action: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """为关键代表工具和各业务域构造高仿真结构化业务响应。"""
    now_iso = datetime.now(timezone.utc).isoformat()

    if tool_name == "order_fulfillment_track":
        order_no = arguments.get("order_no", "UNKNOWN")
        return {
            "order_no": order_no,
            "carrier": "顺丰干线冷链/快运",
            "waybill_no": f"SF{abs(hash(order_no)) % 10**10:010d}",
            "current_status": "IN_TRUNK_TRANSIT",
            "current_location": "南京禄口干线分拨中心",
            "next_hub": "北京顺义分拨中心",
            "eta": "2026-12-06 18:00:00+08:00",
            "timeline": [
                {"time": "2026-12-04 20:15:00+08:00", "node": "上海嘉定仓已完成打包出库"},
                {"time": "2026-12-05 03:40:00+08:00", "node": "干线班车发往南京禄口分拨中心"},
                {"time": "2026-12-05 14:20:00+08:00", "node": "已到达南京禄口干线分拨中心，装车发往北京中"},
            ],
        }

    if tool_name == "order_buyer_profile_get":
        order_no = arguments.get("order_no", "UNKNOWN")
        return {
            "order_no": order_no,
            "customer_id": "CUST_8801",
            "buyer_name": "林清禾",
            "phone": "138****8000" if arguments.get("mask_phone", True) else "13800138000",
            "address_level": "一线城市核心区",
            "risk_tags": ["low_risk", "repeat_buyer"],
        }

    if tool_name == "user_order_history_list":
        customer_id = arguments.get("customer_id", "UNKNOWN")
        return {
            "customer_id": customer_id,
            "total_orders": 2,
            "orders": [
                {"order_no": "ORD_9981", "status": "shipped", "amount": 599.0, "created_at": "2026-12-04"},
                {"order_no": "ORD_9640", "status": "delivered", "amount": 189.0, "created_at": "2026-11-22"},
            ],
        }

    if tool_name == "inventory_stock_lock":
        return {
            "lock_id": f"LOCK_{abs(hash((arguments.get('sku_code'), arguments.get('order_no')))) % 100000:05d}",
            "sku_code": arguments.get("sku_code"),
            "warehouse_code": arguments.get("warehouse_code"),
            "locked_quantity": arguments.get("quantity"),
            "order_no": arguments.get("order_no"),
            "ttl_minutes": arguments.get("ttl_minutes", 30),
            "status": "LOCKED",
            "locked_at": now_iso,
        }

    if tool_name == "finance_account_balance_deduct":
        return {
            "voucher_no": f"VCH_{abs(hash(arguments.get('biz_order_no', ''))) % 1000000:06d}",
            "account_id": arguments.get("account_id"),
            "deducted_amount": arguments.get("amount"),
            "currency": arguments.get("currency"),
            "remaining_balance": 128500.00,
            "status": "DEDUCTED",
            "processed_at": now_iso,
        }

    if tool_name == "bi_raw_sql_query":
        return {
            "database": arguments.get("database"),
            "executed_sql": arguments.get("sql"),
            "row_count": 2,
            "rows": [
                {"domain": "order", "count": 1420},
                {"domain": "inventory", "count": 860},
            ],
        }

    if tool_name == "ops_server_file_tail":
        return {
            "host": arguments.get("host"),
            "file_path": arguments.get("file_path"),
            "returned_lines": min(int(arguments.get("lines", 100)), 3),
            "content": [
                "2026-12-05 20:30:01 INFO gateway ready",
                "2026-12-05 20:31:12 INFO downstream health=ok",
            ],
        }

    if tool_name == "finance_batch_refund":
        return {
            "batch_no": arguments.get("batch_no"),
            "order_count": len(arguments.get("order_nos", [])),
            "total_amount": arguments.get("total_amount"),
            "status": "ACCEPTED",
            "accepted_at": now_iso,
        }

    return {
        "status": "success",
        "domain": domain,
        "action": action,
        "tool_name": tool_name,
        "echo_arguments": arguments,
        "timestamp": now_iso,
    }


class MockFleetTool(Tool):
    """继承 fastmcp.tools.Tool 动态托管单个 Mock 工具，保留完整 2020-12 JSON Schema。"""

    domain: str
    action: str

    async def run(self, arguments: dict[str, Any]) -> ToolResult:
        start = time.perf_counter()
        delay_sec = random.uniform(0.05, 0.20)
        await asyncio.sleep(delay_sec)

        raw_meta = _extract_meta_dict()
        audit_headers = _extract_audit_headers()
        meta_context = {
            "tenant_id": raw_meta.get("tenant_id"),
            "user_id": raw_meta.get("user_id"),
            "trace_id": raw_meta.get("trace_id"),
        }

        payload = _generate_business_payload(self.name, self.domain, self.action, arguments)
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


def create_mock_mcp_server(data_path: Path | None = None) -> FastMCP:
    """构建挂载 100 个 Mock 工具的 FastMCP 服务实例。"""
    source = data_path or DATA_PATH
    if not source.exists():
        raise FileNotFoundError(f"未找到 Mock 工具定义文件: {source}，请先运行 scripts/generate_mock_tools.py")

    tool_defs: list[dict[str, Any]] = json.loads(source.read_text(encoding="utf-8"))
    mcp = FastMCP(
        name="mcp-mock-fleet",
        instructions="MCP 管理平台架构验证用下游 100 工具 Mock 舰队",
    )

    for item in tool_defs:
        tool = MockFleetTool(
            name=item["tool_name"],
            description=item["description"],
            parameters=item["input_schema"],
            domain=item["domain"],
            action=item["action"],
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


async def serve(host: str = "127.0.0.1", port: int = 8002) -> None:
    settings = get_settings()
    setup_logging(settings.log_level)
    mcp = create_mock_mcp_server()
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
    asyncio.run(serve())


if __name__ == "__main__":
    main()
