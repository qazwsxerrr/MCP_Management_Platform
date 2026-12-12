"""pytest 共享配置：Windows SelectorEventLoop 适配与 Mock/Gateway 测试服务生命周期管理。"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator

import httpx
import pytest

from backend.core.database import ensure_selector_event_loop_on_windows
from backend.core.settings import get_settings
from backend.gateway.auth import ensure_dev_keypair

PROJECT_ROOT = Path(__file__).resolve().parent.parent

ensure_selector_event_loop_on_windows()


def _is_http_ready(url: str, timeout: float = 1.5) -> bool:
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.get(url)
            return resp.status_code == 200
    except Exception:
        return False


def _start_service_if_needed(
    *,
    module_name: str,
    health_url: str,
    startup_timeout: float = 25.0,
) -> tuple[subprocess.Popen | None, Path | None]:
    if _is_http_ready(health_url):
        return None, None

    log_dir = PROJECT_ROOT / ".cache" / "pytest_services"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{module_name}.log"
    log_file = open(log_path, "w", encoding="utf-8", errors="replace")

    proc = subprocess.Popen(
        [sys.executable, "-m", module_name],
        cwd=str(PROJECT_ROOT),
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    log_file.close()
    deadline = time.monotonic() + startup_timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            output = log_path.read_text(encoding="utf-8", errors="replace")
            raise RuntimeError(f"服务 {module_name} 启动提前退出 (code={proc.returncode}):\n{output}")
        if _is_http_ready(health_url):
            return proc, log_path
        time.sleep(0.3)

    proc.terminate()
    try:
        proc.wait(timeout=3)
    except Exception:
        proc.kill()
    output = log_path.read_text(encoding="utf-8", errors="replace")
    raise TimeoutError(f"等待服务 {module_name} 就绪超时 ({health_url}):\n{output}")


def _stop_service(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


@pytest.fixture(scope="session")
def mock_fleet_server() -> Iterator[str]:
    """确保下游 Mock MCP 服务运行在 127.0.0.1:8002/mcp。"""
    proc, _ = _start_service_if_needed(
        module_name="mock_fleet.server",
        health_url="http://127.0.0.1:8002/health",
    )
    try:
        yield "http://127.0.0.1:8002/mcp"
    finally:
        _stop_service(proc)


@pytest.fixture(scope="session")
def gateway_server(mock_fleet_server: str) -> Iterator[str]:
    """确保无状态 MCP 网关运行在 127.0.0.1:8000/mcp（依赖 Mock MCP 与 JWT 密钥已就绪）。"""
    _ = mock_fleet_server
    cfg = get_settings()
    if cfg.jwt_private_key_path.strip() and cfg.jwt_public_key_path.strip():
        ensure_dev_keypair(
            cfg.resolve_project_path(cfg.jwt_private_key_path.strip()),
            cfg.resolve_project_path(cfg.jwt_public_key_path.strip()),
        )
    proc, _ = _start_service_if_needed(
        module_name="backend.gateway.app",
        health_url="http://127.0.0.1:8000/health",
    )
    try:
        yield "http://127.0.0.1:8000/mcp"
    finally:
        _stop_service(proc)
