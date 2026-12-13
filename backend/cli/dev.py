"""独立控制面本地启动入口（直接调用官方 langgraph_cli.cli.dev，仅保留 Windows SelectorEventLoop 适配）。

Docker/Linux 直接运行官方命令：`langgraph dev --host 0.0.0.0 --port 8005 --no-browser --no-reload --allow-blocking`
"""

from __future__ import annotations

import argparse
from functools import partial
import os
import sys

import langgraph_cli.cli
from loguru import logger

from backend.core.database import ensure_selector_event_loop_on_windows
from backend.core.logging import setup_logging
from backend.core.settings import PROJECT_ROOT, get_settings


def main() -> None:
    parser = argparse.ArgumentParser(description="独立启动 MCP 管理平台控制面")
    parser.add_argument("--host", default=None)
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--gateway-mcp-url", default=None)
    parser.add_argument("--no-watch", action="store_true")
    parser.add_argument("--reload", action="store_true")
    parser.add_argument("--server-log-level", default="WARNING")
    args = parser.parse_args()

    os.chdir(PROJECT_ROOT)
    ensure_selector_event_loop_on_windows()
    if args.gateway_mcp_url:
        os.environ["GATEWAY_MCP_URL"] = args.gateway_mcp_url.strip()
    if args.no_watch:
        os.environ["DOWNSTREAM_WATCH_ENABLED"] = "false"
    get_settings.cache_clear()

    settings = get_settings()
    setup_logging(settings.log_level)
    host, port = args.host or settings.web_api_host, args.port or settings.web_api_port
    cli_args = [
        "--host", host, "--port", str(port), "--config", str(PROJECT_ROOT / "langgraph.json"),
        "--no-browser", "--allow-blocking", "--server-log-level", args.server_log_level,
        *([] if args.reload else ["--no-reload"]),
    ]
    logger.info("启动独立控制面 http://{}:{} (gateway_mcp_url={})", host, port, settings.gateway_mcp_url)
    # Windows 非 reload 模式 Uvicorn 默认硬编码 ProactorEventLoop 与 psycopg3 冲突，注入 SelectorEventLoop
    lg_api_cli, orig_run = None, None
    if sys.platform == "win32" and not args.reload:
        import langgraph_api.cli as lg_api_cli
        orig_run = lg_api_cli.run_server
        lg_api_cli.run_server = partial(orig_run, loop="asyncio:SelectorEventLoop")  # type: ignore[assignment]
    try:
        langgraph_cli.cli.dev.main(args=cli_args, standalone_mode=False)
    finally:
        if lg_api_cli is not None and orig_run is not None:
            lg_api_cli.run_server = orig_run


if __name__ == "__main__":
    main()
