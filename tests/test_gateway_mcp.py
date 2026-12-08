"""需要真实 PG/Redis/Embedding 的网关集成测试。"""
import uuid

import httpx
import psycopg
from psycopg.rows import dict_row
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from agent.graph import create_gateway_adapter
from config.settings import get_settings

pytestmark = pytest.mark.integration


def _make_gateway_client(url, *, roles="common", tenant_id="t_demo", trace_id=None):
    return Client(StreamableHttpTransport(url=url, headers={
        "X-Tenant-Id": tenant_id, "X-User-Id": "u_test", "X-User-Roles": roles,
        "X-Trace-Id": trace_id or f"tr_test_{uuid.uuid4().hex[:8]}",
    }), timeout=30.0)


def _names(payload):
    return {item["tool_name"] for items in payload["grouped_tools"].values() for item in items}


@pytest.mark.asyncio
async def test_gateway_http_endpoints_and_fixed_three_tools(gateway_server):
    async with httpx.AsyncClient(timeout=10) as client:
        health = await client.get("http://127.0.0.1:8000/health")
        assert health.status_code == 200
        assert health.json()["dependencies"] == {"postgres": True, "redis": True}
        servers = await client.get("http://127.0.0.1:8000/v1/servers")
        mock = next(s for s in servers.json()["servers"] if s["server_name"] == "mock_fleet")
        # 旧数据保留下线记录，运行中的验证语料必须恰好 100 个。
        assert mock["enabled_tools"] == 100
    async with _make_gateway_client(gateway_server) as client:
        raw_tools = await client.list_tools()
        assert {t.name for t in raw_tools} == {"search_tools", "describe_tool", "call_tool"}
        by_name = {t.name: t for t in raw_tools}
        # 验证 Literal 枚举已透传至 MCP Tool Schema，而非自由字符串
        assert set(by_name["search_tools"].input_schema["properties"]["action"]["enum"]) == {
            "read", "write", "delete", "any",
        }
        sections_schema = by_name["describe_tool"].input_schema["properties"]["sections"]
        array_branch = next(
            branch for branch in sections_schema.get("anyOf", [sections_schema]) if branch.get("type") == "array"
        )
        assert set(array_branch["items"]["enum"]) == {"schema", "enums", "examples", "constraints"}
        # 传非法 section 必须报错，不能静默忽略
        with pytest.raises(ToolError):
            await client.call_tool(
                "describe_tool",
                {"tool_name": "calendar_calendars_list", "sections": ["invalid_section"]},
                raise_on_error=True,
            )

    # 验证官方 langchain.mcp.MCPAdapter 动态拉取工具与网关定义单一数据源一致
    async with create_gateway_adapter(
        tenant_id="t_demo",
        user_id="u_test",
        roles=["common"],
        trace_id=f"tr_adapter_{uuid.uuid4().hex[:8]}",
        gateway_url=gateway_server,
    ) as adapter:
        lc_tools = await adapter.list_tools()
        assert {t.name for t in lc_tools} == {"search_tools", "describe_tool", "call_tool"}
        for lc_tool in lc_tools:
            assert lc_tool.description == by_name[lc_tool.name].description


@pytest.mark.asyncio
async def test_gateway_search_describe_call_and_trace_continuity(gateway_server):
    trace = f"tr_flow_{uuid.uuid4().hex[:8]}"
    async with _make_gateway_client(gateway_server, trace_id=trace) as client:
        search = (await client.call_tool("search_tools", {
            "task": "读取指定网页 URL 的正文和标题", "entity": "网页", "action": "read", "top_k": 5,
        }, raise_on_error=True)).data
        assert search["trace_id"] == trace
        item = next(item for group in search["grouped_tools"].values() for item in group if item["tool_name"] == "web_page_fetch")
        assert item["simplified_schema"]["properties"]["url"]["description"].endswith("…")
        assert item["simplified_schema"]["properties"]["format"]["enum"] == ["text", "markdown"]

        details = (await client.call_tool("describe_tool", {
            "tool_name": "calendar_calendars_list", "sections": ["enums", "examples"],
        }, raise_on_error=True)).data
        assert len(details["sections"]["enums"]["calendar_name"]) == 12

        call = (await client.call_tool("call_tool", {
            "tool_name": "files_write_text", "args": {
                "path": "/workspace/notes.md", "content": "会议笔记", "tenant_id": "SPOOFED",
            }, "schema_version": "2.0.0",
        }, raise_on_error=True)).data
        assert call["ok"] is True
        assert call["data"]["status"] == "WRITTEN"
        assert call["data"]["mock"] is True
        audit = call["data"]["_runtime_audit"]
        assert audit["meta_context"] == {"tenant_id": "t_demo", "user_id": "u_test", "trace_id": trace}
        assert "tenant_id" not in audit["received_arg_keys"]

    async with await psycopg.AsyncConnection.connect(get_settings().database_url, row_factory=dict_row) as conn:
        rows = await (await conn.execute("SELECT stage, status FROM call_log WHERE trace_id = %s ORDER BY id", (trace,))).fetchall()
    assert [r["stage"] for r in rows] == ["search", "describe", "call"]
    assert all(r["status"] == "ok" for r in rows)


@pytest.mark.asyncio
async def test_rbac_tenant_validation_and_empty_recall(gateway_server):
    async with _make_gateway_client(gateway_server) as client:
        search = (await client.call_tool("search_tools", {
            "task": "重启 staging 环境的 search-api", "entity": "服务", "action": "write",
        })).data
        assert "ops_service_restart" not in _names(search)
        denied = (await client.call_tool("call_tool", {
            "tool_name": "ops_service_restart", "args": {"service": "search-api", "environment": "staging"},
        })).data
        assert denied["error_type"] == "forbidden"
        invalid = (await client.call_tool("call_tool", {
            "tool_name": "files_write_text", "args": {"path": "/workspace/a.txt"},
        })).data
        assert invalid["error_type"] == "validation_error"
        assert invalid["expected_schema"]
        empty = (await client.call_tool("search_tools", {
            "task": "不支持的能力", "entity": "未知资源", "category": "non_existent_domain",
        })).data
        assert empty["empty_recall"] is True
        assert len(empty["available_domains"]) >= 1
        # action 是召回线索；取消日程可以用 delete 表述，工具实际动作为 write。
        cancel = (await client.call_tool("search_tools", {
            "task": "取消指定日历事件", "entity": "日历事件", "action": "delete",
        })).data
        assert "calendar_event_cancel" in _names(cancel)

    async with _make_gateway_client(gateway_server, roles="ops") as client:
        success = (await client.call_tool("call_tool", {
            "tool_name": "ops_service_restart", "args": {"service": "search-api", "environment": "staging"},
        })).data
        assert success["ok"] is True
        assert success["data"]["status"] == "RESTARTED"
    async with _make_gateway_client(gateway_server, tenant_id="t_other") as client:
        hidden = (await client.call_tool("call_tool", {
            "tool_name": "knowledge_private_search", "args": {"query": "项目方案"},
        })).data
        assert hidden["error_type"] == "forbidden"


@pytest.mark.asyncio
async def test_tool_toggle_and_downstream_error_are_visible(gateway_server):
    settings = get_settings()
    async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
        await conn.execute("UPDATE tool_registry SET is_enabled = FALSE WHERE tool_name = 'files_write_text'")
        await conn.commit()
    try:
        async with _make_gateway_client(gateway_server) as client:
            result = (await client.call_tool("call_tool", {
                "tool_name": "files_write_text", "args": {"path": "/workspace/a.md", "content": "test"},
            })).data
            assert result["error_type"] == "disabled"
    finally:
        async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
            await conn.execute("UPDATE tool_registry SET is_enabled = TRUE WHERE tool_name = 'files_write_text'")
            await conn.commit()

    async with _make_gateway_client(gateway_server, roles="ops") as client:
        # 独立 Mock 下游的显式异常必须沿 MCP 调用链抛出。
        with pytest.raises(ToolError, match="MOCK_DOWNSTREAM_UNAVAILABLE"):
            await client.call_tool("call_tool", {
                "tool_name": "ops_deployment_status", "args": {"deployment_id": "deploy-unavailable"},
            }, raise_on_error=True)
