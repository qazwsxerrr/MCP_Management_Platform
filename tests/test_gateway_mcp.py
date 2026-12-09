"""需要真实 PG/Redis/Embedding/Reranker 的网关集成测试。"""

import json
import uuid

import httpx
import psycopg
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from psycopg.rows import dict_row

from agent.graph import create_gateway_adapter
from config.database import bump_registry_version, create_redis_client
from config.settings import get_settings

pytestmark = pytest.mark.integration


def _make_gateway_client(url, *, roles="common", tenant_id="t_demo", trace_id=None):
    return Client(
        StreamableHttpTransport(
            url=url,
            headers={
                "X-Tenant-Id": tenant_id,
                "X-User-Id": "u_test",
                "X-User-Roles": roles,
                "X-Trace-Id": trace_id or f"tr_test_{uuid.uuid4().hex[:8]}",
            },
        ),
        timeout=30.0,
    )


def _names(payload):
    return {item["tool_name"] for items in payload["grouped_tools"].values() for item in items}


def _ranked_names(payload):
    items = [item for group in payload["grouped_tools"].values() for item in group]
    items.sort(key=lambda i: int(i["rank"]))
    return [i["tool_name"] for i in items]


@pytest.mark.asyncio
async def test_gateway_http_endpoints_and_fixed_three_tools_contract(gateway_server):
    async with httpx.AsyncClient(timeout=10) as client:
        health = await client.get("http://127.0.0.1:8000/health")
        assert health.status_code == 200
        assert health.json()["dependencies"] == {"postgres": True, "redis": True}
        servers = await client.get("http://127.0.0.1:8000/v1/servers")
        mock = next(s for s in servers.json()["servers"] if s["server_name"] == "mock_fleet")
        assert mock["enabled_tools"] == 100

    async with _make_gateway_client(gateway_server) as client:
        raw_tools = await client.list_tools()
        assert {t.name for t in raw_tools} == {"search_tools", "describe_tool", "call_tool"}
        by_name = {t.name: t for t in raw_tools}

        # 新契约：search_tools 不暴露 top_k，且 action 为严格枚举
        search_props = by_name["search_tools"].input_schema["properties"]
        assert "top_k" not in search_props
        assert set(search_props) == {"task", "entity", "action", "category"}
        assert set(search_props["action"]["enum"]) == {"read", "write", "delete", "any"}

        # describe_tool 的 sections 保持严格枚举
        sections_schema = by_name["describe_tool"].input_schema["properties"]["sections"]
        array_branch = next(
            branch for branch in sections_schema.get("anyOf", [sections_schema]) if branch.get("type") == "array"
        )
        assert set(array_branch["items"]["enum"]) == {"schema", "enums", "examples", "constraints"}
        with pytest.raises(ToolError):
            await client.call_tool(
                "describe_tool",
                {"tool_name": "calendar_calendars_list", "sections": ["invalid_section"]},
                raise_on_error=True,
            )

    # 验证官方 langchain.mcp.MCPAdapter 动态拉取与网关定义一致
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
async def test_gateway_search_describe_call_diagnostics_and_trace_continuity(gateway_server):
    trace = f"tr_flow_{uuid.uuid4().hex[:8]}"
    async with _make_gateway_client(gateway_server, trace_id=trace) as client:
        search = (
            await client.call_tool(
                "search_tools",
                {"task": "读取指定网页 URL 的正文和标题", "entity": "网页", "action": "read"},
                raise_on_error=True,
            )
        ).data
        assert search["trace_id"] == trace
        assert search["empty_recall"] is False
        item = next(
            i for group in search["grouped_tools"].values() for i in group if i["tool_name"] == "web_page_fetch"
        )
        assert "server_name" not in item
        assert item["simplified_schema"]["properties"]["url"]["description"].endswith("…")
        assert item["simplified_schema"]["properties"]["format"]["enum"] == ["text", "markdown"]

        # describe_tool 不传 sections 默认仅返回 enums 与 constraints，且不暴露 server_name
        default_details = (
            await client.call_tool("describe_tool", {"tool_name": "calendar_calendars_list"}, raise_on_error=True)
        ).data
        assert "server_name" not in default_details
        assert set(default_details["sections"]) == {"enums", "constraints"}
        assert len(default_details["sections"]["enums"]["calendar_name"]) == 12

        # call_tool 支持 JSON 字符串形式 args，并剥离保留字段、不暴露 server_name
        call = (
            await client.call_tool(
                "call_tool",
                {
                    "tool_name": "files_write_text",
                    "args": json.dumps({"path": "/workspace/notes.md", "content": "会议笔记", "tenant_id": "SPOOFED"}),
                    "schema_version": "2.0.0",
                },
                raise_on_error=True,
            )
        ).data
        assert call["ok"] is True
        assert "server_name" not in call
        assert call["data"]["status"] == "WRITTEN"
        assert call["data"]["mock"] is True
        audit = call["data"]["_runtime_audit"]
        assert audit["meta_context"] == {"tenant_id": "t_demo", "user_id": "u_test", "trace_id": trace}
        assert "tenant_id" not in audit["received_arg_keys"]

    async with await psycopg.AsyncConnection.connect(get_settings().database_url, row_factory=dict_row) as conn:
        rows = await (
            await conn.execute(
                "SELECT stage, status, response_summary FROM call_log WHERE trace_id = %s ORDER BY id",
                (trace,),
            )
        ).fetchall()
    assert [r["stage"] for r in rows] == ["search", "describe", "call"]
    assert all(r["status"] == "ok" for r in rows)
    search_summary = rows[0]["response_summary"]
    assert "timings_ms" in search_summary
    assert "cache_hit" in search_summary
    assert "diagnostics" in search_summary


@pytest.mark.asyncio
async def test_hybrid_rerank_category_robustness_and_redis_cache_invalidation(gateway_server):
    # 1. category 传中文别名 / 拼写偏差 / 误传易混相邻域时均不误杀正确工具
    async with _make_gateway_client(gateway_server) as client:
        cn_cat = (
            await client.call_tool(
                "search_tools",
                {"task": "打开本地 guide.md 查看内容", "entity": "本地文件", "action": "read", "category": "文件"},
                raise_on_error=True,
            )
        ).data
        assert "files_read_text" in _names(cn_cat)

        wrong_neighbor = (
            await client.call_tool(
                "search_tools",
                {"task": "检索项目知识库里的架构设计文档", "entity": "知识库文档", "action": "read", "category": "files"},
                raise_on_error=True,
            )
        ).data
        assert "knowledge_search" in _names(wrong_neighbor)

        # 2. 易混写操作区分：存邮件草稿排在直接发邮件前面
        draft_res = (
            await client.call_tool(
                "search_tools",
                {"task": "先写一封项目周报邮件存为草稿，暂时不要发送", "entity": "邮件草稿", "action": "write"},
                raise_on_error=True,
            )
        ).data
        ranked = _ranked_names(draft_res)
        assert ranked and ranked[0] == "collaboration_email_draft"

    # 3. 验证 Redis 检索缓存命中与 registry_version 递增失效
    unique_task = f"读取指定网页的正文内容并提取标题 ({uuid.uuid4().hex[:6]})"
    trace_1 = f"tr_cache1_{uuid.uuid4().hex[:8]}"
    trace_2 = f"tr_cache2_{uuid.uuid4().hex[:8]}"
    trace_3 = f"tr_cache3_{uuid.uuid4().hex[:8]}"

    async with _make_gateway_client(gateway_server, trace_id=trace_1) as client:
        r1 = (await client.call_tool("search_tools", {"task": unique_task, "entity": "网页", "action": "read"})).data
        assert r1["trace_id"] == trace_1
    async with _make_gateway_client(gateway_server, trace_id=trace_2) as client:
        r2 = (await client.call_tool("search_tools", {"task": unique_task, "entity": "网页", "action": "read"})).data
        assert r2["trace_id"] == trace_2

    redis_client = await create_redis_client()
    try:
        await bump_registry_version(redis_client)
    finally:
        await redis_client.aclose()

    async with _make_gateway_client(gateway_server, trace_id=trace_3) as client:
        r3 = (await client.call_tool("search_tools", {"task": unique_task, "entity": "网页", "action": "read"})).data
        assert r3["trace_id"] == trace_3

    async with await psycopg.AsyncConnection.connect(get_settings().database_url, row_factory=dict_row) as conn:
        logs = {}
        for tid in (trace_1, trace_2, trace_3):
            row = await (
                await conn.execute("SELECT response_summary FROM call_log WHERE trace_id = %s AND stage = 'search'", (tid,))
            ).fetchone()
            logs[tid] = row["response_summary"]
    assert logs[trace_1]["cache_hit"] is False
    assert len(logs[trace_1]["diagnostics"]) >= 1
    assert logs[trace_2]["cache_hit"] is True
    assert logs[trace_3]["cache_hit"] is False


@pytest.mark.asyncio
async def test_rbac_tenant_validation_and_empty_recall(gateway_server):
    async with _make_gateway_client(gateway_server) as client:
        search = (
            await client.call_tool(
                "search_tools",
                {"task": "重启 staging 环境的 search-api", "entity": "服务", "action": "write"},
            )
        ).data
        assert "ops_service_restart" not in _names(search)

        denied = (
            await client.call_tool(
                "call_tool",
                {"tool_name": "ops_service_restart", "args": {"service": "search-api", "environment": "staging"}},
            )
        ).data
        assert denied["error_type"] == "forbidden"

        invalid = (
            await client.call_tool(
                "call_tool",
                {"tool_name": "files_write_text", "args": {"path": "/workspace/a.txt"}},
            )
        ).data
        assert invalid["error_type"] == "validation_error"
        assert invalid["expected_schema"]

        empty = (
            await client.call_tool(
                "search_tools",
                {"task": "替我预订一张明天从北京飞上海的机票", "entity": "机票", "action": "write"},
            )
        ).data
        assert empty["empty_recall"] is True
        assert len(empty["available_domains"]) >= 1

        # action 仅作温和加权；取消日程传 delete，工具实际 action=write 仍能召回
        cancel = (
            await client.call_tool(
                "search_tools",
                {"task": "取消指定日历事件", "entity": "日历事件", "action": "delete"},
            )
        ).data
        assert "calendar_event_cancel" in _names(cancel)

    async with _make_gateway_client(gateway_server, roles="ops") as client:
        success = (
            await client.call_tool(
                "call_tool",
                {"tool_name": "ops_service_restart", "args": {"service": "search-api", "environment": "staging"}},
            )
        ).data
        assert success["ok"] is True
        assert success["data"]["status"] == "RESTARTED"

    async with _make_gateway_client(gateway_server, tenant_id="t_other") as client:
        hidden = (
            await client.call_tool(
                "call_tool",
                {"tool_name": "knowledge_private_search", "args": {"query": "项目方案"}},
            )
        ).data
        assert hidden["error_type"] == "forbidden"


@pytest.mark.asyncio
async def test_tool_toggle_and_downstream_error_are_visible(gateway_server):
    settings = get_settings()
    async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
        await conn.execute("UPDATE tool_registry SET is_enabled = FALSE WHERE tool_name = 'files_write_text'")
        await conn.commit()
    try:
        async with _make_gateway_client(gateway_server) as client:
            result = (
                await client.call_tool(
                    "call_tool",
                    {"tool_name": "files_write_text", "args": {"path": "/workspace/a.md", "content": "test"}},
                )
            ).data
            assert result["error_type"] == "disabled"
    finally:
        async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
            await conn.execute("UPDATE tool_registry SET is_enabled = TRUE WHERE tool_name = 'files_write_text'")
            await conn.commit()

    async with _make_gateway_client(gateway_server, roles="ops") as client:
        with pytest.raises(ToolError, match="MOCK_DOWNSTREAM_UNAVAILABLE"):
            await client.call_tool(
                "call_tool",
                {"tool_name": "ops_deployment_status", "args": {"deployment_id": "deploy-unavailable"}},
                raise_on_error=True,
            )


@pytest.mark.asyncio
async def test_describe_tool_accepts_stringified_sections_and_rejects_invalid(gateway_server):
    async with _make_gateway_client(gateway_server) as client:
        # 1. JSON 数组字符串（Qwen3.8-27B 常见序列化形态）
        res_json_list = (
            await client.call_tool(
                "describe_tool",
                {"tool_name": "files_share_link_create", "sections": '["schema", "examples"]'},
                raise_on_error=True,
            )
        ).data
        assert res_json_list["ok"] is True
        assert set(res_json_list["sections"]) == {"schema", "examples"}

        # 2. 逗号分隔字符串
        res_csv = (
            await client.call_tool(
                "describe_tool",
                {"tool_name": "files_share_link_create", "sections": "schema, constraints"},
                raise_on_error=True,
            )
        ).data
        assert res_csv["ok"] is True
        assert set(res_csv["sections"]) == {"schema", "constraints"}

        # 3. JSON 单值字符串
        res_single = (
            await client.call_tool(
                "describe_tool",
                {"tool_name": "files_share_link_create", "sections": '"schema"'},
                raise_on_error=True,
            )
        ).data
        assert res_single["ok"] is True
        assert set(res_single["sections"]) == {"schema"}

        # 4. 空白或 "null" 回落到默认 enums + constraints
        for empty_val in ("   ", "null"):
            res_empty = (
                await client.call_tool(
                    "describe_tool",
                    {"tool_name": "calendar_calendars_list", "sections": empty_val},
                    raise_on_error=True,
                )
            ).data
            assert res_empty["ok"] is True
            assert set(res_empty["sections"]) == {"enums", "constraints"}

        # 5. 非法枚举值（无论数组还是字符串形式）仍被严格拒绝
        for bad_val in ('["invalid_section"]', "invalid_section", '["schema"'):
            with pytest.raises(ToolError):
                await client.call_tool(
                    "describe_tool",
                    {"tool_name": "files_share_link_create", "sections": bad_val},
                    raise_on_error=True,
                )
