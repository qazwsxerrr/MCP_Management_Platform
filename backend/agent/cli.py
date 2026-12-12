"""Agent 命令行入口（单次查询 & 基于 LangGraph InMemorySaver 的交互式多轮会话）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import uuid

from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver

from backend.agent.graph import ApprovalDecision, run_agent_turn
from backend.core.logging import setup_logging
from backend.core.settings import get_settings
from backend.gateway.auth import TEST_USER_PROFILES


def _cli_approval_handler(req: dict[str, Any]) -> ApprovalDecision:
    args = req.get("args") or {}
    print(f"\n[高危操作审批] {args.get('tool_name')} {args.get('args')}")
    try:
        ok = input("确认执行? [y/N]> ").strip().lower() in {"y", "yes"}
    except (EOFError, KeyboardInterrupt):
        ok = False
    return {"type": "approve"} if ok else {"type": "reject", "message": "用户拒绝执行。"}


async def _run_once(
    query: str,
    *,
    user_id: str,
    roles: list[str],
    access_token: str | None,
    gateway_url: str | None,
    checkpointer: BaseCheckpointSaver | None = None,
    thread_id: str | None = None,
) -> None:
    result = await run_agent_turn(
        query,
        user_id=user_id,
        roles=roles,
        access_token=access_token,
        gateway_url=gateway_url,
        checkpointer=checkpointer,
        thread_id=thread_id,
        approval_handler=_cli_approval_handler,
    )
    print(f"\n[Trace-ID] {result['trace_id']}")
    print(f"[Identity] user={result['user_id']} roles={result['roles']}")
    print(f"[Tool Calls] {json.dumps(result['tool_calls'], ensure_ascii=False)}")
    print(f"\n[Answer]\n{result['final_answer']}\n")


async def _run_interactive(
    user_id: str, roles: list[str], access_token: str | None, gateway_url: str | None
) -> None:
    print(f"MCP Agent 交互模式已启动 (user={user_id}, roles={roles})")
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
            query,
            user_id=user_id,
            roles=roles,
            access_token=access_token,
            gateway_url=gateway_url,
            checkpointer=checkpointer,
            thread_id=thread_id,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="MCP 管理平台 Agent CLI")
    parser.add_argument(
        "--profile",
        choices=sorted(TEST_USER_PROFILES),
        default="common",
        help="预设测试身份（common / analyst / admin）",
    )
    parser.add_argument("--token", default=None, help="直接传入外部 Bearer JWT（可选）")
    parser.add_argument("--gateway-url", default=None, help="覆盖 GATEWAY_MCP_URL")
    parser.add_argument("--query", default=None, help="单次执行的业务问题；省略则进入交互模式")
    args = parser.parse_args()

    setup_logging(get_settings().log_level)
    profile = TEST_USER_PROFILES[args.profile]
    user_id = str(profile["user_id"])
    roles = list(profile["roles"])
    coro = (
        _run_once(
            args.query,
            user_id=user_id,
            roles=roles,
            access_token=args.token,
            gateway_url=args.gateway_url,
        )
        if args.query
        else _run_interactive(user_id, roles, args.token, args.gateway_url)
    )
    asyncio.run(coro)


if __name__ == "__main__":
    main()
