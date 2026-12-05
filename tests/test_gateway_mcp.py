"""直连无状态 MCP 网关 (127.0.0.1:8000/mcp) 验证三工具、RBAC、Schema 精简、插拔隔离与 call_log。"""

from __future__ import annotations

import uuid

import httpx2
import psycopg
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from config.settings import get_settings


def _httpx_factory(**kwargs) -> httpx2.AsyncClient:
    kwargs.setdefault("timeout", httpx2.Timeout(30.0, read=60.0))
    return httpx2.AsyncClient(**kwargs)


def _make_gateway_client(
    gateway_url: str,
    *,
    tenant_id: str,
    user_id: str,
    roles: str,
    trace_id: str,
) -> Client:
    transport = StreamableHttpTransport(
        url=gateway_url,
        headers={
            "X-Tenant-Id": tenant_id,
            "X-User-Id": user_id,
            "X-User-Roles": roles,
            "X-Trace-Id": trace_id,
        },
        httpx_client_factory=_httpx_factory,
    )
    return Client(transport, timeout=30.0)


@pytest.mark.asyncio
async def test_gateway_http_endpoints_and_fixed_three_tools(gateway_server: str) -> None:
    async with httpx2.AsyncClient(timeout=10.0) as http_client:
        health = await http_client.get("http://127.0.0.1:8000/health")
        assert health.status_code == 200
        hdata = health.json()
        assert hdata["status"] == "ok"
        assert hdata["dependencies"]["postgres"] is True
        assert hdata["dependencies"]["redis"] is True

        servers = await http_client.get("http://127.0.0.1:8000/v1/servers")
        assert servers.status_code == 200
        sdata = servers.json()
        assert sdata["count"] >= 1
        mock_srv = next(s for s in sdata["servers"] if s["server_name"] == "mock_fleet")
        assert mock_srv["is_enabled"] is True
        assert mock_srv["total_tools"] == 100

    trace_id = f"tr_gw_list_{uuid.uuid4().hex[:8]}"
    async with _make_gateway_client(
        gateway_server,
        tenant_id="t_demo",
        user_id="u_001",
        roles="common",
        trace_id=trace_id,
    ) as client:
        tools = await client.list_tools()

    assert {t.name for t in tools} == {"search_tools", "describe_tool", "call_tool"}


@pytest.mark.asyncio
async def test_gateway_search_describe_call_and_trace_continuity(gateway_server: str) -> None:
    trace_id = f"tr_gw_flow_{uuid.uuid4().hex[:8]}"
    async with _make_gateway_client(
        gateway_server,
        tenant_id="t_demo",
        user_id="u_001",
        roles="common",
        trace_id=trace_id,
    ) as client:
        # 1. search_tools 召回物流追踪工具并校验 Schema 精简（描述 >80 字被截断）
        search_res = await client.call_tool(
            "search_tools",
            {
                "task": "查询订单干线物流实时轨迹和预计送达时间",
                "entity": "订单物流",
                "action": "read",
                "top_k": 5,
            },
            raise_on_error=True,
        )
        sdata = search_res.structured_content
        assert sdata["trace_id"] == trace_id
        assert sdata["empty_recall"] is False
        all_items = [
            item
            for group in sdata["grouped_tools"].values()
            for item in group
        ]
        matched_names = [i["tool_name"] for i in all_items]
        assert "order_fulfillment_track" in matched_names

        track_item = next(i for i in all_items if i["tool_name"] == "order_fulfillment_track")
        order_no_desc = track_item["simplified_schema"]["properties"]["order_no"]["description"]
        assert len(order_no_desc) <= 81 and order_no_desc.endswith("…")
        assert "enum" in track_item["simplified_schema"]["properties"]["segment_type"]

        # 2. describe_tool 按需展开超大枚举 (>10 项)
        desc_res = await client.call_tool(
            "describe_tool",
            {
                "tool_name": "inventory_warehouse_capacity_get",
                "sections": ["enums", "examples"],
            },
            raise_on_error=True,
        )
        ddata = desc_res.structured_content
        assert ddata["ok"] is True
        assert len(ddata["sections"]["enums"]["warehouse_code"]) == 12

        # 3. call_tool 真实路由转发 + 保留字段净化 + 带外 _meta 透传
        call_res = await client.call_tool(
            "call_tool",
            {
                "tool_name": "inventory_stock_lock",
                "args": {
                    "sku_code": "SKU-1001",
                    "warehouse_code": "WH-SH-01",
                    "quantity": 2,
                    "order_no": "ORD_9981",
                    "tenant_id": "SPOOFED_TENANT",  # 必须被网关剥离
                },
                "schema_version": "1.0.0",
            },
            raise_on_error=True,
        )
        cdata = call_res.structured_content
        assert cdata["ok"] is True
        assert cdata["data"]["status"] == "LOCKED"
        audit = cdata["data"]["_runtime_audit"]
        assert audit["meta_context"] == {
            "tenant_id": "t_demo",
            "user_id": "u_001",
            "trace_id": trace_id,
        }
        assert "tenant_id" not in audit["received_arg_keys"]

    # 4. 校验 PostgreSQL call_log 同 trace_id 串起 search / describe / call
    settings = get_settings()
    async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT stage, tool_name, status FROM call_log WHERE trace_id = %s ORDER BY id ASC;",
                (trace_id,),
            )
            rows = await cur.fetchall()
    stages = [r[0] for r in rows]
    assert stages == ["search", "describe", "call"]
    assert all(r[2] == "ok" for r in rows)


@pytest.mark.asyncio
async def test_gateway_rbac_validation_empty_recall_and_pluggable_toggle(gateway_server: str) -> None:
    trace_common = f"tr_gw_rbac_c_{uuid.uuid4().hex[:8]}"
    async with _make_gateway_client(
        gateway_server,
        tenant_id="t_demo",
        user_id="u_common",
        roles="common",
        trace_id=trace_common,
    ) as client:
        # 1. common 角色检索资金扣款工具：检索期不可见且低于阈值过滤
        res_search = await client.call_tool(
            "search_tools",
            {
                "task": "从企业资金账户扣减可用余额",
                "entity": "资金账户",
                "action": "write",
                "top_k": 10,
            },
            raise_on_error=True,
        )
        s_common = res_search.structured_content
        common_names = {
            item["tool_name"]
            for group in s_common["grouped_tools"].values()
            for item in group
        }
        assert "finance_account_balance_deduct" not in common_names

        # 1b. 域外需求被 min_score 阈值拦截，返回 empty_recall=True（不硬凑无关工具）
        res_oos = await client.call_tool(
            "search_tools",
            {
                "task": "预订明天去上海的机票",
                "entity": "机票",
                "action": "write",
                "top_k": 5,
            },
            raise_on_error=True,
        )
        assert res_oos.structured_content["empty_recall"] is True

        # 1c. action 不再做 SQL 硬过滤：传 action=delete 搜“取消订单”也能召回 order_cancel_execute
        res_cancel = await client.call_tool(
            "search_tools",
            {
                "task": "取消订单",
                "entity": "订单",
                "action": "delete",
                "top_k": 5,
            },
            raise_on_error=True,
        )
        cancel_names = {
            item["tool_name"]
            for group in res_cancel.structured_content["grouped_tools"].values()
            for item in group
        }
        assert "order_cancel_execute" in cancel_names

        # 2. common 角色绕过检索强行调用 -> forbidden
        res_forbid = await client.call_tool(
            "call_tool",
            {
                "tool_name": "finance_account_balance_deduct",
                "args": {
                    "account_id": "ACC_001",
                    "amount": 100.0,
                    "currency": "CNY",
                    "biz_order_no": "BIZ_1",
                    "remark": "test",
                },
            },
            raise_on_error=True,
        )
        assert res_forbid.structured_content["ok"] is False
        assert res_forbid.structured_content["error_type"] == "forbidden"

        # 3. 缺失必填参数 -> 结构化 validation_error 自愈提示
        res_invalid = await client.call_tool(
            "call_tool",
            {
                "tool_name": "inventory_stock_lock",
                "args": {"sku_code": "SKU-1001"},
            },
            raise_on_error=True,
        )
        inv = res_invalid.structured_content
        assert inv["ok"] is False
        assert inv["error_type"] == "validation_error"
        assert len(inv["errors"]) >= 1
        assert "expected_schema" in inv

        # 4. 空召回返回可见业务域目录
        res_empty = await client.call_tool(
            "search_tools",
            {
                "task": "测试空召回",
                "entity": "不存在对象",
                "category": "non_existent_domain",
            },
            raise_on_error=True,
        )
        empty_data = res_empty.structured_content
        assert empty_data["empty_recall"] is True
        assert len(empty_data["available_domains"]) >= 1

    # 5. finance 角色可见并可调用 finance_account_balance_deduct
    trace_fin = f"tr_gw_rbac_f_{uuid.uuid4().hex[:8]}"
    async with _make_gateway_client(
        gateway_server,
        tenant_id="t_demo",
        user_id="u_fin",
        roles="finance",
        trace_id=trace_fin,
    ) as client:
        res_fin_search = await client.call_tool(
            "search_tools",
            {
                "task": "从企业资金账户直接扣减可用余额",
                "entity": "资金账户",
                "action": "write",
                "category": "finance",
                "top_k": 5,
            },
            raise_on_error=True,
        )
        fin_names = {
            item["tool_name"]
            for group in res_fin_search.structured_content["grouped_tools"].values()
            for item in group
        }
        assert "finance_account_balance_deduct" in fin_names

        res_fin_call = await client.call_tool(
            "call_tool",
            {
                "tool_name": "finance_account_balance_deduct",
                "args": {
                    "account_id": "ACC_CORP_001",
                    "amount": 88.5,
                    "currency": "CNY",
                    "biz_order_no": "SETTLE_999",
                    "remark": "测试扣款",
                },
            },
            raise_on_error=True,
        )
        assert res_fin_call.structured_content["ok"] is True
        assert res_fin_call.structured_content["data"]["status"] == "DEDUCTED"

    # 6. 插拔隔离：动态关闭单个工具开关，无需重启网关立即隐藏并拦截
    settings = get_settings()
    async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE tool_registry SET is_enabled = FALSE WHERE tool_name = 'inventory_stock_lock';"
            )
            await conn.commit()

    try:
        trace_toggle = f"tr_gw_toggle_{uuid.uuid4().hex[:8]}"
        async with _make_gateway_client(
            gateway_server,
            tenant_id="t_demo",
            user_id="u_001",
            roles="common",
            trace_id=trace_toggle,
        ) as client:
            res_disabled = await client.call_tool(
                "call_tool",
                {
                    "tool_name": "inventory_stock_lock",
                    "args": {
                        "sku_code": "SKU-1001",
                        "warehouse_code": "WH-SH-01",
                        "quantity": 1,
                        "order_no": "ORD_9981",
                    },
                },
                raise_on_error=True,
            )
            assert res_disabled.structured_content["ok"] is False
            assert res_disabled.structured_content["error_type"] == "disabled"
    finally:
        async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE tool_registry SET is_enabled = TRUE WHERE tool_name = 'inventory_stock_lock';"
                )
                await conn.commit()


def test_simplify_schema_keeps_pagination_and_sync_inference() -> None:
    """校验分页参数不再被误剥离，以及第三方动词开头工具名不会误判为业务域。"""
    from config.server_registry import GatewayPolicyConfig
    from gateway.retriever import simplify_schema
    from scripts.sync_mcp_server import _infer_domain_and_action

    policy = GatewayPolicyConfig()
    schema = {
        "type": "object",
        "properties": {
            "tenant_id": {"type": "string"},
            "trace_id": {"type": "string"},
            "page": {"type": "integer", "description": "页码"},
            "page_size": {"type": "integer", "description": "每页条数"},
        },
        "required": ["tenant_id", "page"],
    }
    simplified = simplify_schema(schema, policy)
    assert "tenant_id" not in simplified["properties"]
    assert "trace_id" not in simplified["properties"]
    assert "page" in simplified["properties"]
    assert "page_size" in simplified["properties"]
    assert simplified["required"] == ["page"]

    assert _infer_domain_and_action("get_customer_orders", "crm_srv") == ("crm_srv", "read")
    assert _infer_domain_and_action("order_cancel_execute", "mock_fleet") == ("order", "write")
    assert _infer_domain_and_action("delete_draft_voucher", "fin_srv") == ("fin_srv", "delete")
