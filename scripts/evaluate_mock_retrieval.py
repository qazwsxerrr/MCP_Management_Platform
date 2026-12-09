"""多阶段检索消融、category 鲁棒性与参数网格校准评测脚本（真实 PG / Redis / Embedding / Reranker）。

运行方式：
    .venv\\Scripts\\python.exe scripts\\evaluate_mock_retrieval.py
    .venv\\Scripts\\python.exe scripts\\evaluate_mock_retrieval.py --via-gateway
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from config.database import (
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    ensure_selector_event_loop_on_windows,
)
from config.logging import setup_logging
from config.server_registry import GatewayPolicyConfig, load_mcp_servers_config
from config.settings import get_settings
from gateway.retriever import (
    RequestIdentity,
    RetrievalMode,
    ToolRetriever,
    filter_and_rank_reranked_candidates,
    normalize_category,
)
from scripts.generate_mock_tools import EVAL_PATH

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * p) - 1))
    return round(ordered[idx], 2)


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总正例 Recall@1 / Recall@5 / MRR、域外空召回率、权限泄漏与延迟指标。"""
    positive = [r for r in results if r["kind"] == "positive"]
    domain_negatives = [r for r in results if r["kind"] == "out_of_scope"]
    access_negatives = [r for r in results if r["kind"] in {"permission", "tenant"}]
    latencies = [float(r["latency_ms"]) for r in results if r.get("latency_ms") is not None]
    r1_hits = [1 if r.get("rank") == 1 else 0 for r in positive]
    return {
        "cases": len(results),
        "kinds": dict(Counter(r["kind"] for r in results)),
        "recall_at_1": round(sum(r1_hits) / len(positive), 4) if positive else None,
        "recall_at_k": round(sum(r["hit"] for r in positive) / len(positive), 4) if positive else None,
        "mrr": round(sum(r["reciprocal_rank"] for r in positive) / len(positive), 4) if positive else None,
        "positive_empty_rate": round(sum(bool(r.get("empty_recall")) for r in positive) / len(positive), 4) if positive else None,
        "out_of_scope_empty_rate": (
            round(sum(bool(r["empty_recall"]) for r in domain_negatives) / len(domain_negatives), 4)
            if domain_negatives
            else None
        ),
        "access_leaks": sum(bool(r["leaked_tools"]) for r in access_negatives),
        "latency_avg_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "latency_p95_ms": _percentile(latencies, 0.95),
    }


def _extract_ranked_names(payload: dict[str, Any]) -> list[str]:
    items = [item for group in payload.get("grouped_tools", {}).values() for item in group]
    items.sort(key=lambda item: int(item["rank"]))
    return [item["tool_name"] for item in items]


async def _run_retriever_cases(
    retriever: ToolRetriever,
    cases: list[dict[str, Any]],
    *,
    mode: RetrievalMode,
    policy: GatewayPolicyConfig,
    category_field: str | None = None,
    concurrency: int = 4,
) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(concurrency)

    async def _eval_one(case: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            identity = RequestIdentity(
                tenant_id=case["tenant_id"],
                user_id="u_retrieval_eval",
                user_roles=tuple(case["roles"]),
                trace_id=f"tr_eval_{uuid.uuid4().hex[:10]}",
            )
            cat_val = case.get(category_field) if category_field else None
            exec_res = await retriever.search_tools(
                task=case["query"],
                entity=case.get("entity", ""),
                action=case.get("action", "any"),
                category=cat_val,
                identity=identity,
                policy_override=policy,
                use_cache=False,
                mode=mode,
            )
            names = _extract_ranked_names(exec_res.payload)
            expected = set(case["expected_tools"])
            rank = next((i for i, name in enumerate(names, 1) if name in expected), None)
            expected_diag = next((d for d in exec_res.diagnostics if d["tool_name"] in expected), None)
            return {
                "id": case["id"],
                "kind": case.get("kind", "positive"),
                "query": case["query"],
                "entity": case.get("entity", ""),
                "action": case.get("action", "any"),
                "category": cat_val,
                "returned_tools": names,
                "expected_tools": case["expected_tools"],
                "rank": rank,
                "hit": rank is not None,
                "full_hit": expected.issubset(set(names)) if expected else False,
                "tool_recall": len(expected & set(names)) / len(expected) if expected else None,
                "reciprocal_rank": round(1.0 / rank, 4) if rank else 0.0,
                "empty_recall": bool(exec_res.payload["empty_recall"]),
                "leaked_tools": sorted(set(names) & set(case.get("forbidden_tools", []))),
                "latency_ms": exec_res.timings_ms.get("total_ms"),
                "timings_ms": exec_res.timings_ms,
                "expected_diagnostic": expected_diag,
                "diagnostics": exec_res.diagnostics,
            }

    return list(await asyncio.gather(*(_eval_one(c) for c in cases)))


_NOISY_ACTION_MAP = {
    "read": "write",
    "write": "read",
    "delete": "write",
}


def _evaluate_action_robustness(
    rerank_results: list[dict[str, Any]],
    base_policy: GatewayPolicyConfig,
) -> dict[str, dict[str, Any]]:
    """基于已采集的原始 rerank_score 对照 correct / any / noisy 三组 action 表现（action 不影响召回与重排）。"""
    policy = base_policy.model_copy(update={"enable_mmr": False})
    modes = (
        ("correct", lambda a: a),
        ("any", lambda _a: "any"),
        ("noisy", lambda a: _NOISY_ACTION_MAP.get(a, "read")),
    )
    summary_by_mode: dict[str, dict[str, Any]] = {}
    for tag, transform in modes:
        replayed = []
        for row in rerank_results:
            cands = [
                {**d, "embedding": np.ones(2, dtype=np.float32)}
                for d in row["diagnostics"]
                if d.get("rerank_score") is not None
            ]
            selected, _ = filter_and_rank_reranked_candidates(
                cands,
                norm_action=transform(row["action"]),
                canonical_category=None,
                policy=policy,
            )
            names = [s["tool_name"] for s in selected]
            expected = set(row["expected_tools"])
            rank = next((i for i, n in enumerate(names, 1) if n in expected), None)
            replayed.append({
                "kind": row["kind"],
                "rank": rank,
                "hit": rank is not None,
                "reciprocal_rank": 1.0 / rank if rank else 0.0,
                "empty_recall": len(names) == 0,
                "leaked_tools": row["leaked_tools"],
            })
        summary_by_mode[tag] = summarize(replayed)
    return summary_by_mode


def _offline_grid_calibration(
    rerank_results: list[dict[str, Any]],
    category_runs: dict[str, list[dict[str, Any]]],
    base_policy: GatewayPolicyConfig,
    retriever: ToolRetriever,
) -> dict[str, Any]:
    """利用已采集的原始 rerank_score 离线极速扫描阈值与 category_match_bonus，零额外 API 费用。"""
    # 1. 扫描 min_rerank_score（覆盖 bge-reranker-v2-m3 真实对数分布区间，观察正例 Recall@5 与域外空召回率权衡）
    threshold_grid = []
    for thresh in (0.003, 0.005, 0.01, 0.02, 0.04, 0.05, 0.08, 0.15, 0.25):
        p = base_policy.model_copy(update={"min_rerank_score": thresh, "enable_mmr": False})
        replayed = []
        for row in rerank_results:
            cands = [
                {**d, "embedding": np.ones(2, dtype=np.float32)}
                for d in row["diagnostics"]
                if d.get("rerank_score") is not None
            ]
            selected, _ = filter_and_rank_reranked_candidates(
                cands, norm_action=row["action"], canonical_category=None, policy=p
            )
            names = [s["tool_name"] for s in selected]
            expected = set(row["expected_tools"])
            rank = next((i for i, n in enumerate(names, 1) if n in expected), None)
            replayed.append({
                "kind": row["kind"],
                "rank": rank,
                "hit": rank is not None,
                "reciprocal_rank": 1.0 / rank if rank else 0.0,
                "empty_recall": len(names) == 0,
                "leaked_tools": row["leaked_tools"],
            })
        s = summarize(replayed)
        threshold_grid.append({
            "min_rerank_score": thresh,
            "recall_at_1": s["recall_at_1"],
            "recall_at_5": s["recall_at_k"],
            "mrr": s["mrr"],
            "positive_empty_rate": s["positive_empty_rate"],
            "out_of_scope_empty_rate": s["out_of_scope_empty_rate"],
        })

    # 2. 扫描 category_match_bonus（对比传正确域 vs 传误判相邻域的 Recall@1 / Recall@5 / MRR）
    bonus_grid = []
    for bonus in (0.00, 0.02, 0.03, 0.05):
        p = base_policy.model_copy(update={"category_match_bonus": bonus, "enable_mmr": False})
        entry: dict[str, Any] = {"category_match_bonus": bonus}
        for tag in ("correct", "alias_or_typo", "wrong_neighbor"):
            replayed = []
            for row in category_runs[tag]:
                cands = [
                    {**d, "embedding": np.ones(2, dtype=np.float32)}
                    for d in row["diagnostics"]
                    if d.get("rerank_score") is not None
                ]
                canon = normalize_category(row["category"], retriever.synonyms)
                selected, _ = filter_and_rank_reranked_candidates(
                    cands, norm_action=row["action"], canonical_category=canon, policy=p
                )
                names = [s["tool_name"] for s in selected]
                expected = set(row["expected_tools"])
                rank = next((i for i, n in enumerate(names, 1) if n in expected), None)
                replayed.append({
                    "kind": "positive",
                    "rank": rank,
                    "hit": rank is not None,
                    "reciprocal_rank": 1.0 / rank if rank else 0.0,
                    "empty_recall": len(names) == 0,
                    "leaked_tools": [],
                })
            s = summarize(replayed)
            entry[tag] = {"r1": s["recall_at_1"], "r5": s["recall_at_k"], "mrr": s["mrr"]}
        bonus_grid.append(entry)

    return {"min_rerank_score_grid": threshold_grid, "category_match_bonus_grid": bonus_grid}


async def evaluate_via_gateway(gateway_url: str, cases: list[dict[str, Any]]) -> dict[str, Any]:
    """通过真实无状态网关 HTTP MCP 接口执行 208 条评测（验证对外新契约，无 top_k）。"""
    results = []
    for case in cases:
        transport = StreamableHttpTransport(
            url=gateway_url,
            headers={
                "X-Tenant-Id": case["tenant_id"],
                "X-User-Id": "u_retrieval_eval",
                "X-User-Roles": ",".join(case["roles"]),
                "X-Trace-Id": f"tr_eval_{uuid.uuid4().hex[:12]}",
            },
        )
        async with Client(transport, timeout=30.0) as client:
            result = await client.call_tool(
                "search_tools",
                {
                    "task": case["query"],
                    "entity": case.get("entity", ""),
                    "action": case.get("action", "any"),
                },
                raise_on_error=True,
            )
        payload = result.structured_content
        if not isinstance(payload, dict) or "grouped_tools" not in payload:
            raise RuntimeError(f"检索返回格式无效：{case['id']}")
        names = _extract_ranked_names(payload)
        expected = set(case["expected_tools"])
        rank = next((i for i, name in enumerate(names, 1) if name in expected), None)
        results.append({
            "id": case["id"],
            "kind": case["kind"],
            "returned_tools": names,
            "expected_tools": case["expected_tools"],
            "rank": rank,
            "hit": rank is not None,
            "reciprocal_rank": round(1.0 / rank, 4) if rank else 0.0,
            "empty_recall": bool(payload["empty_recall"]),
            "leaked_tools": sorted(set(names) & set(case.get("forbidden_tools", []))),
        })
    return {"mode": "via_gateway", "summary": summarize(results), "results": results}


class _EvalMemoizedEmbeddings:
    """仅限评测脚本使用：对同一真实 query 文本在单次消融运行内复用真实 Embedding 返回，确保 4 组消融输入严格一致并避免重复请求打满 QPS。"""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self._cache: dict[str, list[float]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def aembed_query(self, text: str) -> list[float]:
        if text in self._cache:
            return self._cache[text]
        lock = self._locks.setdefault(text, asyncio.Lock())
        async with lock:
            if text not in self._cache:
                self._cache[text] = await self._inner.aembed_query(text)
            return self._cache[text]


async def run_full_ablation(dataset: dict[str, Any], *, concurrency: int = 4) -> dict[str, Any]:
    settings = get_settings()
    setup_logging("WARNING")
    base_policy = load_mcp_servers_config().gateway
    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    embeddings = _EvalMemoizedEmbeddings(create_embeddings(settings))
    reranker = create_reranker(settings)
    try:
        retriever = ToolRetriever(pool, redis_client, embeddings, reranker, base_policy)
        cases = dataset["cases"]
        multi_cases = dataset.get("multi_intent_cases", [])
        cat_cases = dataset.get("category_robustness_cases", [])

        # 1. 四组主链路消融（Hybrid-Rerank 与 Hybrid-Rerank-MMR 共享 Stage 1~3A，避免重复打外部 API）
        ablation_specs: list[tuple[str, RetrievalMode, GatewayPolicyConfig]] = [
            ("Baseline (Dense 0.60)", "dense_only", base_policy.model_copy(update={"enable_mmr": False})),
            ("Hybrid-RRF", "hybrid_rrf", base_policy.model_copy(update={"enable_mmr": False})),
            ("Hybrid-Rerank", "hybrid_rerank", base_policy.model_copy(update={"enable_mmr": False})),
            ("Hybrid-Rerank-MMR", "hybrid_rerank", base_policy.model_copy(update={"enable_mmr": True})),
        ]
        ablation_summaries: dict[str, dict[str, Any]] = {}
        ablation_runs: dict[str, list[dict[str, Any]]] = {}
        for label, mode, pol in ablation_specs:
            rows = await _run_retriever_cases(retriever, cases, mode=mode, policy=pol, concurrency=concurrency)
            ablation_runs[label] = rows
            ablation_summaries[label] = summarize(rows)

        # 2. 多意图复合查询对比（MMR 关 vs 开）
        multi_summary: dict[str, Any] = {}
        if multi_cases:
            for label, enable_mmr in (("Hybrid-Rerank", False), ("Hybrid-Rerank-MMR", True)):
                pol = base_policy.model_copy(update={"enable_mmr": enable_mmr})
                rows = await _run_retriever_cases(retriever, multi_cases, mode="hybrid_rerank", policy=pol, concurrency=concurrency)
                multi_summary[label] = {
                    "cases": len(rows),
                    "full_set_recall": round(sum(r["full_hit"] for r in rows) / len(rows), 4),
                    "avg_tool_recall": round(sum(r["tool_recall"] for r in rows) / len(rows), 4),
                    "details": [
                        {"id": r["id"], "expected": r["expected_tools"], "returned": r["returned_tools"], "full_hit": r["full_hit"]}
                        for r in rows
                    ],
                }

        # 3. category 4 组鲁棒性对照
        category_runs: dict[str, list[dict[str, Any]]] = {}
        category_summary: dict[str, dict[str, Any]] = {}
        if cat_cases:
            for tag, field_name in (
                ("none", None),
                ("correct", "correct_category"),
                ("alias_or_typo", "alias_category"),
                ("wrong_neighbor", "wrong_neighbor_category"),
            ):
                rows = await _run_retriever_cases(
                    retriever,
                    cat_cases,
                    mode="hybrid_rerank",
                    policy=base_policy,
                    category_field=field_name,
                    concurrency=concurrency,
                )
                category_runs[tag] = rows
                category_summary[tag] = summarize(rows)

        # 4. action 鲁棒性对照（correct / any / noisy）与离线网格校准（零额外 API 费用）
        action_summary = _evaluate_action_robustness(ablation_runs["Hybrid-Rerank"], base_policy)
        calibration = _offline_grid_calibration(
            ablation_runs["Hybrid-Rerank"],
            category_runs,
            base_policy,
            retriever,
        )

        # 5. 最终主配置（Hybrid-Rerank-MMR）Bad Cases 丢弃诊断明细
        final_rows = ablation_runs["Hybrid-Rerank-MMR"]
        bad_cases = [
            {
                "id": r["id"],
                "kind": r["kind"],
                "query": r["query"],
                "expected_tools": r["expected_tools"],
                "returned_tools": r["returned_tools"],
                "empty_recall": r["empty_recall"],
                "expected_diagnostic": r["expected_diagnostic"],
            }
            for r in final_rows
            if (r["kind"] == "positive" and not r["hit"])
            or (r["kind"] == "out_of_scope" and not r["empty_recall"])
            or bool(r["leaked_tools"])
        ]

        return {
            "dataset_version": dataset["dataset_version"],
            "policy": base_policy.model_dump(),
            "ablation": ablation_summaries,
            "action_robustness": action_summary,
            "multi_intent": multi_summary,
            "category_robustness": category_summary,
            "grid_calibration": calibration,
            "bad_cases_count": len(bad_cases),
            "bad_cases": bad_cases,
        }
    finally:
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()


def _print_report(report: dict[str, Any]) -> None:
    print("\n=== 1. 四组主链路消融对比（208 条标准集） ===")
    print("| 配置 | Recall@1 | Recall@5 | MRR | 正例空召回率 | 域外空召回率 | 权限泄漏 | Avg(ms) | P95(ms) |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for label, s in report["ablation"].items():
        print(
            f"| {label} | {s['recall_at_1']:.2%} | {s['recall_at_k']:.2%} | {s['mrr']:.4f} | "
            f"{s['positive_empty_rate']:.2%} | {s['out_of_scope_empty_rate']:.2%} | {s['access_leaks']} | "
            f"{s['latency_avg_ms']} | {s['latency_p95_ms']} |"
        )

    if report.get("action_robustness"):
        print("\n=== 1b. action 鲁棒性对照（correct / any / noisy，208 条标准集） ===")
        print("| action 模式 | Recall@1 | Recall@5 | MRR | 正例空召回率 | 域外空召回率 |")
        print("|---|---:|---:|---:|---:|---:|")
        for tag, s in report["action_robustness"].items():
            print(
                f"| {tag} | {s['recall_at_1']:.2%} | {s['recall_at_k']:.2%} | {s['mrr']:.4f} | "
                f"{s['positive_empty_rate']:.2%} | {s['out_of_scope_empty_rate']:.2%} |"
            )

    if report.get("multi_intent"):
        print("\n=== 2. 多意图复合查询对比 ===")
        for label, m in report["multi_intent"].items():
            print(f"- {label}: full_set_recall={m['full_set_recall']:.2%}, avg_tool_recall={m['avg_tool_recall']:.2%}")

    if report.get("category_robustness"):
        print("\n=== 3. category 4 组鲁棒性对照（14 条跨域/易混样本） ===")
        print("| category 模式 | Recall@1 | Recall@5 | MRR | 空召回率 |")
        print("|---|---:|---:|---:|---:|")
        for tag, s in report["category_robustness"].items():
            print(
                f"| {tag} | {s['recall_at_1']:.2%} | {s['recall_at_k']:.2%} | {s['mrr']:.4f} | {s['positive_empty_rate']:.2%} |"
            )

    grid = report.get("grid_calibration", {})
    if grid.get("min_rerank_score_grid"):
        print("\n=== 4. min_rerank_score 离线网格扫描 ===")
        for item in grid["min_rerank_score_grid"]:
            print(
                f"- thresh={item['min_rerank_score']:.3f}: R@1={item['recall_at_1']:.2%}, R@5={item['recall_at_5']:.2%}, "
                f"MRR={item['mrr']:.4f}, pos_empty={item['positive_empty_rate']:.2%}, oos_empty={item['out_of_scope_empty_rate']:.2%}"
            )
    if grid.get("category_match_bonus_grid"):
        print("\n=== 5. category_match_bonus 离线网格扫描 ===")
        for item in grid["category_match_bonus_grid"]:
            print(
                f"- bonus={item['category_match_bonus']:.2f}: correct={item['correct']}, "
                f"alias={item['alias_or_typo']}, wrong_neighbor={item['wrong_neighbor']}"
            )

    print(f"\n=== 6. Hybrid-Rerank-MMR Bad Cases ({report['bad_cases_count']} 条) ===")
    for bc in report["bad_cases"][:15]:
        print(f"- [{bc['kind']}] {bc['id']} | expected={bc['expected_tools']} | returned={bc['returned_tools']} | diag={bc['expected_diagnostic']}")


def main() -> None:
    parser = argparse.ArgumentParser(description="多阶段工具检索消融、鲁棒性与网格校准评测")
    parser.add_argument("--via-gateway", action="store_true", help="通过真实 HTTP 网关端到端评测 208 条主集")
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--cases", type=Path, default=EVAL_PATH)
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / ".cache" / "mock_retrieval_eval.json")
    parser.add_argument("--concurrency", type=int, default=4)
    args = parser.parse_args()

    ensure_selector_event_loop_on_windows()
    dataset = json.loads(args.cases.read_text(encoding="utf-8"))
    if args.via_gateway:
        report = asyncio.run(evaluate_via_gateway(args.gateway_url, dataset["cases"]))
        report["dataset_version"] = dataset["dataset_version"]
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
        return

    report = asyncio.run(run_full_ablation(dataset, concurrency=args.concurrency))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _print_report(report)


if __name__ == "__main__":
    main()
