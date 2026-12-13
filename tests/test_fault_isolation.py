"""02 控制面故障隔离专项测试（单元 + 竞态/完整性 + 官方订阅与轮询 + 真实双进程与 Nginx Compose 隔离）。"""

from __future__ import annotations

import ast
import asyncio
from functools import partial
import inspect
import json
import subprocess
import sys
import time
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit, urlunsplit
import uuid

from fastmcp import Client, FastMCP
from fastmcp.client.auth import BearerAuth
from fastmcp.client.transports import StreamableHttpTransport
import httpx
from langgraph_sdk import get_client as get_langgraph_client
import numpy as np
from pgvector import Vector
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
import pytest
import redis.asyncio as aioredis

from backend.control.api.jobs import GovernanceJobManager, JobConflictError
from backend.control.evaluation.gate import run_release_gate
from backend.control.onboarding import build_embedding_text, compute_raw_schema_hash, compute_schema_hash, compute_tool_content_hash
from backend.control.registry import delete_tool_policy, set_tool_policy, toggle_tool_enabled
from backend.control.release import promote_index_version, rollback_index_version
from backend.control.snapshot import generate_candidate_version, persist_candidate_snapshot, stage_description_override
from backend.control.sync import DownstreamDiscoveryManager, stage_server_sync, watch_mcp_server
from backend.core.database import (
    ACTIVE_INDEX_VERSION_KEY, PERM_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY,
    RUNTIME_CHANGED_CHANNEL, RuntimeVersionState, create_embeddings, create_pg_pool,
    create_redis_client, read_runtime_state_from_pg, resync_runtime_state_to_redis, sync_runtime_state_to_redis,
)
from backend.core.schema import ensure_tables
from backend.core.server_registry import get_gateway_policy_config, resolve_transport_url
from backend.core.settings import PROJECT_ROOT, get_settings
from backend.gateway.auth import ensure_dev_keypair, issue_access_token
from backend.gateway.hot_reload import GatewayRuntimeReloader, PublishedConfigView, load_published_config_view
from backend.gateway.policy import PolicyEngine
from backend.gateway.retriever import _ToolCorpusEntry, get_synonyms_config
from conftest import free_port, start_temp_mcp, stop_subprocess, wait_http_ok
from mock_fleet.server import create_mock_mcp_server


def _gw_client(url: str, *, trace_id: str | None = None, user_id: str = "u_common", roles: list[str] | None = None) -> Client:
    tok = issue_access_token(user_id=user_id, roles=roles or ["common"])
    return Client(StreamableHttpTransport(url=url, headers={"X-Trace-Id": trace_id or f"tr_iso_{uuid.uuid4().hex[:10]}"}), auth=BearerAuth(tok), timeout=30.0)


async def _verify_mcp_three_tools(mcp_url: str, trace_id: str, *, task: str, entity: str, describe_name: str, file_path: str) -> None:
    async with _gw_client(mcp_url, trace_id=trace_id) as c:
        assert (await c.call_tool("search_tools", {"task": task, "entity": entity, "action": "read"}, raise_on_error=True)).data["empty_recall"] is False
        assert (await c.call_tool("describe_tool", {"tool_name": describe_name}, raise_on_error=True)).data["ok"] is True
        res = (await c.call_tool("call_tool", {"tool_name": "files_read_text", "args": {"path": file_path}}, raise_on_error=True)).data
        assert res["ok"] is True and res["data"]["_runtime_audit"]["meta_context"]["trace_id"] == trace_id


async def _wait_status(url: str, code: int = 200, timeout_sec: float = 45.0) -> httpx.Response:
    deadline = time.monotonic() + timeout_sec
    async with httpx.AsyncClient(timeout=5.0) as client:
        while time.monotonic() < deadline:
            try:
                if (resp := await client.get(url)).status_code == code:
                    return resp
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.3)
    raise TimeoutError(f"等待 {url} -> {code} 超时")


def _dummy_view(active: str = "v1_seed", reg: int = 1, perm: int = 1) -> PublishedConfigView:
    entry = _ToolCorpusEntry("demo_tool", "mock_fleet", "files", f"d-{active}", {"type": "object", "properties": {}}, "1.0.0", np.zeros(4, dtype=np.float32), ["demo"])
    return PublishedConfigView(
        state=RuntimeVersionState(active, None, reg, perm),
        servers={"mock_fleet": {"server_name": "mock_fleet", "is_enabled": True}},
        tools={"demo_tool": {"tool_name": "demo_tool", "category": "files", "is_published": True, "in_active_snapshot": True, "tool_enabled": True, "server_enabled": True}},
        policies=(), corpus=(entry,),
    )


# ==================== 单元测试 ====================


def test_control_plane_never_imports_or_mounts_gateway() -> None:
    for rel in ("backend/control/api/app.py", "backend/control/api/unified_app.py"):
        src = (PROJECT_ROOT / rel).read_text(encoding="utf-8")
        tree = ast.parse(src, filename=rel)
        imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        assert "backend.gateway.app" not in imports and "create_gateway_mcp" not in src and "mount_gateway" not in src


def test_downstream_discovery_never_auto_promotes() -> None:
    """验证后台下游发现（watch_mcp_server / DownstreamDiscoveryManager）仅生成待治理候选，不包含自动发布路径。"""
    src = (PROJECT_ROOT / "backend/control/sync.py").read_text(encoding="utf-8")
    tree = ast.parse(src, filename="backend/control/sync.py")
    imports = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names} | {
        n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module
    }
    assert "backend.control.release" not in imports
    assert "promote_index_version" not in src
    assert "auto_promote" not in inspect.signature(watch_mcp_server).parameters
    assert "auto_promote" not in inspect.signature(DownstreamDiscoveryManager.__init__).parameters


def test_resolve_transport_url_endpoint_overrides(monkeypatch: pytest.MonkeyPatch) -> None:
    try:
        monkeypatch.setenv("DOWNSTREAM_ENDPOINT_OVERRIDES", "")
        get_settings.cache_clear()
        assert resolve_transport_url("http://127.0.0.1:8002/mcp") == "http://127.0.0.1:8002/mcp"
        monkeypatch.setenv("DOWNSTREAM_ENDPOINT_OVERRIDES", "127.0.0.1:8002=mcp-mock-fleet:8002,localhost:8002=mcp-mock-fleet:8002,127.0.0.1:8003=mcp-demo:8003")
        get_settings.cache_clear()
        assert resolve_transport_url("http://127.0.0.1:8002/mcp") == "http://mcp-mock-fleet:8002/mcp"
        assert resolve_transport_url("http://localhost:8002/sse") == "http://mcp-mock-fleet:8002/sse"
        assert resolve_transport_url("http://127.0.0.1:8003/mcp") == "http://mcp-demo:8003/mcp"
        assert resolve_transport_url("http://127.0.0.1:9009/mcp") == "http://127.0.0.1:9009/mcp"
        assert resolve_transport_url("https://example.com/mcp") == "https://example.com/mcp"
    finally:
        monkeypatch.delenv("DOWNSTREAM_ENDPOINT_OVERRIDES", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_reloader_monotonic_and_dual_off() -> None:
    """并发乱序不覆盖、回滚生效、禁双关推送与核对。"""
    gate, calls = asyncio.Event(), 0

    async def _loader(_pool, **_kw) -> PublishedConfigView:
        nonlocal calls
        calls += 1
        if calls == 2:
            await gate.wait()
            return _dummy_view("v2_old", 11, 5)
        return (_dummy_view("v1_seed", 10, 5), None, _dummy_view("v3_new", 12, 5), _dummy_view("v1_seed", 13, 6))[calls - 1]  # type: ignore[return-value]

    rel = GatewayRuntimeReloader(pool=None, redis_client=None, policy=get_gateway_policy_config(), policy_engine=PolicyEngine(None, None), reconcile_interval_sec=0.0, enable_pubsub=False, view_loader=_loader)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="禁止同时关闭"):
        await rel.start()

    assert await rel.refresh(reason="startup") is True
    t_old = asyncio.create_task(rel.refresh(reason="notification"))
    await asyncio.sleep(0.02)
    assert await rel.refresh(reason="notification") is True and rel.current_view.state.active_index_version == "v3_new"
    gate.set()
    assert await t_old is False and rel.current_view.state.active_index_version == "v3_new"
    assert await rel.refresh(reason="notification") is True and rel.current_view.state == RuntimeVersionState("v1_seed", None, 13, 6)


@pytest.mark.parametrize("ack", [None, {"type": "message", "channel": RUNTIME_CHANGED_CHANNEL}, {"type": "subscribe", "channel": "other"}, ConnectionError("refused")])
async def test_startup_requires_redis_subscription_ack(ack) -> None:
    redis = MagicMock(spec=aioredis.Redis)
    pubsub = redis.pubsub.return_value.__aenter__.return_value
    pubsub.subscribe = AsyncMock()
    pubsub.get_message = AsyncMock(side_effect=[ack])
    loader = AsyncMock()
    reloader = GatewayRuntimeReloader(
        pool=None, redis_client=redis, policy=get_gateway_policy_config(),
        policy_engine=PolicyEngine(None, redis), view_loader=loader,
    )
    with pytest.raises(ConnectionError if isinstance(ack, ConnectionError) else RuntimeError):
        await reloader.start()
    loader.assert_not_awaited()
    assert not reloader.sync_channel_status()["healthy"]


# ==================== 集成测试 ====================


@pytest.mark.integration
@pytest.mark.asyncio
async def test_gateway_refuses_startup_when_formal_version_missing_unpublished_or_incomplete() -> None:
    """缺少正式版本、未登记正式版、空快照或 tool_count 不完整均拒绝装载；内容未变时复用语料。"""
    settings, schema = get_settings(), f"iso_empty_{uuid.uuid4().hex[:8]}"
    admin_pool, iso_pool = await create_pg_pool(settings, min_size=1, max_size=2), None
    try:
        async with admin_pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(f"CREATE SCHEMA {schema};")
        iso_pool = AsyncConnectionPool(conninfo=settings.database_url, min_size=1, max_size=2, open=False, configure=register_vector_async, kwargs={"row_factory": dict_row, "options": f"-c search_path={schema},public"})
        await iso_pool.open(wait=True)
        await ensure_tables(iso_pool, settings.embedding_dim)
        pol, syn = get_gateway_policy_config(), get_synonyms_config()

        with pytest.raises(RuntimeError, match="缺少正式版本记录"):
            await load_published_config_view(iso_pool, policy=pol, synonyms=syn)
        async with iso_pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("INSERT INTO gateway_runtime_state (id, active_index_version, registry_version, perm_version) VALUES (1, 'cand_u', 1, 1);")
        with pytest.raises(RuntimeError, match="published_index_version"):
            await load_published_config_view(iso_pool, policy=pol, synonyms=syn)
        async with iso_pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("INSERT INTO published_index_version (index_version, commit_action, tool_count) VALUES ('cand_u', 'promote', 0);")
        with pytest.raises(RuntimeError, match="无可用的已发布工具快照"):
            await load_published_config_view(iso_pool, policy=pol, synonyms=syn)

        zvec = Vector([0.0] * settings.embedding_dim)
        async with iso_pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled) VALUES ('s1', 's1', 'streamable-http', 'http://127.0.0.1:8002/mcp', TRUE);")
                await conn.execute("INSERT INTO tool_registry (tool_name, server_name, category, description, input_schema, is_published, is_enabled, content_hash, embedding) VALUES ('t1', 's1', 'files', 'demo', '{}'::jsonb, TRUE, TRUE, 'h1', %s);", (zvec,))
                await conn.execute("INSERT INTO tool_index_snapshot (index_version, tool_name, server_name, category, description, effective_description, input_schema, schema_hash, schema_version, is_enabled, change_type, embedding_model, content_hash, embedding) VALUES ('cand_u', 't1', 's1', 'files', 'demo', 'demo', '{}'::jsonb, 'sh1', 'v1', TRUE, 'unchanged', 'm', 'h1', %s);", (zvec,))
                await conn.execute("UPDATE published_index_version SET tool_count = 2 WHERE index_version = 'cand_u';")
        with pytest.raises(RuntimeError, match="快照完整性校验失败"):
            await load_published_config_view(iso_pool, policy=pol, synonyms=syn)
        async with iso_pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE published_index_version SET tool_count = 1 WHERE index_version = 'cand_u';")
        reloader = GatewayRuntimeReloader(
            pool=iso_pool, redis_client=None, policy=pol, policy_engine=PolicyEngine(iso_pool, None), synonyms=syn
        )
        await reloader.refresh(reason="startup")
        original = reloader.current_view
        await reloader.refresh(reason="reconcile")
        assert reloader.current_view.corpus is original.corpus
        async with iso_pool.connection() as conn:
            await conn.execute("UPDATE mcp_server SET timeout_sec = 42 WHERE server_name = 's1';")
            await conn.execute("UPDATE tool_registry SET require_approval = TRUE WHERE tool_name = 't1';")
            await conn.execute("INSERT INTO policy (subject_type, subject_id, tool_name, effect) VALUES ('user', 'u_test', 't1', 'deny');")
        await reloader.refresh(reason="reconcile")
        repaired = reloader.current_view
        assert repaired.state == original.state and repaired.tools["t1"]["require_approval"]
        assert repaired.servers["s1"]["timeout_sec"] == repaired.tools["t1"]["timeout_sec"] == 42
        assert repaired.policies[0]["effect"] == "deny"
        async with iso_pool.connection() as conn:
            await conn.execute("UPDATE published_index_version SET tool_count = 2 WHERE index_version = 'cand_u';")
        with pytest.raises(RuntimeError, match="快照完整性校验失败"):
            await reloader.refresh(reason="reconcile")
        assert reloader.current_view is repaired
    finally:
        if iso_pool:
            await iso_pool.close()
        async with admin_pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE;")
        await admin_pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_redis_broadcast_not_lost_when_gateway_heals_equal_version_first() -> None:
    """网关自愈先写 V11 不广播后，控制面以相同 V11 仍能发出广播；过期 V10 仍被拒绝。"""
    parts = urlsplit(get_settings().redis_url)
    iso = aioredis.from_url(urlunsplit((parts.scheme, parts.netloc, "/1", parts.query, parts.fragment)), decode_responses=True)
    ps = iso.pubsub()
    try:
        await iso.delete(ACTIVE_INDEX_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY, PERM_VERSION_KEY)
        v11, v10 = RuntimeVersionState("v1_seed", None, 11, 5), RuntimeVersionState("v1_seed", None, 10, 5)
        await ps.subscribe(RUNTIME_CHANGED_CHANNEL)
        await asyncio.wait_for(ps.get_message(ignore_subscribe_messages=False, timeout=2.0), timeout=3.0)
        assert await sync_runtime_state_to_redis(iso, v11, event_type="gw_heal", allow_equal=True, allow_rebuild=True) is True
        assert await ps.get_message(ignore_subscribe_messages=True, timeout=0.1) is None
        assert await sync_runtime_state_to_redis(iso, v11, notify_runtime=True, event_type="ctrl_toggle") is True
        msg = await ps.get_message(ignore_subscribe_messages=True, timeout=2.0)
        assert msg and json.loads(msg["data"])["registry_version"] == 11
        assert await sync_runtime_state_to_redis(iso, v10, notify_runtime=True, event_type="stale") is False
        assert await ps.get_message(ignore_subscribe_messages=True, timeout=0.15) is None
    finally:
        await ps.unsubscribe(RUNTIME_CHANGED_CHANNEL)
        await ps.aclose()
        await iso.delete(ACTIVE_INDEX_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY, PERM_VERSION_KEY)
        await iso.aclose()


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_downstream_official_listen_notification_and_polling_paths_independently() -> None:
    """独立验证官方 Client.listen() 通知路径（60s 长轮询）、纯轮询兜底、任务互斥、缺工具识别与过期候选重生成。"""
    settings, srv = get_settings(), f"disc_{uuid.uuid4().hex[:6]}"
    t1, t2, t3 = f"disc_a_{uuid.uuid4().hex[:4]}", f"disc_b_{uuid.uuid4().hex[:4]}", f"disc_c_{uuid.uuid4().hex[:4]}"
    dmcp = FastMCP(name=srv, cache_ttl=60)

    @dmcp.tool(name=t1)
    def alpha(doc_id: str) -> dict[str, Any]:
        """按文档编号查询发现测试工具的只读元数据。"""
        return {"doc_id": doc_id}

    uv_srv, serve_task, port = await start_temp_mcp(dmcp)
    pool, redis_client, emb = await create_pg_pool(settings), await create_redis_client(settings), create_embeddings(settings)
    orig_state, jobs = await read_runtime_state_from_pg(pool), GovernanceJobManager()
    watcher = DownstreamDiscoveryManager(pool=pool, redis_client=redis_client, embeddings=emb, jobs=jobs, poll_interval_sec=60.0, server_refresh_interval_sec=0.5, server_filter=[srv])

    async def _wait_batches(n: int, timeout_sec: float = 40.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout_sec
        while time.monotonic() < deadline:
            for job in jobs.list_jobs():
                if job["status"] == "failed":
                    pytest.fail(f"{job['job_id']} 下游发现失败: {job['error']}")
            async with pool.connection() as conn:
                rows = list(await (await conn.execute("SELECT release_id, status, operator, current_candidate_version, diff_summary FROM release_batch WHERE server_name = %s ORDER BY created_at ASC;", (srv,))).fetchall())
            if len(rows) >= n and rows[-1]["status"] == "staged":
                return rows
            await asyncio.sleep(0.3)
        raise TimeoutError(f"等待 {n} 个 staged 批次超时")

    try:
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description) VALUES (%s, %s, 'streamable-http', %s, TRUE, 15.0, '发现测试');", (srv, srv, f"http://127.0.0.1:{port}/mcp"))

        # 互斥校验：手动占用 sync:{srv} 期间，watcher 不重复建批
        hold = asyncio.Event()
        mjob = jobs.start_job(job_type="sync", target=srv, runner=lambda _e: hold.wait(), exclusive_key=f"sync:{srv}")  # type: ignore[arg-type]
        with pytest.raises(JobConflictError):
            jobs.start_job(job_type="sync", target=srv, runner=lambda _e: hold.wait(), exclusive_key=f"sync:{srv}")  # type: ignore[arg-type]
        await watcher.start()
        await asyncio.sleep(1.0)
        async with pool.connection() as conn:
            assert (await (await conn.execute("SELECT COUNT(*) AS cnt FROM release_batch WHERE server_name = %s;", (srv,))).fetchone())["cnt"] == 0
        hold.set()
        await mjob.task  # type: ignore[misc]
        await watcher.stop()
        await watcher.start()

        b1 = await _wait_batches(1)
        assert b1[0]["operator"] == "downstream_watcher" and b1[0]["diff_summary"]["list_changed_supported"] is True
        assert any(j["job_type"] == "sync" and j["release_id"] == b1[0]["release_id"] for j in jobs.list_jobs())

        # 官方 Client.listen() 通知路径（60s 轮询周期远大于等待时间）
        @dmcp.tool(name=t2)
        def beta(keyword: str) -> dict[str, Any]:
            """按关键词检索动态新增的发现测试条目。"""
            return {"keyword": keyword}

        await dmcp.notify_tools_changed()
        b2 = await _wait_batches(2, timeout_sec=35.0)
        assert set(b2[1]["diff_summary"]["added_tools"]) == {t1, t2}
        assert b2[1]["diff_summary"]["synced_embedded"] == 1 and b2[1]["diff_summary"]["reused_embeddings"] == 1
        assert await read_runtime_state_from_pg(pool) == orig_state

        # 过期候选基线重生成（0 LLM / 0 Embedding 复用隔离行）
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("UPDATE release_batch SET base_version = 'stale_old_ver' WHERE server_name = %s;", (srv,))
        await watcher.stop()

        async def add_without_notification(summary):
            if summary["watch_cycle"] == 1:
                @dmcp.tool(name=t3)
                def gamma(tag: str) -> dict[str, Any]:
                    """按标签筛选纯轮询兜底发现测试记录。"""
                    return {"tag": tag}

        rebuilt, polled, unchanged = await watch_mcp_server(
            srv, poll_interval_sec=0.4, max_cycles=3, operator="poll_verify", on_staged=add_without_notification,
            pool=pool, redis_client=redis_client, embeddings=emb,
        )
        assert set(rebuilt["added_tools"]) == {t1, t2} and rebuilt["synced_embedded"] == 0 and rebuilt["reused_embeddings"] == 2
        assert polled["list_changed_notifications"] == 0 and set(polled["added_tools"]) == {t1, t2, t3}
        assert polled["synced_embedded"] == 1 and polled["reused_embeddings"] == 2
        assert unchanged["reason"] == "already_staged"

        fleet = create_mock_mcp_server()
        missing_one = "files_search"
        fleet.local_provider.remove_tool(missing_one)
        fleet_server, fleet_task, fleet_port = await start_temp_mcp(fleet)
        try:
            async with Client(f"http://127.0.0.1:{fleet_port}/mcp") as client:
                check_missing = partial(
                    stage_server_sync, "mock_fleet", operator=srv, skip_if_unchanged_or_staged=True,
                    downstream_client=client, pool=pool, redis_client=redis_client, embeddings=emb,
                )

                first = await check_missing()
                try:
                    assert first["missing_from_remote_tools"] == [missing_one] and not first["candidate_version"]
                    assert (await check_missing())["reason"] == "already_staged"
                finally:
                    async with pool.connection() as conn:
                        await conn.execute("DELETE FROM release_batch WHERE release_id = %s AND operator = %s;", (first["release_id"], srv))
        finally:
            fleet_server.should_exit = True
            await fleet_task
    finally:
        await watcher.stop()
        await jobs.shutdown()
        uv_srv.should_exit = True
        await serve_task
        async with pool.connection() as conn:
            async with conn.transaction():
                cands = [str(r["current_candidate_version"]) for r in await (await conn.execute("SELECT current_candidate_version FROM release_batch WHERE server_name = %s AND current_candidate_version IS NOT NULL;", (srv,))).fetchall()]
                await conn.execute("DELETE FROM release_batch WHERE server_name = %s;", (srv,))
                if cands:
                    await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);", (cands,))
                await conn.execute("DELETE FROM tool_registry WHERE server_name = %s;", (srv,))
                await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (srv,))
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_multi_instance_push_toggle_and_perm_under_5s_missed_notify_and_redis_heal() -> None:
    """多实例推送（启停/权限均 <5s 且权限变更复用语料）、漏通知核对追平与 Redis 缺失自愈。"""
    settings, pol = get_settings(), get_gateway_policy_config()
    p1, p2 = await create_pg_pool(settings, min_size=1, max_size=3), await create_pg_pool(settings, min_size=1, max_size=3)
    r1, r2 = await create_redis_client(settings), await create_redis_client(settings)
    parts = urlsplit(settings.redis_url)
    iso = aioredis.from_url(urlunsplit((parts.scheme, parts.netloc, "/1", parts.query, parts.fragment)), decode_responses=True)
    rel1 = GatewayRuntimeReloader(pool=p1, redis_client=r1, policy=pol, policy_engine=PolicyEngine(p1, r1), reconcile_interval_sec=30.0)
    rel2 = GatewayRuntimeReloader(pool=p2, redis_client=r2, policy=pol, policy_engine=PolicyEngine(p2, r2), reconcile_interval_sec=1.0)
    tool_name, puser, orig_en = "files_search", f"u_perm_{uuid.uuid4().hex[:6]}", None
    try:
        async with p1.connection() as conn:
            orig_en = bool((await (await conn.execute("SELECT is_enabled FROM tool_registry WHERE tool_name = %s;", (tool_name,))).fetchone())["is_enabled"])
        await rel1.start()
        await rel2.start()

        t0 = time.perf_counter()
        reg_off = (await toggle_tool_enabled(tool_name, enabled=False, pool=p1, redis_client=r1))["registry_version"]
        while time.perf_counter() - t0 < 5.0 and not (rel1.current_view.state.registry_version >= reg_off and rel2.current_view.state.registry_version >= reg_off):
            await asyncio.sleep(0.02)
        assert time.perf_counter() - t0 < 5.0 and rel1.current_view.tools[tool_name]["tool_enabled"] is False and rel2.current_view.tools[tool_name]["tool_enabled"] is False

        corpus_before = rel1.current_view.corpus
        t1 = time.perf_counter()
        pver = (await set_tool_policy(subject_type="user", subject_id=puser, tool_name="database_query_readonly", effect="allow", pool=p1, redis_client=r1))["perm_version"]
        while time.perf_counter() - t1 < 5.0 and not (rel1.current_view.state.perm_version >= pver and rel2.current_view.state.perm_version >= pver):
            await asyncio.sleep(0.02)
        assert time.perf_counter() - t1 < 5.0 and rel1.current_view.corpus is corpus_before
        assert "database_query_readonly" in rel1.policy_engine.resolve_permissions_from_published(state=rel1.current_view.state, enabled_tools=rel1.current_view.enabled_tools_for_tenant("t_demo"), policies=rel1.current_view.policies, user_id=puser, roles=("common",), tenant_id="t_demo").visible_tools

        rel2._pubsub_task.cancel()  # type: ignore[union-attr]
        await asyncio.gather(rel2._pubsub_task, return_exceptions=True)  # type: ignore[arg-type]
        reg_on = (await toggle_tool_enabled(tool_name, enabled=True, pool=p1, redis_client=r1))["registry_version"]
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and rel2.current_view.state.registry_version < reg_on:
            await asyncio.sleep(0.05)
        assert rel2.current_view.state.registry_version >= reg_on and rel2.current_view.tools[tool_name]["tool_enabled"] is True
        await rel2._start_pubsub()

        await iso.delete(ACTIVE_INDEX_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY, PERM_VERSION_KEY)
        await GatewayRuntimeReloader(pool=p1, redis_client=iso, policy=pol, policy_engine=PolicyEngine(p1, iso), reconcile_interval_sec=0.0, enable_pubsub=False).refresh(reason="reconcile", heal_redis=True)
        assert await iso.get(REGISTRY_VERSION_KEY) == str((await read_runtime_state_from_pg(p1)).registry_version)
    finally:
        await rel1.stop()
        await rel2.stop()
        await delete_tool_policy(subject_type="user", subject_id=puser, tool_name="database_query_readonly", pool=p1, redis_client=r1)
        if orig_en is not None:
            await toggle_tool_enabled(tool_name, enabled=orig_en, pool=p1, redis_client=r1)
        await iso.delete(ACTIVE_INDEX_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY, PERM_VERSION_KEY)
        await iso.aclose()
        await r1.aclose()
        await r2.aclose()
        await p1.close()
        await p2.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_real_process_fault_isolation_with_8002_mock_fleet(mock_fleet_server: str, process_spawner) -> None:
    """真实双进程故障隔离：默认自动发现 + 真实未发布候选不可见 + 治理中途强杀控制面 + 冷重启网关 + 恢复核对。"""
    _ = mock_fleet_server
    cfg = get_settings()
    if cfg.jwt_private_key_path.strip() and cfg.jwt_public_key_path.strip():
        ensure_dev_keypair(cfg.resolve_project_path(cfg.jwt_private_key_path.strip()), cfg.resolve_project_path(cfg.jwt_public_key_path.strip()))
    gw_port, ctrl_port = free_port(), free_port()
    while ctrl_port == gw_port:
        ctrl_port = free_port()
    gw_base, mcp_url, ctrl_base = f"http://127.0.0.1:{gw_port}", f"http://127.0.0.1:{gw_port}/mcp", f"http://127.0.0.1:{ctrl_port}"
    gw_cmd = [sys.executable, "-m", "backend.gateway.app", "--host", "127.0.0.1", "--port", str(gw_port), "--reconcile-interval", "2.0"]
    ctrl_cmd = [sys.executable, "-m", "backend.cli.dev", "--host", "127.0.0.1", "--port", str(ctrl_port), "--gateway-mcp-url", mcp_url]

    slow_srv, slow_entered, slow_rel = f"slow_kill_{uuid.uuid4().hex[:6]}", asyncio.Event(), asyncio.Event()
    slow_mcp = FastMCP(name=slow_srv)

    @slow_mcp.tool(name=f"{slow_srv}_probe")
    def slow_probe(item_id: str) -> dict[str, Any]:
        return {"item_id": item_id}

    orig_lt = slow_mcp.list_tools

    async def _block_lt(*a, **k):
        slow_entered.set()
        try:
            await asyncio.wait_for(slow_rel.wait(), timeout=20.0)
        except TimeoutError:
            pass
        return await orig_lt(*a, **k)

    slow_mcp.list_tools = _block_lt  # type: ignore[method-assign]
    uv_slow, slow_task, slow_port = await start_temp_mcp(slow_mcp)

    pool, redis_client = await create_pg_pool(cfg), await create_redis_client(cfg)
    unpub_tool, unpub_ver = f"unpub_cand_{uuid.uuid4().hex[:6]}", generate_candidate_version("cand_iso")
    killed_rid, orig_en = None, None
    try:
        orig_state = await read_runtime_state_from_pg(pool)
        async with pool.connection() as conn:
            orig_en = bool((await (await conn.execute("SELECT is_enabled FROM tool_registry WHERE tool_name = 'files_search';")).fetchone())["is_enabled"])
            active_rows = {str(r["tool_name"]): dict(r) for r in await (await conn.execute("SELECT * FROM tool_index_snapshot WHERE index_version = %s AND change_type <> 'disabled';", (orig_state.active_index_version,))).fetchall()}
        cs = {"type": "object", "properties": {"k": {"type": "string"}}, "required": ["k"]}
        sh = compute_schema_hash(cs, get_gateway_policy_config().stripped_fields)
        await persist_candidate_snapshot(
            pool, active_version=orig_state.active_index_version, candidate_version=unpub_ver, missing_disabled=[], active_rows=active_rows, embedding_model=cfg.embedding_model,
            changed_records=[{"tool_name": unpub_tool, "server_name": "mock_fleet", "category": "files", "require_approval": False, "description": "未发布候选", "description_override": None, "effective_description": "未发布候选", "raw_description": "未发布候选", "raw_schema_hash": compute_raw_schema_hash(cs), "input_schema": cs, "schema_hash": sh, "schema_version": f"v1_{sh[:8]}", "examples": [], "constraints": [], "cacheable": False, "cache_ttl_sec": 0, "cache_entity_type": None, "cache_entity_arg": None, "cache_scope": "private", "is_enabled": True, "target_roles": ["common", "admin"], "change_type": "added", "content_hash": compute_tool_content_hash(build_embedding_text(unpub_tool, "files", "未发布候选", cs, get_gateway_policy_config().stripped_fields), cfg.embedding_model), "embedding": Vector([0.0] * cfg.embedding_dim), "prev_live": None}],
        )
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description) VALUES (%s, %s, 'streamable-http', %s, TRUE, 30.0, '中断测试');", (slow_srv, slow_srv, f"http://127.0.0.1:{slow_port}/mcp"))
            before_servers = await (await conn.execute("SELECT server_name, updated_at FROM mcp_server ORDER BY server_name;")).fetchall()

        gw1, gw1_log = process_spawner("gw1", gw_cmd)
        await wait_http_ok([f"{gw_base}/health"], gw1, gw1_log, 30.0)
        ctrl1, ctrl1_log = process_spawner("ctrl1", ctrl_cmd)
        await wait_http_ok([f"{ctrl_base}/ok", f"{ctrl_base}/api/health"], ctrl1, ctrl1_log, 45.0)

        async with httpx.AsyncClient(timeout=15.0) as http:
            assert (await http.get(f"{ctrl_base}/api/health")).json()["downstream_watcher_running"] is True
            assert (await http.get(f"{ctrl_base}/tools")).status_code == 200 and (await http.get(f"{ctrl_base}/governance")).status_code == 200
            assert (await http.get(f"{ctrl_base}/api/system/status")).json()["dependencies"] == {"postgres": True, "redis": True, "gateway": True}
            sr = await http.post(f"{ctrl_base}/api/governance/sync", json={"server_name": slow_srv})
            if sr.status_code == 409:
                async with pool.connection() as conn:
                    killed_rid = str((await (await conn.execute("SELECT release_id FROM release_batch WHERE server_name = %s AND status = 'syncing' ORDER BY created_at DESC LIMIT 1;", (slow_srv,))).fetchone())["release_id"])
            else:
                assert sr.status_code == 202
                killed_rid = str(sr.json()["release_id"])
        await asyncio.wait_for(slow_entered.wait(), timeout=15.0)

        # 治理运行中途强杀控制面 -> 停服调用与未发布候选不可见 -> 保持停服冷重启网关
        stop_subprocess(ctrl1)
        slow_rel.set()
        async with httpx.AsyncClient(timeout=10.0) as http:
            with pytest.raises(httpx.ConnectError):
                await http.get(f"{ctrl_base}/api/system/status")
            assert (await http.get("http://127.0.0.1:8002/health")).status_code == 200
            assert (await http.get(f"{gw_base}/health")).json()["sync_channel"]["healthy"] is True
        await _verify_mcp_three_tools(mcp_url, f"tr_dn_{uuid.uuid4().hex[:8]}", task=f"获取指定网页正文 ({uuid.uuid4().hex[:6]})", entity="网页", describe_name="web_page_fetch", file_path=f"/workspace/dn_{uuid.uuid4().hex[:6]}.md")
        async with _gw_client(mcp_url) as c:
            assert (await c.call_tool("describe_tool", {"tool_name": unpub_tool}, raise_on_error=True)).data["error_type"] == "not_found"
            assert (await c.call_tool("call_tool", {"tool_name": unpub_tool, "args": {"k": "v"}}, raise_on_error=True)).data["error_type"] == "not_found"

        stop_subprocess(gw1)
        gw2, gw2_log = process_spawner("gw2", gw_cmd)
        await wait_http_ok([f"{gw_base}/health"], gw2, gw2_log, 30.0)
        tr_cold = f"tr_cold_{uuid.uuid4().hex[:8]}"
        await _verify_mcp_three_tools(mcp_url, tr_cold, task=f"检索读取本地文件 ({uuid.uuid4().hex[:6]})", entity="本地文件", describe_name="files_read_text", file_path=f"/workspace/cl_{uuid.uuid4().hex[:6]}.md")
        async with pool.connection() as conn:
            assert await (await conn.execute("SELECT server_name, updated_at FROM mcp_server ORDER BY server_name;")).fetchall() == before_servers
            async with conn.transaction():
                await conn.execute("UPDATE mcp_server SET is_enabled = FALSE WHERE server_name = %s;", (slow_srv,))
        assert await read_runtime_state_from_pg(pool) == orig_state

        ctrl2, ctrl2_log = process_spawner("ctrl2", ctrl_cmd)
        await wait_http_ok([f"{ctrl_base}/ok", f"{ctrl_base}/api/health"], ctrl2, ctrl2_log, 45.0)
        async with httpx.AsyncClient(timeout=15.0) as http:
            det = (await http.get(f"{ctrl_base}/api/releases/{killed_rid}")).json()
            assert det["interrupted_stage"] == "sync" and det["can_promote"] is False
            assert (await http.post(f"{ctrl_base}/api/releases/{killed_rid}/promote", json={})).status_code == 409
            assert (await http.get(f"{ctrl_base}/api/chat/traces/{tr_cold}")).json()["count"] >= 2
            t0 = time.perf_counter()
            reg = (await http.post(f"{ctrl_base}/api/tools/files_search/toggle", json={"enabled": False})).json()["registry_version"]
            while time.perf_counter() - t0 < 5.0 and ((await http.get(f"{gw_base}/health")).json().get("runtime_state") or {}).get("registry_version", 0) < reg:
                await asyncio.sleep(0.05)
            assert time.perf_counter() - t0 < 5.0
            async with _gw_client(mcp_url) as c:
                assert (await c.call_tool("call_tool", {"tool_name": "files_search", "args": {"directory": "/workspace", "pattern": "*.md"}})).data["error_type"] == "disabled"
    finally:
        slow_rel.set()
        uv_slow.should_exit = True
        await slow_task
        if orig_en is not None:
            await toggle_tool_enabled("files_search", enabled=orig_en, pool=pool, redis_client=redis_client)
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM release_batch WHERE server_name = %s;", (slow_srv,))
                await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (unpub_ver,))
                await conn.execute("DELETE FROM tool_registry WHERE tool_name = %s;", (unpub_tool,))
                await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (slow_srv,))
        await resync_runtime_state_to_redis(pool, redis_client)
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_compose_nginx_ingress_fault_isolation_and_convergence_slas(request: pytest.FixtureRequest, tmp_path) -> None:
    """实际部署拓扑验收：Nginx :8000 (mcp-ingress) -> mcp-gateway / mcp-control -> mcp-mock-fleet 及三项 SLA 实测。"""
    if not request.config.getoption("--run-compose-faults"):
        pytest.skip("停启服务和正式发布需显式指定 --run-compose-faults")
    services = subprocess.check_output(
        ["docker", "compose", "ps", "--status", "running", "--services"], cwd=PROJECT_ROOT, text=True, timeout=15
    )
    required = {"mcp-ingress", "mcp-gateway", "mcp-control", "mcp-mock-fleet", "mcp-redis"}
    assert required.issubset(services.splitlines()), f"Compose 隔离栈未全运行: {services}"

    base, mcp_url = "http://127.0.0.1:8000", "http://127.0.0.1:8000/mcp"
    pool, redis_client = await create_pg_pool(), await create_redis_client()
    orig_state = await read_runtime_state_from_pg(pool)
    puser = f"u_ng_{uuid.uuid4().hex[:6]}"
    stopped = restore_toggle = restore_policy = False
    cand_ver = None
    try:
        async with pool.connection() as conn:
            orig_en = bool((await (await conn.execute("SELECT is_enabled FROM tool_registry WHERE tool_name = 'files_search';")).fetchone())["is_enabled"])

        async with httpx.AsyncClient(base_url=base, timeout=30.0) as http:
            assert (await http.get("/tools")).status_code == 200 and (await http.get("/governance")).status_code == 200
            assert (await http.get("/api/health")).json()["downstream_watcher_running"] is True
            assert (await http.get("/health")).json()["sync_channel"]["healthy"] is True and (await http.get("/v1/servers")).status_code == 200
            lg = get_langgraph_client(url=base)
            tr_ag = f"tr_ng_ag_{uuid.uuid4().hex[:8]}"
            evs = [c async for c in lg.runs.stream((await lg.threads.create())["thread_id"], "mcp_agent", input={"messages": [{"role": "user", "content": "读取 https://example.org/nginx 的网页正文"}]}, config={"configurable": {"user_id": "u_common", "roles": ["common"], "trace_id": tr_ag, "require_approval": False}}, stream_mode=["messages", "updates"])]
            assert any(e.event.startswith("messages") for e in evs) and (await http.get(f"/api/chat/traces/{tr_ag}")).json()["count"] >= 2
        await _verify_mcp_three_tools(mcp_url, f"tr_ng_b_{uuid.uuid4().hex[:8]}", task=f"读取本地文本文件 ({uuid.uuid4().hex[:6]})", entity="本地文件", describe_name="files_read_text", file_path=f"/workspace/ngb_{uuid.uuid4().hex[:6]}.md")

        stopped = True
        subprocess.run(["docker", "compose", "stop", "mcp-control"], cwd=str(PROJECT_ROOT), check=True, timeout=30)
        async with httpx.AsyncClient(base_url=base, timeout=10.0) as http:
            assert (await http.get("/api/health")).status_code in {502, 503, 504} and (await http.get("/health")).status_code == 200
        await _verify_mcp_three_tools(mcp_url, f"tr_ng_d_{uuid.uuid4().hex[:8]}", task=f"获取指定网页正文 ({uuid.uuid4().hex[:6]})", entity="网页", describe_name="web_page_fetch", file_path=f"/workspace/ngd_{uuid.uuid4().hex[:6]}.md")

        subprocess.run(["docker", "compose", "restart", "mcp-gateway"], cwd=str(PROJECT_ROOT), check=True, timeout=30)
        assert (await _wait_status(f"{base}/health")).json()["sync_channel"]["healthy"] is True
        tr_cold = f"tr_ng_c_{uuid.uuid4().hex[:8]}"
        await _verify_mcp_three_tools(mcp_url, tr_cold, task=f"读取本地文本内容 ({uuid.uuid4().hex[:6]})", entity="本地文件", describe_name="files_read_text", file_path=f"/workspace/ngc_{uuid.uuid4().hex[:6]}.md")
        assert await read_runtime_state_from_pg(pool) == orig_state

        subprocess.run(["docker", "compose", "start", "mcp-control"], cwd=str(PROJECT_ROOT), check=True, timeout=30)
        stopped = False
        await _wait_status(f"{base}/ok")
        await _wait_status(f"{base}/api/health")

        async with httpx.AsyncClient(base_url=base, timeout=15.0) as http:
            assert (await http.get(f"/api/chat/traces/{tr_cold}")).json()["count"] >= 2
            restore_toggle = True
            t_tog = time.perf_counter()
            reg = (await http.post("/api/tools/files_search/toggle", json={"enabled": not orig_en})).raise_for_status().json()["registry_version"]
            while time.perf_counter() - t_tog < 5.0 and ((await http.get("/health")).json().get("runtime_state") or {}).get("registry_version", 0) < reg:
                await asyncio.sleep(0.05)
            async with _gw_client(mcp_url, roles=["admin"]) as client:
                result = (await client.call_tool("describe_tool", {"tool_name": "files_search"}, raise_on_error=True)).data
                assert result.get("error_type") == "disabled" if orig_en else result["ok"] is True
            tog_s = time.perf_counter() - t_tog
            (await http.post("/api/tools/files_search/toggle", json={"enabled": orig_en})).raise_for_status()
            restore_toggle = False
            assert tog_s < 5.0

            restore_policy = True
            t_perm = time.perf_counter()
            pv = (await set_tool_policy(subject_type="user", subject_id=puser, tool_name="database_query_readonly", effect="allow", pool=pool, redis_client=redis_client))["perm_version"]
            while time.perf_counter() - t_perm < 5.0 and ((await http.get("/health")).json().get("runtime_state") or {}).get("perm_version", 0) < pv:
                await asyncio.sleep(0.05)
            async with _gw_client(mcp_url, user_id=puser, roles=["common"]) as c:
                assert (await c.call_tool("describe_tool", {"tool_name": "database_query_readonly"}, raise_on_error=True)).data["ok"] is True
            perm_s = time.perf_counter() - t_perm
            await delete_tool_policy(subject_type="user", subject_id=puser, tool_name="database_query_readonly", pool=pool, redis_client=redis_client)
            restore_policy = False
            assert perm_s < 5.0

            marker, t_desc = f"NginxSLA_{uuid.uuid4().hex[:6]}", time.perf_counter()
            ovr = await stage_description_override("files_metadata_get", f"读取本地文件精确元信息（{marker}）", operator="compose_sla", pool=pool, redis_client=redis_client)
            cand_ver = str(ovr["candidate_version"])
            report = await run_release_gate(
                index_version=cand_ver, release_id=ovr["release_id"], pool=pool, output_path=tmp_path / "compose_gate.json"
            )
            assert report["is_release_eligible"] and report["gate"]["passed"], report["gate"]
            prom = await promote_index_version(
                cand_ver, release_id=ovr["release_id"], expected_active_version=orig_state.active_index_version,
                pool=pool, redis_client=redis_client,
            )
            while time.perf_counter() - t_desc < 120.0 and ((await http.get("/health")).json().get("runtime_state") or {}).get("registry_version", 0) < prom["registry_version"]:
                await asyncio.sleep(0.1)
            async with _gw_client(mcp_url) as c:
                assert marker in str((await c.call_tool("describe_tool", {"tool_name": "files_metadata_get"}, raise_on_error=True)).data.get("description") or "")
                sr = (await c.call_tool("search_tools", {"task": f"查询本地文件精确元信息 ({marker})", "entity": "本地文件", "action": "read"}, raise_on_error=True)).data
            desc_s = time.perf_counter() - t_desc
            print(f"[COMPOSE SLA] toggle={tog_s:.3f}s, perm={perm_s:.3f}s, desc_update={desc_s:.3f}s, eval={report['eval_run_id']}")
            assert desc_s < 120.0 and any(i["tool_name"] == "files_metadata_get" for g in sr.get("grouped_tools", {}).values() for i in g)
    finally:
        try:
            if stopped:
                subprocess.run(["docker", "compose", "start", "mcp-control"], cwd=PROJECT_ROOT, check=True, timeout=30)
            if restore_toggle:
                await toggle_tool_enabled("files_search", enabled=orig_en, pool=pool, redis_client=redis_client)
            if restore_policy:
                await delete_tool_policy(subject_type="user", subject_id=puser, tool_name="database_query_readonly", pool=pool, redis_client=redis_client)
            if cand_ver and (await read_runtime_state_from_pg(pool)).active_index_version == cand_ver:
                await rollback_index_version(
                    orig_state.active_index_version, expected_active_version=cand_ver, pool=pool, redis_client=redis_client
                )
        finally:
            await redis_client.aclose()
            await pool.close()
