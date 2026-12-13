"""第一阶段两面职责切分与依赖边界验收测试（静态依赖、独立网关启动、双实例检索一致性与候选索引隔离）。"""

from __future__ import annotations

import ast
import asyncio
import json
import socket
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.client.transports import StreamableHttpTransport
from pgvector import Vector

from backend.control.evaluation.retrieval import (
    SNAPSHOT_PATH,
    _eval_roles_for_case,
    build_replay_identity,
)
from backend.control.onboarding import (
    build_embedding_text,
    compute_raw_schema_hash,
    compute_schema_hash,
    compute_tool_content_hash,
)
from backend.control.snapshot import (
    ISOLATED_REG_UPSERT_SQL,
    SNAP_INSERT_SQL,
    build_snapshot_params,
    clone_snapshot,
    generate_candidate_version,
)
from backend.core.database import (
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    get_runtime_state,
)
from backend.core.server_registry import get_gateway_policy_config
from backend.core.settings import PROJECT_ROOT, get_settings
from backend.gateway.app import create_gateway_mcp, get_search_tools_openai_tool
from backend.gateway.auth import issue_access_token
from backend.gateway.policy import PolicyEngine
from backend.gateway.retriever import RequestIdentity, ToolRetriever
from backend.gateway.service import GatewayService


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _extract_imports(py_file: Path) -> set[str]:
    tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found.add(alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
    return found


def _ranked_names(payload: dict[str, Any]) -> list[str]:
    items = [item for grp in (payload.get("grouped_tools") or {}).values() for item in grp]
    items.sort(key=lambda i: int(i.get("rank", 9999)))
    return [str(i["tool_name"]) for i in items]


# -------------------- 静态依赖与独立导入验证 --------------------


def test_gateway_and_core_never_import_control_plane() -> None:
    """数据面与公共基础设施禁止反向导入控制面模块，且已清理旧包目录。"""
    assert not (PROJECT_ROOT / "backend" / "api").exists()
    assert not (PROJECT_ROOT / "backend" / "eval").exists()
    assert not (PROJECT_ROOT / "backend" / "gateway" / "onboarding.py").exists()

    forbidden_prefixes = ("backend.control", "backend.api", "backend.eval", "backend.gateway.onboarding")
    for subdir in ("gateway", "core"):
        base_dir = PROJECT_ROOT / "backend" / subdir
        for py_file in sorted(base_dir.rglob("*.py")):
            imports = _extract_imports(py_file)
            bad = [imp for imp in imports if imp.startswith(forbidden_prefixes)]
            assert not bad, f"{py_file.relative_to(PROJECT_ROOT)} 反向依赖禁止模块: {bad}"

    # 网关入口不得引入建表或 YAML 服务同步写入
    gw_app_imports = _extract_imports(PROJECT_ROOT / "backend" / "gateway" / "app.py")
    assert "backend.core.schema" not in gw_app_imports
    gw_app_src = (PROJECT_ROOT / "backend" / "gateway" / "app.py").read_text(encoding="utf-8")
    assert "ensure_tables" not in gw_app_src
    assert "sync_servers_to_db" not in gw_app_src


def test_gateway_imports_cleanly_in_isolated_subprocess() -> None:
    """独立子进程导入全部数据面模块时，sys.modules 中不得出现任何控制面模块。"""
    code = (
        "import sys; "
        "import backend.gateway.app, backend.gateway.service, backend.gateway.hot_reload, "
        "backend.gateway.retriever, backend.gateway.reranker, backend.gateway.policy, "
        "backend.gateway.auth, backend.gateway.cache, backend.gateway.validator, backend.gateway.router; "
        "leaked = sorted(m for m in sys.modules if m == 'backend.control' or m.startswith('backend.control.')); "
        "assert not leaked, f'控制面模块被隐式导入: {leaked}'; "
        "print('OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert proc.stdout.strip() == "OK"


@pytest.mark.asyncio
async def test_search_tools_openai_tool_matches_live_gateway_definition() -> None:
    """评测采集复用的 search_tools 工具规范必须与网关对外暴露的真实定义完全一致。"""
    exported = get_search_tools_openai_tool()
    assert exported["type"] == "function"
    fn = exported["function"]
    mcp = create_gateway_mcp()
    live_tool = next(t for t in await mcp.list_tools() if t.name == "search_tools")
    assert fn["name"] == live_tool.name == "search_tools"
    assert fn["description"] == (live_tool.description or "")
    assert fn["parameters"] == live_tool.parameters
    assert "identity" not in fn["parameters"]["properties"]
    assert "service" not in fn["parameters"]["properties"]


# -------------------- 集成验收：独立启动、双实例一致、候选隔离 --------------------


async def _wait_uvicorn_started(
    uv_server: uvicorn.Server,
    serve_task: asyncio.Task[None],
    *,
    port: int,
    timeout_sec: float = 20.0,
) -> None:
    """带退出检测与超时的 Uvicorn 启动等待，避免启动异常时无限挂起。"""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_sec
    while not uv_server.started:
        if serve_task.done():
            exc = serve_task.exception() if not serve_task.cancelled() else RuntimeError("serve_task cancelled")
            raise RuntimeError(f"临时网关服务启动提前退出 (port={port}): {exc!r}") from exc
        if loop.time() >= deadline:
            uv_server.should_exit = True
            raise TimeoutError(f"等待临时网关服务就绪超时 (port={port}, timeout={timeout_sec}s)")
        await asyncio.sleep(0.05)


async def _stop_uvicorn_server(uv_server: uvicorn.Server, serve_task: asyncio.Task[None], *, timeout_sec: float = 10.0) -> None:
    uv_server.should_exit = True
    try:
        await asyncio.wait_for(serve_task, timeout=timeout_sec)
    except asyncio.TimeoutError:
        serve_task.cancel()
        try:
            await serve_task
        except asyncio.CancelledError:
            pass
        raise


@pytest.mark.asyncio
async def test_wait_uvicorn_started_fails_fast_on_early_exit_and_timeout() -> None:
    """验证网关启动等待逻辑在 serve 任务提前异常退出或超时时立即失败，不会无限等待。"""

    class _DummyServer:
        started = False
        should_exit = False

    async def _fail_soon() -> None:
        await asyncio.sleep(0.02)
        raise RuntimeError("bind failed")

    task = asyncio.create_task(_fail_soon())
    with pytest.raises(RuntimeError, match="启动提前退出"):
        await _wait_uvicorn_started(_DummyServer(), task, port=19999, timeout_sec=2.0)  # type: ignore[arg-type]

    async def _never_start() -> None:
        await asyncio.sleep(5.0)

    dummy = _DummyServer()
    slow_task = asyncio.create_task(_never_start())
    try:
        with pytest.raises(TimeoutError, match="就绪超时"):
            await _wait_uvicorn_started(dummy, slow_task, port=19999, timeout_sec=0.15)  # type: ignore[arg-type]
        assert dummy.should_exit is True
    finally:
        slow_task.cancel()
        try:
            await slow_task
        except asyncio.CancelledError:
            pass


@pytest.mark.integration
@pytest.mark.asyncio
async def test_standalone_gateway_starts_without_db_writes_and_exposes_three_tools() -> None:
    """验收项 1：独立启动网关不改 mcp_server、不建表，且 tools/list 仅暴露三个固定工具。"""
    settings = get_settings()
    pool = await create_pg_pool(settings)
    try:
        async with pool.connection() as conn:
            before_rows = await (
                await conn.execute("SELECT server_name, updated_at FROM mcp_server ORDER BY server_name;")
            ).fetchall()

        port = _free_port()
        mcp_app = create_gateway_mcp().http_app(path="/mcp", stateless_http=True)
        uv_server = uvicorn.Server(uvicorn.Config(mcp_app, host="127.0.0.1", port=port, log_level="error"))
        serve_task = asyncio.create_task(uv_server.serve())
        try:
            await _wait_uvicorn_started(uv_server, serve_task, port=port)

            async with httpx.AsyncClient(timeout=10.0) as http:
                health = await http.get(f"http://127.0.0.1:{port}/health")
                assert health.status_code == 200
                assert health.json()["dependencies"] == {"postgres": True, "redis": True}

            token = issue_access_token(user_id="u_common", roles=["common"])
            async with Client(
                StreamableHttpTransport(
                    url=f"http://127.0.0.1:{port}/mcp",
                    headers={"X-Trace-Id": f"tr_standalone_{uuid.uuid4().hex[:8]}"},
                ),
                auth=BearerAuth(token),
                timeout=20.0,
            ) as client:
                tools = await client.list_tools()
                assert {t.name for t in tools} == {"search_tools", "describe_tool", "call_tool"}
        finally:
            await _stop_uvicorn_server(uv_server, serve_task)

        async with pool.connection() as conn:
            after_rows = await (
                await conn.execute("SELECT server_name, updated_at FROM mcp_server ORDER BY server_name;")
            ).fetchall()
        assert after_rows == before_rows, "独立启动网关不得写回 mcp_server 表"
    finally:
        await pool.close()


class _SharedRealEmbeddings:
    """透传真实 OpenAIEmbeddings，对同一文本复用首次真实返回的向量以消除远程 GPU 推理微小浮点抖动。"""

    def __init__(self, real_embeddings: Any) -> None:
        self._real = real_embeddings
        self._cache: dict[str, list[float]] = {}

    async def aembed_query(self, text: str) -> list[float]:
        if text not in self._cache:
            self._cache[text] = await self._real.aembed_query(text)
        return self._cache[text]


class _SharedRealReranker:
    """透传真实 RerankerClient，对完全相同的 (query, docs) 复用首次真实打分（输入稍有不同即真实重算）。"""

    def __init__(self, real_reranker: Any) -> None:
        self._real = real_reranker
        self._cache: dict[tuple[str, tuple[str, ...]], list[float]] = {}

    async def rerank(self, query: str, documents: list[str], *, top_n: int | None = None) -> list[float]:
        key = (query, tuple(documents))
        if key not in self._cache:
            self._cache[key] = await self._real.rerank(query, documents, top_n=top_n)
        return list(self._cache[key])

    async def aclose(self) -> None:
        await self._real.aclose()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_online_and_control_replay_retrievers_match_on_published_index() -> None:
    """验收项 2：同一已发布内容、与真实 Replay 一致的身份规则及真实检索入参在关闭缓存时，两实例候选、排序与可见性完全一致。"""
    assert SNAPSHOT_PATH.exists(), f"缺少真实入参快照: {SNAPSHOT_PATH}"
    snapshot_doc = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
    cases = snapshot_doc["cases"]
    # 覆盖全部 4 类真实用例（含非 common 角色正例、权限负例、跨租户负例与域外例）
    sample_cases = [
        next(c for c in cases if c["kind"] == "positive" and c.get("search_args", {}).get("task")),
        next(
            c
            for c in cases
            if c["kind"] == "positive"
            and c.get("roles") != ["common"]
            and c.get("search_args", {}).get("task")
        ),
        next(c for c in cases if c["kind"] == "permission" and c.get("search_args", {}).get("task")),
        next(c for c in cases if c["kind"] == "tenant" and c.get("search_args", {}).get("task")),
        next(c for c in cases if c["kind"] == "out_of_scope" and c.get("search_args", {}).get("task")),
    ]

    # 核对真实 Replay 身份映射规则：正例/域外例统一用 admin 评测全量启用工具，permission/tenant 保留用例角色与租户
    assert _eval_roles_for_case(sample_cases[0]) == ("admin",)
    assert _eval_roles_for_case(sample_cases[1]) == ("admin",)
    assert _eval_roles_for_case(sample_cases[2]) == tuple(sample_cases[2]["roles"])
    assert _eval_roles_for_case(sample_cases[3]) == tuple(sample_cases[3]["roles"])
    assert build_replay_identity(sample_cases[3], trace_id="tr_chk").tenant_id == sample_cases[3]["tenant_id"]

    settings = get_settings()
    policy_cfg = get_gateway_policy_config()

    real_embeddings = create_embeddings(settings)
    real_reranker = create_reranker(settings)
    shared_embeddings = _SharedRealEmbeddings(real_embeddings)
    shared_reranker = _SharedRealReranker(real_reranker)

    # 实例 B：数据面独立连接池与 ToolRetriever（线上正式路径）
    pool_dp = await create_pg_pool(settings, min_size=1, max_size=4)
    redis_dp = await create_redis_client(settings)
    pe_dp = PolicyEngine(pool_dp, redis_dp)
    retriever_dp = ToolRetriever(pool_dp, redis_dp, shared_embeddings, shared_reranker, policy_cfg, pe_dp)  # type: ignore[arg-type]

    # 实例 A：控制面回放独立连接池与 ToolRetriever（显式指定正式版本、关闭缓存）
    pool_cp = await create_pg_pool(settings, min_size=1, max_size=4)
    redis_cp = await create_redis_client(settings)
    pe_cp = PolicyEngine(pool_cp, redis_cp)
    retriever_cp = ToolRetriever(pool_cp, redis_cp, shared_embeddings, shared_reranker, policy_cfg, pe_cp)  # type: ignore[arg-type]

    try:
        active_ver = (await get_runtime_state(pool_dp, redis_dp)).active_index_version
        for case in sample_cases:
            sargs = case["search_args"]
            ident = build_replay_identity(case, trace_id=f"tr_parity_{uuid.uuid4().hex[:8]}")

            perms_dp = await pe_dp.resolve_permissions(
                user_id=ident.user_id, roles=ident.user_roles, tenant_id=ident.tenant_id
            )
            perms_cp = await pe_cp.resolve_permissions_for_snapshot(
                index_version=active_ver, user_id=ident.user_id, roles=ident.user_roles, tenant_id=ident.tenant_id
            )
            assert perms_dp.visible_tools == perms_cp.visible_tools

            res_dp = await retriever_dp.search_tools(
                task=sargs.get("task") or "",
                entity=sargs.get("entity") or "",
                action=sargs.get("action") or "any",
                category=sargs.get("category"),
                identity=ident,
                use_cache=False,
                index_version=None,
            )
            res_cp = await retriever_cp.search_tools(
                task=sargs.get("task") or "",
                entity=sargs.get("entity") or "",
                action=sargs.get("action") or "any",
                category=sargs.get("category"),
                identity=ident,
                use_cache=False,
                index_version=active_ver,
            )
            assert res_dp.payload == res_cp.payload
            assert _ranked_names(res_dp.payload) == _ranked_names(res_cp.payload)
    finally:
        await shared_reranker.aclose()
        await redis_cp.aclose()
        await pool_cp.close()
        await redis_dp.aclose()
        await pool_dp.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_candidate_snapshot_tool_is_isolated_from_online_gateway() -> None:
    """验收项 3：新增工具只进影子候选版本后，线上 search/describe/call 均不可见不可访问，控制面回放按候选授权可检索。"""
    settings = get_settings()
    policy_cfg = get_gateway_policy_config()
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    reranker = create_reranker(settings)
    embeddings = create_embeddings(settings)
    pe = PolicyEngine(pool, redis_client)
    dp_service = GatewayService(
        pool=pool,
        redis_client=redis_client,
        embeddings=embeddings,
        reranker=reranker,
        policy=policy_cfg,
        policy_engine=pe,
    )
    cp_retriever = ToolRetriever(pool, redis_client, embeddings, reranker, policy_cfg, PolicyEngine(pool, redis_client))

    shadow_tool = f"quantum_isotope_verify_{uuid.uuid4().hex[:6]}"
    cand_ver = generate_candidate_version("cand_iso")
    schema = {
        "type": "object",
        "properties": {"sample_code": {"type": "string", "description": "同位素核素样本编号"}},
        "required": ["sample_code"],
    }
    desc = "按同位素核素样本编号校验量子光谱检测报告真伪，适合实验室核素溯源复核。"
    emb_text = build_embedding_text(shadow_tool, "knowledge", desc, schema, policy_cfg.stripped_fields)
    chash = compute_tool_content_hash(emb_text, settings.embedding_model)
    shash = compute_schema_hash(schema, policy_cfg.stripped_fields)

    try:
        active_ver = (await get_runtime_state(pool, redis_client)).active_index_version
        vec = Vector(await embeddings.aembed_query(emb_text))
        row = {
            "tool_name": shadow_tool,
            "server_name": "mock_fleet",
            "category": "knowledge",
            "require_approval": False,
            "description": desc,
            "description_override": None,
            "effective_description": desc,
            "raw_description": desc,
            "raw_schema_hash": compute_raw_schema_hash(schema),
            "input_schema": schema,
            "schema_hash": shash,
            "schema_version": f"v1_{shash[:8]}",
            "examples": [],
            "constraints": [],
            "cacheable": False,
            "cache_ttl_sec": 0,
            "cache_entity_type": None,
            "cache_entity_arg": None,
            "cache_scope": "private",
            "is_enabled": True,
            "target_roles": ["common", "admin"],
            "change_type": "added",
            "content_hash": chash,
            "embedding": vec,
        }
        async with pool.connection() as conn:
            async with conn.transaction():
                await clone_snapshot(conn, src_version=active_ver, dst_version=cand_ver, exclude_tools=[shadow_tool])
                params = build_snapshot_params(cand_ver, row, settings.embedding_model)
                await conn.execute(SNAP_INSERT_SQL, params)
                await conn.execute(ISOLATED_REG_UPSERT_SQL, params)

        ident_common = RequestIdentity(user_id="u_common", user_roles=("common",), trace_id=f"tr_iso_c_{uuid.uuid4().hex[:6]}")
        ident_analyst = RequestIdentity(user_id="u_analyst", user_roles=("analyst",), trace_id=f"tr_iso_a_{uuid.uuid4().hex[:6]}")

        # 线上 search 不返回候选工具
        online_search = await dp_service.handle_search_tools(
            task="校验同位素核素样本的量子光谱检测报告真伪",
            entity="同位素样本报告",
            action="read",
            identity=ident_common,
        )
        assert shadow_tool not in _ranked_names(online_search)

        # 线上 describe 与 call 均不能访问候选工具（PublishedConfigView 不装载待发候选 -> 完全不可见）
        online_desc = await dp_service.handle_describe_tool(tool_name=shadow_tool, identity=ident_common)
        assert online_desc["ok"] is False
        assert online_desc["error_type"] == "not_found"

        online_call = await dp_service.handle_call_tool(
            tool_name=shadow_tool,
            args={"sample_code": "ISO-42"},
            identity=ident_common,
        )
        assert online_call["ok"] is False
        assert online_call["error_type"] == "not_found"

        # 控制面回放按候选授权可检索（common 可见，analyst 不可见）
        shadow_common = await cp_retriever.search_tools(
            task="校验同位素核素样本的量子光谱检测报告真伪",
            entity="同位素样本报告",
            action="read",
            identity=ident_common,
            use_cache=False,
            index_version=cand_ver,
        )
        assert shadow_tool in _ranked_names(shadow_common.payload)

        shadow_analyst = await cp_retriever.search_tools(
            task="校验同位素核素样本的量子光谱检测报告真伪",
            entity="同位素样本报告",
            action="read",
            identity=ident_analyst,
            use_cache=False,
            index_version=cand_ver,
        )
        assert shadow_tool not in _ranked_names(shadow_analyst.payload)
    finally:
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (cand_ver,))
                await conn.execute("DELETE FROM tool_registry WHERE tool_name = %s;", (shadow_tool,))
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()
