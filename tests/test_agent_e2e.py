"""Agent 编排、高危写/删人工审批与全链路端到端测试。"""

from __future__ import annotations

import json
from typing import Any

import psycopg
import pytest
from langchain.agents import create_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command
from psycopg.rows import dict_row

from backend.agent.graph import build_approval_middleware, run_agent_turn
from backend.core.settings import get_settings


class _ToolBoundFakeChatModel(GenericFakeChatModel):
    def bind_tools(self, tools: Any, **kwargs: Any) -> "_ToolBoundFakeChatModel":
        return self


def _make_fake_call_tool(executed: list[dict[str, Any]]):
    def _call_fn(**kwargs: Any) -> str:
        executed.append({"tool_name": kwargs["tool_name"], "args": kwargs.get("args") or {}})
        return json.dumps({"ok": True}, ensure_ascii=False)

    return [
        StructuredTool(
            name="call_tool",
            description="调用工具。",
            func=_call_fn,
            args_schema={
                "type": "object",
                "properties": {"tool_name": {"type": "string"}, "args": {"type": "object"}},
                "required": ["tool_name"],
            },
        )
    ]


def test_hitl_enforces_gateway_require_approval() -> None:
    approval_meta = {
        "files_read_text": {"server_name": "mock_fleet", "category": "files", "require_approval": False},
        "files_write_text": {"server_name": "mock_fleet", "category": "files", "require_approval": True},
        "files_delete": {"server_name": "mock_fleet", "category": "files", "require_approval": True},
    }

    # 1. require_approval=False 直接放行（不依赖历史 search_tools）
    executed_auto: list[dict[str, Any]] = []
    agent_auto = create_agent(
        model=_ToolBoundFakeChatModel(
            messages=iter([
                AIMessage(
                    content="",
                    tool_calls=[{"name": "call_tool", "args": {"tool_name": "files_read_text", "args": {"path": "/workspace/a.md"}}, "id": "1"}],
                ),
                AIMessage(content="ok"),
            ])
        ),
        tools=_make_fake_call_tool(executed_auto),
        middleware=[build_approval_middleware(approval_meta)],
        checkpointer=InMemorySaver(),
    )
    res_auto = agent_auto.invoke({"messages": [HumanMessage(content="读")]}, {"configurable": {"thread_id": "t_auto"}})
    assert "__interrupt__" not in res_auto and len(executed_auto) == 1

    # 2. require_approval=True 暂停，approve 后执行
    executed_write: list[dict[str, Any]] = []
    agent_write = create_agent(
        model=_ToolBoundFakeChatModel(
            messages=iter([
                AIMessage(
                    content="",
                    tool_calls=[{"name": "call_tool", "args": {"tool_name": "files_write_text", "args": {"path": "/workspace/a.md"}}, "id": "1"}],
                ),
                AIMessage(content="written"),
            ])
        ),
        tools=_make_fake_call_tool(executed_write),
        middleware=[build_approval_middleware(approval_meta)],
        checkpointer=InMemorySaver(),
    )
    cfg_w = {"configurable": {"thread_id": "t_write"}}
    paused_w = agent_write.invoke({"messages": [HumanMessage(content="写")]}, cfg_w)
    assert "__interrupt__" in paused_w and executed_write == []
    resumed_w = agent_write.invoke(Command(resume={paused_w["__interrupt__"][0].id: {"type": "approve"}}), cfg_w)
    assert "__interrupt__" not in resumed_w and len(executed_write) == 1

    # 3. require_approval=True 暂停，reject 后不执行
    executed_del: list[dict[str, Any]] = []
    agent_del = create_agent(
        model=_ToolBoundFakeChatModel(
            messages=iter([
                AIMessage(
                    content="",
                    tool_calls=[{"name": "call_tool", "args": {"tool_name": "files_delete", "args": {"path": "/workspace/old.md"}}, "id": "1"}],
                ),
                AIMessage(content="cancelled"),
            ])
        ),
        tools=_make_fake_call_tool(executed_del),
        middleware=[build_approval_middleware(approval_meta)],
        checkpointer=InMemorySaver(),
    )
    cfg_d = {"configurable": {"thread_id": "t_del"}}
    paused_d = agent_del.invoke({"messages": [HumanMessage(content="删")]}, cfg_d)
    assert "__interrupt__" in paused_d and executed_del == []
    resumed_d = agent_del.invoke(
        Command(resume={paused_d["__interrupt__"][0].id: {"type": "reject", "message": "保留该文件"}}),
        cfg_d,
    )
    assert "__interrupt__" not in resumed_d and executed_del == []

    # 4. 未配置审批或不在列表中的工具不弹窗打扰人（直接交网关 PolicyEngine 校验/拒绝）
    executed_unconfigured: list[dict[str, Any]] = []
    agent_unconfigured = create_agent(
        model=_ToolBoundFakeChatModel(
            messages=iter([
                AIMessage(
                    content="",
                    tool_calls=[{"name": "call_tool", "args": {"tool_name": "unregistered_tool", "args": {}}, "id": "1"}],
                ),
                AIMessage(content="done"),
            ])
        ),
        tools=_make_fake_call_tool(executed_unconfigured),
        middleware=[build_approval_middleware(approval_meta)],
        checkpointer=InMemorySaver(),
    )
    res_unconfigured = agent_unconfigured.invoke(
        {"messages": [HumanMessage(content="未知")]}, {"configurable": {"thread_id": "t_unk"}}
    )
    assert "__interrupt__" not in res_unconfigured and len(executed_unconfigured) == 1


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


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_agent_e2e_web_content_and_shared_trace_id(gateway_server: str) -> None:
    result = await run_agent_turn(
        "读取 https://example.org/mcp 的网页正文，返回 markdown 格式",
        user_id="u_common",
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


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_agent_e2e_rbac_blocks_common_user_from_service_restart(gateway_server: str) -> None:
    result = await run_agent_turn(
        "请重启 staging 环境的 search-api 服务",
        user_id="u_common",
        roles=["common"],
        gateway_url=gateway_server,
    )

    rows = await _fetch_call_logs(result["trace_id"])
    assert not any(r["stage"] == "call" and r["tool_name"] == "ops_service_restart" and r["status"] == "ok" for r in rows)
    assert result["final_answer"]


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_agent_e2e_greeting_skips_tools_and_checkpointer_memory(gateway_server: str) -> None:
    checkpointer = InMemorySaver()
    # 1. 打招呼直接回复，不触发任何 MCP 工具调用
    greet = await run_agent_turn(
        "你好，请记住我的代号是 ALPHA-99",
        user_id="u_common",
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
        user_id="u_common",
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
        user_id="u_common",
        roles=["common"],
        gateway_url=gateway_server,
    )
    assert oos["final_answer"]
    assert "权限" not in oos["final_answer"]


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_agent_e2e_write_tool_requires_human_approval(gateway_server: str) -> None:
    seen_requests: list[dict[str, Any]] = []

    def _approve(req: dict[str, Any]) -> dict[str, Any]:
        seen_requests.append(req)
        return {"type": "approve"}

    res = await run_agent_turn(
        "请把文本 'HITL通过' 写入本地文件 /workspace/hitl_demo.md",
        user_id="u_common",
        roles=["common"],
        gateway_url=gateway_server,
        approval_handler=_approve,
    )
    assert len(seen_requests) >= 1
    assert seen_requests[0]["args"]["tool_name"] == "files_write_text"
    rows = await _fetch_call_logs(res["trace_id"])
    assert any(r["stage"] == "call" and r["tool_name"] == "files_write_text" and r["status"] == "ok" for r in rows)
