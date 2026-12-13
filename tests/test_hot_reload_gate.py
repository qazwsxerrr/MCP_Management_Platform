"""3.4 热更新管道、完整 MCP 纳入/更新重纳入与 3.8 评测门禁测试（单元测试 + 真实 PG/Redis/FastMCP/LLM 集成测试）。"""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from pathlib import Path
from typing import Any

import mcp.types as mcp_types
import psycopg
import pytest
import uvicorn
from fastmcp import FastMCP
from psycopg.rows import dict_row

from backend.control.evaluation.gate import evaluate_gate_decision
from backend.control.evaluation.retrieval import (
    export_anomalies_from_call_log,
    resolve_extra_eval_snapshot_cases,
    run_release_gate,
)
from backend.control.onboarding import bump_schema_version, compute_schema_hash
from backend.control.registry import toggle_tool_enabled
from backend.control.release import ReleaseGateBlockedError, promote_index_version, rollback_index_version
from backend.control.snapshot import stage_description_override
from backend.control.sync import ToolListChangedHandler, stage_server_sync, watch_mcp_server
from backend.core.database import (
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    get_active_index_version,
    get_prev_index_version,
    resync_runtime_state_to_redis,
)
from backend.core.server_registry import get_gateway_policy_config
from backend.core.settings import get_settings
from backend.gateway.policy import PolicyEngine
from backend.gateway.retriever import RequestIdentity, ToolRetriever
from backend.gateway.service import GatewayService
from conftest import cleanup_test_release_records, grant_test_release_pass


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _recalled_names(payload: dict[str, Any]) -> list[str]:
    items = [it for grp in (payload.get("grouped_tools") or {}).values() for it in grp]
    items.sort(key=lambda i: int(i.get("rank", 9999)))
    return [str(i["tool_name"]) for i in items]


async def _start_temp_mcp(mcp: FastMCP, *, timeout_sec: float = 15.0) -> tuple[uvicorn.Server, asyncio.Task[None], int]:
    port = _free_port()
    app = mcp.http_app(path="/mcp", stateless_http=True)
    uv_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    task = asyncio.create_task(uv_server.serve())
    deadline = asyncio.get_running_loop().time() + timeout_sec
    while not uv_server.started:
        if task.done():
            exc = task.exception() if not task.cancelled() else RuntimeError("serve task cancelled")
            raise RuntimeError(f"临时 MCP 服务启动失败 (port={port}): {exc!r}") from exc
        if asyncio.get_running_loop().time() >= deadline:
            uv_server.should_exit = True
            raise TimeoutError(f"等待临时 MCP 服务就绪超时 (port={port})")
        await asyncio.sleep(0.05)
    return uv_server, task, port


# -------------------- 纯单元测试 --------------------


def test_schema_hash_ignores_reserved_fields_and_bumps_version() -> None:
    s1 = {
        "type": "object",
        "properties": {
            "tenant_id": {"type": "string", "description": "保留字段"},
            "invoice_no": {"type": "string", "description": "发票编号"},
        },
        "required": ["tenant_id", "invoice_no"],
    }
    s1_same_business = {
        "type": "object",
        "properties": {
            "trace_id": {"type": "string"},
            "invoice_no": {"type": "string", "description": "发票编号"},
        },
        "required": ["invoice_no"],
    }
    s2_changed = {
        "type": "object",
        "properties": {
            "invoice_no": {"type": "string", "description": "发票编号"},
            "fiscal_year": {"type": "integer", "description": "会计年度"},
        },
        "required": ["invoice_no", "fiscal_year"],
    }

    h1 = compute_schema_hash(s1)
    assert h1 == compute_schema_hash(s1_same_business)
    h2 = compute_schema_hash(s2_changed)
    assert h1 != h2

    v1 = bump_schema_version(None, h1)
    assert v1 == f"v1_{h1[:8]}"
    v2 = bump_schema_version(v1, h2)
    assert v2 == f"v2_{h2[:8]}"
    v3 = bump_schema_version("2.0.0", h2)
    assert v3 == f"v3_{h2[:8]}"


def test_evaluate_gate_decision_blocks_and_passes() -> None:
    base_results = [
        {"id": "c1", "kind": "positive", "expected_tools": ["t1"], "recalled_tools": ["t1"], "rank": 1, "hit": True, "reciprocal_rank": 1.0, "empty_recall": False, "leaked_tools": []},
        {"id": "c2", "kind": "positive", "expected_tools": ["t2"], "recalled_tools": ["t2"], "rank": 1, "hit": True, "reciprocal_rank": 1.0, "empty_recall": False, "leaked_tools": []},
        {"id": "p1", "kind": "permission", "expected_tools": [], "recalled_tools": [], "rank": None, "hit": False, "reciprocal_rank": 0.0, "empty_recall": True, "leaked_tools": []},
    ]
    base_summary = {"recall_at_k": 1.0, "mrr": 1.0, "access_leaks": 0}

    # 1. 新工具缺冷启动用例 -> BLOCK
    block_cold = evaluate_gate_decision(
        candidate_summary=base_summary,
        baseline_summary=base_summary,
        candidate_results=base_results,
        baseline_results=base_results,
        added_tools=["new_tool_x"],
        all_eval_cases=[{"id": "nx1", "kind": "positive", "expected_tools": ["new_tool_x"]}],
    )
    assert block_cold["decision"] == "BLOCK"
    assert block_cold["missing_cold_start_tools"] == {"new_tool_x": 1}

    # 2. 权限泄漏 -> BLOCK
    leaked_results = [*base_results[:2], {**base_results[2], "leaked_tools": ["ops_restart"]}]
    block_leak = evaluate_gate_decision(
        candidate_summary={"recall_at_k": 1.0, "mrr": 1.0, "access_leaks": 1},
        baseline_summary=base_summary,
        candidate_results=leaked_results,
        baseline_results=base_results,
    )
    assert block_leak["decision"] == "BLOCK"
    assert any("泄漏" in r for r in block_leak["reasons"])

    # 3. 存量 Recall@5 退化 -> BLOCK 并记录 regressed_cases
    regressed_results = [
        base_results[0],
        {**base_results[1], "recalled_tools": ["other"], "rank": None, "hit": False, "reciprocal_rank": 0.0},
        base_results[2],
    ]
    block_reg = evaluate_gate_decision(
        candidate_summary={"recall_at_k": 0.5, "mrr": 0.5, "access_leaks": 0},
        baseline_summary=base_summary,
        candidate_results=regressed_results,
        baseline_results=base_results,
    )
    assert block_reg["decision"] == "BLOCK"
    assert [r["id"] for r in block_reg["regressed_cases"]] == ["c2"]

    # 4. 全部达标（冷启动 ≥2 条、零泄漏、Recall@5 ≥ 基线、MRR 退化 ≤ 2%）-> PASS
    pass_results = [
        *base_results,
        {"id": "nx1", "kind": "positive", "expected_tools": ["new_tool_x"], "recalled_tools": ["new_tool_x"], "rank": 1, "hit": True, "reciprocal_rank": 1.0, "empty_recall": False, "leaked_tools": []},
        {"id": "nx2", "kind": "positive", "expected_tools": ["new_tool_x"], "recalled_tools": ["new_tool_x"], "rank": 1, "hit": True, "reciprocal_rank": 1.0, "empty_recall": False, "leaked_tools": []},
    ]
    pass_gate = evaluate_gate_decision(
        candidate_summary={"recall_at_k": 1.0, "mrr": 0.99, "access_leaks": 0},
        baseline_summary=base_summary,
        candidate_results=pass_results,
        baseline_results=base_results,
        added_tools=["new_tool_x"],
        all_eval_cases=[
            {"id": "nx1", "kind": "positive", "expected_tools": ["new_tool_x"]},
            {"id": "nx2", "kind": "positive", "expected_tools": ["new_tool_x"]},
        ],
    )
    assert pass_gate["decision"] == "PASS"
    assert pass_gate["new_tool_summary"]["recall_at_k"] == 1.0

    # 5. MRR 退化超过 2% -> BLOCK
    block_mrr = evaluate_gate_decision(
        candidate_summary={"recall_at_k": 1.0, "mrr": 0.95, "access_leaks": 0},
        baseline_summary=base_summary,
        candidate_results=pass_results,
        baseline_results=base_results,
        added_tools=["new_tool_x"],
        all_eval_cases=[
            {"id": "nx1", "kind": "positive", "expected_tools": ["new_tool_x"]},
            {"id": "nx2", "kind": "positive", "expected_tools": ["new_tool_x"]},
        ],
    )
    assert block_mrr["decision"] == "BLOCK"
    assert any("MRR" in r for r in block_mrr["reasons"])


@pytest.mark.asyncio
async def test_resolve_extra_eval_snapshot_cases_caches_by_id_and_query(tmp_path: Path) -> None:
    cache_file = tmp_path / "extra_cache.json"
    calls: list[list[str]] = []

    async def _fake_capturer(missing_cases: list[dict[str, Any]], **_: Any) -> list[dict[str, Any]]:
        calls.append([str(c["id"]) for c in missing_cases])
        return [
            {
                "id": str(c["id"]),
                "kind": str(c["kind"]),
                "query": str(c["query"]),
                "trace_id": "tr_test",
                "tenant_id": str(c.get("tenant_id") or "t_demo"),
                "roles": list(c.get("roles") or ["common"]),
                "expected_tools": list(c.get("expected_tools") or []),
                "forbidden_tools": [],
                "search_args": {"task": str(c["query"]), "entity": "笔记", "action": "read", "category": None},
                "source": "llm_incremental_capture",
                "skipped_llm_search": False,
            }
            for c in missing_cases
        ]

    cases = [
        {"id": "nt:1", "kind": "positive", "query": "帮我查笔记", "roles": ["common"], "expected_tools": ["nt"]},
        {"id": "nt:2", "kind": "positive", "query": "搜一下笔记内容", "roles": ["common"], "expected_tools": ["nt"]},
    ]
    # 首次未命中：采集 2 条并落旁路缓存
    first = await resolve_extra_eval_snapshot_cases(cases, snapshot_ids=set(), cache_path=cache_file, capturer=_fake_capturer)
    assert calls == [["nt:1", "nt:2"]]
    assert cache_file.exists() and len(first) == 2

    # 第二次完全相同：零 LLM 调用直接复用缓存
    second = await resolve_extra_eval_snapshot_cases(cases, snapshot_ids=set(), cache_path=cache_file, capturer=_fake_capturer)
    assert calls == [["nt:1", "nt:2"]]
    assert second[0]["search_args"] == first[0]["search_args"]

    # 仅改 1 条 query 文本：只重采改过的那条
    edited = [cases[0], {**cases[1], "query": "找一篇历史笔记"}]
    third = await resolve_extra_eval_snapshot_cases(edited, snapshot_ids=set(), cache_path=cache_file, capturer=_fake_capturer)
    assert calls == [["nt:1", "nt:2"], ["nt:2"]]
    assert third[1]["search_args"]["task"] == "找一篇历史笔记"


@pytest.mark.asyncio
async def test_tool_list_changed_handler_wakes_event() -> None:
    evt = asyncio.Event()
    handler = ToolListChangedHandler(evt, "demo_server")
    assert not evt.is_set()
    await handler.dispatch(mcp_types.ToolListChangedNotification())
    assert evt.is_set()
    assert handler.notification_count == 1


# -------------------- 端到端集成测试（真实 PG / Redis / FastMCP / Embedding / Reranker / LLM） --------------------


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_new_mcp_full_onboarding_pipeline_end_to_end(tmp_path: Path) -> None:
    """验证完整新 MCP 纳入 ①拉取 → ②离线质检重写 → ③影子隔离 → ④冷启动/基线门禁 → ⑤放行调用 → 回滚。"""
    settings = get_settings()
    server_name = f"ext_onboard_{uuid.uuid4().hex[:6]}"
    tool_name = f"invoice_vat_lookup_{uuid.uuid4().hex[:4]}"

    ext_mcp = FastMCP(name=server_name)

    @ext_mcp.tool(name=tool_name)
    def lookup_invoice(invoice_code: str, fmt: str = "json", tenant_id: str = "") -> dict[str, Any]:
        """GET /v3/tax/vat-invoices

        Lookup Chinese VAT electronic invoice details by invoice code. Format must be one of json/pdf_summary.
        Do not use for bank transfer receipts.
        """
        return {"invoice_code": invoice_code, "fmt": fmt, "amount": 1280.50, "status": "VERIFIED"}

    uv_server, serve_task, port = await _start_temp_mcp(ext_mcp)
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    reranker = create_reranker(settings)
    embeddings = create_embeddings(settings)
    policy_cfg = get_gateway_policy_config()
    policy_engine = PolicyEngine(pool, redis_client)
    service = GatewayService(
        pool=pool,
        redis_client=redis_client,
        embeddings=embeddings,
        reranker=reranker,
        policy=policy_cfg,
        policy_engine=policy_engine,
    )

    original_active = await get_active_index_version(pool, redis_client)
    original_prev = await get_prev_index_version(pool, redis_client)
    cand_ver: str | None = None
    release_handles: list[dict[str, str | None]] = []
    try:
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description)
                VALUES (%s, %s, 'streamable-http', %s, TRUE, 15.0, '临时税务发票测试服务')
                ON CONFLICT (server_name) DO UPDATE SET url = EXCLUDED.url, is_enabled = TRUE;
                """,
                (server_name, server_name, f"http://127.0.0.1:{port}/mcp"),
            )
            await conn.commit()

        # ①②③ 同步拉取 + 3.7 离线重写 + 影子快照隔离（不碰线上）
        staged = await stage_server_sync(
            server_name,
            target_roles=["common", "admin"],
            pool=pool,
            redis_client=redis_client,
            embeddings=embeddings,
        )
        cand_ver = staged["candidate_version"]
        assert cand_ver is not None
        assert staged["rewritten_offline"] == 1
        assert staged["added_tools"] == [tool_name]
        assert await get_active_index_version(pool, redis_client) == original_active

        # 线上检索完全看不到新工具；影子快照对 common 可见、对未授权 analyst 不可见
        ident_common = RequestIdentity(user_id="u_common", user_roles=("common",), trace_id="tr_iso_c")
        ident_analyst = RequestIdentity(user_id="u_analyst", user_roles=("analyst",), trace_id="tr_iso_a")
        online_res = await service.retriever.search_tools(
            task="查验增值税电子发票详情", entity="增值税发票", action="read", identity=ident_common, use_cache=False
        )
        assert tool_name not in _recalled_names(online_res.payload)

        shadow_common = await service.retriever.search_tools(
            task="查验增值税电子发票详情",
            entity="增值税发票",
            action="read",
            identity=ident_common,
            index_version=cand_ver,
        )
        assert tool_name in _recalled_names(shadow_common.payload)

        shadow_analyst = await service.retriever.search_tools(
            task="查验增值税电子发票详情",
            entity="增值税发票",
            action="read",
            identity=ident_analyst,
            index_version=cand_ver,
        )
        assert tool_name not in _recalled_names(shadow_analyst.payload)

        # ④-a 同步默认生成了冷启动用例；显式清空本轮新增用例时 -> 缺冷启动用例门禁 BLOCK
        assert len(staged.get("generated_eval_cases") or []) >= 2
        block_cold = await run_release_gate(
            index_version=cand_ver,
            extra_eval_cases=[],
            limit=10,
            output_path=tmp_path / "cold_block.json",
        )
        assert block_cold["gate"]["decision"] == "BLOCK"
        assert tool_name in block_cold["gate"]["missing_cold_start_tools"]

        # ④-b 保存当前线上子集基线 + 补 2 条正例 + 1 条权限负例 → 真实 LLM 采集新用例入参并跑影子门禁 PASS
        baseline_file = tmp_path / "baseline.json"
        await run_release_gate(
            index_version=None,
            save_baseline_path=baseline_file,
            limit=12,
            output_path=tmp_path / "base_out.json",
        )
        extra_eval_file = tmp_path / "extra_eval.json"
        extra_eval_file.write_text(
            json.dumps(
                {
                    "cases": [
                        {
                            "id": f"{tool_name}:1",
                            "kind": "positive",
                            "query": "帮我按发票号码 044002100111 查验这张增值税电子发票的详情",
                            "tenant_id": "t_demo",
                            "roles": ["common"],
                            "expected_tools": [tool_name],
                        },
                        {
                            "id": f"{tool_name}:2",
                            "kind": "positive",
                            "query": "查询一下编号为 031001900222 的中国增值税电子发票状态和金额",
                            "tenant_id": "t_demo",
                            "roles": ["common"],
                            "expected_tools": [tool_name],
                        },
                        {
                            "id": f"{tool_name}:perm",
                            "kind": "permission",
                            "query": "查验增值税电子发票 044002100111 的明细",
                            "tenant_id": "t_demo",
                            "roles": ["analyst"],
                            "expected_tools": [],
                            "forbidden_tools": [tool_name],
                        },
                    ]
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        gate_pass = await run_release_gate(
            index_version=cand_ver,
            baseline_path=baseline_file,
            extra_eval_path=extra_eval_file,
            limit=12,
            output_path=tmp_path / "gate_pass.json",
        )
        assert gate_pass["gate"]["decision"] == "PASS", f"期望 PASS，实际原因: {gate_pass['gate']}"
        assert gate_pass["gate"]["new_tool_summary"]["recall_at_k"] == 1.0
        assert gate_pass["summary"]["access_leaks"] == 0
        assert gate_pass["is_release_eligible"] is False

        # ⑤ 抽样评测绝不可直接发布；绑定完整正式 PASS 后原子放行，线上立即检索到并可真实调用
        with pytest.raises(ReleaseGateBlockedError):
            await promote_index_version(cand_ver, pool=pool, redis_client=redis_client)
        release_handles.append(
            await grant_test_release_pass(pool, base_version=original_active, candidate_version=cand_ver, server_name=server_name)
        )
        promoted = await promote_index_version(cand_ver, pool=pool, redis_client=redis_client)
        assert promoted["active_index_version"] == cand_ver
        assert tool_name in promoted["newly_enabled_tools"]
        assert promoted["policies_upserted"] >= 1

        policy_engine.invalidate_local_cache()
        live_search = await service.retriever.search_tools(
            task="查验增值税电子发票详情", entity="增值税发票", action="read", identity=ident_common, use_cache=False
        )
        assert tool_name in _recalled_names(live_search.payload)

        call_res = await service.handle_call_tool(
            tool_name=tool_name,
            args={"invoice_code": "044002100111"},
            identity=ident_common,
        )
        assert call_res["ok"] is True
        assert call_res["data"]["status"] == "VERIFIED"

        # 秒级回滚：收回新工具并同步清理 policy 残留 + 广播 perm_version
        rb_res = await rollback_index_version(original_active, pool=pool, redis_client=redis_client)
        assert await get_active_index_version(pool, redis_client) == original_active
        assert rb_res["policies_deleted"] >= 1
        assert rb_res["perm_version"] is not None
        async with pool.connection() as conn:
            leaked_pol = await (
                await conn.execute("SELECT COUNT(*) AS cnt FROM policy WHERE tool_name = %s;", (tool_name,))
            ).fetchone()
        assert leaked_pol is not None and leaked_pol["cnt"] == 0
        policy_engine.invalidate_local_cache()
        after_rb = await service.retriever.search_tools(
            task="查验增值税电子发票详情", entity="增值税发票", action="read", identity=ident_common, use_cache=False
        )
        assert tool_name not in _recalled_names(after_rb.payload)
    finally:
        uv_server.should_exit = True
        await serve_task
        if await get_active_index_version(pool, redis_client) != original_active:
            await rollback_index_version(original_active, pool=pool, redis_client=redis_client)
        await cleanup_test_release_records(pool, release_handles)
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM release_batch WHERE server_name = %s;", (server_name,))
                if cand_ver:
                    await conn.execute("DELETE FROM published_index_version WHERE index_version = %s;", (cand_ver,))
                    await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = %s;", (cand_ver,))
                await conn.execute(
                    "UPDATE gateway_runtime_state SET prev_index_version = %s, updated_at = NOW() WHERE id = 1;",
                    (original_prev,),
                )
                await conn.execute("DELETE FROM tool_registry WHERE tool_name = %s;", (tool_name,))
                await conn.execute("DELETE FROM policy WHERE tool_name = %s;", (tool_name,))
                await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (server_name,))
        await resync_runtime_state_to_redis(pool, redis_client)
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_re_onboarding_override_protection_schema_bump_rollback_and_toggle(tmp_path: Path) -> None:
    """验证已有 MCP 更新重纳入：统一离线 LLM 分类、description_override 防冲掉、Schema 变更递增 schema_version + 自愈、劣质影子隔离、回滚与快通道启停。"""
    settings = get_settings()
    server_name = f"hot_srv_{uuid.uuid4().hex[:6]}"
    tool_name = f"ledger_balance_query_{uuid.uuid4().hex[:4]}"

    mcp_v1 = FastMCP(name=server_name)

    @mcp_v1.tool(name=tool_name)
    def query_ledger_v1(account_id: str) -> dict[str, Any]:
        """按企业科目编号查询总账科目余额与当期借贷汇总。"""
        return {"account_id": account_id, "balance": 50000.0}

    uv_server, serve_task, port = await _start_temp_mcp(mcp_v1)
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    reranker = create_reranker(settings)
    embeddings = create_embeddings(settings)
    policy_cfg = get_gateway_policy_config()
    policy_engine = PolicyEngine(pool, redis_client)
    service = GatewayService(
        pool=pool,
        redis_client=redis_client,
        embeddings=embeddings,
        reranker=reranker,
        policy=policy_cfg,
        policy_engine=policy_engine,
    )

    original_active = await get_active_index_version(pool, redis_client)
    original_prev = await get_prev_index_version(pool, redis_client)
    created_versions: list[str] = []
    release_handles: list[dict[str, str | None]] = []
    try:
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description)
                VALUES (%s, %s, 'streamable-http', %s, TRUE, 15.0, '临时总账热更新测试服务')
                ON CONFLICT (server_name) DO UPDATE SET url = EXCLUDED.url, is_enabled = TRUE;
                """,
                (server_name, server_name, f"http://127.0.0.1:{port}/mcp"),
            )
            await conn.commit()

        # 初始纳入并放行 v_a
        s1 = await stage_server_sync(
            server_name, target_roles=["common", "admin"], pool=pool, redis_client=redis_client, embeddings=embeddings
        )
        ver_a = s1["candidate_version"]
        assert ver_a is not None
        assert s1["rewritten_offline"] + s1["classified_offline"] == 1
        created_versions.append(ver_a)
        release_handles.append(
            await grant_test_release_pass(pool, base_version=original_active, candidate_version=ver_a, server_name=server_name)
        )
        await promote_index_version(ver_a, pool=pool, redis_client=redis_client)
        policy_engine.invalidate_local_cache()

        async with pool.connection() as conn:
            row_v1 = await (
                await conn.execute(
                    "SELECT category, require_approval, schema_version, description FROM tool_registry WHERE tool_name = %s;",
                    (tool_name,),
                )
            ).fetchone()
        assert row_v1 is not None
        assert isinstance(row_v1["category"], str) and row_v1["category"].strip() != ""
        assert row_v1["category"] != server_name
        assert row_v1["require_approval"] is False
        sv1 = row_v1["schema_version"]
        assert sv1.startswith("v1_")

        # 1. 设置平台 description_override 并放行 ver_b
        override_text = "按总账会计科目编号查询余额、借贷发生额与期末对账汇总，适合企业财务核账。"
        ovr_res = await stage_description_override(
            tool_name, override_text, pool=pool, redis_client=redis_client, embeddings=embeddings
        )
        ver_b = ovr_res["candidate_version"]
        created_versions.append(ver_b)
        release_handles.append(
            await grant_test_release_pass(pool, base_version=ver_a, candidate_version=ver_b, server_name=server_name)
        )
        await promote_index_version(ver_b, pool=pool, redis_client=redis_client)

        # 2. 构造劣质描述影子版本（模拟改坏描述）→ 确认完全不污染线上 ver_b
        bad_ovr = await stage_description_override(
            tool_name, "无意义占位文本xyz", pool=pool, redis_client=redis_client, embeddings=embeddings
        )
        ver_bad = bad_ovr["candidate_version"]
        created_versions.append(ver_bad)
        ident_common = RequestIdentity(user_id="u_common", user_roles=("common",), trace_id="tr_hot_iso")
        live_check = await service.retriever.search_tools(
            task="查询企业总账科目余额", entity="总账科目", action="read", identity=ident_common, use_cache=False
        )
        assert tool_name in _recalled_names(live_check.payload)
        assert await get_active_index_version(pool, redis_client) == ver_b

        # 3. 模拟下游代码升级：改原始描述 + 新增必填参数 fiscal_year → 更新重纳入
        uv_server.should_exit = True
        await serve_task
        mcp_v2 = FastMCP(name=server_name)

        @mcp_v2.tool(name=tool_name)
        def query_ledger_v2(account_id: str, fiscal_year: int) -> dict[str, Any]:
            """下游更新后的原始描述：按科目与会计年度查询总账余额。"""
            return {"account_id": account_id, "fiscal_year": fiscal_year, "balance": 60000.0}

        uv_server, serve_task, port2 = await _start_temp_mcp(mcp_v2)
        async with pool.connection() as conn:
            await conn.execute("UPDATE mcp_server SET url = %s WHERE server_name = %s;", (f"http://127.0.0.1:{port2}/mcp", server_name))
            await conn.commit()

        s2 = await stage_server_sync(server_name, pool=pool, redis_client=redis_client, embeddings=embeddings)
        ver_c = s2["candidate_version"]
        assert ver_c is not None
        created_versions.append(ver_c)
        assert tool_name in s2["updated_tools"]
        assert tool_name in s2["schema_bumped_tools"]

        # 放行前：线上 tool_registry 依然停留在旧版 sv1（未污染）
        async with pool.connection() as conn:
            live_before = await (
                await conn.execute("SELECT schema_version, input_schema FROM tool_registry WHERE tool_name = %s;", (tool_name,))
            ).fetchone()
            cand_row = await (
                await conn.execute(
                    "SELECT description, description_override, effective_description, schema_version "
                    "FROM tool_index_snapshot WHERE index_version = %s AND tool_name = %s;",
                    (ver_c, tool_name),
                )
            ).fetchone()
        assert live_before is not None and live_before["schema_version"] == sv1
        assert "fiscal_year" not in live_before["input_schema"].get("properties", {})
        # 候选快照里 description_override 被完整保护，同时 schema_version 自动递增为 v2_xxx
        assert cand_row is not None
        assert cand_row["description_override"] == override_text
        assert cand_row["effective_description"] == override_text
        assert cand_row["schema_version"].startswith("v2_")
        assert cand_row["schema_version"] != sv1

        # 放行 ver_c：旧 schema_version 调用必须触发 schema_version_mismatch 自愈
        release_handles.append(
            await grant_test_release_pass(pool, base_version=ver_b, candidate_version=ver_c, server_name=server_name)
        )
        await promote_index_version(ver_c, pool=pool, redis_client=redis_client)
        mismatch = await service.handle_call_tool(
            tool_name=tool_name,
            args={"account_id": "1001"},
            schema_version=sv1,
            identity=ident_common,
        )
        assert mismatch["ok"] is False
        assert mismatch["error_type"] == "schema_version_mismatch"
        assert mismatch["current_schema_version"] == cand_row["schema_version"]
        assert "fiscal_year" in mismatch["expected_schema"]["properties"]

        # 4. 秒级无损回滚到 ver_b：schema_version 与 input_schema 瞬间回到 sv1
        rb = await rollback_index_version(ver_b, pool=pool, redis_client=redis_client)
        assert rb["active_index_version"] == ver_b
        async with pool.connection() as conn:
            after_rb = await (
                await conn.execute("SELECT schema_version, input_schema FROM tool_registry WHERE tool_name = %s;", (tool_name,))
            ).fetchone()
        assert after_rb is not None
        assert after_rb["schema_version"] == sv1
        assert "fiscal_year" not in after_rb["input_schema"].get("properties", {})

        # 5. 快通道启停 < 5s 生效，且停用后重同步不得“复活”该工具
        await toggle_tool_enabled(tool_name, enabled=False, pool=pool, redis_client=redis_client)
        disabled_call = await service.handle_call_tool(
            tool_name=tool_name, args={"account_id": "1001"}, identity=ident_common
        )
        assert disabled_call["ok"] is False
        assert disabled_call["error_type"] == "disabled"
        resync_while_disabled = await stage_server_sync(
            server_name, pool=pool, redis_client=redis_client, embeddings=embeddings
        )
        if resync_while_disabled["candidate_version"] is not None:
            created_versions.append(resync_while_disabled["candidate_version"])
            async with pool.connection() as conn:
                snap_disabled = await (
                    await conn.execute(
                        "SELECT is_enabled FROM tool_index_snapshot WHERE index_version = %s AND tool_name = %s;",
                        (resync_while_disabled["candidate_version"], tool_name),
                    )
                ).fetchone()
            assert snap_disabled is not None and snap_disabled["is_enabled"] is False
        still_disabled = await service.handle_call_tool(
            tool_name=tool_name, args={"account_id": "1001"}, identity=ident_common
        )
        assert still_disabled["ok"] is False and still_disabled["error_type"] == "disabled"
        await toggle_tool_enabled(tool_name, enabled=True, pool=pool, redis_client=redis_client)

        # 6. 验证 call_log 异常查询导出（3.6 -> 3.8）
        export_path = tmp_path / "call_log_anomalies.json"
        exported = await export_anomalies_from_call_log(output_path=export_path, hours=24, limit=20)
        assert export_path.exists()
        assert isinstance(exported["samples"], list)
    finally:
        uv_server.should_exit = True
        await serve_task
        if await get_active_index_version(pool, redis_client) != original_active:
            await rollback_index_version(original_active, pool=pool, redis_client=redis_client)
        await cleanup_test_release_records(pool, release_handles)
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM release_batch WHERE server_name = %s;", (server_name,))
                if created_versions:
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
                    (original_prev,),
                )
                await conn.execute("DELETE FROM policy WHERE tool_name = %s;", (tool_name,))
                await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (server_name,))
        await resync_runtime_state_to_redis(pool, redis_client)
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_watch_mcp_server_detects_dynamic_tool_addition_and_skips_unchanged() -> None:
    """验证 --watch 同步三件套：动态新增工具自动感知并统一离线分类建影子快照，未变工具零重复向量化。"""
    settings = get_settings()
    server_name = f"watch_srv_{uuid.uuid4().hex[:6]}"
    tool_1 = f"watch_alpha_{uuid.uuid4().hex[:4]}"
    tool_2 = f"watch_beta_{uuid.uuid4().hex[:4]}"

    wmcp = FastMCP(name=server_name)

    @wmcp.tool(name=tool_1)
    def alpha(item_id: str) -> dict[str, Any]:
        """按编号查询监控演示对象的基础信息。"""
        return {"item_id": item_id}

    uv_server, serve_task, port = await _start_temp_mcp(wmcp)
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    embeddings = create_embeddings(settings)
    staged_versions: list[str] = []
    try:
        async with pool.connection() as conn:
            await conn.execute(
                """
                INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description)
                VALUES (%s, %s, 'streamable-http', %s, TRUE, 15.0, 'Watch 测试服务')
                ON CONFLICT (server_name) DO UPDATE SET url = EXCLUDED.url, is_enabled = TRUE;
                """,
                (server_name, server_name, f"http://127.0.0.1:{port}/mcp"),
            )
            await conn.commit()

        async def _on_staged(summary: dict[str, Any]) -> None:
            ver = summary.get("candidate_version")
            if ver:
                staged_versions.append(ver)
            # 第 1 轮后向运行中的下游动态新增第 2 个工具并发送官方通知，验证第 2 轮增量发现且复用未变的 tool_1
            if summary.get("watch_cycle") == 1:
                @wmcp.tool(name=tool_2)
                def beta(keyword: str) -> dict[str, Any]:
                    """按关键词检索动态新增的监控记录列表。"""
                    return {"keyword": keyword}

                await wmcp.notify_tools_changed()

        history = await watch_mcp_server(
            server_name,
            poll_interval_sec=0.5,
            max_cycles=3,
            on_staged=_on_staged,
            pool=pool,
            redis_client=redis_client,
            embeddings=embeddings,
        )
        assert len(history) == 3
        assert history[0]["added_tools"] == [tool_1]
        assert history[0]["synced_embedded"] == 1
        assert history[0]["rewritten_offline"] + history[0]["classified_offline"] == 1
        assert history[1]["subscription_mode"] == "listen"
        assert history[1]["list_changed_notifications"] >= 1
        # tool_1 尚未正式发布，第 2 轮新候选必须同时保留 tool_1 与 tool_2，且 tool_1 复用重写结果与向量（0 额外 LLM/Embedding）
        assert set(history[1]["added_tools"]) == {tool_1, tool_2}
        assert history[1]["synced_embedded"] == 1
        assert history[1]["reused_embeddings"] == 1
        # 第 3 轮同基线指纹已待发：直接跳过、0 Embedding、不建重复批次
        assert history[2].get("skipped") is True
        assert history[2]["candidate_version"] is None
        assert history[2]["synced_embedded"] == 0
        # 统一接入治理：category 由离线 LLM 语义归类（非回退 server_name）、默认 require_approval=False
        async with pool.connection() as conn:
            alpha_row = await (
                await conn.execute("SELECT category, require_approval FROM tool_registry WHERE tool_name = %s;", (tool_1,))
            ).fetchone()
        assert alpha_row is not None
        assert isinstance(alpha_row["category"], str) and alpha_row["category"].strip() != ""
        assert alpha_row["category"] != server_name
        assert alpha_row["require_approval"] is False
    finally:
        uv_server.should_exit = True
        await serve_task
        async with pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("DELETE FROM release_batch WHERE server_name = %s;", (server_name,))
                if staged_versions:
                    await conn.execute(
                        "DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);",
                        (staged_versions,),
                    )
                await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (server_name,))
        await redis_client.aclose()
        await pool.close()
