"""pytest 共享配置：Windows SelectorEventLoop 适配与 Mock/Gateway 测试服务生命周期管理。"""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path
from typing import Iterator

import httpx
import pytest

from backend.control.release_store import (
    build_retrieval_config_snapshot,
    complete_release_sync,
    compute_eval_cases_hash,
    create_release_batch,
    find_release_by_candidate,
    generate_eval_run_id,
    get_formal_baseline,
    merge_eval_cases,
    save_eval_run,
)
from backend.core.database import ensure_selector_event_loop_on_windows
from backend.core.settings import get_settings
from backend.gateway.auth import ensure_dev_keypair

PROJECT_ROOT = Path(__file__).resolve().parent.parent

ensure_selector_event_loop_on_windows()


async def grant_test_release_pass(
    pool,
    *,
    base_version: str,
    candidate_version: str,
    server_name: str = "mock_fleet",
    eval_cases: list[dict] | None = None,
) -> dict[str, str | None]:
    """为隔离集成测试准备符合 04 门禁契约的正式基线 + Release 批次 + 完整 PASS 评测记录（并返回清理句柄）。"""
    created_baseline_ver: str | None = None
    created_baseline_eval_id: str | None = None
    existing_base = await get_formal_baseline(pool, base_version, include_results=False)
    cfg = build_retrieval_config_snapshot()
    if existing_base is None:
        base_cases = [
            {"id": "t:pos1", "kind": "positive", "query": "查询订单详情", "tenant_id": "t_demo", "roles": ["admin"], "expected_tools": ["order_get"], "search_args": {"task": "查询订单详情", "entity": "订单", "action": "read", "category": None}},
            {"id": "t:perm1", "kind": "permission", "query": "重启服务", "tenant_id": "t_demo", "roles": ["common"], "expected_tools": [], "forbidden_tools": ["ops_restart"], "search_args": {"task": "重启服务", "entity": "服务", "action": "write", "category": None}},
        ]
        created_baseline_eval_id = generate_eval_run_id("tbase")
        await save_eval_run(
            pool,
            eval_run={
                "eval_run_id": created_baseline_eval_id,
                "release_id": None,
                "run_kind": "formal_baseline",
                "index_version": base_version,
                "baseline_version": None,
                "baseline_eval_run_id": None,
                "is_release_eligible": False,
                "retrieval_config": cfg,
                "eval_cases_hash": compute_eval_cases_hash(base_cases),
                "eval_cases": base_cases,
                "summary": {"cases": 2, "positive_cases": 1, "executed_positive_cases": 1, "recall_at_k": 1.0, "mrr": 1.0, "access_leaks": 0, "permission_cases_executed": 1, "access_cases_executed": 1, "access_cases_errored": 0, "access_zero_leak_verified": True},
                "gate": {"decision": "BASELINE", "passed": True, "reasons": []},
                "results": [],
            },
            bind_formal_version=base_version,
        )
        created_baseline_ver = base_version
        existing_base = await get_formal_baseline(pool, base_version, include_results=False)
    assert existing_base is not None

    batch = await find_release_by_candidate(pool, candidate_version)
    created_batch_id: str | None = None
    if batch is None:
        batch = await create_release_batch(pool, server_name=server_name, base_version=base_version, operator="pytest")
        created_batch_id = str(batch["release_id"])
        await complete_release_sync(
            pool,
            release_id=created_batch_id,
            summary={"candidate_version": candidate_version, "server_name": server_name, "generated_eval_cases": eval_cases or []},
        )
        batch = await find_release_by_candidate(pool, candidate_version)
    assert batch is not None

    merged = merge_eval_cases(existing_base.get("eval_cases") or (), batch.get("eval_cases") or ())
    eval_run_id = generate_eval_run_id("tpass")
    await save_eval_run(
        pool,
        eval_run={
            "eval_run_id": eval_run_id,
            "release_id": batch["release_id"],
            "run_kind": "candidate_gate",
            "index_version": candidate_version,
            "baseline_version": base_version,
            "baseline_eval_run_id": existing_base["eval_run_id"],
            "is_release_eligible": True,
            "retrieval_config": cfg,
            "eval_cases_hash": compute_eval_cases_hash(merged),
            "eval_cases": merged,
            "summary": {"cases": len(merged), "recall_at_k": 1.0, "mrr": 1.0, "access_leaks": 0, "permission_cases_executed": 1, "access_cases_executed": 1, "access_cases_errored": 0, "access_zero_leak_verified": True},
            "gate": {"decision": "PASS", "passed": True, "reasons": []},
            "results": [],
        },
    )
    return {
        "release_id": str(batch["release_id"]),
        "eval_run_id": eval_run_id,
        "created_batch_id": created_batch_id,
        "created_baseline_ver": created_baseline_ver,
        "created_baseline_eval_id": created_baseline_eval_id,
    }


async def cleanup_test_release_records(pool, handles: list[dict[str, str | None]]) -> None:
    """清理测试期间创建的临时 Release 批次与临时测试基线绑定。"""
    async with pool.connection() as conn:
        async with conn.transaction():
            for h in reversed(handles):
                if h.get("created_baseline_ver") and h.get("created_baseline_eval_id"):
                    await conn.execute(
                        "UPDATE published_index_version SET baseline_eval_run_id = NULL WHERE index_version = %s AND baseline_eval_run_id = %s;",
                        (h["created_baseline_ver"], h["created_baseline_eval_id"]),
                    )
                    await conn.execute("DELETE FROM release_eval_run WHERE eval_run_id = %s;", (h["created_baseline_eval_id"],))
                if h.get("release_id"):
                    await conn.execute("DELETE FROM release_batch WHERE release_id = %s;", (h["release_id"],))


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
