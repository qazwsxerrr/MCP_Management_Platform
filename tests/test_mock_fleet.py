"""通过真实 Streamable HTTP 读取工具并调用独立 Mock 服务；无需 DB/LLM。"""
import json

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import MCPError

from scripts.generate_mock_tools import build_100_mock_tools

REQUIRED_REPRESENTATIVE_TOOLS = {
    "web_search", "files_read_text", "code_search", "database_query_readonly",
    "knowledge_search", "collaboration_email_draft", "calendar_event_create",
    "media_image_ocr", "geo_route_driving", "ops_service_restart",
}


def _client(url, meta=None):
    headers = {}
    if meta:
        headers = {"X-Tenant-Id": meta["tenant_id"], "X-User-Id": meta["user_id"], "X-Trace-Id": meta["trace_id"]}
    return Client(StreamableHttpTransport(url=url, headers=headers), timeout=20.0)


@pytest.mark.asyncio
async def test_mock_fleet_health_and_100_tools(mock_fleet_server):
    async with httpx.AsyncClient(timeout=10.0) as client:
        health = await client.get("http://127.0.0.1:8002/health")
        assert health.status_code == 200
        assert health.json()["tool_count"] == 100
    async with _client(mock_fleet_server) as client:
        tools = await client.list_tools()
    assert len(tools) == 100
    assert REQUIRED_REPRESENTATIVE_TOOLS <= {t.name for t in tools}
    assert len({t.meta["source_profile"] for t in tools}) == 20
    for tool in tools:
        assert not (set(tool.input_schema.get("properties", {})) & {"tenant_id", "operator_id", "user_id", "trace_id"})


@pytest.mark.asyncio
async def test_all_success_fixtures_execute_over_real_mcp(mock_fleet_server):
    meta = {"tenant_id": "t_demo", "user_id": "u_protocol", "trace_id": "tr_all_sources"}
    async with _client(mock_fleet_server, meta) as client:
        for tool in build_100_mock_tools():
            if tool["mock_behavior"] == "error":
                continue
            example = tool["examples"][0]
            result = await client.call_tool(tool["tool_name"], example, meta=meta, raise_on_error=True)
            payload = result.structured_content
            assert payload["mock"] is True
            assert payload["source_profile"] == tool["source_profile"]
            assert payload["echo_arguments"] == example
            audit = payload["_runtime_audit"]
            assert audit["meta_context"] == meta
            assert audit["header_context"]["x-trace-id"] == meta["trace_id"]
            assert audit["received_arg_keys"] == sorted(example)


@pytest.mark.asyncio
async def test_explicit_mock_errors_and_large_results(mock_fleet_server):
    async with _client(mock_fleet_server) as client:
        with pytest.raises(ToolError, match="MOCK_DOWNSTREAM_UNAVAILABLE"):
            await client.call_tool("ops_deployment_status", {"deployment_id": "deploy-unavailable"}, raise_on_error=True)
        result = await client.call_tool("database_table_export", {"connection": "analytics", "table": "events"}, raise_on_error=True)
        assert len(result.structured_content["rows"]) == 200
        assert len(json.dumps(result.structured_content)) > 200_000
        # 数据夹具固定 750ms 延迟；客户端超时必须表现为异常。
        with pytest.raises((TimeoutError, MCPError), match="(?i)timed out|timeout"):
            await client.call_tool("media_video_transcribe", {"video_ref": "mock://meeting.mp4"}, timeout=0.05, raise_on_error=True)
