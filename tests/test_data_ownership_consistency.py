"""第二阶段（03 数据归属与版本一致性）专项验收测试。

覆盖全部核心验收要求（严格隔离测试条件，不清空共享 Redis、不破坏现有开发库真实数据）：
1. 服务动态修改后重启，YAML 不覆盖数据库配置；日常增删改不改变 YAML；服务停用后已缓存路由/结果停止执行；
2. Redis 版本副本与 JWT 吊销键被淘汰（隔离 DB 1）时由 PostgreSQL 核实重建；Redis 连接失败真实抛异常；seed 默认拒绝覆盖既有开发库；
3. 运行配置变更（启停、审批、缓存白名单、权限）零 Embedding 重算；未发布候选工具禁止通过普通启停提前上线；
4. 候选构建后独立修改启停、权限、审批与缓存白名单，经发布与回滚后均不被历史快照覆盖；
5. search_tools / describe_tool / call_tool / approval 在同一正式版本与本地缓存命中路径上完全一致；
6. 统一正式提交机制覆盖：未发布回滚拒绝、PG 事务失败回滚、重复提交拦截、并发发布冲突、旧候选防覆盖、PG 已提交而 Redis 通知失败报告及补同步恢复；
7. 外键 ON DELETE RESTRICT、服务注销保护与已发布快照删除保护。
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import psycopg
import pytest
import redis.asyncio as aioredis
import uvicorn
from fastmcp import Client, FastMCP
from pgvector import Vector

from backend.cli.seed import seed_database
from backend.control.api.app import create_web_api_app
from backend.control.onboarding import (
    build_embedding_text,
    compute_raw_schema_hash,
    compute_schema_hash,
    compute_tool_content_hash,
)
from backend.control.registry import (
    delete_server_in_db,
    delete_tool_policy,
    set_tool_cache_config,
    set_tool_policy,
    set_tool_require_approval,
    toggle_tool_enabled,
    upsert_server_in_db,
)
from backend.control.release import (
    DuplicateCommitError,
    ReleaseConflictError,
    commit_published_version,
    promote_index_version,
    rollback_index_version,
)
from backend.control.snapshot import (
    ISOLATED_REG_UPSERT_SQL,
    SNAP_INSERT_SQL,
    build_snapshot_params,
    clone_snapshot,
    generate_candidate_version,
    persist_candidate_snapshot,
    prune_old_snapshots,
    stage_description_override,
)
from backend.control.sync import stage_server_sync
from backend.core.database import (
    ACTIVE_INDEX_VERSION_KEY,
    PERM_VERSION_KEY,
    PREV_INDEX_VERSION_KEY,
    REGISTRY_VERSION_KEY,
    PostCommitSyncError,
    RuntimeVersionState,
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    get_runtime_state,
    read_runtime_state_from_pg,
    read_runtime_state_from_redis,
    resync_runtime_state_to_redis,
    sync_runtime_state_to_redis,
)
from backend.core.server_registry import MCPServerConfig, get_gateway_policy_config, get_server_by_name
from backend.core.settings import get_settings
from backend.gateway.auth import JWT_REVOKED_PREFIX, is_jwt_revoked, revoke_jwt
from backend.gateway.policy import PolicyEngine
from backend.gateway.retriever import RequestIdentity
from backend.gateway.service import GatewayService
from conftest import cleanup_test_release_records, grant_test_release_pass


def _isolated_redis_url(base_url: str, db_index: int = 1) -> str:
    parts = urlsplit(base_url)
    return urlunsplit((parts.scheme, parts.netloc, f"/{db_index}", parts.query, parts.fragment))


def _ranked_names(payload: dict[str, Any]) -> list[str]:
    items = [item for grp in (payload.get("grouped_tools") or {}).values() for item in grp]
    items.sort(key=lambda i: int(i.get("rank", 9999)))
    return [str(i["tool_name"]) for i in items]


async def _start_temp_mcp(mcp: FastMCP) -> tuple[uvicorn.Server, asyncio.Task[None], int]:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    uv_server = uvicorn.Server(
        uvicorn.Config(mcp.http_app(path="/mcp", stateless_http=True), host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(uv_server.serve())
    deadline = asyncio.get_running_loop().time() + 15.0
    while not uv_server.started:
        if serve_task.done():
            raise RuntimeError(f"temp_mcp 启动失败: {serve_task.exception()!r}")
        if asyncio.get_running_loop().time() >= deadline:
            uv_server.should_exit = True
            raise TimeoutError("temp_mcp 启动超时")
        await asyncio.sleep(0.05)
    return uv_server, serve_task, port


async def _make_zero_cost_candidate(
    pool: Any,
    *,
    base_version: str,
    candidate_version: str,
    extra_tool: dict[str, Any] | None = None,
    override_existing: tuple[str, str] | None = None,
) -> None:
    """复用已有真实 pgvector 向量构造候选快照（零外部 Embedding 调用，用于隔离验证状态机与一致性）。"""
    async with pool.connection() as conn:
        async with conn.transaction():
            exclude: list[str] = []
            if extra_tool:
                exclude.append(str(extra_tool["tool_name"]))
            if override_existing:
                exclude.append(override_existing[0])

            await clone_snapshot(
                conn,
                src_version=base_version,
                dst_version=candidate_version,
                exclude_tools=exclude,
                base_index_version=base_version,
            )

            if override_existing:
                tname, new_desc = override_existing
                src_row = await (
                    await conn.execute(
                        "SELECT * FROM tool_index_snapshot WHERE index_version = %s AND tool_name = %s;",
                        (base_version, tname),
                    )
                ).fetchone()
                assert src_row is not None
                params = build_snapshot_params(
                    candidate_version,
                    src_row,
                    str(src_row["embedding_model"]),
                    description_override=new_desc,
                    effective_description=new_desc,
                    change_type="override_updated",
                    base_index_version=base_version,
                )
                await conn.execute(SNAP_INSERT_SQL, params)

            if extra_tool:
                sample = await (
                    await conn.execute(
                        "SELECT embedding, embedding_model FROM tool_index_snapshot WHERE index_version = %s LIMIT 1;",
                        (base_version,),
                    )
                ).fetchone()
                assert sample is not None
                schema = extra_tool["input_schema"]
                desc = extra_tool["description"]
                emb_text = build_embedding_text(extra_tool["tool_name"], extra_tool["category"], desc, schema)
                chash = compute_tool_content_hash(emb_text, str(sample["embedding_model"]))
                shash = compute_schema_hash(schema)
                row = {
                    "tool_name": extra_tool["tool_name"],
                    "server_name": extra_tool.get("server_name", "mock_fleet"),
                    "category": extra_tool["category"],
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
                    "cacheable": bool(extra_tool.get("cacheable", False)),
                    "cache_ttl_sec": int(extra_tool.get("cache_ttl_sec", 0)),
                    "cache_entity_type": None,
                    "cache_entity_arg": None,
                    "cache_scope": "private",
                    "is_enabled": True,
                    "target_roles": list(extra_tool.get("target_roles", ["common", "admin"])),
                    "change_type": "added",
                    "base_index_version": base_version,
                    "content_hash": chash,
                    "embedding": sample["embedding"],
                }
                params = build_snapshot_params(
                    candidate_version, row, str(sample["embedding_model"]), base_index_version=base_version
                )
                await conn.execute(SNAP_INSERT_SQL, params)
                await conn.execute(ISOLATED_REG_UPSERT_SQL, params)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_yaml_never_overwrites_db_on_restart_and_never_modified_by_crud() -> None:
    """验收 1 & 2：动态修改服务后重启应用，YAML 不覆盖数据库；日常服务增删改不改变 YAML；停用服务阻断缓存路由。"""
    settings = get_settings()
    yaml_path = settings.mcp_servers_config_path
    yaml_before = yaml_path.read_text(encoding="utf-8")

    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    orig_mock = await get_server_by_name(pool, "mock_fleet")
    assert orig_mock is not None
    temp_srv = f"p2_srv_{uuid.uuid4().hex[:6]}"
    temp_tool = f"p2_route_tool_{uuid.uuid4().hex[:5]}"
    cand_ver = generate_candidate_version("cand_p2_srv")
    orig_state = await read_runtime_state_from_pg(pool)

    # 临时独立下游 MCP（用于验证服务停用后结果缓存与路由同时停止执行）
    temp_mcp = FastMCP(name=temp_srv)

    @temp_mcp.tool(name=temp_tool)
    def echo_route(item: str) -> dict[str, Any]:
        """按条目名称回显临时路由验证结果。"""
        return {"item": item, "ok": True}

    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = int(s.getsockname()[1])
    uv_server = uvicorn.Server(
        uvicorn.Config(temp_mcp.http_app(path="/mcp", stateless_http=True), host="127.0.0.1", port=port, log_level="error")
    )
    serve_task = asyncio.create_task(uv_server.serve())
    deadline = asyncio.get_running_loop().time() + 15.0
    while not uv_server.started:
        if serve_task.done():
            raise RuntimeError(f"temp_mcp 启动失败: {serve_task.exception()!r}")
        if asyncio.get_running_loop().time() >= deadline:
            uv_server.should_exit = True
            raise TimeoutError("temp_mcp 启动超时")
        await asyncio.sleep(0.05)

    reranker = create_reranker(settings)
    embeddings = create_embeddings(settings)
    policy_cfg = get_gateway_policy_config()
    pe = PolicyEngine(pool, redis_client)
    gw = GatewayService(
        pool=pool,
        redis_client=redis_client,
        embeddings=embeddings,
        reranker=reranker,
        policy=policy_cfg,
        policy_engine=pe,
    )

    try:
        # 1. 动态修改 mock_fleet 描述与 timeout，并新增临时服务
        modified_desc = f"{orig_mock.description} [P2-PERSIST-{uuid.uuid4().hex[:6]}]"
        await upsert_server_in_db(
            pool,
            orig_mock.model_copy(update={"description": modified_desc, "timeout_sec": 42.0}),
            redis_client=redis_client,
        )
        await upsert_server_in_db(
            pool,
            MCPServerConfig(
                server_name=temp_srv,
                display_name="Phase2 临时路由服务",
                url=f"http://127.0.0.1:{port}/mcp",
                is_enabled=True,
                timeout_sec=15.0,
            ),
            redis_client=redis_client,
        )
        assert yaml_path.read_text(encoding="utf-8") == yaml_before, "日常服务增改绝不得写入 mcp_servers.yaml"

        # 2. 重启控制面应用（lifespan），核实数据库配置不被 YAML 覆盖
        app = create_web_api_app()
        async with app.router.lifespan_context(app):
            after_restart = await get_server_by_name(pool, "mock_fleet")
            assert after_restart is not None
            assert after_restart.description == modified_desc
            assert after_restart.timeout_sec == 42.0
            assert await get_server_by_name(pool, temp_srv) is not None

        # 3. 发布临时服务工具（开启结果缓存），首次调用写缓存 + 命中缓存；然后停用服务 -> 路由与结果缓存立即失效
        await _make_zero_cost_candidate(
            pool,
            base_version=orig_state.active_index_version,
            candidate_version=cand_ver,
            extra_tool={
                "tool_name": temp_tool,
                "server_name": temp_srv,
                "category": "knowledge",
                "description": "按条目名称回显临时路由验证结果。",
                "input_schema": {
                    "type": "object",
                    "properties": {"item": {"type": "string", "description": "条目名"}},
                    "required": ["item"],
                },
                "cacheable": True,
                "cache_ttl_sec": 60,
                "target_roles": ["common", "admin"],
            },
        )
        h_srv = await grant_test_release_pass(pool, base_version=orig_state.active_index_version, candidate_version=cand_ver, server_name=temp_srv)
        await promote_index_version(cand_ver, pool=pool, redis_client=redis_client)
        ident = RequestIdentity(user_id="u_common", user_roles=("common",), trace_id=f"tr_p2_srv_{uuid.uuid4().hex[:6]}")

        first_call = await gw.handle_call_tool(tool_name=temp_tool, args={"item": "alpha"}, identity=ident)
        assert first_call["ok"] is True
        cached_call = await gw.handle_call_tool(tool_name=temp_tool, args={"item": "alpha"}, identity=ident)
        assert cached_call["ok"] is True

        # 停用服务：已缓存元数据与结果缓存均不可继续放行
        await upsert_server_in_db(
            pool,
            MCPServerConfig(
                server_name=temp_srv,
                display_name="Phase2 临时路由服务",
                url=f"http://127.0.0.1:{port}/mcp",
                is_enabled=False,
                timeout_sec=15.0,
            ),
            redis_client=redis_client,
        )
        blocked_call = await gw.handle_call_tool(tool_name=temp_tool, args={"item": "alpha"}, identity=ident)
        assert blocked_call["ok"] is False
        assert blocked_call["error_type"] == "disabled"

        # 4. 保护验证：服务仍被已发布快照引用时，禁止注销且底层 FK ON DELETE RESTRICT 兜底
        await rollback_index_version(orig_state.active_index_version, pool=pool, redis_client=redis_client)
        with pytest.raises(ValueError, match="历史快照引用"):
            await delete_server_in_db(pool, temp_srv, redis_client=redis_client)
        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            async with pool.connection() as conn:
                await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (temp_srv,))
                await conn.commit()

        # 清理快照后再注销服务 -> 成功且 YAML 保持不变
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM published_index_version WHERE index_version = %s;", (cand_ver,))
                await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (cand_ver,))
        del_res = await delete_server_in_db(pool, temp_srv, redis_client=redis_client)
        assert del_res["deleted"] is True
        assert yaml_path.read_text(encoding="utf-8") == yaml_before
    finally:
        uv_server.should_exit = True
        await serve_task
        if (await read_runtime_state_from_pg(pool)).active_index_version != orig_state.active_index_version:
            await rollback_index_version(orig_state.active_index_version, pool=pool, redis_client=redis_client)
        await cleanup_test_release_records(pool, [h_srv] if "h_srv" in locals() else [])
        await upsert_server_in_db(pool, orig_mock, redis_client=redis_client)
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM published_index_version WHERE index_version = %s;", (cand_ver,))
                await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (cand_ver,))
                await conn.execute("DELETE FROM policy WHERE tool_name = %s;", (temp_tool,))
                await conn.execute("DELETE FROM tool_registry WHERE tool_name = %s;", (temp_tool,))
                await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (temp_srv,))
                await conn.execute(
                    "UPDATE gateway_runtime_state SET prev_index_version = %s, updated_at = NOW() WHERE id = 1;",
                    (orig_state.prev_index_version,),
                )
        await resync_runtime_state_to_redis(pool, redis_client)
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_redis_eviction_rebuilds_from_pg_while_redis_down_raises_real_error() -> None:
    """验收 3：隔离验证 Redis 副本键/JWT 吊销键被淘汰后由 PG 核实重建；Redis 故障直接抛真实异常；seed 默认拒绝覆盖。"""
    settings = get_settings()
    pool = await create_pg_pool(settings)
    # 使用独立 Redis DB 1，绝不清空或影响共享 DB 0
    iso_redis = aioredis.from_url(_isolated_redis_url(settings.redis_url, db_index=1), decode_responses=True)
    test_jti = f"tok_p2_evict_{uuid.uuid4().hex[:10]}"
    try:
        assert await iso_redis.ping()
        pg_state = await read_runtime_state_from_pg(pool)

        # 1. 模拟 Redis 全部版本副本键被 LRU 淘汰（仅删 DB 1 上的这 4 个键）
        await iso_redis.delete(
            ACTIVE_INDEX_VERSION_KEY,
            PREV_INDEX_VERSION_KEY,
            REGISTRY_VERSION_KEY,
            PERM_VERSION_KEY,
        )
        rebuilt = await get_runtime_state(pool, iso_redis)
        assert rebuilt == pg_state
        # 核实副本已在 DB 1 重建完毕
        assert await iso_redis.get(ACTIVE_INDEX_VERSION_KEY) == pg_state.active_index_version
        assert await iso_redis.get(REGISTRY_VERSION_KEY) == str(pg_state.registry_version)
        assert await iso_redis.get(PERM_VERSION_KEY) == str(pg_state.perm_version)

        # 2. 模拟 JWT 吊销键被 LRU 淘汰：不得恢复访问权限，必须查 PG jwt_revocation 继续拒绝并重建加速键
        await revoke_jwt(pool, iso_redis, test_jti, ttl_sec=180, reason="p2_eviction_test")
        assert await is_jwt_revoked(test_jti, pool=pool, redis_client=iso_redis) is True
        await iso_redis.delete(f"{JWT_REVOKED_PREFIX}{test_jti}")
        assert await iso_redis.get(f"{JWT_REVOKED_PREFIX}{test_jti}") is None
        assert await is_jwt_revoked(test_jti, pool=pool, redis_client=iso_redis) is True
        assert await iso_redis.get(f"{JWT_REVOKED_PREFIX}{test_jti}") == "1"

        # 3. 真实 Redis 连接失败必须直接抛出真实异常（绝不静默降级）
        broken_redis = aioredis.from_url("redis://127.0.0.1:1/1", decode_responses=True, socket_connect_timeout=0.5)
        try:
            with pytest.raises(aioredis.RedisError):
                await get_runtime_state(pool, broken_redis)
            with pytest.raises(aioredis.RedisError):
                await is_jwt_revoked(test_jti, pool=pool, redis_client=broken_redis)
        finally:
            await broken_redis.aclose()

        # 4. 已初始化开发库默认禁止通过 seed 重置
        with pytest.raises(RuntimeError, match="禁止通过 seed 重置已有开发数据"):
            await seed_database(allow_reset=False)
    finally:
        await iso_redis.delete(
            ACTIVE_INDEX_VERSION_KEY,
            PREV_INDEX_VERSION_KEY,
            REGISTRY_VERSION_KEY,
            PERM_VERSION_KEY,
            f"{JWT_REVOKED_PREFIX}{test_jti}",
        )
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM jwt_revocation WHERE jti = %s;", (test_jti,))
        await iso_redis.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_runtime_config_separation_across_promote_rollback_and_three_tools_consistency() -> None:
    """验收 4, 5, 6：未发布工具禁止普通启停；候选构建后独立改启停/权限/审批/缓存，发布与回滚后均不被旧快照覆盖；三工具视图一致。"""
    settings = get_settings()
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    reranker = create_reranker(settings)
    embeddings = create_embeddings(settings)
    policy_cfg = get_gateway_policy_config()
    pe = PolicyEngine(pool, redis_client)
    gw = GatewayService(
        pool=pool,
        redis_client=redis_client,
        embeddings=embeddings,
        reranker=reranker,
        policy=policy_cfg,
        policy_engine=pe,
    )

    orig_state = await read_runtime_state_from_pg(pool)
    orig_active = orig_state.active_index_version
    tool_disable = "files_search"
    tool_perm_cache = "files_read_text"
    tool_approval = "calendar_calendars_list"
    tool_desc_upd = "files_metadata_get"
    new_tool = f"p2_isolated_tool_{uuid.uuid4().hex[:6]}"
    cand_ver = generate_candidate_version("cand_p2_sep")

    # 记录原始运行配置用于结束后精确还原
    async with pool.connection() as conn:
        orig_rows = {
            r["tool_name"]: dict(r)
            for r in await (
                await conn.execute(
                    """
                    SELECT tool_name, is_enabled, require_approval, cacheable, cache_ttl_sec,
                           cache_entity_type, cache_entity_arg
                    FROM tool_registry
                    WHERE tool_name = ANY(%s::text[]);
                    """,
                    ([tool_disable, tool_perm_cache, tool_approval],),
                )
            ).fetchall()
        }

    try:
        # 1. 构建候选快照 cand_ver（包含新增隔离工具 + 修改既有工具描述）
        updated_desc = f"读取本地文件精确元信息（Phase2 一致性校验描述 {uuid.uuid4().hex[:6]}）"
        await _make_zero_cost_candidate(
            pool,
            base_version=orig_active,
            candidate_version=cand_ver,
            override_existing=(tool_desc_upd, updated_desc),
            extra_tool={
                "tool_name": new_tool,
                "server_name": "mock_fleet",
                "category": "knowledge",
                "description": "第二阶段未发布隔离测试工具。",
                "input_schema": {
                    "type": "object",
                    "properties": {"q": {"type": "string", "description": "查询词"}},
                    "required": ["q"],
                },
                "target_roles": ["common", "analyst", "admin"],
            },
        )

        # 2. 未发布工具禁止通过普通启停接口提前上线，且三工具与审批元数据均不可见
        with pytest.raises(ValueError, match="尚未正式发布"):
            await toggle_tool_enabled(new_tool, enabled=True, pool=pool, redis_client=redis_client)

        ident_common = RequestIdentity(user_id="u_common", user_roles=("common",), trace_id=f"tr_p2_c_{uuid.uuid4().hex[:6]}")
        ident_analyst = RequestIdentity(user_id="u_analyst", user_roles=("analyst",), trace_id=f"tr_p2_a_{uuid.uuid4().hex[:6]}")

        assert (await gw.handle_describe_tool(tool_name=new_tool, identity=ident_common))["error_type"] == "not_found"
        assert (await gw.handle_call_tool(tool_name=new_tool, args={"q": "x"}, identity=ident_common))["error_type"] == "not_found"
        assert new_tool not in (await gw.handle_list_approval_metadata(ident_common))

        # 3. 候选构建之后，独立变更运行配置（零 Embedding）：
        #    - 禁用 tool_disable
        #    - 收回 common 对 tool_perm_cache 的权限、授予 analyst 权限、关闭其结果缓存
        #    - 翻转 tool_approval 的审批开关
        #    - 对 new_tool 预先配置 analyst 显式 deny（验证发布时 DO NOTHING 不会把 deny 改成 allow）
        await toggle_tool_enabled(tool_disable, enabled=False, pool=pool, redis_client=redis_client)
        await delete_tool_policy(subject_type="role", subject_id="common", tool_name=tool_perm_cache, pool=pool, redis_client=redis_client)
        await set_tool_policy(subject_type="role", subject_id="analyst", tool_name=tool_perm_cache, effect="allow", pool=pool, redis_client=redis_client)
        await set_tool_cache_config(tool_perm_cache, cacheable=False, cache_ttl_sec=0, pool=pool, redis_client=redis_client)
        flipped_approval = not bool(orig_rows[tool_approval]["require_approval"])
        await set_tool_require_approval(tool_approval, require_approval=flipped_approval, pool=pool, redis_client=redis_client)
        await set_tool_policy(subject_type="role", subject_id="analyst", tool_name=new_tool, effect="deny", pool=pool, redis_client=redis_client)

        # 4. 正式发布 cand_ver
        h_rt = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_ver)
        prom = await promote_index_version(cand_ver, pool=pool, redis_client=redis_client)
        assert prom["active_index_version"] == cand_ver
        assert prom["previous_version"] == orig_active
        assert new_tool in prom["newly_enabled_tools"]
        reg_after_prom = prom["registry_version"]

        # 核实发布未覆盖任何独立运行配置与权限
        async with pool.connection() as conn:
            after_prom = {
                r["tool_name"]: dict(r)
                for r in await (
                    await conn.execute(
                        "SELECT tool_name, is_published, is_enabled, require_approval, cacheable, cache_ttl_sec "
                        "FROM tool_registry WHERE tool_name = ANY(%s::text[]);",
                        ([tool_disable, tool_perm_cache, tool_approval, new_tool],),
                    )
                ).fetchall()
            }
            analyst_deny_row = await (
                await conn.execute(
                    "SELECT effect FROM policy WHERE subject_type = 'role' AND subject_id = 'analyst' AND tool_name = %s;",
                    (new_tool,),
                )
            ).fetchone()
        assert after_prom[tool_disable]["is_enabled"] is False
        assert after_prom[tool_perm_cache]["cacheable"] is False
        assert after_prom[tool_approval]["require_approval"] is flipped_approval
        assert after_prom[new_tool]["is_published"] is True
        assert after_prom[new_tool]["is_enabled"] is True
        assert analyst_deny_row is not None and analyst_deny_row["effect"] == "deny"

        # 核实 search / describe / call / approval 一致性（含本地元数据缓存命中路径）
        perms_common = await pe.resolve_permissions(user_id="u_common", roles=("common",), tenant_id="t_demo")
        perms_analyst = await pe.resolve_permissions(user_id="u_analyst", roles=("analyst",), tenant_id="t_demo")
        assert tool_disable not in perms_common.visible_tools
        assert tool_perm_cache not in perms_common.visible_tools
        assert tool_perm_cache in perms_analyst.visible_tools
        assert new_tool in perms_common.visible_tools
        assert new_tool not in perms_analyst.visible_tools

        desc_disabled = await gw.handle_describe_tool(tool_name=tool_disable, identity=ident_common)
        assert desc_disabled["ok"] is False and desc_disabled["error_type"] == "disabled"
        call_revoked = await gw.handle_call_tool(tool_name=tool_perm_cache, args={"path": "/a.md"}, identity=ident_common)
        assert call_revoked["ok"] is False and call_revoked["error_type"] == "forbidden"

        # describe_tool（直接命中本地 PublishedConfigView 正式视图）与 search_tools 返回同一 cand_ver 的新描述，且禁用/收回权限的工具不出现
        d1, st1, _, hit1 = await gw.retriever.describe_tool(tool_name=tool_desc_upd, identity=ident_common)
        d2, st2, _, hit2 = await gw.retriever.describe_tool(tool_name=tool_desc_upd, identity=ident_common)
        assert st1 == "ok" and st2 == "ok" and hit1 is True and hit2 is True
        assert d1["description"] == updated_desc and d2["description"] == updated_desc

        search_meta = await gw.handle_search_tools(
            task="获取本地文件的精确元信息与大小修改时间",
            entity="本地文件元信息",
            action="read",
            category="files",
            identity=ident_common,
        )
        search_items = {
            item["tool_name"]: item
            for grp in (search_meta.get("grouped_tools") or {}).values()
            for item in grp
        }
        assert tool_desc_upd in search_items
        assert search_items[tool_desc_upd]["description"] == updated_desc
        assert search_items[tool_desc_upd]["schema_version"] == d1["schema_version"]
        assert tool_disable not in search_items
        assert tool_perm_cache not in search_items

        approval_meta = await gw.handle_list_approval_metadata(ident_common)
        assert approval_meta[tool_approval]["require_approval"] is flipped_approval
        assert tool_disable not in approval_meta
        assert tool_perm_cache not in approval_meta

        # 5. 回滚至 orig_active：新工具下线且授权清理，旧运行配置/禁用/权限撤销/审批/关闭缓存均严格保留，版本号单调递增
        rb = await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        assert rb["active_index_version"] == orig_active
        assert rb["registry_version"] > reg_after_prom
        assert new_tool in rb["removed_tools"]

        async with pool.connection() as conn:
            after_rb = {
                r["tool_name"]: dict(r)
                for r in await (
                    await conn.execute(
                        "SELECT tool_name, is_published, is_enabled, require_approval, cacheable "
                        "FROM tool_registry WHERE tool_name = ANY(%s::text[]);",
                        ([tool_disable, tool_perm_cache, tool_approval, new_tool],),
                    )
                ).fetchall()
            }
            new_tool_allow_cnt = (
                await (
                    await conn.execute(
                        "SELECT COUNT(*) AS cnt FROM policy WHERE subject_type = 'role' AND effect = 'allow' AND tool_name = %s;",
                        (new_tool,),
                    )
                ).fetchone()
            )["cnt"]
        assert after_rb[tool_disable]["is_enabled"] is False
        assert after_rb[tool_perm_cache]["cacheable"] is False
        assert after_rb[tool_approval]["require_approval"] is flipped_approval
        assert after_rb[new_tool]["is_published"] is False
        assert new_tool_allow_cnt == 0

        # 回滚后正式配置视图自动刷新，describe_tool 立即恢复原版描述，且新工具退出正式集合不可见、不能通过启停复活
        d3, st3, _, hit3 = await gw.retriever.describe_tool(tool_name=tool_desc_upd, identity=ident_common)
        assert st3 == "ok" and hit3 is True and d3["description"] != updated_desc
        ident_admin_rb = RequestIdentity(user_id="u_admin_rb", user_roles=("admin",), trace_id="tr_p2_rb_adm")
        _, st_new_rb, _, _ = await gw.retriever.describe_tool(tool_name=new_tool, identity=ident_admin_rb)
        assert st_new_rb == "not_found"
        with pytest.raises(ValueError, match="尚未正式发布"):
            await toggle_tool_enabled(new_tool, enabled=True, pool=pool, redis_client=redis_client)
    finally:
        if (await read_runtime_state_from_pg(pool)).active_index_version != orig_active:
            await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        await cleanup_test_release_records(pool, [h_rt] if "h_rt" in locals() else [])
        # 还原所有既有工具运行配置与策略
        if tool_disable in orig_rows:
            await toggle_tool_enabled(tool_disable, enabled=bool(orig_rows[tool_disable]["is_enabled"]), pool=pool, redis_client=redis_client)
        if tool_perm_cache in orig_rows:
            await set_tool_policy(subject_type="role", subject_id="common", tool_name=tool_perm_cache, effect="allow", pool=pool, redis_client=redis_client)
            await delete_tool_policy(subject_type="role", subject_id="analyst", tool_name=tool_perm_cache, pool=pool, redis_client=redis_client)
            await set_tool_cache_config(
                tool_perm_cache,
                cacheable=bool(orig_rows[tool_perm_cache]["cacheable"]),
                cache_ttl_sec=int(orig_rows[tool_perm_cache]["cache_ttl_sec"]),
                cache_entity_type=orig_rows[tool_perm_cache]["cache_entity_type"],
                cache_entity_arg=orig_rows[tool_perm_cache]["cache_entity_arg"],
                pool=pool,
                redis_client=redis_client,
            )
        if tool_approval in orig_rows:
            await set_tool_require_approval(
                tool_approval,
                require_approval=bool(orig_rows[tool_approval]["require_approval"]),
                pool=pool,
                redis_client=redis_client,
            )
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM published_index_version WHERE index_version = %s;", (cand_ver,))
                await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (cand_ver,))
                await conn.execute("DELETE FROM policy WHERE tool_name = %s;", (new_tool,))
                await conn.execute("DELETE FROM tool_registry WHERE tool_name = %s;", (new_tool,))
                await conn.execute(
                    "UPDATE gateway_runtime_state SET prev_index_version = %s, updated_at = NOW() WHERE id = 1;",
                    (orig_state.prev_index_version,),
                )
        await resync_runtime_state_to_redis(pool, redis_client)
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_formal_commit_concurrency_duplicate_pg_rollback_and_post_commit_redis_failure() -> None:
    """验收 7：未发布回滚拒绝、PG 事务失败回滚、重复提交、并发发布冲突、旧候选拒覆盖、PG 已提交而 Redis 通知失败与补同步恢复。"""
    settings = get_settings()
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    iso_redis = aioredis.from_url(_isolated_redis_url(settings.redis_url, db_index=1), decode_responses=True)

    orig_state = await read_runtime_state_from_pg(pool)
    orig_active = orig_state.active_index_version
    cand_a = generate_candidate_version("cand_p2_con_a")
    cand_b = generate_candidate_version("cand_p2_con_b")
    cand_unpub = generate_candidate_version("cand_p2_unpub")

    try:
        await _make_zero_cost_candidate(
            pool,
            base_version=orig_active,
            candidate_version=cand_a,
            override_existing=("files_metadata_get", "并发分支 A 描述"),
        )
        await _make_zero_cost_candidate(
            pool,
            base_version=orig_active,
            candidate_version=cand_b,
            override_existing=("files_metadata_get", "并发分支 B 描述"),
        )
        await _make_zero_cost_candidate(
            pool,
            base_version=orig_active,
            candidate_version=cand_unpub,
            override_existing=("files_metadata_get", "未发布候选描述"),
        )

        # 1. 回滚到从未发布过的候选版本 -> 拒绝
        with pytest.raises(ValueError, match="从未正式发布"):
            await rollback_index_version(cand_unpub, pool=pool, redis_client=redis_client)

        # 2. 重复提交当前正式版本 -> DuplicateCommitError
        with pytest.raises(DuplicateCommitError):
            await promote_index_version(orig_active, pool=pool, redis_client=redis_client)

        # 3. PG 事务内失败（模拟 pre_commit_check 或 SQL 异常）-> 整个事务回滚，正式版本与版本号不变
        before_fail = await read_runtime_state_from_pg(pool)

        async def _boom_check(_conn: Any, _state: Any, _target: str) -> None:
            raise RuntimeError("simulated_pg_tx_failure")

        h_unpub = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_unpub)
        with pytest.raises(RuntimeError, match="simulated_pg_tx_failure"):
            await commit_published_version(
                action="promote",
                target_version=cand_unpub,
                pre_commit_check=_boom_check,
                pool=pool,
                redis_client=redis_client,
            )
        assert await read_runtime_state_from_pg(pool) == before_fail

        # 4. 并发发布冲突：cand_a 与 cand_b 均基于 orig_active 同时提交 -> 严格 1 成功 + 1 ReleaseConflictError
        h_ca = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_a)
        h_cb = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_b)
        res_a, res_b = await asyncio.gather(
            promote_index_version(cand_a, pool=pool, redis_client=redis_client),
            promote_index_version(cand_b, pool=pool, redis_client=redis_client),
            return_exceptions=True,
        )
        successes = [r for r in (res_a, res_b) if isinstance(r, dict)]
        conflicts = [r for r in (res_a, res_b) if isinstance(r, ReleaseConflictError)]
        assert len(successes) == 1, f"期望恰好 1 个成功，实际: {(res_a, res_b)}"
        assert len(conflicts) == 1, f"期望恰好 1 个 ReleaseConflictError，实际: {(res_a, res_b)}"
        winner = successes[0]["active_index_version"]
        loser = cand_b if winner == cand_a else cand_a
        assert (await read_runtime_state_from_pg(pool)).active_index_version == winner

        # 5. 旧候选再次尝试覆盖新正式状态 -> 拒绝
        with pytest.raises(ReleaseConflictError, match="旧正式版本"):
            await promote_index_version(loser, pool=pool, redis_client=redis_client)

        # 6. PG 已提交但 Redis 通知/刷新失败 -> 显式抛 PostCommitSyncError 且 PG 已生效；补同步不递增版本
        broken_redis = aioredis.from_url("redis://127.0.0.1:1/1", decode_responses=True, socket_connect_timeout=0.5)
        try:
            with pytest.raises(PostCommitSyncError) as sync_exc_info:
                await rollback_index_version(orig_active, pool=pool, redis_client=broken_redis)
            committed = sync_exc_info.value.committed_result
            assert committed["active_index_version"] == orig_active
            pg_after_partial = await read_runtime_state_from_pg(pool)
            assert pg_after_partial.active_index_version == orig_active
            assert pg_after_partial.registry_version == committed["registry_version"]
        finally:
            await broken_redis.aclose()

        # 恢复后仅补同步（不递增 registry_version、不重新发布）
        synced_state = await resync_runtime_state_to_redis(pool, iso_redis)
        assert synced_state == pg_after_partial
        assert await iso_redis.get(ACTIVE_INDEX_VERSION_KEY) == orig_active
        assert await iso_redis.get(REGISTRY_VERSION_KEY) == str(pg_after_partial.registry_version)
        # 同步真实 DB 0 副本
        await resync_runtime_state_to_redis(pool, redis_client)

        # 7. DELETE /api/snapshots 保护当前正式版与已发布可回滚版本
        app = create_web_api_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                del_active = await client.delete(f"/api/snapshots/{orig_active}")
                assert del_active.status_code == 400
                del_published = await client.delete(f"/api/snapshots/{winner}")
                assert del_published.status_code == 400
                # 活跃发布批次引用的候选快照先受保护 (400)，释放批次引用后方可正常删除 (200)
                assert (await client.delete(f"/api/snapshots/{cand_unpub}")).status_code == 400
                await cleanup_test_release_records(pool, [h_unpub])
                del_unpub = await client.delete(f"/api/snapshots/{cand_unpub}")
                assert del_unpub.status_code == 200 and del_unpub.json()["deleted"] is True
    finally:
        if (await read_runtime_state_from_pg(pool)).active_index_version != orig_active:
            await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        await cleanup_test_release_records(pool, [h for n in ("h_unpub", "h_ca", "h_cb") if (h := locals().get(n))])
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM published_index_version WHERE index_version = ANY(%s::text[]);",
                    ([cand_a, cand_b, cand_unpub],),
                )
                await conn.execute(
                    "DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);",
                    ([cand_a, cand_b, cand_unpub],),
                )
                await conn.execute(
                    "UPDATE gateway_runtime_state SET prev_index_version = %s, updated_at = NOW() WHERE id = 1;",
                    (orig_state.prev_index_version,),
                )
        await resync_runtime_state_to_redis(pool, redis_client)
        await iso_redis.delete(
            ACTIVE_INDEX_VERSION_KEY,
            PREV_INDEX_VERSION_KEY,
            REGISTRY_VERSION_KEY,
            PERM_VERSION_KEY,
        )
        await iso_redis.aclose()
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_retired_tool_never_resurrects_and_rollback_preserves_manual_disable() -> None:
    """回归问题 1 & 2：
    1. V1(100) -> 下架工具 A 发布 V2(99) -> 基于 V2 修改其他工具发布 V3 必须保持 99（A 不复活）；
    2. 管理员禁用工具 A -> 下架 A 发布 V2 -> 回滚回 V1 时，A 回到正式集合但保持 is_enabled=False；
    3. 临时下游 MCP 下架工具后重新提供该工具，必须通过 stage_server_sync 正常生成候选（复用向量、不跳过）再经发布恢复。
    """
    settings = get_settings()
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    embeddings = create_embeddings(settings)
    reranker = create_reranker(settings)
    orig_state = await read_runtime_state_from_pg(pool)
    orig_active = orig_state.active_index_version

    target_tool = "collaboration_document_get"
    other_tool = "files_metadata_get"
    v2_ver = generate_candidate_version("cand_p2_retire_v2")
    v3_ver = generate_candidate_version("cand_p2_next_v3")
    temp_srv = f"p2_reintro_{uuid.uuid4().hex[:6]}"
    temp_tool = f"p2_reintro_tool_{uuid.uuid4().hex[:6]}"
    created_versions: list[str] = [v2_ver, v3_ver]
    uv_server: uvicorn.Server | None = None
    serve_task: asyncio.Task[None] | None = None
    orig_target_enabled: bool | None = None

    try:
        async with pool.connection() as conn:
            active_rows = {
                str(r["tool_name"]): dict(r)
                for r in await (
                    await conn.execute(
                        "SELECT * FROM tool_index_snapshot WHERE index_version = %s AND change_type <> 'disabled';",
                        (orig_active,),
                    )
                ).fetchall()
            }
            orig_row = await (
                await conn.execute(
                    "SELECT is_enabled, first_published_at FROM tool_registry WHERE tool_name = %s;",
                    (target_tool,),
                )
            ).fetchone()
            assert orig_row is not None and orig_row["first_published_at"] is not None
            orig_target_enabled = bool(orig_row["is_enabled"])
            orig_pub_count = len(active_rows)
            emb_model = str(active_rows[target_tool]["embedding_model"])

        # Step A（问题 2 前置）：管理员手动禁用 target_tool
        await toggle_tool_enabled(target_tool, enabled=False, pool=pool, redis_client=redis_client)

        # Step B（问题 1 & 2）：下架 target_tool 构建并发布 V2
        await persist_candidate_snapshot(
            pool,
            active_version=orig_active,
            candidate_version=v2_ver,
            changed_records=[],
            missing_disabled=[target_tool],
            active_rows=active_rows,
            embedding_model=emb_model,
        )
        h_v2 = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=v2_ver)
        res_v2 = await promote_index_version(v2_ver, pool=pool, redis_client=redis_client)
        assert res_v2["promoted_tools"] == orig_pub_count - 1
        assert target_tool in res_v2["removed_tools"]

        async with pool.connection() as conn:
            t_after_v2 = await (
                await conn.execute(
                    "SELECT is_published, is_enabled, first_published_at FROM tool_registry WHERE tool_name = %s;",
                    (target_tool,),
                )
            ).fetchone()
        assert t_after_v2 is not None
        assert t_after_v2["is_published"] is False
        assert t_after_v2["is_enabled"] is False
        assert t_after_v2["first_published_at"] is not None

        # 对 V2 中已下架工具执行描述重写 -> 必须拒绝（禁止悄悄复活）
        with pytest.raises(ValueError, match="已下架"):
            await stage_description_override(
                target_tool,
                "尝试改写已下架工具描述",
                base_version=v2_ver,
                pool=pool,
                redis_client=redis_client,
                embeddings=embeddings,
            )

        # Step C（问题 1 核心）：基于 V2 修改另一个工具并构建发布 V3 -> 正式工具数仍为 orig_pub_count - 1，target_tool 不得复活！
        await _make_zero_cost_candidate(
            pool,
            base_version=v2_ver,
            candidate_version=v3_ver,
            override_existing=(other_tool, "V3 修改其他工具描述，不应复活 V2 已下架工具"),
        )
        h_v3 = await grant_test_release_pass(pool, base_version=v2_ver, candidate_version=v3_ver)
        res_v3 = await promote_index_version(v3_ver, pool=pool, redis_client=redis_client)
        assert res_v3["promoted_tools"] == orig_pub_count - 1
        assert target_tool not in res_v3["newly_enabled_tools"]

        async with pool.connection() as conn:
            v3_has_target = await (
                await conn.execute(
                    "SELECT 1 FROM tool_index_snapshot WHERE index_version = %s AND tool_name = %s;",
                    (v3_ver, target_tool),
                )
            ).fetchone()
            t_after_v3 = await (
                await conn.execute(
                    "SELECT is_published, is_enabled FROM tool_registry WHERE tool_name = %s;",
                    (target_tool,),
                )
            ).fetchone()
        assert v3_has_target is None
        assert t_after_v3 is not None and t_after_v3["is_published"] is False and t_after_v3["is_enabled"] is False

        # Step D（问题 2 核心）：回滚到 V1 -> target_tool 重新进入正式成员，但管理员的手动禁用状态必须保持 False！
        rb_v1 = await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        assert rb_v1["active_index_version"] == orig_active
        assert rb_v1["restored_tools"] == orig_pub_count
        async with pool.connection() as conn:
            t_after_rb = await (
                await conn.execute(
                    "SELECT is_published, is_enabled FROM tool_registry WHERE tool_name = %s;",
                    (target_tool,),
                )
            ).fetchone()
        assert t_after_rb is not None
        assert t_after_rb["is_published"] is True
        assert t_after_rb["is_enabled"] is False

        # 数据面校验：被手动禁用的工具在回滚后仍然不可见、不可描述
        policy_engine = PolicyEngine(pool, redis_client)
        gw = GatewayService(
            pool=pool,
            redis_client=redis_client,
            policy=get_gateway_policy_config(),
            policy_engine=policy_engine,
            embeddings=embeddings,
            reranker=reranker,
        )
        ident_admin = RequestIdentity(user_id="u_admin", user_roles=("admin",), trace_id="tr_p2_rb_dis")
        eff_admin = await policy_engine.resolve_permissions(user_id="u_admin", roles=("admin",))
        assert target_tool not in eff_admin.visible_tools
        _, desc_status, _, _ = await gw.retriever.describe_tool(tool_name=target_tool, identity=ident_admin)
        assert desc_status == "disabled"

        # Step E（问题 1 延伸）：下游重新提供曾下架工具时，走正常 stage_server_sync 候选治理恢复（0 LLM / 0 Embedding 复用）
        mcp_with_tool = FastMCP(name=temp_srv)

        @mcp_with_tool.tool(name=temp_tool)
        def _temp_reintro_fn(item_id: str) -> dict[str, Any]:
            """查询测试对象详情用于验证下架后重新提供走候选恢复流程。"""
            return {"item_id": item_id}

        uv_server, serve_task, port1 = await _start_temp_mcp(mcp_with_tool)
        await upsert_server_in_db(
            pool,
            MCPServerConfig(
                server_name=temp_srv,
                display_name="P2 Reintro Test",
                transport="streamable-http",
                url=f"http://127.0.0.1:{port1}/mcp",
                is_enabled=True,
            ),
            redis_client=redis_client,
        )
        # 构造并发布含 temp_tool 的初始正式版（直接拉取真实下游 tools/list，保证 raw_description / raw_schema_hash 100% 真实一致）
        async with Client(f"http://127.0.0.1:{port1}/mcp") as tmp_client:
            fetched_tools = await tmp_client.list_tools()
        assert len(fetched_tools) == 1
        raw_desc = fetched_tools[0].description or ""
        raw_schema = getattr(fetched_tools[0], "input_schema", None) or {"type": "object", "properties": {}}
        v_with_tmp = generate_candidate_version("cand_p2_with_tmp")
        created_versions.append(v_with_tmp)
        sample = active_rows[other_tool]
        policy_cfg = get_gateway_policy_config()
        shash = compute_schema_hash(raw_schema, policy_cfg.stripped_fields)
        emb_txt = build_embedding_text(temp_tool, "files", raw_desc, raw_schema, policy_cfg.stripped_fields)
        chash = compute_tool_content_hash(emb_txt, emb_model)
        tmp_rec = {
            "tool_name": temp_tool,
            "server_name": temp_srv,
            "category": "files",
            "require_approval": False,
            "description": raw_desc,
            "description_override": None,
            "effective_description": raw_desc,
            "raw_description": raw_desc,
            "raw_schema_hash": compute_raw_schema_hash(raw_schema),
            "input_schema": raw_schema,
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
            "target_roles": ["admin"],
            "change_type": "added",
            "base_index_version": orig_active,
            "content_hash": chash,
            "embedding": sample["embedding"],
        }
        async with pool.connection() as conn:
            async with conn.transaction():
                await clone_snapshot(
                    conn,
                    src_version=orig_active,
                    dst_version=v_with_tmp,
                    exclude_tools=[temp_tool],
                    base_index_version=orig_active,
                )
                params = build_snapshot_params(v_with_tmp, tmp_rec, emb_model, base_index_version=orig_active)
                await conn.execute(SNAP_INSERT_SQL, params)
                await conn.execute(ISOLATED_REG_UPSERT_SQL, params)
        h_tmp1 = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=v_with_tmp, server_name=temp_srv)
        await promote_index_version(v_with_tmp, pool=pool, redis_client=redis_client)

        # 下游移除该工具 -> stage_server_sync(disable_missing=True) -> 发布下架版
        uv_server.should_exit = True
        await serve_task
        mcp_empty = FastMCP(name=temp_srv)
        uv_server, serve_task, port2 = await _start_temp_mcp(mcp_empty)
        await upsert_server_in_db(
            pool,
            MCPServerConfig(
                server_name=temp_srv,
                display_name="P2 Reintro Test",
                transport="streamable-http",
                url=f"http://127.0.0.1:{port2}/mcp",
                is_enabled=True,
            ),
            redis_client=redis_client,
        )
        sync_rm = await stage_server_sync(
            temp_srv, disable_missing=True, pool=pool, redis_client=redis_client, embeddings=embeddings
        )
        if sync_rm.get("candidate_version"):
            created_versions.append(sync_rm["candidate_version"])
        assert sync_rm["candidate_version"] is not None
        assert temp_tool in sync_rm["disabled_missing_tools"]
        h_tmp2 = await grant_test_release_pass(pool, base_version=v_with_tmp, candidate_version=sync_rm["candidate_version"], server_name=temp_srv)
        await promote_index_version(sync_rm["candidate_version"], pool=pool, redis_client=redis_client)

        # 下游重新提供原工具 -> stage_server_sync 必须识别为重新纳入（不跳过、复用已有向量），走候选发布恢复
        uv_server.should_exit = True
        await serve_task
        uv_server, serve_task, port3 = await _start_temp_mcp(mcp_with_tool)
        await upsert_server_in_db(
            pool,
            MCPServerConfig(
                server_name=temp_srv,
                display_name="P2 Reintro Test",
                transport="streamable-http",
                url=f"http://127.0.0.1:{port3}/mcp",
                is_enabled=True,
            ),
            redis_client=redis_client,
        )
        sync_back = await stage_server_sync(
            temp_srv, disable_missing=True, pool=pool, redis_client=redis_client, embeddings=embeddings
        )
        if sync_back.get("candidate_version"):
            created_versions.append(sync_back["candidate_version"])
        assert sync_back["candidate_version"] is not None
        assert temp_tool in sync_back["added_tools"]
        assert sync_back["rewritten_offline"] == 0 and sync_back["classified_offline"] == 0
        assert sync_back["synced_embedded"] == 0 and sync_back["reused_embeddings"] == 1
        h_tmp3 = await grant_test_release_pass(pool, base_version=sync_rm["candidate_version"], candidate_version=sync_back["candidate_version"], server_name=temp_srv)
        res_back = await promote_index_version(sync_back["candidate_version"], pool=pool, redis_client=redis_client)
        assert temp_tool in res_back["newly_enabled_tools"]
    finally:
        if uv_server is not None:
            uv_server.should_exit = True
        if serve_task is not None:
            await serve_task
        if (await read_runtime_state_from_pg(pool)).active_index_version != orig_active:
            await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        await cleanup_test_release_records(pool, [h for n in ("h_v2", "h_v3", "h_tmp1", "h_tmp2", "h_tmp3") if (h := locals().get(n))])
        if orig_target_enabled is not None:
            await toggle_tool_enabled(target_tool, enabled=orig_target_enabled, pool=pool, redis_client=redis_client)
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM published_index_version WHERE index_version = ANY(%s::text[]);",
                    (created_versions,),
                )
                await conn.execute(
                    "DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);",
                    (created_versions,),
                )
                await conn.execute("DELETE FROM policy WHERE tool_name = %s;", (temp_tool,))
                await conn.execute("DELETE FROM tool_registry WHERE tool_name = %s;", (temp_tool,))
                await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (temp_srv,))
                await conn.execute(
                    "UPDATE gateway_runtime_state SET prev_index_version = %s, updated_at = NOW() WHERE id = 1;",
                    (orig_state.prev_index_version,),
                )
        await resync_runtime_state_to_redis(pool, redis_client)
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_redis_mirror_monotonic_no_regression_and_baseless_candidate_rejected() -> None:
    """回归问题 3 & 4：
    1. Redis 版本副本通过原子 Lua 脚本拒绝旧 registry_version / perm_version 倒退覆写，同时允许正常回滚（reg 递增）；
    2. /api/system/status 始终以 PG 权威状态为准，并显式识别 PG 与 Redis 副本不一致（mirror_in_sync=False）；
    3. 无基线（全 NULL / 部分 NULL / 多基线）的候选快照禁止直接 promote，且 stage_description_override 禁止为其伪造基线。
    """
    settings = get_settings()
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    iso_redis = aioredis.from_url(_isolated_redis_url(settings.redis_url, db_index=1), decode_responses=True)
    embeddings = create_embeddings(settings)

    orig_state = await read_runtime_state_from_pg(pool)
    orig_active = orig_state.active_index_version
    cand_no_base = generate_candidate_version("cand_p2_nobase")
    cand_partial_base = generate_candidate_version("cand_p2_partbase")
    cand_mixed_base = generate_candidate_version("cand_p2_mixbase")
    created_versions = [cand_no_base, cand_partial_base, cand_mixed_base]

    try:
        # -------- 问题 3：Redis 副本原子防倒退 --------
        await iso_redis.delete(
            ACTIVE_INDEX_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY, PERM_VERSION_KEY
        )
        newer = RuntimeVersionState(
            active_index_version="review_V3",
            prev_index_version="review_V2",
            registry_version=385,
            perm_version=206,
        )
        older_reg = RuntimeVersionState(
            active_index_version="v1_seed",
            prev_index_version=None,
            registry_version=383,
            perm_version=206,
        )
        older_perm = RuntimeVersionState(
            active_index_version="review_V3",
            prev_index_version="review_V2",
            registry_version=385,
            perm_version=205,
        )
        rollback_valid = RuntimeVersionState(
            active_index_version="v1_seed",
            prev_index_version="review_V3",
            registry_version=386,
            perm_version=206,
        )
        # 空库初始化必须显式 allow_rebuild=True；普通更新在空/缺键时拒绝用未核实状态填空
        assert await sync_runtime_state_to_redis(iso_redis, newer, event_type="promote") is False
        assert await read_runtime_state_from_redis(iso_redis) is None
        assert (
            await sync_runtime_state_to_redis(iso_redis, newer, event_type="init", allow_rebuild=True, allow_equal=True)
            is True
        )
        assert await read_runtime_state_from_redis(iso_redis) == newer

        # 较早版本延迟写入 -> 原子拒绝，Redis 副本不倒退
        assert await sync_runtime_state_to_redis(iso_redis, older_reg, event_type="delayed_sync") is False
        assert await sync_runtime_state_to_redis(iso_redis, older_perm, event_type="delayed_perm") is False
        assert await read_runtime_state_from_redis(iso_redis) == newer

        # 正常回滚：active 回到历史版本但 registry_version 单调递增 -> 正常接受
        assert await sync_runtime_state_to_redis(iso_redis, rollback_valid, event_type="rollback") is True
        assert await read_runtime_state_from_redis(iso_redis) == rollback_valid

        # -------- 组合场景：Redis 版本键被 LRU 淘汰 + 延迟旧写入同时发生，绝不倒退 --------
        # 先把 iso_redis 同步为当前 PG 权威状态
        await iso_redis.delete(
            ACTIVE_INDEX_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY, PERM_VERSION_KEY
        )
        pg_now = await resync_runtime_state_to_redis(pool, iso_redis, notify_policy=False, notify_runtime=False)
        delayed_old_reg = RuntimeVersionState(
            active_index_version="stale_v_reg",
            prev_index_version=None,
            registry_version=max(1, pg_now.registry_version - 1),
            perm_version=pg_now.perm_version,
        )
        delayed_old_perm = RuntimeVersionState(
            active_index_version=pg_now.active_index_version,
            prev_index_version=pg_now.prev_index_version,
            registry_version=pg_now.registry_version,
            perm_version=max(1, pg_now.perm_version - 1),
        )

        # (a) 淘汰 registry_version 后，无 pool 的普通延迟旧写入被拒，随后网关读自动从 PG 重建回最新权威值
        await iso_redis.delete(REGISTRY_VERSION_KEY)
        assert await sync_runtime_state_to_redis(iso_redis, delayed_old_reg, event_type="delayed_after_reg_evict") is False
        assert await read_runtime_state_from_redis(iso_redis) is None
        assert await get_runtime_state(pool, iso_redis) == pg_now

        # (b) 淘汰 registry_version 后，带 pool 的普通延迟旧写入自动丢弃旧值并回源 PG 重建最新权威值
        await iso_redis.delete(REGISTRY_VERSION_KEY)
        assert (
            await sync_runtime_state_to_redis(
                iso_redis, delayed_old_reg, pool=pool, event_type="delayed_after_reg_evict_with_pool"
            )
            is True
        )
        assert await read_runtime_state_from_redis(iso_redis) == pg_now
        assert await get_runtime_state(pool, iso_redis) == pg_now

        # (c) 淘汰 perm_version 后，无 pool 与带 pool 的延迟旧 perm 写入均不得使副本倒退
        await iso_redis.delete(PERM_VERSION_KEY)
        assert (
            await sync_runtime_state_to_redis(iso_redis, delayed_old_perm, event_type="delayed_after_perm_evict")
            is False
        )
        assert await get_runtime_state(pool, iso_redis) == pg_now

        await iso_redis.delete(PERM_VERSION_KEY)
        assert (
            await sync_runtime_state_to_redis(
                iso_redis, delayed_old_perm, pool=pool, event_type="delayed_after_perm_evict_with_pool"
            )
            is True
        )
        assert await read_runtime_state_from_redis(iso_redis) == pg_now
        assert await get_runtime_state(pool, iso_redis) == pg_now

        # /api/system/status 识别 PG 与滞后 Redis 副本的不一致（使用隔离 DB 1 替换 ctx.redis，不破坏真实 DB 0）
        app = create_web_api_app()
        async with app.router.lifespan_context(app):
            real_ctx_redis = app.state.ctx.redis
            try:
                await iso_redis.delete(
                    ACTIVE_INDEX_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY, PERM_VERSION_KEY
                )
                stale_mirror = RuntimeVersionState(
                    active_index_version="stale_old_ver",
                    prev_index_version=None,
                    registry_version=max(1, orig_state.registry_version - 1),
                    perm_version=orig_state.perm_version,
                )
                await sync_runtime_state_to_redis(
                    iso_redis, stale_mirror, event_type="test_stale", allow_rebuild=True, allow_equal=True
                )
                app.state.ctx.redis = iso_redis
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as client:
                    resp = await client.get("/api/system/status")
                assert resp.status_code == 200
                body = resp.json()
                assert body["status"] == "degraded"
                assert body["mirror_in_sync"] is False
                assert "redis_mirror" in body["errors"]
                # 主状态仍以 PG 权威状态为准，不被过期 Redis 覆盖
                assert body["active_index_version"] == orig_state.active_index_version
                assert body["registry_version"] == str(orig_state.registry_version)
                assert body["redis_mirror"]["active_index_version"] == "stale_old_ver"
            finally:
                app.state.ctx.redis = real_ctx_redis

        # -------- 问题 4：无基线/部分缺失基线/混合基线候选严禁发布或被 override 洗白 --------
        async with pool.connection() as conn:
            async with conn.transaction():
                # 1. 全量无基线候选（模拟历史残留候选）
                await clone_snapshot(
                    conn,
                    src_version=orig_active,
                    dst_version=cand_no_base,
                    exclude_tools=[],
                    base_index_version="",
                )
                # 2. 部分行缺少基线
                await clone_snapshot(
                    conn,
                    src_version=orig_active,
                    dst_version=cand_partial_base,
                    exclude_tools=[],
                    base_index_version=orig_active,
                )
                await conn.execute(
                    "UPDATE tool_index_snapshot SET base_index_version = NULL "
                    "WHERE index_version = %s AND tool_name = 'files_metadata_get';",
                    (cand_partial_base,),
                )
                # 3. 混合了两个不同基线
                await clone_snapshot(
                    conn,
                    src_version=orig_active,
                    dst_version=cand_mixed_base,
                    exclude_tools=[],
                    base_index_version=orig_active,
                )
                await conn.execute(
                    "UPDATE tool_index_snapshot SET base_index_version = 'v_other_fake_base' "
                    "WHERE index_version = %s AND tool_name = 'files_metadata_get';",
                    (cand_mixed_base,),
                )

        with pytest.raises(ReleaseConflictError, match="缺少明确的正式基线"):
            await promote_index_version(cand_no_base, pool=pool, redis_client=redis_client)

        with pytest.raises(ReleaseConflictError, match="缺少明确的正式基线"):
            await promote_index_version(cand_partial_base, pool=pool, redis_client=redis_client)

        with pytest.raises(ReleaseConflictError, match="多个不一致的基线"):
            await promote_index_version(cand_mixed_base, pool=pool, redis_client=redis_client)

        # 描述重写入口同样必须拒绝无基线候选，绝不伪造补填为当前正式版本
        with pytest.raises(ValueError, match="缺少明确的正式基线"):
            await stage_description_override(
                "files_metadata_get",
                "尝试通过 override 洗白无基线历史候选",
                base_version=cand_no_base,
                pool=pool,
                redis_client=redis_client,
                embeddings=embeddings,
            )

        with pytest.raises(ValueError, match="多个不一致基线"):
            await stage_description_override(
                "files_metadata_get",
                "尝试基于混合基线候选重写",
                base_version=cand_mixed_base,
                pool=pool,
                redis_client=redis_client,
                embeddings=embeddings,
            )

        assert (await read_runtime_state_from_pg(pool)).active_index_version == orig_active
    finally:
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);",
                    (created_versions,),
                )
        await iso_redis.delete(
            ACTIVE_INDEX_VERSION_KEY, PREV_INDEX_VERSION_KEY, REGISTRY_VERSION_KEY, PERM_VERSION_KEY
        )
        await iso_redis.aclose()
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_prune_old_snapshots_serialized_with_concurrent_promote() -> None:
    """回归自动清理并发误删：双独立 PG 连接并发执行 prune_old_snapshots 与正式发布，绝不把已发布快照删成 0 行。"""
    settings = get_settings()
    pool = await create_pg_pool(settings, min_size=4, max_size=8)
    redis_client = await create_redis_client(settings)
    orig_state = await read_runtime_state_from_pg(pool)
    orig_active = orig_state.active_index_version

    cand_old_pub = generate_candidate_version("cand_p2_prune_pub")
    cand_old_junk = generate_candidate_version("cand_p2_prune_junk")
    cand_recent = generate_candidate_version("cand_p2_prune_recent")
    cand_race = generate_candidate_version("cand_p2_prune_race")
    created_versions = [cand_old_pub, cand_old_junk, cand_recent, cand_race]

    try:
        for ver, desc in (
            (cand_old_pub, "待发布的旧候选快照"),
            (cand_old_junk, "真正可清理的旧废弃候选"),
            (cand_recent, "最新占位候选（使旧候选跌出 keep_recent=1）"),
        ):
            await _make_zero_cost_candidate(
                pool,
                base_version=orig_active,
                candidate_version=ver,
                override_existing=("files_metadata_get", desc),
            )
        # 将 cand_old_pub 与 cand_old_junk 的创建时间拨早，确保在未发布前均位于 keep_recent=1 之外
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE tool_index_snapshot SET created_at = NOW() - INTERVAL '2 days' "
                    "WHERE index_version = ANY(%s::text[]);",
                    ([cand_old_pub, cand_old_junk],),
                )
                await conn.execute(
                    "UPDATE tool_index_snapshot SET created_at = NOW() + INTERVAL '1 minute' "
                    "WHERE index_version = %s;",
                    (cand_recent,),
                )

        # 场景 A（受控双连接锁竞争）：promote 先拿 gateway_runtime_state FOR UPDATE 行锁，
        # 清理任务在另一条独立 PG 连接上同时启动，必须阻塞等待 promote 提交，提交后重查受保护名单 -> 不删 cand_old_pub，仅删 cand_old_junk！
        lock_acquired = asyncio.Event()
        prune_task: asyncio.Task[int] | None = None

        async def _hold_lock_while_prune_starts(_conn: Any, _state: Any, _target: str) -> None:
            lock_acquired.set()
            # 给并发 prune 任务充足时间进入 PG 并阻塞在 gateway_runtime_state FOR UPDATE 上
            await asyncio.sleep(0.25)
            assert prune_task is not None and not prune_task.done(), "prune_old_snapshots 未被行锁串行阻塞"

        async def _run_concurrent_prune() -> int:
            await lock_acquired.wait()
            return await prune_old_snapshots(pool, protected=[], keep_recent=1)

        h_p1 = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_old_pub)
        prune_task = asyncio.create_task(_run_concurrent_prune())
        prom_res = await commit_published_version(
            action="promote",
            target_version=cand_old_pub,
            keep_recent_versions=None,
            pre_commit_check=_hold_lock_while_prune_starts,
            pool=pool,
            redis_client=redis_client,
        )
        pruned_cnt = await prune_task

        assert prom_res["active_index_version"] == cand_old_pub
        assert pruned_cnt >= 1
        async with pool.connection() as conn:
            active_cnt = (
                await (
                    await conn.execute(
                        "SELECT COUNT(*)::int AS cnt FROM tool_index_snapshot WHERE index_version = %s;",
                        (cand_old_pub,),
                    )
                ).fetchone()
            )["cnt"]
            junk_cnt = (
                await (
                    await conn.execute(
                        "SELECT COUNT(*)::int AS cnt FROM tool_index_snapshot WHERE index_version = %s;",
                        (cand_old_junk,),
                    )
                ).fetchone()
            )["cnt"]
        assert active_cnt == prom_res["promoted_tools"] and active_cnt > 0
        assert junk_cnt == 0

        # 回滚恢复 orig_active，再测试场景 B（无人工同步点的真实并发竞速）：
        # 不管 prune 还是 promote 先拿到行锁，正式指针绝不会指向 0 行快照
        await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        await _make_zero_cost_candidate(
            pool,
            base_version=orig_active,
            candidate_version=cand_race,
            override_existing=("files_metadata_get", "自由并发竞速候选"),
        )
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "UPDATE tool_index_snapshot SET created_at = NOW() - INTERVAL '3 days' WHERE index_version = %s;",
                    (cand_race,),
                )

        h_p2 = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_race)
        race_prune, race_prom = await asyncio.gather(
            prune_old_snapshots(pool, protected=[], keep_recent=1),
            promote_index_version(cand_race, keep_recent_versions=None, pool=pool, redis_client=redis_client),
            return_exceptions=True,
        )
        assert not isinstance(race_prune, Exception)
        if isinstance(race_prom, Exception):
            # prune 先拿锁删掉了 cand_race -> promote 必须干净失败，正式版本仍保持 orig_active 且快照完整
            assert isinstance(race_prom, ValueError) and "不存在版本" in str(race_prom)
            cur_after_race = await read_runtime_state_from_pg(pool)
            assert cur_after_race.active_index_version == orig_active
        else:
            # promote 先拿锁发布了 cand_race -> prune 后拿到锁必须看到 cand_race 已发布并完整保留
            assert race_prom["active_index_version"] == cand_race
            cur_after_race = await read_runtime_state_from_pg(pool)
            assert cur_after_race.active_index_version == cand_race

        async with pool.connection() as conn:
            live_snap_cnt = (
                await (
                    await conn.execute(
                        "SELECT COUNT(*)::int AS cnt FROM tool_index_snapshot WHERE index_version = %s;",
                        (cur_after_race.active_index_version,),
                    )
                ).fetchone()
            )["cnt"]
        assert live_snap_cnt > 0
    finally:
        if (await read_runtime_state_from_pg(pool)).active_index_version != orig_active:
            await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        await cleanup_test_release_records(pool, [h for n in ("h_p1", "h_p2") if (h := locals().get(n))])
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM published_index_version WHERE index_version = ANY(%s::text[]);",
                    (created_versions,),
                )
                await conn.execute(
                    "DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);",
                    (created_versions,),
                )
                await conn.execute(
                    "UPDATE gateway_runtime_state SET prev_index_version = %s, updated_at = NOW() WHERE id = 1;",
                    (orig_state.prev_index_version,),
                )
        await resync_runtime_state_to_redis(pool, redis_client)
        await redis_client.aclose()
        await pool.close()
