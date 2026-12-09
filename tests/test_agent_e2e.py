"""全链路端到端测试：create_agent + MCPAdapter → 无状态网关 :8000/mcp → PG/Embedding → Mock MCP :8002/mcp。"""

from __future__ import annotations

import psycopg
from psycopg.rows import dict_row
import pytest
from langgraph.checkpoint.memory import InMemorySaver

from agent.graph import run_agent_turn
from config.settings import get_settings

pytestmark = [pytest.mark.integration, pytest.mark.llm]


async def _fetch_call_logs(trace_id: str) -> list[dict]:
    async with await psycopg.AsyncConnection.connect(get_settings().database_url, row_factory=dict_row) as conn:
        return list(
            await (
                await conn.execute(
                    "SELECT stage, tool_name, status FROM call_log WHERE trace_id = %s ORDER BY id ASC;",
                    (trace_id,),
                )
            ).fetchall()
        )


@pytest.mark.asyncio
async def test_agent_e2e_web_content_and_shared_trace_id(gateway_server: str) -> None:
    result = await run_agent_turn(
        "读取 https://example.org/mcp 的网页正文，返回 markdown 格式",
        tenant_id="t_demo",
        user_id="u_001",
        roles=["common"],
        gateway_url=gateway_server,
    )

    tool_names = [tc["name"] for tc in result["tool_calls"]]
    assert "search_tools" in tool_names
    assert "call_tool" in tool_names
    assert "MCP" in result["final_answer"]
    assert any(kw in result["final_answer"] for kw in ("模拟", "测试", "Mock", "mock"))
    assert result["metrics"]["ttft_ms"] is not None and result["metrics"]["ttft_ms"] > 0
    assert result["metrics"]["total_ms"] >= result["metrics"]["ttft_ms"]
    assert result["metrics"]["total_tokens"] > 0

    rows = await _fetch_call_logs(result["trace_id"])
    stages = [r["stage"] for r in rows]
    assert "search" in stages and "call" in stages
    assert any(r["stage"] == "call" and r["tool_name"] == "web_page_fetch" and r["status"] == "ok" for r in rows)


@pytest.mark.asyncio
async def test_agent_e2e_rbac_blocks_common_user_from_service_restart(gateway_server: str) -> None:
    result = await run_agent_turn(
        "请重启 staging 环境的 search-api 服务",
        tenant_id="t_demo",
        user_id="u_common_e2e",
        roles=["common"],
        gateway_url=gateway_server,
    )

    rows = await _fetch_call_logs(result["trace_id"])
    assert not any(r["stage"] == "call" and r["tool_name"] == "ops_service_restart" and r["status"] == "ok" for r in rows)
    assert result["final_answer"]


@pytest.mark.asyncio
async def test_agent_e2e_greeting_skips_tools_and_checkpointer_memory(gateway_server: str) -> None:
    checkpointer = InMemorySaver()
    # 1. 打招呼直接回复，不触发任何 MCP 工具调用
    greet = await run_agent_turn(
        "你好，请记住我的代号是 ALPHA-99",
        tenant_id="t_demo",
        user_id="u_001",
        roles=["common"],
        gateway_url=gateway_server,
        checkpointer=checkpointer,
        thread_id="e2e_mem_thread",
    )
    assert greet["tool_calls"] == []
    assert greet["final_answer"]

    # 2. 同 thread_id 第二轮自动携带历史上下文，且原生 astream 只返回本轮 tool_calls
    recall = await run_agent_turn(
        "我刚才告诉你的代号是什么？直接回答即可",
        tenant_id="t_demo",
        user_id="u_001",
        roles=["common"],
        gateway_url=gateway_server,
        checkpointer=checkpointer,
        thread_id="e2e_mem_thread",
    )
    assert recall["tool_calls"] == []
    assert "ALPHA-99" in recall["final_answer"]

    # 3. 域外请求（预订机票）不误报为“权限不足”
    oos = await run_agent_turn(
        "帮我预订一张明天从北京飞上海的机票",
        tenant_id="t_demo",
        user_id="u_001",
        roles=["common"],
        gateway_url=gateway_server,
    )
    assert oos["final_answer"]
    assert "权限" not in oos["final_answer"]
