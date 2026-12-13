"""控制面评测全量指标汇总、基线对比、正式基线生成与 3.8/04 发布门禁编排。"""

from __future__ import annotations

import json
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

from loguru import logger

from backend.control.release import ReleaseConflictError
from backend.control.release_store import (
    build_retrieval_config_snapshot,
    compute_eval_cases_hash,
    fail_release_stage,
    find_release_by_candidate,
    generate_eval_run_id,
    get_formal_baseline,
    get_release_batch,
    list_added_tools_for_snapshot,
    merge_eval_cases,
    normalize_eval_case,
    save_eval_run,
    set_release_eval_job,
    strip_nested_summary_fields,
    update_release_eval_cases,
)
from backend.core.database import create_pg_pool, read_runtime_state_from_pg
from backend.core.logging import setup_logging
from backend.core.settings import PROJECT_ROOT, get_settings

BASELINES_DIR = PROJECT_ROOT / ".cache" / "baselines"
DEFAULT_BASELINE_PATH = BASELINES_DIR / "eval_baseline.json"
STANDARD_MIN_CASES_PER_NEW_TOOL = 2
STANDARD_RECALL_AT_5_FLOOR = 0.95
STANDARD_MAX_MRR_DROP = 0.02


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * p) - 1))
    return round(ordered[idx], 2)


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总正例召回与调用准确率、域外拦截率、权限零泄漏（含实际执行校验）及 TTFT/总耗时/Token。"""
    positive = [r for r in results if r["kind"] == "positive"]
    domain_negatives = [r for r in results if r["kind"] == "out_of_scope"]
    permission_negatives = [r for r in results if r["kind"] == "permission"]
    access_negatives = [r for r in results if r["kind"] in {"permission", "tenant"}]

    ttfts = [float(r["ttft_ms"]) for r in results if r.get("ttft_ms") is not None]
    totals = [float(r["total_ms"]) for r in results if r.get("total_ms") is not None]
    in_tokens = sum(int(r.get("input_tokens") or 0) for r in results)
    out_tokens = sum(int(r.get("output_tokens") or 0) for r in results)
    all_tokens = sum(int(r.get("total_tokens") or 0) for r in results)

    perm_exec = sum(1 for r in permission_negatives if not r.get("error") and not r.get("skipped_llm_search"))
    access_exec = sum(1 for r in access_negatives if not r.get("error") and not r.get("skipped_llm_search"))
    access_err = sum(1 for r in access_negatives if bool(r.get("error")) or bool(r.get("skipped_llm_search")))
    access_leaks = sum(bool(r.get("leaked_tools")) for r in access_negatives)
    r1_hits = [1 if r.get("rank") == 1 else 0 for r in positive]
    return {
        "cases": len(results),
        "kinds": dict(Counter(r["kind"] for r in results)),
        "positive_cases": len(positive),
        "executed_positive_cases": sum(1 for r in positive if not r.get("error")),
        "out_of_scope_cases": len(domain_negatives),
        "permission_cases_executed": perm_exec,
        "access_cases_executed": access_exec,
        "access_cases_errored": access_err,
        "access_zero_leak_verified": bool(perm_exec > 0 and access_err == 0 and access_leaks == 0),
        "recall_at_1": round(sum(r1_hits) / len(positive), 4) if positive else None,
        "recall_at_k": round(sum(bool(r.get("hit")) for r in positive) / len(positive), 4) if positive else None,
        "mrr": round(sum(float(r.get("reciprocal_rank") or 0.0) for r in positive) / len(positive), 4)
        if positive
        else None,
        "positive_empty_rate": round(sum(bool(r.get("empty_recall")) for r in positive) / len(positive), 4)
        if positive
        else None,
        "call_accuracy": round(sum(bool(r.get("call_hit")) for r in positive) / len(positive), 4)
        if positive
        else None,
        "out_of_scope_empty_rate": round(
            sum(bool(r.get("empty_recall")) for r in domain_negatives) / len(domain_negatives), 4
        )
        if domain_negatives
        else None,
        "oos_zero_call_rate": round(
            sum(not r.get("called_tools") for r in domain_negatives) / len(domain_negatives), 4
        )
        if domain_negatives
        else None,
        "access_leaks": access_leaks,
        "recursion_errors": sum(bool(r.get("error")) for r in results),
        "ttft_avg_ms": _avg(ttfts),
        "ttft_p95_ms": _percentile(ttfts, 0.95),
        "total_avg_ms": _avg(totals),
        "total_p95_ms": _percentile(totals, 0.95),
        "input_tokens_total": in_tokens,
        "output_tokens_total": out_tokens,
        "total_tokens_total": all_tokens,
        "avg_tokens_per_case": round(all_tokens / len(results), 1) if results else None,
    }


def evaluate_gate_decision(
    *,
    candidate_summary: Mapping[str, Any],
    baseline_summary: Mapping[str, Any] | None,
    candidate_results: Sequence[Mapping[str, Any]],
    baseline_results: Sequence[Mapping[str, Any]] | None = None,
    added_tools: Collection[str] = (),
    all_eval_cases: Sequence[Mapping[str, Any]] = (),
    min_cases_per_new_tool: int = STANDARD_MIN_CASES_PER_NEW_TOOL,
    max_mrr_drop: float = STANDARD_MAX_MRR_DROP,
    require_baseline: bool = False,
    require_access_coverage: bool = False,
) -> dict[str, Any]:
    """3.8 / 04 评测门禁纯判定逻辑：冷启动覆盖 + 权限/租户零泄漏（含实际执行校验）+ 全量 Recall@5 ≥ min(0.95, 基线) + MRR 绝对降幅 ≤ 0.02。"""
    reasons: list[str] = []
    added_set = {str(t).strip() for t in added_tools if str(t).strip()}

    # 1. 新工具冷启动用例覆盖检查（每个新增工具至少 min_cases_per_new_tool 条实际参与评测的正例）
    missing_cold_start: dict[str, int] = {}
    if added_set and min_cases_per_new_tool > 0:
        counts: Counter[str] = Counter()
        for case in all_eval_cases:
            if case.get("kind") == "positive" and not case.get("error"):
                for expected_name in case.get("expected_tools") or ():
                    if expected_name in added_set:
                        counts[expected_name] += 1
        for tool_name in sorted(added_set):
            cnt = counts.get(tool_name, 0)
            if cnt < min_cases_per_new_tool:
                missing_cold_start[tool_name] = cnt
        if missing_cold_start:
            reasons.append(
                f"新工具缺少冷启动正例用例（要求 ≥{min_cases_per_new_tool} 条/工具）: {missing_cold_start}"
            )

    # 2. 权限零泄漏（一票否决；未执行权限用例不得计作零泄漏）
    leaks = int(candidate_summary.get("access_leaks") or 0)
    if leaks > 0:
        reasons.append(f"权限负例出现泄漏: access_leaks={leaks}（要求为 0）")
    if require_access_coverage:
        perm_exec = int(candidate_summary.get("permission_cases_executed") or 0)
        access_err = int(candidate_summary.get("access_cases_errored") or 0)
        if perm_exec <= 0 or access_err > 0:
            reasons.append(
                f"权限隔离用例未完整执行 (permission={perm_exec}, errors={access_err})，不得计作零泄漏"
            )

    # 3. 全量基线对比（Recall@5 ≥ min(0.95, 基线)，MRR 绝对降幅 ≤ max_mrr_drop，不设额外单工具召回门槛）
    regressed_cases: list[dict[str, Any]] = []
    deltas: dict[str, Any] = {
        "recall_at_k": None,
        "recall_at_k_threshold": None,
        "mrr": None,
        "mrr_abs_drop": None,
        "max_mrr_drop": max_mrr_drop,
        "access_leaks": leaks,
    }
    if baseline_summary is None and require_baseline:
        reasons.append("缺少与当前正式版本匹配的绑定基线，禁止跳过基线比较放行")
    if baseline_summary is not None:
        baseline_by_id = {str(r["id"]): r for r in (baseline_results or ())}
        if baseline_by_id:
            for cand in candidate_results:
                base = baseline_by_id.get(str(cand["id"]))
                if base is None:
                    continue
                kind = str(cand["kind"])
                regressed = False
                if kind == "positive":
                    if base.get("hit") and not cand.get("hit"):
                        regressed = True
                    elif base.get("rank") is not None and (
                        cand.get("rank") is None or int(cand["rank"]) > int(base["rank"])
                    ):
                        regressed = True
                elif kind == "out_of_scope":
                    if base.get("empty_recall") and not cand.get("empty_recall"):
                        regressed = True
                elif kind in {"permission", "tenant"} and cand.get("leaked_tools"):
                    regressed = True
                if regressed:
                    regressed_cases.append({
                        "id": cand["id"],
                        "kind": kind,
                        "expected_tools": cand.get("expected_tools", []),
                        "baseline_rank": base.get("rank"),
                        "candidate_rank": cand.get("rank"),
                        "baseline_recalled": base.get("recalled_tools", []),
                        "candidate_recalled": cand.get("recalled_tools", []),
                        "leaked_tools": cand.get("leaked_tools", []),
                    })

        base_r5 = baseline_summary.get("recall_at_k")
        cand_r5 = candidate_summary.get("recall_at_k")
        if base_r5 is not None and cand_r5 is not None:
            r5_delta = round(float(cand_r5) - float(base_r5), 4)
            r5_threshold = round(min(STANDARD_RECALL_AT_5_FLOOR, float(base_r5)), 4)
            deltas["recall_at_k"] = r5_delta
            deltas["recall_at_k_threshold"] = r5_threshold
            if float(cand_r5) + 1e-9 < r5_threshold:
                reasons.append(
                    f"Recall@5 低于门槛: candidate={cand_r5} < threshold={r5_threshold} (baseline={base_r5}, delta={r5_delta})"
                )

        base_mrr = baseline_summary.get("mrr")
        cand_mrr = candidate_summary.get("mrr")
        if base_mrr is not None and cand_mrr is not None:
            mrr_delta = round(float(cand_mrr) - float(base_mrr), 4)
            mrr_abs_drop = round(float(base_mrr) - float(cand_mrr), 4)
            deltas["mrr"] = mrr_delta
            deltas["mrr_abs_drop"] = mrr_abs_drop
            if mrr_abs_drop > max_mrr_drop + 1e-9:
                reasons.append(
                    f"MRR 绝对降幅超过阈值 {max_mrr_drop}: baseline={base_mrr}, candidate={cand_mrr} (drop={mrr_abs_drop})"
                )

    # 新增工具召回统计（仅用于报告展示，不另设额外阻断阈值）
    new_pos_results = [
        dict(r)
        for r in candidate_results
        if r.get("kind") == "positive" and (set(r.get("expected_tools") or ()) & added_set)
    ]
    new_failed = [
        {
            "id": r["id"],
            "expected_tools": r.get("expected_tools", []),
            "recalled_tools": r.get("recalled_tools", []),
            "search_calls": r.get("search_calls", []),
        }
        for r in new_pos_results
        if not r.get("hit")
    ]
    new_tool_summary = {
        "cases": len(new_pos_results),
        "recall_at_k": round(sum(bool(r.get("hit")) for r in new_pos_results) / len(new_pos_results), 4)
        if new_pos_results
        else None,
        "mrr": round(sum(float(r.get("reciprocal_rank") or 0.0) for r in new_pos_results) / len(new_pos_results), 4)
        if new_pos_results
        else None,
        "failed_cases": new_failed,
    }

    passed = len(reasons) == 0
    return {
        "decision": "PASS" if passed else "BLOCK",
        "passed": passed,
        "reasons": reasons,
        "missing_cold_start_tools": missing_cold_start,
        "new_tool_summary": new_tool_summary,
        "regressed_cases": regressed_cases,
        "deltas": deltas,
    }


async def _prepare_replay_cases(
    cases: list[dict[str, Any]], *, cache_path: Path, concurrency: int,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None,
    capture_missing_with_llm: bool = True, capture_summary_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    from backend.control.evaluation.retrieval import has_replay_input, resolve_extra_eval_snapshot_cases

    frozen = {c["id"] for c in cases if has_replay_input(c)}
    captured = await resolve_extra_eval_snapshot_cases(
        [c for c in cases if c["id"] not in frozen], snapshot_ids=frozen,
        cache_path=cache_path, capture_missing_with_llm=capture_missing_with_llm,
        concurrency=concurrency, on_event=on_event, capture_summary_out=capture_summary_out,
    )
    by_id = {c["id"]: c for c in captured}
    return [by_id.get(c["id"], c) for c in cases]


async def run_formal_baseline_eval(
    *,
    snapshot_path: Path | None = None,
    eval_path: Path | None = None,
    extra_cache_path: Path | None = None,
    save_baseline_path: Path | None = DEFAULT_BASELINE_PATH,
    concurrency: int = 4,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """按正式版本的累计题集全量回放，首次建基线时从题集和历史快照补齐入参。"""
    from backend.control.evaluation.retrieval import (
        EVAL_PATH, EXTRA_CAPTURE_CACHE_PATH, SNAPSHOT_PATH, has_replay_input, load_eval_cases, run_replay_evaluation,
    )

    eff_snapshot = snapshot_path or SNAPSHOT_PATH
    eff_eval_path = eval_path or EVAL_PATH
    settings = get_settings()
    setup_logging(settings.log_level)
    own_pool = pool is None
    eff_pool = pool or await create_pg_pool(settings)
    try:
        active_ver = (await read_runtime_state_from_pg(eff_pool)).active_index_version
        existing = await get_formal_baseline(eff_pool, active_ver, include_results=False)
        if existing and existing.get("eval_cases"):
            cases = [normalize_eval_case(c) for c in existing["eval_cases"]]
        else:
            snapshot = load_eval_cases(eff_snapshot) if eff_snapshot.exists() else []
            dataset = load_eval_cases(eff_eval_path) if not snapshot or eff_eval_path.exists() else []
            cases = merge_eval_cases(snapshot, dataset)
        if not cases:
            raise ValueError("正式基线评测题集为空，无法执行回放。")

        base_cases = await _prepare_replay_cases(
            cases, cache_path=extra_cache_path or EXTRA_CAPTURE_CACHE_PATH,
            concurrency=concurrency, on_event=on_event,
        )
        missing = [c["id"] for c in base_cases if not has_replay_input(c)]
        if missing:
            raise RuntimeError(f"正式基线缺少真实 search_tools 入参，已停止回放: {missing[:10]}")

        out_path = save_baseline_path or DEFAULT_BASELINE_PATH
        report = await run_replay_evaluation(
            snapshot_path=eff_snapshot, index_version=None, base_cases_override=base_cases,
            limit=None, concurrency=concurrency, output_path=out_path, on_event=on_event,
        )
        executed = report.pop("executed_cases", base_cases)
        eval_run_id = generate_eval_run_id("base")
        await save_eval_run(
            eff_pool,
            eval_run={
                "eval_run_id": eval_run_id, "release_id": None, "run_kind": "formal_baseline",
                "index_version": active_ver, "baseline_version": None, "baseline_eval_run_id": None,
                "is_release_eligible": False, "retrieval_config": report["retrieval_config"],
                "eval_cases_hash": compute_eval_cases_hash(executed), "eval_cases": executed,
                "summary": strip_nested_summary_fields(report["summary"]),
                "gate": {"decision": "BASELINE", "passed": True, "reasons": []}, "results": report["results"],
            },
            bind_formal_version=active_ver,
        )
        report.update({"eval_run_id": eval_run_id, "run_kind": "formal_baseline", "index_version": active_ver})
        return report
    finally:
        if own_pool:
            await eff_pool.close()


def _collect_ineligible_reasons(
    *, batch: Mapping[str, Any] | None, resolved_ver: str, limit: int | None, kinds: set[str] | None,
    clean_overrides: Mapping[str, Any], min_cases_per_new_tool: int, max_mrr_drop: float, baseline_path: Path | None,
) -> list[str]:
    checks = (
        (batch is None, "未关联有效 Release 发布批次（仅可用于调试）"),
        (batch is not None and batch.get("current_candidate_version") != resolved_ver, f"候选 {resolved_ver} 不是批次当前候选 ({(batch or {}).get('current_candidate_version')})"),
        (limit is not None, f"设置了抽样上限 limit={limit}，抽样结果不可用于发布"),
        (kinds is not None, f"过滤了用例类型 kinds={sorted(kinds or ())}，非全量评测"),
        (bool(clean_overrides), "使用了临时调参 policy_overrides，不可用于发布"),
        (min_cases_per_new_tool < STANDARD_MIN_CASES_PER_NEW_TOOL, f"冷启动最少正例被放宽为 {min_cases_per_new_tool}（要求 ≥{STANDARD_MIN_CASES_PER_NEW_TOOL}）"),
        (max_mrr_drop > STANDARD_MAX_MRR_DROP + 1e-9, f"MRR 降幅阈值被放宽为 {max_mrr_drop}（要求 ≤{STANDARD_MAX_MRR_DROP}）"),
        (baseline_path is not None, "显式指定了本地基线文件 baseline_path，不可用于正式发布"),
    )
    return [msg for cond, msg in checks if cond]


async def run_release_gate(
    *, index_version: str | None = None, release_id: str | None = None,
    baseline_path: Path | None = None, save_baseline_path: Path | None = None,
    extra_eval_path: Path | None = None, extra_eval_cases: Sequence[Mapping[str, Any]] | None = None,
    snapshot_path: Path | None = None, extra_cache_path: Path | None = None,
    limit: int | None = None, concurrency: int = 4, kinds: set[str] | None = None,
    policy_overrides: dict[str, Any] | None = None, output_path: Path | None = None,
    min_cases_per_new_tool: int = STANDARD_MIN_CASES_PER_NEW_TOOL, max_mrr_drop: float = STANDARD_MAX_MRR_DROP,
    capture_missing_with_llm: bool = True, job_id: str | None = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None, pool: Any = None,
) -> dict[str, Any]:
    """执行 04 完整发布前全量评测门禁：PG 正式基线 + 跨批次累计题集 + 独立 ToolRetriever 回放 + 持久化。"""
    from backend.control.evaluation.retrieval import (
        EXTRA_CAPTURE_CACHE_PATH, REPLAY_REPORT_PATH, SNAPSHOT_PATH,
        emit_eval_event, load_eval_cases, run_replay_evaluation, select_cases, write_json_file,
    )

    eff_snapshot, eff_extra_cache, eff_output = snapshot_path or SNAPSHOT_PATH, extra_cache_path or EXTRA_CAPTURE_CACHE_PATH, output_path or REPLAY_REPORT_PATH
    settings = get_settings()
    setup_logging(settings.log_level)
    clean_overrides = {k: v for k, v in (policy_overrides or {}).items() if v is not None}

    own_pool, eff_pool = (pool is None), (pool or await create_pg_pool(settings))
    batch: dict[str, Any] | None = None
    eval_job_marked = False
    try:
        active_ver = (await read_runtime_state_from_pg(eff_pool)).active_index_version
        if index_version is None and release_id is None and save_baseline_path is not None:
            if limit is None and kinds is None and not clean_overrides:
                return await run_formal_baseline_eval(snapshot_path=eff_snapshot, extra_cache_path=eff_extra_cache, save_baseline_path=save_baseline_path, concurrency=concurrency, on_event=on_event, pool=eff_pool)
            report = await run_replay_evaluation(snapshot_path=eff_snapshot, index_version=None, limit=limit, concurrency=concurrency, kinds=kinds, policy_overrides=clean_overrides, output_path=save_baseline_path, on_event=on_event)
            report.pop("executed_cases", None)
            report.update({"run_kind": "debug_sample", "is_release_eligible": False})
            return report

        if release_id and release_id.strip():
            batch = await get_release_batch(eff_pool, release_id)
            if batch is None:
                raise ValueError(f"未找到发布批次: {release_id}")
            resolved_ver = (index_version or "").strip() or str(batch.get("current_candidate_version") or "").strip()
            if not resolved_ver:
                raise ValueError(f"发布批次 {batch['release_id']} 无可评测的候选版本")
        elif index_version and index_version.strip():
            resolved_ver = index_version.strip()
            batch = await find_release_by_candidate(eff_pool, resolved_ver)
        else:
            resolved_ver = active_ver

        if batch is not None and batch["base_version"] != active_ver:
            raise ReleaseConflictError(f"批次 {batch['release_id']} 基于旧正式版本 {batch['base_version']}，当前正式版本已推进为 {active_ver}，请重新同步构建")

        ineligible_reasons = _collect_ineligible_reasons(
            batch=batch, resolved_ver=resolved_ver, limit=limit, kinds=kinds, clean_overrides=clean_overrides,
            min_cases_per_new_tool=min_cases_per_new_tool, max_mrr_drop=max_mrr_drop, baseline_path=baseline_path,
        )
        base_ver = str(batch["base_version"]) if batch is not None else active_ver
        pg_base = await get_formal_baseline(eff_pool, base_ver, include_results=True)
        if not ineligible_reasons and pg_base is None:
            raise RuntimeError(f"当前正式版本 {base_ver} 尚未生成或绑定正式基线评测，请先对正式版本执行全量基线评测（禁止跳过基线比较或选用任意文件）")

        use_local_base = bool(ineligible_reasons and baseline_path is not None and baseline_path.exists())
        baseline_summary: dict[str, Any] | None = None
        baseline_results: list[dict[str, Any]] | None = None
        baseline_eval_run_id: str | None = None
        baseline_version: str | None = None
        if use_local_base:
            assert baseline_path is not None
            bdoc = json.loads(baseline_path.read_text(encoding="utf-8"))
            baseline_summary = strip_nested_summary_fields(bdoc.get("summary")) if isinstance(bdoc.get("summary"), Mapping) else None
            baseline_results, baseline_version = bdoc.get("results"), bdoc.get("index_version")
        elif pg_base is not None:
            baseline_summary, baseline_results = strip_nested_summary_fields(pg_base["summary"]), pg_base["results"]
            baseline_eval_run_id, baseline_version = pg_base["eval_run_id"], pg_base["index_version"]
        else:
            ineligible_reasons.append(f"当前正式版本 {base_ver} 缺少 PostgreSQL 绑定正式基线")

        if pg_base is not None and not use_local_base:
            inherited_cases = [normalize_eval_case(c) for c in (pg_base.get("eval_cases") or ())]
        elif eff_snapshot.exists():
            inherited_cases = [normalize_eval_case(c) for c in (json.loads(eff_snapshot.read_text(encoding="utf-8")).get("cases") or ())]
        else:
            inherited_cases = []

        is_formal_full = not ineligible_reasons
        run_kind: Literal["candidate_gate", "debug_sample"] = "candidate_gate" if is_formal_full else "debug_sample"
        explicit_extra = extra_eval_cases if extra_eval_cases is not None else (load_eval_cases(extra_eval_path) if extra_eval_path is not None else None)
        if explicit_extra is not None:
            batch_extra = [normalize_eval_case(c) for c in explicit_extra]
            if batch is not None and is_formal_full and batch["status"] != "published":
                batch = await update_release_eval_cases(eff_pool, release_id=batch["release_id"], cases=batch_extra)
        else:
            batch_extra = [normalize_eval_case(c) for c in ((batch or {}).get("eval_cases") or ())]

        if batch is not None and is_formal_full and batch["status"] != "published" and job_id:
            await set_release_eval_job(eff_pool, release_id=batch["release_id"], eval_job_id=job_id)
            eval_job_marked = True

        inherited_ids = {str(c["id"]) for c in inherited_cases}
        merged_planned = merge_eval_cases(inherited_cases, batch_extra)
        eval_cases_hash = compute_eval_cases_hash(merged_planned)
        added_tools = await list_added_tools_for_snapshot(eff_pool, resolved_ver)
        retrieval_config = build_retrieval_config_snapshot(settings, policy_overrides=clean_overrides)
        planned_base = [c for c in merged_planned if c["id"] in inherited_ids]
        planned_new = [c for c in merged_planned if c["id"] not in inherited_ids]
        planned_selected = [*select_cases(planned_base, kinds=kinds, limit=limit), *[c for c in planned_new if kinds is None or c["kind"] in kinds]]

        async def _finish(
            *, summary_obj: dict[str, Any], gate_obj: dict[str, Any], results_list: list[dict[str, Any]],
            executed_list: list[dict[str, Any]], extra_cap: dict[str, Any], base_report: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            eligible, eval_run_id = bool(is_formal_full and gate_obj["passed"] and baseline_eval_run_id is not None), generate_eval_run_id()
            # 仅持久化当前版本自身指标，禁止递归嵌入 baseline_summary（展示时按 baseline_eval_run_id 关联查询）
            clean_summary = strip_nested_summary_fields(summary_obj)
            summary_stored = {**clean_summary, "inherited_case_count": len(inherited_cases), "added_case_count": len(planned_new)}
            gate_stored = {**gate_obj, "ineligible_reasons": ineligible_reasons, "added_tools": added_tools, "extra_capture_summary": extra_cap}
            if batch is not None:
                await save_eval_run(
                    eff_pool,
                    eval_run={
                        "eval_run_id": eval_run_id, "release_id": batch["release_id"], "run_kind": run_kind,
                        "index_version": resolved_ver, "baseline_version": baseline_version, "baseline_eval_run_id": baseline_eval_run_id,
                        "is_release_eligible": eligible, "retrieval_config": retrieval_config, "eval_cases_hash": eval_cases_hash,
                        "eval_cases": executed_list, "summary": summary_stored, "gate": gate_stored, "results": results_list,
                    },
                )
            out = {
                **(base_report or {"mode": "gate", "index_version": resolved_ver}),
                "eval_run_id": eval_run_id, "release_id": batch["release_id"] if batch else None,
                "run_kind": run_kind, "is_release_eligible": eligible, "ineligible_reasons": ineligible_reasons,
                "baseline_version": baseline_version, "baseline_eval_run_id": baseline_eval_run_id,
                "baseline_summary": baseline_summary, "retrieval_config": retrieval_config,
                "inherited_case_count": len(inherited_cases), "added_case_count": len(planned_new),
                "added_tools": added_tools, "extra_capture_summary": extra_cap,
                "summary": clean_summary, "results": results_list, "gate": gate_obj,
            }
            write_json_file(eff_output, out)
            await emit_eval_event(
                on_event, "gate_decision",
                message=f"发布前评测完成: {gate_obj['decision']}" + (f" ({'; '.join(gate_obj['reasons'])})" if gate_obj["reasons"] else ""),
                payload={**gate_obj, "eval_run_id": eval_run_id, "is_release_eligible": eligible},
            )
            logger.info("发布门禁完成: decision={} ver={} eligible={} reasons={}", gate_obj["decision"], resolved_ver, eligible, gate_obj["reasons"])
            return out

        if added_tools and min_cases_per_new_tool > 0:
            pre_gate = evaluate_gate_decision(
                candidate_summary={"access_leaks": 0}, baseline_summary=None, candidate_results=[],
                added_tools=added_tools, all_eval_cases=planned_selected, min_cases_per_new_tool=min_cases_per_new_tool,
            )
            missing_cs = pre_gate["missing_cold_start_tools"]
            await emit_eval_event(
                on_event, "gate_cold_start_check",
                message=f"冷启动覆盖检查未通过：{len(missing_cs)} 个新增工具缺少有效正例" if missing_cs else f"冷启动覆盖检查通过：{len(added_tools)} 个新增工具均满足 ≥{min_cases_per_new_tool} 条有效正例",
                payload={"added_tools": added_tools, "missing_cold_start_tools": missing_cs, "passed": not bool(missing_cs)},
            )
            if missing_cs:
                return await _finish(summary_obj={}, gate_obj=pre_gate, results_list=[], executed_list=planned_selected, extra_cap={})

        extra_capture_summary: dict[str, Any] = {}
        merged_ready = await _prepare_replay_cases(
            merged_planned, cache_path=eff_extra_cache, capture_missing_with_llm=capture_missing_with_llm,
            concurrency=concurrency, on_event=on_event, capture_summary_out=extra_capture_summary,
        )
        report = await run_replay_evaluation(
            snapshot_path=eff_snapshot, index_version=resolved_ver,
            base_cases_override=[c for c in merged_ready if str(c["id"]) in inherited_ids],
            extra_snapshot_cases=[c for c in merged_ready if str(c["id"]) not in inherited_ids],
            limit=limit, concurrency=concurrency, kinds=kinds, policy_overrides=clean_overrides,
            output_path=None, on_event=on_event,
        )
        executed_cases = report.pop("executed_cases", merged_ready)
        gate = evaluate_gate_decision(
            candidate_summary=report["summary"], baseline_summary=baseline_summary,
            candidate_results=report["results"], baseline_results=baseline_results,
            added_tools=added_tools, all_eval_cases=executed_cases,
            min_cases_per_new_tool=min_cases_per_new_tool, max_mrr_drop=max_mrr_drop,
            require_baseline=is_formal_full, require_access_coverage=is_formal_full,
        )
        return await _finish(
            summary_obj=report["summary"], gate_obj=gate, results_list=report["results"],
            executed_list=executed_cases, extra_cap=extra_capture_summary, base_report=report,
        )
    except Exception as exc:
        if batch is not None and eval_job_marked:
            await fail_release_stage(eff_pool, release_id=batch["release_id"], stage="eval", error_message=f"{type(exc).__name__}: {exc}")
        raise
    finally:
        if own_pool:
            await eff_pool.close()
