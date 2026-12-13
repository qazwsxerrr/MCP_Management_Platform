"""独立控制面本地启动入口（薄封装官方 langgraph_api.cli.run_server，仅保留 Windows SelectorEventLoop 适配）。

Docker/Linux 直接运行官方命令：`langgraph dev --host 0.0.0.0 --port 8005 --no-browser --no-reload --allow-blocking`
"""

from __future__ import annotations

import argparse
import os
import sys

from langgraph_api.cli import run_server
import langgraph_cli.config
from loguru import logger

from backend.core.database import ensure_selector_event_loop_on_windows
from backend.core.logging import setup_logging
from backend.core.settings import PROJECT_ROOT, get_settings

_CONFIG_KEYS = ("env", "store", "auth", "priority", "http", "ui", "ui_config", "webhooks", "checkpointer", "disable_persistence")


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
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))
    ensure_selector_event_loop_on_windows()
    if args.gateway_mcp_url:
        os.environ["GATEWAY_MCP_URL"] = args.gateway_mcp_url.strip()
    if args.no_watch:
        os.environ["DOWNSTREAM_WATCH_ENABLED"] = "false"
    get_settings.cache_clear()

    settings = get_settings()
    setup_logging(settings.log_level)
    host, port = args.host or settings.web_api_host, args.port or settings.web_api_port
    cfg = langgraph_cli.config.validate_config_file(PROJECT_ROOT / "langgraph.json")
    extra = {"loop": "asyncio:SelectorEventLoop"} if (sys.platform == "win32" and not args.reload) else {}
    logger.info("启动独立控制面 http://{}:{} (gateway_mcp_url={})", host, port, settings.gateway_mcp_url)
    run_server(
        host=host, port=port, reload=args.reload, graphs=cfg.get("graphs", {}),
        open_browser=False, allow_blocking=True, server_level=args.server_log_level,
        **{k: cfg[k] for k in _CONFIG_KEYS if k in cfg}, **extra,
    )


if __name__ == "__main__":
    main()
