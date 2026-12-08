"""Agent 命令行入口（单次查询 & 基于 LangGraph InMemorySaver 的交互式多轮会话）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

from agent.graph import run_agent_turn
from config.logging import setup_logging
from config.settings import get_settings


async def _run_once(
    query: str,
    *,
    tenant_id: str,
    user_id: str,
    roles: list[str],
    gateway_url: str | None,
    checkpointer: BaseCheckpointSaver | None = None,
    thread_id: str | None = None,
) -> None:
    result = await run_agent_turn(
        query,
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        gateway_url=gateway_url,
        checkpointer=checkpointer,
        thread_id=thread_id,
    )
    print(f"\n[Trace-ID] {result['trace_id']}")
    print(f"[Identity] tenant={result['tenant_id']} user={result['user_id']} roles={result['roles']}")
    print(f"[Tool Calls] {json.dumps(result['tool_calls'], ensure_ascii=False)}")
    print(f"\n[Answer]\n{result['final_answer']}\n")


async def _run_interactive(tenant_id: str, user_id: str, roles: list[str], gateway_url: str | None) -> None:
    print(f"MCP Agent 交互模式已启动 (tenant={tenant_id}, user={user_id}, roles={roles})")
    print("输入业务问题按回车执行，输入 clear 清空对话上下文，输入 exit / quit 退出。")
    checkpointer, thread_id = InMemorySaver(), f"cli_{uuid.uuid4().hex[:8]}"
    while True:
        try:
            query = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            return print("\n已退出。")
        if not query:
            continue
        if query.lower() in {"exit", "quit", "q"}:
            return print("已退出。")
        if query.lower() in {"clear", "/clear", "reset"}:
            thread_id = f"cli_{uuid.uuid4().hex[:8]}"
            print("已清空当前会话上下文。")
            continue
        await _run_once(
            query, tenant_id=tenant_id, user_id=user_id, roles=roles,
            gateway_url=gateway_url, checkpointer=checkpointer, thread_id=thread_id,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="MCP 管理平台 Agent CLI")
    parser.add_argument("--role", "--roles", dest="role", default="common", help="用户角色，多个用逗号分隔")
    parser.add_argument("--tenant", default="t_demo", help="租户 ID")
    parser.add_argument("--user", default="u_001", help="用户 ID")
    parser.add_argument("--gateway-url", default=None, help="覆盖 GATEWAY_MCP_URL")
    parser.add_argument("--query", default=None, help="单次执行的业务问题；省略则进入交互模式")
    args = parser.parse_args()

    setup_logging(get_settings().log_level)
    roles = [r.strip() for r in args.role.split(",") if r.strip()] or ["common"]
    coro = (
        _run_once(args.query, tenant_id=args.tenant, user_id=args.user, roles=roles, gateway_url=args.gateway_url)
        if args.query
        else _run_interactive(args.tenant, args.user, roles, args.gateway_url)
    )
    asyncio.run(coro)


if __name__ == "__main__":
    main()
