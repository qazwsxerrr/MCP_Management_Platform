"""LangGraph Agent 命令行单次与交互测试入口。

示例：
    .venv\\Scripts\\python.exe -m agent.cli --role common --tenant t_demo --user u_001 --query "帮我查一下订单 ORD_9981 的干线物流现在到哪了"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from langchain_core.messages import BaseMessage

from agent.graph import run_agent_turn
from config.logging import setup_logging
from config.settings import get_settings


async def _run_once(
    *,
    query: str,
    tenant_id: str,
    user_id: str,
    roles: list[str],
    gateway_url: str | None,
    history: list[BaseMessage] | None = None,
) -> list[BaseMessage]:
    result = await run_agent_turn(
        query,
        tenant_id=tenant_id,
        user_id=user_id,
        roles=roles,
        gateway_url=gateway_url,
        history=history,
    )
    print(f"\n[Trace-ID] {result['trace_id']}")
    print(f"[Identity] tenant={result['tenant_id']} user={result['user_id']} roles={result['roles']}")
    print(f"[Tool Calls] {json.dumps(result['tool_calls'], ensure_ascii=False)}")
    print(f"\n[Answer]\n{result['final_answer']}\n")
    return result["messages"]


async def _run_interactive(
    *,
    tenant_id: str,
    user_id: str,
    roles: list[str],
    gateway_url: str | None,
) -> None:
    print(f"MCP Agent 交互模式已启动 (tenant={tenant_id}, user={user_id}, roles={roles})")
    print("输入业务问题按回车执行，输入 clear 清空对话上下文，输入 exit / quit 退出。")
    history: list[BaseMessage] = []
    while True:
        try:
            query = input("\n你> ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n已退出。")
            return
        if not query:
            continue
        if query.lower() in {"exit", "quit", "q"}:
            print("已退出。")
            return
        if query.lower() in {"clear", "/clear", "reset"}:
            history = []
            print("已清空当前会话上下文。")
            continue
        history = await _run_once(
            query=query,
            tenant_id=tenant_id,
            user_id=user_id,
            roles=roles,
            gateway_url=gateway_url,
            history=history,
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="MCP 管理平台 LangGraph Agent CLI")
    parser.add_argument("--role", "--roles", dest="role", default="common", help="用户角色，多个用逗号分隔")
    parser.add_argument("--tenant", default="t_demo", help="租户 ID")
    parser.add_argument("--user", default="u_001", help="用户 ID")
    parser.add_argument("--gateway-url", default=None, help="覆盖 GATEWAY_MCP_URL")
    parser.add_argument("--query", default=None, help="单次执行的业务问题；省略则进入交互模式")
    args = parser.parse_args()

    settings = get_settings()
    setup_logging(settings.log_level)
    roles = [r.strip() for r in args.role.split(",") if r.strip()] or ["common"]

    if args.query:
        asyncio.run(
            _run_once(
                query=args.query,
                tenant_id=args.tenant,
                user_id=args.user,
                roles=roles,
                gateway_url=args.gateway_url,
            )
        )
    else:
        asyncio.run(
            _run_interactive(
                tenant_id=args.tenant,
                user_id=args.user,
                roles=roles,
                gateway_url=args.gateway_url,
            )
        )


if __name__ == "__main__":
    main()
