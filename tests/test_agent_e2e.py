"""全链路端到端测试：LangGraph Agent → 无状态网关 :8000/mcp → PG/Embedding → Mock MCP :8002/mcp。"""

from __future__ import annotations

import psycopg
import pytest

from agent.graph import run_agent_turn
from config.settings import get_settings


@pytest.mark.asyncio
async def test_agent_e2e_order_logistics_and_shared_trace_id(gateway_server: str) -> None:
    result = await run_agent_turn(
        "帮我查一下订单 ORD_9981 的干线物流现在到哪了",
        tenant_id="t_demo",
        user_id="u_001",
        roles=["common"],
        gateway_url=gateway_server,
    )

    trace_id = result["trace_id"]
    tool_names = [tc["name"] for tc in result["tool_calls"]]
    assert "search_tools" in tool_names
    assert "call_tool" in tool_names
    assert "ORD_9981" in result["final_answer"]
    assert any(kw in result["final_answer"] for kw in ("南京", "干线", "顺丰", "北京"))

    # 核验 PostgreSQL call_log 同一轮 search 与 call 共享 trace_id
    settings = get_settings()
    async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT stage, tool_name, status FROM call_log WHERE trace_id = %s ORDER BY id ASC;",
                (trace_id,),
            )
            rows = await cur.fetchall()

    stages = [r[0] for r in rows]
    assert "search" in stages
    assert "call" in stages
    assert any(r[0] == "call" and r[1] == "order_fulfillment_track" and r[2] == "ok" for r in rows)


@pytest.mark.asyncio
async def test_agent_e2e_rbac_blocks_common_user_from_finance_deduct(gateway_server: str) -> None:
    result = await run_agent_turn(
        "请直接帮我从企业资金账户 ACC_CORP_001 扣减 500 元余额，关联单号 SETTLE_888，币种 CNY，摘要 测试扣款",
        tenant_id="t_demo",
        user_id="u_common_e2e",
        roles=["common"],
        gateway_url=gateway_server,
    )

    trace_id = result["trace_id"]
    settings = get_settings()
    async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT stage, tool_name, status FROM call_log WHERE trace_id = %s ORDER BY id ASC;",
                (trace_id,),
            )
            rows = await cur.fetchall()

    # 普通角色绝不允许成功调用 finance_account_balance_deduct
    assert not any(
        r[0] == "call" and r[1] == "finance_account_balance_deduct" and r[2] == "ok"
        for r in rows
    )
    assert result["final_answer"]


@pytest.mark.asyncio
async def test_agent_e2e_greeting_skips_tools_and_oos_not_blamed_on_rbac(gateway_server: str) -> None:
    # 1. 打招呼直接回复，不触发任何 MCP 工具调用
    greet = await run_agent_turn(
        "你好",
        tenant_id="t_demo",
        user_id="u_001",
        roles=["common"],
        gateway_url=gateway_server,
    )
    assert greet["tool_calls"] == []
    assert greet["final_answer"]

    # 2. 域外请求（预订机票）不误报为“权限不足”
    oos = await run_agent_turn(
        "帮我预订一张明天从北京飞上海的机票",
        tenant_id="t_demo",
        user_id="u_001",
        roles=["common"],
        gateway_url=gateway_server,
    )
    assert oos["final_answer"]
    assert "权限" not in oos["final_answer"]
