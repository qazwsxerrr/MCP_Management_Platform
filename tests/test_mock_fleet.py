"""直连下游 Mock MCP (127.0.0.1:8002/mcp) 验证 100 工具清单与带外 _meta 上下文回显。"""

from __future__ import annotations

import httpx2
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

REQUIRED_REPRESENTATIVE_TOOLS = {
    "order_fulfillment_track",
    "order_buyer_profile_get",
    "user_order_history_list",
    "finance_account_balance_deduct",
    "inventory_stock_lock",
    "bi_raw_sql_query",
    "ops_server_file_tail",
    "finance_batch_refund",
}


def _httpx_factory(**kwargs) -> httpx2.AsyncClient:
    kwargs.setdefault("timeout", httpx2.Timeout(20.0, read=60.0))
    return httpx2.AsyncClient(**kwargs)


@pytest.mark.asyncio
async def test_mock_fleet_health_and_100_tools(mock_fleet_server: str) -> None:
    async with httpx2.AsyncClient(timeout=10.0) as http_client:
        health = await http_client.get("http://127.0.0.1:8002/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["tool_count"] == 100

    transport = StreamableHttpTransport(
        url=mock_fleet_server,
        httpx_client_factory=_httpx_factory,
    )
    async with Client(transport, timeout=20.0) as client:
        tools = await client.list_tools()

    assert len(tools) == 100
    names = {t.name for t in tools}
    assert REQUIRED_REPRESENTATIVE_TOOLS.issubset(names)

    for tool in tools:
        schema = tool.input_schema
        assert isinstance(schema, dict)
        props = set(schema.get("properties", {}).keys())
        assert not (props & {"tenant_id", "operator_id", "user_id", "trace_id"}), (
            f"工具 {tool.name} 不应包含网关保留上下文字段: {props}"
        )


@pytest.mark.asyncio
async def test_mock_fleet_pure_args_and_meta_audit_echo(mock_fleet_server: str) -> None:
    meta = {
        "tenant_id": "t_mock_verify",
        "user_id": "u_mock_01",
        "trace_id": "tr_mock_audit_001",
    }
    transport = StreamableHttpTransport(
        url=mock_fleet_server,
        headers={
            "X-Tenant-Id": meta["tenant_id"],
            "X-User-Id": meta["user_id"],
            "X-Trace-Id": meta["trace_id"],
        },
        httpx_client_factory=_httpx_factory,
    )
    async with Client(transport, timeout=20.0) as client:
        res = await client.call_tool(
            "order_fulfillment_track",
            {"order_no": "ORD_9981", "segment_type": "trunk"},
            meta=meta,
            raise_on_error=True,
        )

    payload = res.structured_content
    assert payload is not None
    assert payload["order_no"] == "ORD_9981"
    assert payload["current_status"] == "IN_TRUNK_TRANSIT"
    assert len(payload["timeline"]) >= 2

    audit = payload["_runtime_audit"]
    assert audit["server_name"] == "mock_fleet"
    assert audit["tool_name"] == "order_fulfillment_track"
    assert audit["simulated_latency_ms"] >= 45.0
    assert audit["meta_context"] == meta
    assert audit["received_arg_keys"] == ["order_no", "segment_type"]


@pytest.mark.asyncio
async def test_mock_fleet_inventory_stock_lock_echo(mock_fleet_server: str) -> None:
    meta = {
        "tenant_id": "t_warehouse",
        "user_id": "u_wh_09",
        "trace_id": "tr_mock_lock_002",
    }
    transport = StreamableHttpTransport(
        url=mock_fleet_server,
        httpx_client_factory=_httpx_factory,
    )
    async with Client(transport, timeout=20.0) as client:
        res = await client.call_tool(
            "inventory_stock_lock",
            {
                "sku_code": "SKU-1001",
                "warehouse_code": "WH-SH-01",
                "quantity": 3,
                "order_no": "ORD_9981",
            },
            meta=meta,
            raise_on_error=True,
        )

    payload = res.structured_content
    assert payload["status"] == "LOCKED"
    assert payload["locked_quantity"] == 3
    assert payload["_runtime_audit"]["meta_context"] == meta
