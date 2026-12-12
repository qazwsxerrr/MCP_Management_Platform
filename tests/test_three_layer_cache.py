"""三层缓存单元测试与端到端集成测试（元数据缓存、检索缓存、白名单结果缓存与实体标签失效）。"""

from __future__ import annotations

import uuid

import psycopg
import pytest
from fastmcp import Client
from fastmcp.client.auth import BearerAuth
from fastmcp.client.transports import StreamableHttpTransport
from psycopg.rows import dict_row

from backend.core.database import (
    bump_perm_version,
    bump_registry_version,
    create_pg_pool,
    create_redis_client,
)
from backend.core.settings import get_settings
from backend.gateway.auth import issue_access_token
from backend.gateway.cache import MetadataLocalCache, ResultCacheManager, build_downstream_cache_config
from backend.gateway.retriever import ToolRetriever


def _make_client(url: str, *, user_id: str, roles: list[str], trace_id: str) -> Client:
    token = issue_access_token(user_id=user_id, roles=roles)
    return Client(
        StreamableHttpTransport(url=url, headers={"X-Trace-Id": trace_id}),
        auth=BearerAuth(token),
        timeout=30.0,
    )


async def _fetch_call_log_summary(trace_id: str, stage: str) -> dict:
    async with await psycopg.AsyncConnection.connect(get_settings().database_url, row_factory=dict_row) as conn:
        row = await (
            await conn.execute(
                "SELECT response_summary FROM call_log WHERE trace_id = %s AND stage = %s ORDER BY id DESC LIMIT 1",
                (trace_id, stage),
            )
        ).fetchone()
    assert row is not None, f"未找到 trace_id={trace_id} stage={stage} 的 call_log"
    return row["response_summary"]


# -------------------- 单元测试 --------------------


def test_metadata_local_cache_hit_and_version_invalidation() -> None:
    cache = MetadataLocalCache(ttl_sec=60, maxsize=64)
    assert cache.get("1", "files_read_text") is None
    assert cache.misses == 1

    cache.set("1", "files_read_text", {"tool_name": "files_read_text", "cacheable": True})
    hit = cache.get("1", "files_read_text")
    assert hit is not None and hit["cacheable"] is True
    assert cache.hits == 1

    # 修改返回副本不影响缓存原值
    hit["cacheable"] = False
    assert cache.get("1", "files_read_text")["cacheable"] is True

    # 版本号递增自动失效
    assert cache.get("2", "files_read_text") is None

    # ttl_sec=0 视为关闭
    disabled = MetadataLocalCache(ttl_sec=0)
    disabled.set("1", "files_read_text", {"tool_name": "files_read_text"})
    assert disabled.get("1", "files_read_text") is None


def test_downstream_cache_config_disables_public_sharing() -> None:
    cfg = build_downstream_cache_config()
    assert cfg.share_public is False
    assert cfg.default_ttl_ms == 0


def test_search_cache_key_includes_tenant_and_visible_tools_hash() -> None:
    base = ToolRetriever._build_cache_key(
        registry_version="5",
        tenant_id="t_demo",
        visible_tools_hash="hash_a",
        norm_task="读取网页正文",
        norm_entity="网页",
        norm_action="read",
        canonical_category="web",
    )
    diff_tenant = ToolRetriever._build_cache_key(
        registry_version="5",
        tenant_id="t_other",
        visible_tools_hash="hash_a",
        norm_task="读取网页正文",
        norm_entity="网页",
        norm_action="read",
        canonical_category="web",
    )
    diff_vis = ToolRetriever._build_cache_key(
        registry_version="5",
        tenant_id="t_demo",
        visible_tools_hash="hash_b",
        norm_task="读取网页正文",
        norm_entity="网页",
        norm_action="read",
        canonical_category="web",
    )
    diff_idx = ToolRetriever._build_cache_key(
        registry_version="5",
        index_version="cand_v2",
        tenant_id="t_demo",
        visible_tools_hash="hash_a",
        norm_task="读取网页正文",
        norm_entity="网页",
        norm_action="read",
        canonical_category="web",
    )
    assert base.startswith("mcp:search:v7:5:default:t_demo:hash_a:")
    assert base != diff_tenant
    assert base != diff_vis
    assert base != diff_idx


def test_result_cache_five_dim_key_and_whitelist_gate() -> None:
    mgr = ResultCacheManager(redis_client=None, enabled=True)  # type: ignore[arg-type]
    # 白名单三条件校验
    valid_rec = {"cacheable": True, "cache_ttl_sec": 30}
    assert mgr.is_cacheable(valid_rec) is True
    assert mgr.is_cacheable({**valid_rec, "cacheable": False}) is False
    assert mgr.is_cacheable({**valid_rec, "cache_ttl_sec": 0}) is False
    assert ResultCacheManager(redis_client=None, enabled=False).is_cacheable(valid_rec) is False  # type: ignore[arg-type]

    # 五维 Key 隔离与参数键序无关
    k1 = mgr.build_key(
        tenant_id="t_demo", user_id="u1", tool_name="files_read_text", schema_version="2.0.0", clean_args={"a": 1, "b": 2}
    )
    k1_reordered = mgr.build_key(
        tenant_id="t_demo", user_id="u1", tool_name="files_read_text", schema_version="2.0.0", clean_args={"b": 2, "a": 1}
    )
    assert k1 == k1_reordered
    assert k1 != mgr.build_key(
        tenant_id="t_other", user_id="u1", tool_name="files_read_text", schema_version="2.0.0", clean_args={"a": 1, "b": 2}
    )
    assert k1 != mgr.build_key(
        tenant_id="t_demo", user_id="u2", tool_name="files_read_text", schema_version="2.0.0", clean_args={"a": 1, "b": 2}
    )
    assert k1 != mgr.build_key(
        tenant_id="t_demo", user_id="u1", tool_name="files_metadata_get", schema_version="2.0.0", clean_args={"a": 1, "b": 2}
    )
    assert k1 != mgr.build_key(
        tenant_id="t_demo", user_id="u1", tool_name="files_read_text", schema_version="2.1.0", clean_args={"a": 1, "b": 2}
    )
    assert k1 != mgr.build_key(
        tenant_id="t_demo", user_id="u1", tool_name="files_read_text", schema_version="2.0.0", clean_args={"a": 1, "b": 3}
    )

    # 实体标签提取
    rec = {"cache_entity_type": "file", "cache_entity_arg": "path"}
    assert mgr.extract_entity_tag(tenant_id="t_demo", rec=rec, clean_args={"path": "/a.md"}) == (
        "file:/a.md",
        "mcp:tag:t_demo:file:/a.md",
    )
    assert mgr.extract_entity_tag(tenant_id="t_demo", rec=rec, clean_args={"path": "  "}) is None
    assert mgr.extract_entity_tag(tenant_id="t_demo", rec=rec, clean_args={"path": True}) is None


# -------------------- 集成测试 --------------------


@pytest.mark.integration
@pytest.mark.asyncio
async def test_metadata_cache_hit_and_registry_version_refresh(gateway_server: str) -> None:
    pool = await create_pg_pool()
    redis_client = await create_redis_client()
    try:
        # 先递增版本号确保冷缓存
        await bump_registry_version(pool, redis_client)

        t1 = f"tr_meta1_{uuid.uuid4().hex[:8]}"
        t2 = f"tr_meta2_{uuid.uuid4().hex[:8]}"
        t3 = f"tr_meta3_{uuid.uuid4().hex[:8]}"

        async with _make_client(gateway_server, user_id="u_common", roles=["common"], trace_id=t1) as client:
            r1 = (await client.call_tool("describe_tool", {"tool_name": "files_read_text"}, raise_on_error=True)).data
            assert r1["ok"] is True

        async with _make_client(gateway_server, user_id="u_common", roles=["common"], trace_id=t2) as client:
            r2 = (await client.call_tool("describe_tool", {"tool_name": "files_read_text"}, raise_on_error=True)).data
            assert r2["ok"] is True

        # 递增版本号，本地元数据缓存自动失效并穿透重查 PG
        await bump_registry_version(pool, redis_client)

        async with _make_client(gateway_server, user_id="u_common", roles=["common"], trace_id=t3) as client:
            r3 = (await client.call_tool("describe_tool", {"tool_name": "files_read_text"}, raise_on_error=True)).data
            assert r3["ok"] is True
    finally:
        await redis_client.aclose()
        await pool.close()

    s1 = await _fetch_call_log_summary(t1, "describe")
    s2 = await _fetch_call_log_summary(t2, "describe")
    s3 = await _fetch_call_log_summary(t3, "describe")
    assert s1["meta_cache_hit"] is False
    assert s2["meta_cache_hit"] is True
    assert s3["meta_cache_hit"] is False


@pytest.mark.integration
@pytest.mark.asyncio
async def test_search_cache_user_isolation_and_no_cross_user_invalidation(gateway_server: str) -> None:
    user_a = f"u_iso_a_{uuid.uuid4().hex[:6]}"
    user_b = f"u_iso_b_{uuid.uuid4().hex[:6]}"
    unique_task = f"在分析数据库运行只读 SQL 查询统计数据 ({uuid.uuid4().hex[:6]})"
    tb1, tb2, ta1, tb3 = (f"tr_iso_{tag}_{uuid.uuid4().hex[:6]}" for tag in ("b1", "b2", "a1", "b3"))

    pool = await create_pg_pool()
    redis_client = await create_redis_client()
    try:
        # 1. user_b 先检索并写热缓存（仅 common 角色，看不到 database_query_readonly）
        async with _make_client(gateway_server, user_id=user_b, roles=["common"], trace_id=tb1) as client:
            rb1 = (
                await client.call_tool(
                    "search_tools",
                    {"task": unique_task, "entity": "数据库 SQL", "action": "read", "category": "database"},
                    raise_on_error=True,
                )
            ).data
        b1_names = {i["tool_name"] for g in rb1["grouped_tools"].values() for i in g}
        assert "database_query_readonly" not in b1_names

        # 2. user_b 二次检索应命中缓存
        async with _make_client(gateway_server, user_id=user_b, roles=["common"], trace_id=tb2) as client:
            await client.call_tool(
                "search_tools",
                {"task": unique_task, "entity": "数据库 SQL", "action": "read", "category": "database"},
                raise_on_error=True,
            )

        # 3. 单独给 user_a 授予 database_query_readonly 并广播权限变更
        async with await psycopg.AsyncConnection.connect(get_settings().database_url) as conn:
            await conn.execute(
                """
                INSERT INTO policy (subject_type, subject_id, tool_name, effect, updated_at)
                VALUES ('user', %s, 'database_query_readonly', 'allow', NOW())
                ON CONFLICT (subject_type, subject_id, tool_name) DO UPDATE SET effect = 'allow', updated_at = NOW();
                """,
                (user_a,),
            )
            await conn.commit()
        await bump_perm_version(pool, redis_client)

        # 4. user_a 检索同一 query：不串 user_b 缓存，能看到 database_query_readonly
        async with _make_client(gateway_server, user_id=user_a, roles=["common"], trace_id=ta1) as client:
            ra1 = (
                await client.call_tool(
                    "search_tools",
                    {"task": unique_task, "entity": "数据库 SQL", "action": "read", "category": "database"},
                    raise_on_error=True,
                )
            ).data
        a1_names = {i["tool_name"] for g in ra1["grouped_tools"].values() for i in g}
        assert "database_query_readonly" in a1_names

        # 5. user_b 再次检索：因为 key 不含全局 perm_version，user_b 缓存未被 user_a 权限变更打穿
        async with _make_client(gateway_server, user_id=user_b, roles=["common"], trace_id=tb3) as client:
            rb3 = (
                await client.call_tool(
                    "search_tools",
                    {"task": unique_task, "entity": "数据库 SQL", "action": "read", "category": "database"},
                    raise_on_error=True,
                )
            ).data
        b3_names = {i["tool_name"] for g in rb3["grouped_tools"].values() for i in g}
        assert "database_query_readonly" not in b3_names
    finally:
        async with await psycopg.AsyncConnection.connect(get_settings().database_url) as conn:
            await conn.execute(
                "DELETE FROM policy WHERE subject_type = 'user' AND subject_id = %s AND tool_name = 'database_query_readonly';",
                (user_a,),
            )
            await conn.commit()
        await bump_perm_version(pool, redis_client)
        await redis_client.aclose()
        await pool.close()

    assert (await _fetch_call_log_summary(tb1, "search"))["cache_hit"] is False
    assert (await _fetch_call_log_summary(tb2, "search"))["cache_hit"] is True
    assert (await _fetch_call_log_summary(ta1, "search"))["cache_hit"] is False
    assert (await _fetch_call_log_summary(tb3, "search"))["cache_hit"] is True


@pytest.mark.integration
@pytest.mark.asyncio
async def test_result_cache_isolation_write_invalidation_and_non_cacheable(gateway_server: str) -> None:
    target_path = f"/workspace/cache_target_{uuid.uuid4().hex[:8]}.md"
    other_path = f"/workspace/cache_other_{uuid.uuid4().hex[:8]}.md"
    u1 = f"u_res1_{uuid.uuid4().hex[:6]}"
    u2 = f"u_res2_{uuid.uuid4().hex[:6]}"
    t1, t2, t_other, t_u2, t_write, t_after, t_other_after, t_nc1, t_nc2 = (
        f"tr_res_{tag}_{uuid.uuid4().hex[:6]}"
        for tag in ("r1", "r2", "other1", "u2", "w", "after", "other2", "nc1", "nc2")
    )

    # 1. u1 首次读 target_path（回源下游）与 other_path（对照实体）
    async with _make_client(gateway_server, user_id=u1, roles=["common"], trace_id=t1) as client:
        r1 = (await client.call_tool("call_tool", {"tool_name": "files_read_text", "args": {"path": target_path}})).data
        assert r1["ok"] is True
        assert r1["data"]["_runtime_audit"]["meta_context"]["trace_id"] == t1

    async with _make_client(gateway_server, user_id=u1, roles=["common"], trace_id=t_other) as client:
        ro1 = (await client.call_tool("call_tool", {"tool_name": "files_read_text", "args": {"path": other_path}})).data
        assert ro1["ok"] is True

    # 2. u1 二次读 target_path：命中结果缓存，跳过下游（data 内 trace_id 仍为 t1，外层 trace_id 为 t2）
    async with _make_client(gateway_server, user_id=u1, roles=["common"], trace_id=t2) as client:
        r2 = (await client.call_tool("call_tool", {"tool_name": "files_read_text", "args": {"path": target_path}})).data
        assert r2["ok"] is True
        assert r2["trace_id"] == t2
        assert r2["data"]["_runtime_audit"]["meta_context"]["trace_id"] == t1

    # 3. 跨用户 u2 读相同 target_path：绝不命中 u1 的结果缓存
    async with _make_client(gateway_server, user_id=u2, roles=["common"], trace_id=t_u2) as client:
        ru2 = (await client.call_tool("call_tool", {"tool_name": "files_read_text", "args": {"path": target_path}})).data
        assert ru2["ok"] is True
        assert ru2["data"]["_runtime_audit"]["meta_context"]["trace_id"] == t_u2

    # 4. 对 target_path 执行写操作：按实体标签精准失效 target_path 关联缓存
    async with _make_client(gateway_server, user_id=u1, roles=["common"], trace_id=t_write) as client:
        rw = (
            await client.call_tool(
                "call_tool",
                {"tool_name": "files_write_text", "args": {"path": target_path, "content": "updated"}},
            )
        ).data
        assert rw["ok"] is True

    # 5. 写后 u1 再次读 target_path 必穿透回源；未修改的 other_path 依然命中缓存
    async with _make_client(gateway_server, user_id=u1, roles=["common"], trace_id=t_after) as client:
        r_after = (
            await client.call_tool("call_tool", {"tool_name": "files_read_text", "args": {"path": target_path}})
        ).data
        assert r_after["ok"] is True
        assert r_after["data"]["_runtime_audit"]["meta_context"]["trace_id"] == t_after

    async with _make_client(gateway_server, user_id=u1, roles=["common"], trace_id=t_other_after) as client:
        ro2 = (await client.call_tool("call_tool", {"tool_name": "files_read_text", "args": {"path": other_path}})).data
        assert ro2["ok"] is True
        assert ro2["data"]["_runtime_audit"]["meta_context"]["trace_id"] == t_other

    # 6. 非 cacheable 工具（database_table_export，cacheable=false）绝不缓存
    async with _make_client(gateway_server, user_id="u_admin", roles=["admin"], trace_id=t_nc1) as client:
        nc1 = (
            await client.call_tool(
                "call_tool", {"tool_name": "database_table_export", "args": {"connection": "analytics", "table": "events"}}
            )
        ).data
        assert nc1["ok"] is True

    async with _make_client(gateway_server, user_id="u_admin", roles=["admin"], trace_id=t_nc2) as client:
        nc2 = (
            await client.call_tool(
                "call_tool", {"tool_name": "database_table_export", "args": {"connection": "analytics", "table": "events"}}
            )
        ).data
        assert nc2["ok"] is True
        assert nc2["data"]["_runtime_audit"]["meta_context"]["trace_id"] == t_nc2

    # 核对 call_log 缓存指标
    assert (await _fetch_call_log_summary(t1, "call"))["result_cache_hit"] is False
    s2 = await _fetch_call_log_summary(t2, "call")
    assert s2["result_cache_hit"] is True
    assert s2["meta_cache_hit"] is True
    assert (await _fetch_call_log_summary(t_u2, "call"))["result_cache_hit"] is False

    sw = await _fetch_call_log_summary(t_write, "call")
    assert sw["result_cache_hit"] is False
    assert sw["invalidated_tags"] == [f"file:{target_path}"]

    assert (await _fetch_call_log_summary(t_after, "call"))["result_cache_hit"] is False
    assert (await _fetch_call_log_summary(t_other_after, "call"))["result_cache_hit"] is True
    assert (await _fetch_call_log_summary(t_nc1, "call"))["result_cache_hit"] is False
    assert (await _fetch_call_log_summary(t_nc2, "call"))["result_cache_hit"] is False
