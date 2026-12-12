"""MCP 管理平台一键启动入口（2 端口架构：统一平台 :8000 + 下游 Mock MCP :8002）。

默认启动：
    .venv\\Scripts\\python.exe -m backend.cli.dev

统一平台端口（默认 http://127.0.0.1:8000）由官方 langgraph_api + FastMCP.http_app + Starlette StaticFiles 原生组合承载：
    - 前端工作台：/、/governance、/chat、/tools、/snapshots、/logs、/assets/*
    - 控制面与追踪：/api/*
    - 对话运行时：/threads/*、/runs/*、/assistants/*、/ok、/docs
    - 无状态 MCP 网关：/mcp、/health、/v1/servers

下游被测 Mock MCP 保持独立进程与端口（默认 http://127.0.0.1:8002/mcp），严守真实 MCP 协议调用边界。
"""

from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
from dotenv import dotenv_values
from langgraph_api.cli import run_server
import langgraph_cli.config
from loguru import logger

from backend.core.database import ensure_selector_event_loop_on_windows
from backend.core.logging import setup_logging
from backend.core.settings import MOCK_FIXTURES_DIR, PROJECT_ROOT, get_settings
from backend.gateway.auth import ensure_dev_keypair


def _is_port_in_use(host: str, port: int) -> bool:
    probe_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.5)
        return sock.connect_ex((probe_host, port)) == 0


def _is_http_healthy(url: str, timeout: float = 1.5) -> bool:
    try:
        with httpx.Client(timeout=timeout) as client:
            return client.get(url).status_code == 200
    except Exception:
        return False


def _start_child_mcp(
    *,
    label: str,
    cmd: list[str],
    health_url: str,
    startup_timeout: float = 25.0,
) -> subprocess.Popen[bytes] | None:
    if _is_http_healthy(health_url):
        logger.info("{} 已在运行，直接复用 ({})", label, health_url)
        return None

    logger.info("启动 {}: {}", label, " ".join(cmd))
    proc = subprocess.Popen(cmd, cwd=str(PROJECT_ROOT))
    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"{label} 启动失败并提前退出 (exit_code={proc.returncode})")
        if _is_http_healthy(health_url):
            logger.info("{} 已就绪 ({})", label, health_url)
            return proc
        time.sleep(0.25)

    _stop_child(proc, label)
    raise TimeoutError(f"等待 {label} 就绪超时 ({health_url})")


def _stop_child(proc: subprocess.Popen[bytes] | None, label: str) -> None:
    if proc is None or proc.poll() is not None:
        return
    logger.info("正在停止 {} (pid={})...", label, proc.pid)
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)


def _load_merged_env(raw_env: str | Path | dict[str, str] | None, *, gateway_mcp_url: str) -> dict[str, str]:
    merged: dict[str, str] = {}
    if isinstance(raw_env, (str, Path)):
        env_path = Path(raw_env)
        if not env_path.is_absolute():
            env_path = PROJECT_ROOT / env_path
        if env_path.exists():
            for k, v in dotenv_values(env_path).items():
                if v is not None:
                    merged[k] = v
    elif isinstance(raw_env, dict):
        merged.update({str(k): str(v) for k, v in raw_env.items()})

    # 进程显式传入的环境变量优先于 .env，确保自定义端口与网关地址一致
    for key in list(merged.keys()):
        if key in os.environ:
            merged[key] = os.environ[key]
    merged["GATEWAY_MCP_URL"] = gateway_mcp_url
    return merged


def main() -> None:
    parser = argparse.ArgumentParser(
        description="一键启动 MCP 管理平台（统一平台 :8000 + 下游 Mock MCP :8002）"
    )
    parser.add_argument("--host", default=None, help="平台监听地址（默认读取 GATEWAY_HOST，通常为 127.0.0.1）")
    parser.add_argument("--port", type=int, default=None, help="统一平台端口（默认读取 GATEWAY_PORT，通常为 8000）")
    parser.add_argument("--no-mock", action="store_true", help="不自动拉起下游 Mock MCP 舰队（:8002）")
    parser.add_argument("--mock-port", type=int, default=8002, help="下游 Mock MCP 舰队端口（默认 8002）")
    parser.add_argument(
        "--with-demo-mcp",
        action="store_true",
        help="同时拉起附加演示 MCP 服务（:8003，加载 mock_fleet/fixtures/mock_tools_additional_20.json）",
    )
    parser.add_argument("--demo-port", type=int, default=8003, help="第三方演示 MCP 端口（默认 8003）")
    parser.add_argument(
        "--reload",
        action="store_true",
        help="开启代码热重载（默认关闭，避免治理台写 mcp_servers.yaml / .cache 时中断异步任务）",
    )
    parser.add_argument(
        "--server-log-level",
        default="WARNING",
        help="LangGraph / Uvicorn 服务端日志级别（默认 WARNING）",
    )
    args = parser.parse_args()

    os.chdir(PROJECT_ROOT)
    if str(PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(PROJECT_ROOT))

    ensure_selector_event_loop_on_windows()
    settings = get_settings()
    setup_logging(settings.log_level)

    host = args.host or settings.gateway_host
    port = args.port or settings.gateway_port
    if _is_port_in_use(host, port):
        raise SystemExit(
            f"端口 {host}:{port} 已被占用，请先关闭旧服务或通过 --port 指定其他端口。"
        )

    if settings.jwt_private_key_path.strip() and settings.jwt_public_key_path.strip():
        ensure_dev_keypair(
            settings.resolve_project_path(settings.jwt_private_key_path.strip()),
            settings.resolve_project_path(settings.jwt_public_key_path.strip()),
        )

    config_path = PROJECT_ROOT / "langgraph.json"
    config_json = langgraph_cli.config.validate_config_file(config_path)

    client_host = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    gateway_mcp_url = f"http://{client_host}:{port}/mcp"
    os.environ["GATEWAY_MCP_URL"] = gateway_mcp_url
    get_settings.cache_clear()
    merged_env = _load_merged_env(config_json.get("env"), gateway_mcp_url=gateway_mcp_url)

    children: list[tuple[str, subprocess.Popen[bytes]]] = []
    try:
        if not args.no_mock:
            mock_proc = _start_child_mcp(
                label=f"下游 Mock MCP 舰队 (:{args.mock_port})",
                cmd=[
                    sys.executable,
                    "-m",
                    "mock_fleet.server",
                    "--host",
                    host,
                    "--port",
                    str(args.mock_port),
                ],
                health_url=f"http://{host}:{args.mock_port}/health",
            )
            if mock_proc is not None:
                children.append((f"Mock MCP (:{args.mock_port})", mock_proc))

        if args.with_demo_mcp:
            demo_data = MOCK_FIXTURES_DIR / "mock_tools_additional_20.json"
            demo_proc = _start_child_mcp(
                label=f"附加演示 MCP (:{args.demo_port})",
                cmd=[
                    sys.executable,
                    "-m",
                    "mock_fleet.server",
                    "--host",
                    host,
                    "--port",
                    str(args.demo_port),
                    "--data",
                    str(demo_data),
                ],
                health_url=f"http://{host}:{args.demo_port}/health",
            )
            if demo_proc is not None:
                children.append((f"附加演示 MCP (:{args.demo_port})", demo_proc))

        logger.info("=" * 68)
        logger.info("MCP 管理平台统一入口: http://{}:{}", host, port)
        logger.info("  - 前端工作台:       http://{}:{}/", host, port)
        logger.info("  - 控制面与追踪 API: http://{}:{}/api/*", host, port)
        logger.info("  - 对话运行时 API:   http://{}:{}/docs (LangGraph /threads, /runs)", host, port)
        logger.info("  - 无状态 MCP 网关:  http://{}:{}/mcp (/health, /v1/servers)", host, port)
        if not args.no_mock:
            logger.info("下游 Mock MCP 舰队:   http://{}:{}/mcp", host, args.mock_port)
        if args.with_demo_mcp:
            logger.info("第三方演示 MCP:       http://{}:{}/mcp", host, args.demo_port)
        logger.info("=" * 68)

        extra_uvicorn_kwargs: dict[str, object] = {}
        if sys.platform == "win32" and not args.reload:
            # Windows 下 psycopg 3 异步连接池强制要求 SelectorEventLoop
            extra_uvicorn_kwargs["loop"] = "asyncio:SelectorEventLoop"

        run_server(
            host=host,
            port=port,
            reload=args.reload,
            graphs=config_json.get("graphs", {}),
            open_browser=False,
            env=merged_env,
            store=config_json.get("store"),
            auth=config_json.get("auth"),
            priority=config_json.get("priority"),
            http=config_json.get("http"),
            ui=config_json.get("ui"),
            ui_config=config_json.get("ui_config"),
            webhooks=config_json.get("webhooks"),
            checkpointer=config_json.get("checkpointer"),
            disable_persistence=config_json.get("disable_persistence", False),
            allow_blocking=True,
            server_level=args.server_log_level,
            **extra_uvicorn_kwargs,
        )
    except KeyboardInterrupt:
        logger.info("收到退出信号，正在关闭服务...")
    finally:
        for label, proc in reversed(children):
            _stop_child(proc, label)


if __name__ == "__main__":
    main()
