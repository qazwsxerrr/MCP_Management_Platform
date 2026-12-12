"""控制面评测全量指标汇总、基线对比与 3.8 发布门禁纯判定逻辑。"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from backend.core.settings import PROJECT_ROOT

BASELINES_DIR = PROJECT_ROOT / ".cache" / "baselines"
DEFAULT_BASELINE_PATH = BASELINES_DIR / "eval_baseline.json"
STANDARD_MIN_CASES_PER_NEW_TOOL = 2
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
    """3.8 / 04 评测门禁纯判定逻辑：冷启动覆盖 + 权限/租户零泄漏（含实际执行校验）+ 全量 Recall@5 ≥ 基线 + MRR 绝对降幅 ≤ 0.02。"""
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

    # 3. 全量基线对比（Recall@5 ≥ 基线，MRR 绝对降幅 ≤ max_mrr_drop，不设额外单工具召回门槛）
    regressed_cases: list[dict[str, Any]] = []
    deltas: dict[str, Any] = {
        "recall_at_k": None,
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
            deltas["recall_at_k"] = r5_delta
            if float(cand_r5) < float(base_r5):
                reasons.append(f"Recall@5 退化: candidate={cand_r5} < baseline={base_r5} (delta={r5_delta})")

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
