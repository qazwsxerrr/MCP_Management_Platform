"""04 发布批次与导入治理专项回归测试（覆盖门禁边界、批次追踪、旧候选失效、跨批次累计题集、并发、中断恢复与回滚）。"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest

from backend.control.api.app import create_web_api_app
from backend.control.evaluation.gate import evaluate_gate_decision, summarize
from backend.control.release import (
    ReleaseConflictError,
    ReleaseGateBlockedError,
    promote_index_version,
    rollback_index_version,
)
from backend.control.release_store import (
    _ser_eval_run,
    attach_override_candidate,
    build_retrieval_config_snapshot,
    complete_release_sync,
    compute_eval_cases_hash,
    create_release_batch,
    evaluate_release_eligibility,
    generate_eval_run_id,
    get_formal_baseline,
    get_release_batch_detail,
    list_release_batches,
    merge_eval_cases,
    save_eval_run,
    set_release_eval_job,
    strip_nested_summary_fields,
    update_release_eval_cases,
)
from backend.control.snapshot import clone_snapshot, generate_candidate_version
from backend.core.database import (
    RuntimeVersionState,
    create_pg_pool,
    create_redis_client,
    read_runtime_state_from_pg,
    resync_runtime_state_to_redis,
)
from backend.core.settings import get_settings
from conftest import cleanup_test_release_records, grant_test_release_pass


# ==================== 纯单元测试：指标口径、累计合并、发布资格 ====================


def test_gate_mrr_absolute_drop_boundary_and_no_extra_single_tool_block() -> None:
    """严格验证 04 发布指标：MRR 按绝对降幅 ≤0.02（0.80->0.78 PASS, 0.80->0.77 BLOCK），不设单工具召回阻断。"""
    base_summary = {"recall_at_k": 0.90, "mrr": 0.80, "access_leaks": 0}
    cand_results = [
        {"id": "old1", "kind": "positive", "expected_tools": ["t_old"], "recalled_tools": ["t_old"], "rank": 1, "hit": True, "reciprocal_rank": 1.0, "empty_recall": False, "leaked_tools": []},
        # 新增工具两条正例均未命中，但整体 Recall@5 / MRR 达标时绝不因单工具 0 命中额外阻断
        {"id": "new1", "kind": "positive", "expected_tools": ["t_new"], "recalled_tools": ["t_old"], "rank": None, "hit": False, "reciprocal_rank": 0.0, "empty_recall": False, "leaked_tools": []},
        {"id": "new2", "kind": "positive", "expected_tools": ["t_new"], "recalled_tools": ["t_old"], "rank": None, "hit": False, "reciprocal_rank": 0.0, "empty_recall": False, "leaked_tools": []},
        {"id": "p1", "kind": "permission", "expected_tools": [], "recalled_tools": [], "rank": None, "hit": False, "reciprocal_rank": 0.0, "empty_recall": True, "leaked_tools": []},
    ]
    cases = [
        {"id": "new1", "kind": "positive", "expected_tools": ["t_new"]},
        {"id": "new2", "kind": "positive", "expected_tools": ["t_new"]},
    ]
    summary_078 = {**summarize(cand_results), "recall_at_k": 0.90, "mrr": 0.78}
    g_pass = evaluate_gate_decision(
        candidate_summary=summary_078, baseline_summary=base_summary, candidate_results=cand_results,
        added_tools=["t_new"], all_eval_cases=cases, require_baseline=True, require_access_coverage=True,
    )
    assert g_pass["decision"] == "PASS"
    assert g_pass["deltas"]["mrr_abs_drop"] == 0.02
    assert g_pass["new_tool_summary"]["recall_at_k"] == 0.0  # 仅诊断展示，不阻断

    # MRR = 0.77（绝对降幅 0.03 > 0.02）-> BLOCK
    summary_077 = {**summary_078, "mrr": 0.77}
    g_block = evaluate_gate_decision(
        candidate_summary=summary_077, baseline_summary=base_summary, candidate_results=cand_results,
        added_tools=["t_new"], all_eval_cases=cases, require_baseline=True, require_access_coverage=True,
    )
    assert g_block["decision"] == "BLOCK"
    assert any("MRR" in r for r in g_block["reasons"])

    # 未执行权限用例时不得计作零泄漏
    no_access = summarize([r for r in cand_results if r["kind"] == "positive"])
    g_no_acc = evaluate_gate_decision(
        candidate_summary={**no_access, "recall_at_k": 0.95, "mrr": 0.80},
        baseline_summary=base_summary, candidate_results=cand_results[:3],
        require_baseline=True, require_access_coverage=True,
    )
    assert g_no_acc["decision"] == "BLOCK"
    assert any("权限" in r for r in g_no_acc["reasons"])

    # 缺少正式基线时 require_baseline=True 必须 BLOCK
    g_no_base = evaluate_gate_decision(
        candidate_summary=summary_078, baseline_summary=None, candidate_results=cand_results,
        require_baseline=True, require_access_coverage=True,
    )
    assert g_no_base["decision"] == "BLOCK"


def test_merge_eval_cases_dedup_and_query_change_invalidates_search_args() -> None:
    inherited = [
        {"id": "c1", "kind": "positive", "query": "查库存", "expected_tools": ["inv_get"], "search_args": {"task": "查库存", "entity": "库存", "action": "read", "category": None}},
        {"id": "c2", "kind": "positive", "query": "查订单", "expected_tools": ["ord_get"], "search_args": {"task": "查订单", "entity": "订单", "action": "read", "category": None}},
    ]
    batch1 = [
        {"id": "c2", "kind": "positive", "query": "查历史订单", "expected_tools": ["ord_get"]},  # 改了 query -> 必须清旧 search_args
        {"id": "c3", "kind": "positive", "query": "查物流", "expected_tools": ["ship_get"]},
    ]
    m1 = merge_eval_cases(inherited, batch1)
    by_id = {c["id"]: c for c in m1}
    assert list(by_id.keys()) == ["c1", "c2", "c3"]
    assert "search_args" in by_id["c1"]
    assert "search_args" not in by_id["c2"]
    assert compute_eval_cases_hash(inherited) != compute_eval_cases_hash(m1)


def test_evaluate_release_eligibility_matrix() -> None:
    cfg = build_retrieval_config_snapshot()
    state = RuntimeVersionState("v1_seed", None, 10, 5)
    base_cases = [{"id": "c1", "kind": "positive", "query": "q1", "expected_tools": ["t1"]}]
    base = {"eval_run_id": "base_1", "index_version": "v1_seed", "eval_cases": base_cases}
    batch = {
        "release_id": "rel_1", "base_version": "v1_seed", "current_candidate_version": "cand_2",
        "status": "staged", "sync_job_id": None, "eval_job_id": None, "eval_cases": [], "eligible_eval_run_id": "ev_1",
    }
    ev = {
        "eval_run_id": "ev_1", "release_id": "rel_1", "run_kind": "candidate_gate", "index_version": "cand_2",
        "baseline_version": "v1_seed", "baseline_eval_run_id": "base_1", "is_release_eligible": True,
        "retrieval_config": cfg, "eval_cases_hash": compute_eval_cases_hash(base_cases), "gate": {"decision": "PASS"},
    }
    ok, reasons = evaluate_release_eligibility(
        batch=batch, target_version="cand_2", current_state=state, eligible_eval=ev, active_baseline=base, current_retrieval_cfg=cfg
    )
    assert ok and reasons == []

    # 旧候选被替代
    ok_old, _ = evaluate_release_eligibility(
        batch=batch, target_version="cand_1", current_state=state, eligible_eval=ev, active_baseline=base, current_retrieval_cfg=cfg
    )
    assert not ok_old

    # 中断的 sync / eval 任务绝不得视作可发布
    ok_int_sync, r_sync = evaluate_release_eligibility(
        batch={**batch, "status": "syncing", "sync_job_id": "dead_job"}, target_version="cand_2",
        current_state=state, eligible_eval=ev, active_baseline=base, current_retrieval_cfg=cfg, running_job_ids=set(),
    )
    assert not ok_int_sync and any("中断" in r for r in r_sync)

    ok_int_eval, r_eval = evaluate_release_eligibility(
        batch={**batch, "eval_job_id": "dead_eval"}, target_version="cand_2",
        current_state=state, eligible_eval=ev, active_baseline=base, current_retrieval_cfg=cfg, running_job_ids=set(),
    )
    assert not ok_int_eval and any("中断" in r for r in r_eval)

    # 抽样/调参不可发布
    ok_dbg, _ = evaluate_release_eligibility(
        batch=batch, target_version="cand_2", current_state=state,
        eligible_eval={**ev, "run_kind": "debug_sample", "is_release_eligible": False},
        active_baseline=base, current_retrieval_cfg=cfg,
    )
    assert not ok_dbg

    # 检索配置漂移不可发布
    ok_cfg, _ = evaluate_release_eligibility(
        batch=batch, target_version="cand_2", current_state=state, eligible_eval=ev, active_baseline=base,
        current_retrieval_cfg={**cfg, "rerank_model": "other-reranker"},
    )
    assert not ok_cfg


def test_eval_summary_strips_nested_baseline_summary() -> None:
    """确保评测摘要持久化与读取均只保留单层自身指标，防止连续发布造成递归嵌套膨胀。"""
    nested = {
        "recall_at_k": 0.98,
        "mrr": 0.96,
        "baseline_summary": {
            "recall_at_k": 0.97,
            "baseline_summary": {"recall_at_k": 0.95},
        },
    }
    clean = strip_nested_summary_fields(nested)
    assert clean == {"recall_at_k": 0.98, "mrr": 0.96}
    assert "baseline_summary" not in clean

    serialized = _ser_eval_run(
        {
            "eval_run_id": "eval_v3",
            "summary": nested,
            "baseline_summary": nested["baseline_summary"],
        }
    )
    assert serialized is not None
    assert "baseline_summary" not in serialized["summary"]
    assert serialized["baseline_summary"] == {"recall_at_k": 0.97}
    assert "baseline_summary" not in serialized["baseline_summary"]


# ==================== 真实 PostgreSQL + Redis + FastAPI 集成闭环测试 ====================


async def _clone_test_cand(pool: Any, *, base_ver: str, cand_ver: str) -> None:
    async with pool.connection() as conn:
        async with conn.transaction():
            await clone_snapshot(conn, src_version=base_ver, dst_version=cand_ver, exclude_tools=[], base_index_version=base_ver)


@pytest.mark.integration
@pytest.mark.asyncio
async def test_release_gate_enforcement_consecutive_batches_concurrency_and_rollback() -> None:
    """覆盖未评测/BLOCK/旧PASS/改题失效/连续两批累计题集/回滚恢复基线/并发冲突/重启中断感知与 API 放行。"""
    settings = get_settings()
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    orig_state = await read_runtime_state_from_pg(pool)
    orig_active = orig_state.active_index_version
    orig_prev = orig_state.prev_index_version

    created_snaps: list[str] = []
    handles: list[dict[str, str | None]] = []
    extra_batches: list[str] = []
    try:
        # 1. 构造候选 A 并挂入批次 1（未评测直接发布 -> ReleaseGateBlockedError）
        cand_a = generate_candidate_version("cand_04_a")
        created_snaps.append(cand_a)
        await _clone_test_cand(pool, base_ver=orig_active, cand_ver=cand_a)
        batch1 = await create_release_batch(pool, server_name="mock_fleet", base_version=orig_active, operator="pytest")
        rel1 = batch1["release_id"]
        extra_batches.append(rel1)
        case_b1 = {"id": f"b1_{uuid.uuid4().hex[:4]}", "kind": "positive", "query": "批次1新增测试题", "expected_tools": ["order_get"]}
        await complete_release_sync(pool, release_id=rel1, summary={"candidate_version": cand_a, "server_name": "mock_fleet", "generated_eval_cases": [case_b1]})

        with pytest.raises(ReleaseGateBlockedError):
            await promote_index_version(cand_a, pool=pool, redis_client=redis_client)

        # 2. 写入 BLOCK 评测 -> 仍被拒绝
        await save_eval_run(
            pool,
            eval_run={
                "eval_run_id": generate_eval_run_id("blk"), "release_id": rel1, "run_kind": "candidate_gate",
                "index_version": cand_a, "baseline_version": orig_active, "baseline_eval_run_id": None,
                "is_release_eligible": False, "retrieval_config": build_retrieval_config_snapshot(settings),
                "eval_cases_hash": "", "eval_cases": [case_b1], "summary": {"recall_at_k": 0.5},
                "gate": {"decision": "BLOCK", "passed": False, "reasons": ["Recall@5 退化"]}, "results": [],
            },
        )
        with pytest.raises(ReleaseGateBlockedError):
            await promote_index_version(cand_a, pool=pool, redis_client=redis_client)

        # 3. 授予 cand_a 完整 PASS 后，再在同一批次执行覆盖生成 cand_b -> cand_a（旧候选）与 cand_b（未重评）均必须被拒绝！
        h1 = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_a)
        handles.append(h1)

        cand_b = generate_candidate_version("cand_04_b")
        created_snaps.append(cand_b)
        await _clone_test_cand(pool, base_ver=orig_active, cand_ver=cand_b)
        await attach_override_candidate(
            pool, release_id=rel1, source_version=cand_a, formal_base_version=orig_active,
            candidate_version=cand_b, tool_name="files_read_text", description_override="优化描述",
            effective_description="优化描述", server_name="mock_fleet",
        )
        with pytest.raises(ReleaseGateBlockedError):
            await promote_index_version(cand_a, pool=pool, redis_client=redis_client)
        with pytest.raises(ReleaseGateBlockedError):
            await promote_index_version(cand_b, pool=pool, redis_client=redis_client)

        # 4. 为 cand_b 授予 PASS，改题后自动撤销 PASS，再重授 PASS -> 经 Web API /api/releases/{rel1}/promote 放行
        h2 = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_b)
        handles.append(h2)
        await update_release_eval_cases(pool, release_id=rel1, cases=[case_b1, {"id": f"b1_edit_{uuid.uuid4().hex[:4]}", "kind": "positive", "query": "补题2", "expected_tools": ["order_get"]}])
        with pytest.raises(ReleaseGateBlockedError):
            await promote_index_version(cand_b, pool=pool, redis_client=redis_client)

        h3 = await grant_test_release_pass(pool, base_version=orig_active, candidate_version=cand_b)
        handles.append(h3)

        app = create_web_api_app()
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
                # 验证进程中断（eval_job_id 指向不存在的内存 job）时详情报告 interrupted_stage='eval' 且 can_promote=False
                await set_release_eval_job(pool, release_id=rel1, eval_job_id="job_gate_dead_restart")
                det_int = (await client.get(f"/api/releases/{rel1}")).json()
                assert det_int["interrupted_stage"] == "eval"
                assert det_int["can_promote"] is False
                assert (await client.post(f"/api/releases/{rel1}/promote", json={})).status_code == 409

                # 清除中断态后正式发布 cand_b
                await set_release_eval_job(pool, release_id=rel1, eval_job_id=None)
                det_ready = (await client.get(f"/api/releases/{rel1}")).json()
                assert det_ready["can_promote"] is True
                prom_resp = await client.post(f"/api/releases/{rel1}/promote", json={"notes": "batch1 promote"})
                assert prom_resp.status_code == 200
                assert prom_resp.json()["active_index_version"] == cand_b
                assert prom_resp.json()["eval_run_id"] == h3["eval_run_id"]

        # 5. 连续第 2 批继承第 1 批已发布题集 + 并发发布冲突（仅 1 成功 1 拒绝）
        base_after_b1 = await get_formal_baseline(pool, cand_b, include_results=False)
        assert base_after_b1 is not None
        b1_case_ids = {c["id"] for c in base_after_b1["eval_cases"]}
        assert case_b1["id"] in b1_case_ids

        cand_c1 = generate_candidate_version("cand_04_c1")
        cand_c2 = generate_candidate_version("cand_04_c2")
        created_snaps.extend([cand_c1, cand_c2])
        await _clone_test_cand(pool, base_ver=cand_b, cand_ver=cand_c1)
        await _clone_test_cand(pool, base_ver=cand_b, cand_ver=cand_c2)
        case_b2 = {"id": f"b2_{uuid.uuid4().hex[:4]}", "kind": "positive", "query": "批次2新增题", "expected_tools": ["order_get"]}
        hc1 = await grant_test_release_pass(pool, base_version=cand_b, candidate_version=cand_c1, eval_cases=[case_b2])
        hc2 = await grant_test_release_pass(pool, base_version=cand_b, candidate_version=cand_c2)
        handles.extend([hc1, hc2])

        r1, r2 = await asyncio.gather(
            promote_index_version(cand_c1, pool=pool, redis_client=redis_client),
            promote_index_version(cand_c2, pool=pool, redis_client=redis_client),
            return_exceptions=True,
        )
        ok_res = [r for r in (r1, r2) if isinstance(r, dict)]
        err_res = [r for r in (r1, r2) if isinstance(r, ReleaseConflictError)]
        assert len(ok_res) == 1 and len(err_res) == 1
        winner = ok_res[0]["active_index_version"]
        if winner == cand_c1:
            base_after_b2 = await get_formal_baseline(pool, cand_c1, include_results=False)
            assert base_after_b2 is not None
            b2_ids = {c["id"] for c in base_after_b2["eval_cases"]}
            assert {case_b1["id"], case_b2["id"]}.issubset(b2_ids)

        # 6. 禁止回滚至未发布候选；回滚至 orig_active 后自动恢复 orig_active 原基线与题集
        with pytest.raises(ValueError, match="从未正式发布"):
            await rollback_index_version(cand_a, pool=pool, redis_client=redis_client)

        rb = await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        assert rb["active_index_version"] == orig_active
        restored_base = await get_formal_baseline(pool, orig_active, include_results=False)
        assert restored_base is not None
        assert case_b1["id"] not in {c["id"] for c in restored_base["eval_cases"]}

        # 7. 验证列表查询零异常且能看到批次与过期标记，同时摘要无嵌套且按 baseline_eval_run_id 组合顶层 baseline_summary
        batches = await list_release_batches(pool, limit=10)
        assert any(b["release_id"] == rel1 and b["status"] == "published" for b in batches)
        detail1 = await get_release_batch_detail(pool, rel1)
        assert detail1 is not None and len(detail1["eval_runs"]) >= 2
        assert detail1["latest_eval"] is not None
        assert "baseline_summary" not in (detail1["latest_eval"].get("summary") or {})
        assert detail1["latest_eval"].get("baseline_summary") is not None
        assert "baseline_summary" not in detail1["latest_eval"]["baseline_summary"]
    finally:
        if (await read_runtime_state_from_pg(pool)).active_index_version != orig_active:
            await rollback_index_version(orig_active, pool=pool, redis_client=redis_client)
        await cleanup_test_release_records(pool, handles)
        async with pool.connection() as conn:
            async with conn.transaction():
                if extra_batches:
                    await conn.execute("DELETE FROM release_batch WHERE release_id = ANY(%s::text[]);", (extra_batches,))
                if created_snaps:
                    await conn.execute("DELETE FROM published_index_version WHERE index_version = ANY(%s::text[]);", (created_snaps,))
                    await conn.execute("DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);", (created_snaps,))
                await conn.execute("UPDATE gateway_runtime_state SET prev_index_version = %s, updated_at = NOW() WHERE id = 1;", (orig_prev,))
        await resync_runtime_state_to_redis(pool, redis_client)
        await redis_client.aclose()
        await pool.close()
