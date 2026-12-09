"""真实 LLM + 无状态 MCP 网关端到端在线评测与快照回放脚本。

两阶段评测流程：
1. --mode online（默认）：调用真实 Agent 跑端到端评测，并自动将真实 search_tools 入参冻结为快照；
2. --mode replay：复用快照跳过上层 LLM，直接调用真实 ToolRetriever（Embedding + PG + BM25 + BGE-Reranker），
   支持 --policy-json 临时覆盖检索参数，快速回归调参。

运行方式：
    .venv\\Scripts\\python.exe scripts\\evaluate_mock_retrieval.py
    .venv\\Scripts\\python.exe scripts\\evaluate_mock_retrieval.py --mode replay
    .venv\\Scripts\\python.exe scripts\\evaluate_mock_retrieval.py --mode replay --policy-json '{"min_rerank_score": 0.03, "rrf_top_n": 10}'
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langgraph.errors import GraphRecursionError

from agent.graph import run_agent_turn
from config.database import (
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    ensure_selector_event_loop_on_windows,
)
from config.logging import setup_logging
from config.server_registry import load_mcp_servers_config
from config.settings import get_settings
from gateway.retriever import RequestIdentity, ToolRetriever
from scripts.generate_mock_tools import EVAL_PATH

PROJECT_ROOT = Path(__file__).resolve().parent.parent
REPORT_PATH = PROJECT_ROOT / ".cache" / "llm_e2e_eval.json"
REPLAY_REPORT_PATH = PROJECT_ROOT / ".cache" / "llm_replay_eval.json"
SNAPSHOT_PATH = PROJECT_ROOT / ".cache" / "search_inputs_snapshot.json"


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * p) - 1))
    return round(ordered[idx], 2)


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


def _extract_search_tools_payloads(tool_outputs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    payloads: list[dict[str, Any]] = []
    for item in tool_outputs:
        if item.get("name") != "search_tools":
            continue
        content = item.get("content")
        raw_text: str | None = None
        if isinstance(content, str):
            raw_text = content
        elif isinstance(content, list):
            parts = [
                blk.get("text", "")
                for blk in content
                if isinstance(blk, dict) and isinstance(blk.get("text"), str)
            ]
            raw_text = "".join(parts) if parts else None
        if not raw_text:
            continue
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            payloads.append(data)
    return payloads


def _extract_recalled_tools(tool_outputs: list[dict[str, Any]]) -> tuple[list[str], bool]:
    """提取本轮 search_tools 召回的有序工具名列表及是否全部空召回。"""
    payloads = _extract_search_tools_payloads(tool_outputs)
    if not payloads:
        return [], True

    recalled: list[str] = []
    for payload in payloads:
        grouped = payload.get("grouped_tools")
        if not isinstance(grouped, dict):
            continue
        items = [it for group in grouped.values() if isinstance(group, list) for it in group]
        items.sort(key=lambda it: int(it.get("rank", 9999)))
        for it in items:
            name = it.get("tool_name") if isinstance(it, dict) else None
            if name and str(name) not in recalled:
                recalled.append(str(name))
    return recalled, len(recalled) == 0


def _extract_called_tools(tool_calls: list[dict[str, Any]]) -> list[str]:
    called: list[str] = []
    for tc in tool_calls:
        if tc.get("name") == "call_tool":
            args = tc.get("args") or {}
            if isinstance(args, dict) and args.get("tool_name"):
                called.append(str(args["tool_name"]))
    return called


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    """汇总正例召回与调用准确率、域外拦截率、权限/租户零泄漏及 TTFT/总耗时/Token。"""
    positive = [r for r in results if r["kind"] == "positive"]
    domain_negatives = [r for r in results if r["kind"] == "out_of_scope"]
    access_negatives = [r for r in results if r["kind"] in {"permission", "tenant"}]

    ttfts = [float(r["ttft_ms"]) for r in results if r.get("ttft_ms") is not None]
    totals = [float(r["total_ms"]) for r in results if r.get("total_ms") is not None]
    in_tokens = sum(int(r.get("input_tokens") or 0) for r in results)
    out_tokens = sum(int(r.get("output_tokens") or 0) for r in results)
    all_tokens = sum(int(r.get("total_tokens") or 0) for r in results)

    r1_hits = [1 if r.get("rank") == 1 else 0 for r in positive]
    return {
        "cases": len(results),
        "kinds": dict(Counter(r["kind"] for r in results)),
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
        "access_leaks": sum(bool(r.get("leaked_tools")) for r in access_negatives),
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


def _select_cases(cases: list[dict[str, Any]], *, kinds: set[str] | None, limit: int | None) -> list[dict[str, Any]]:
    filtered = [c for c in cases if kinds is None or c["kind"] in kinds]
    if limit is None or limit <= 0 or limit >= len(filtered):
        return filtered
    if kinds is not None:
        return filtered[:limit]

    # 抽样时优先覆盖权限/租户与部分域外反例，剩余配额按顺序分配正例
    access = [c for c in filtered if c["kind"] in {"permission", "tenant"}]
    oos = [c for c in filtered if c["kind"] == "out_of_scope"]
    pos = [c for c in filtered if c["kind"] == "positive"]
    picked: list[dict[str, Any]] = []
    picked.extend(access[: min(len(access), max(1, limit // 5))])
    oos_quota = min(len(oos), max(1, limit // 3))
    picked.extend(oos[:oos_quota])
    remaining = max(0, limit - len(picked))
    picked.extend(pos[:remaining])
    return picked[:limit]


async def _run_cases(
    cases: list[dict[str, Any]],
    *,
    gateway_url: str,
    concurrency: int,
) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _eval_one(case: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            trace_id = f"tr_eval_{uuid.uuid4().hex[:12]}"
            t0 = time.perf_counter()
            try:
                turn = await run_agent_turn(
                    case["query"],
                    tenant_id=case["tenant_id"],
                    user_id="u_llm_eval",
                    roles=case["roles"],
                    trace_id=trace_id,
                    gateway_url=gateway_url,
                )
            except GraphRecursionError as exc:
                return {
                    "id": case["id"],
                    "kind": case["kind"],
                    "query": case["query"],
                    "trace_id": trace_id,
                    "error": f"GraphRecursionError: {exc}",
                    "search_calls": [],
                    "recalled_tools": [],
                    "called_tools": [],
                    "expected_tools": case["expected_tools"],
                    "rank": None,
                    "hit": False,
                    "call_hit": False,
                    "reciprocal_rank": 0.0,
                    "empty_recall": True,
                    "leaked_tools": [],
                    "ttft_ms": None,
                    "total_ms": round((time.perf_counter() - t0) * 1000, 2),
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                    "models": [],
                }
            recalled_tools, empty_recall = _extract_recalled_tools(turn["tool_outputs"])
            called_tools = _extract_called_tools(turn["tool_calls"])
            search_calls = [tc["args"] for tc in turn["tool_calls"] if tc.get("name") == "search_tools"]

            expected = set(case["expected_tools"])
            forbidden = set(case.get("forbidden_tools", []))
            rank = next((i for i, name in enumerate(recalled_tools, 1) if name in expected), None)
            leaked = sorted((set(recalled_tools) | set(called_tools)) & forbidden)
            metrics = turn["metrics"]
            return {
                "id": case["id"],
                "kind": case["kind"],
                "query": case["query"],
                "trace_id": turn["trace_id"],
                "error": None,
                "search_calls": search_calls,
                "recalled_tools": recalled_tools,
                "called_tools": called_tools,
                "expected_tools": case["expected_tools"],
                "rank": rank,
                "hit": rank is not None,
                "call_hit": bool(expected & set(called_tools)) if expected else False,
                "reciprocal_rank": round(1.0 / rank, 4) if rank else 0.0,
                "empty_recall": empty_recall,
                "leaked_tools": leaked,
                "ttft_ms": metrics["ttft_ms"],
                "total_ms": metrics["total_ms"],
                "input_tokens": metrics["input_tokens"],
                "output_tokens": metrics["output_tokens"],
                "total_tokens": metrics["total_tokens"],
                "models": metrics["models"],
            }

    return list(await asyncio.gather(*(_eval_one(c) for c in cases)))


async def _collect_gateway_timings(trace_ids: list[str]) -> dict[str, Any]:
    """按本次评测的 trace_id 从 PostgreSQL call_log 汇总网关 RAG 分段耗时与下游调用耗时。"""
    if not trace_ids:
        return {}
    pool = await create_pg_pool()
    try:
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT stage, latency_ms, response_summary FROM call_log WHERE trace_id = ANY(%s);",
                    (trace_ids,),
                )
            ).fetchall()
    finally:
        await pool.close()

    search_rows = [r for r in rows if r["stage"] == "search"]
    desc_rows = [r for r in rows if r["stage"] == "describe"]
    call_rows = [r for r in rows if r["stage"] == "call"]

    embed_ms: list[float] = []
    dense_ms: list[float] = []
    bm25_ms: list[float] = []
    rerank_ms: list[float] = []
    gw_search_ms: list[float] = []
    cache_hits = 0
    for r in search_rows:
        rs = r["response_summary"] or {}
        if rs.get("cache_hit"):
            cache_hits += 1
        tm = rs.get("timings_ms") or {}
        if tm.get("embed_ms") is not None:
            embed_ms.append(float(tm["embed_ms"]))
        if tm.get("dense_ms") is not None:
            dense_ms.append(float(tm["dense_ms"]))
        if tm.get("bm25_ms") is not None:
            bm25_ms.append(float(tm["bm25_ms"]))
        if tm.get("rerank_ms") is not None:
            rerank_ms.append(float(tm["rerank_ms"]))
        if tm.get("total_ms") is not None:
            gw_search_ms.append(float(tm["total_ms"]))

    desc_lat = [float(r["latency_ms"]) for r in desc_rows if r["latency_ms"] is not None]
    call_lat = [float(r["latency_ms"]) for r in call_rows if r["latency_ms"] is not None]

    def _stats(vals: list[float]) -> dict[str, float | None]:
        return {"avg_ms": _avg(vals), "p50_ms": _percentile(vals, 0.50), "p95_ms": _percentile(vals, 0.95)}

    return {
        "search_calls": len(search_rows),
        "cache_hits": cache_hits,
        "describe_calls": len(desc_rows),
        "call_tool_calls": len(call_rows),
        "embed": _stats(embed_ms),
        "dense": _stats(dense_ms),
        "bm25": _stats(bm25_ms),
        "rerank": _stats(rerank_ms),
        "gw_search": _stats(gw_search_ms),
        "describe": _stats(desc_lat),
        "call_tool": _stats(call_lat),
    }


def _fmt_pct(val: float | None) -> str:
    return "-" if val is None else f"{val * 100:.2f}%"


def _extract_recalled_from_payload(payload: dict[str, Any]) -> tuple[list[str], bool]:
    grouped = payload.get("grouped_tools")
    if not isinstance(grouped, dict):
        return [], True
    items = [it for group in grouped.values() if isinstance(group, list) for it in group]
    items.sort(key=lambda it: int(it.get("rank", 9999)))
    recalled: list[str] = []
    for it in items:
        name = it.get("tool_name") if isinstance(it, dict) else None
        if name and str(name) not in recalled:
            recalled.append(str(name))
    return recalled, len(recalled) == 0


def build_search_inputs_snapshot(
    *,
    results: list[dict[str, Any]],
    case_meta: dict[str, dict[str, Any]],
    dataset_version: str,
    llm_model: str,
    fallback_search_args_by_trace: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """从真实在线评测结果提取冻结的 search_tools 入参快照（供后续 replay 复用）。"""
    fallback_map = fallback_search_args_by_trace or {}
    captured: list[dict[str, Any]] = []
    skipped_no_search: list[str] = []
    for r in results:
        meta = case_meta.get(r["id"]) or {}
        sc_list = r.get("search_calls") or []
        if sc_list:
            first_call = sc_list[0]
            source = "agent_turn"
        elif r.get("trace_id") in fallback_map:
            first_call = fallback_map[r["trace_id"]]
            source = "call_log"
        else:
            skipped_no_search.append(r["id"])
            continue

        captured.append(
            {
                "id": r["id"],
                "kind": r["kind"],
                "query": r["query"],
                "trace_id": r["trace_id"],
                "tenant_id": meta.get("tenant_id", "t_demo"),
                "roles": list(meta.get("roles") or ["common"]),
                "expected_tools": list(meta.get("expected_tools", r.get("expected_tools", []))),
                "forbidden_tools": list(meta.get("forbidden_tools", [])),
                "search_args": {
                    "task": str(first_call.get("task") or ""),
                    "entity": str(first_call.get("entity") or ""),
                    "action": str(first_call.get("action") or "any"),
                    "category": first_call.get("category"),
                },
                "source": source,
            }
        )

    return {
        "llm_model": llm_model,
        "dataset_version": dataset_version,
        "captured_at": datetime.now(timezone.utc).isoformat(),
        "total_eval_cases": len(results),
        "captured_search_cases": len(captured),
        "skipped_no_search_cases": skipped_no_search,
        "cases": captured,
    }


async def _fetch_first_search_args_from_call_log(trace_ids: list[str]) -> dict[str, dict[str, Any]]:
    if not trace_ids:
        return {}
    pool = await create_pg_pool()
    try:
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    "SELECT trace_id, request_payload FROM call_log WHERE trace_id = ANY(%s) AND stage = 'search' ORDER BY id;",
                    (trace_ids,),
                )
            ).fetchall()
    finally:
        await pool.close()
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        tid = row["trace_id"]
        if tid not in found and isinstance(row.get("request_payload"), dict):
            found[tid] = row["request_payload"]
    return found


def _print_report(
    summary: dict[str, Any],
    gateway_timings: dict[str, Any],
    results: list[dict[str, Any]],
    *,
    mode: str = "online",
    extra_header: str = "",
) -> None:
    label = "真实 LLM + 网关在线评测结果" if mode == "online" else "快照回放检索评测结果 [REPLAY]"
    print(f"\n=== {label}（{summary['cases']} 条，分布={summary['kinds']}） ===")
    if extra_header:
        print(extra_header)
    pos = [r for r in results if r["kind"] == "positive"]
    avg_ret = round(sum(len(r.get("recalled_tools") or []) for r in pos) / len(pos), 2) if pos else 0.0
    print(f"- Recall@1: {_fmt_pct(summary['recall_at_1'])} | Recall@5: {_fmt_pct(summary['recall_at_k'])} | MRR: {summary['mrr']}")
    print(
        f"- 正例空召回率: {_fmt_pct(summary['positive_empty_rate'])} | 正例平均返回数: {avg_ret}"
        + (f" | 正例调用准确率: {_fmt_pct(summary['call_accuracy'])}" if mode == "online" else "")
    )
    print(
        f"- 域外空召回率: {_fmt_pct(summary['out_of_scope_empty_rate'])} | 权限/租户泄漏: {summary['access_leaks']}"
        + (
            f" | 域外零误调率: {_fmt_pct(summary['oos_zero_call_rate'])} | 递归超限: {summary['recursion_errors']}"
            if mode == "online"
            else f" | 检索耗时: avg={summary['total_avg_ms']}ms, p95={summary['total_p95_ms']}ms"
        )
    )
    if mode == "online":
        print(
            f"- LLM TTFT: avg={summary['ttft_avg_ms']}ms, p95={summary['ttft_p95_ms']}ms | "
            f"端到端总耗时: avg={summary['total_avg_ms']}ms, p95={summary['total_p95_ms']}ms | "
            f"Token: {summary['total_tokens_total']} (avg={summary['avg_tokens_per_case']}/case)"
        )

    if gateway_timings:
        print(
            f"\n=== 网关 RAG 分段耗时（search={gateway_timings['search_calls']}, "
            f"cache_hit={gateway_timings['cache_hits']}, describe={gateway_timings['describe_calls']}, "
            f"call_tool={gateway_timings['call_tool_calls']}） ==="
        )
        for name, key in (
            ("Embedding (embed_ms)    ", "embed"),
            ("向量召回 (dense_ms)     ", "dense"),
            ("BM25 召回 (bm25_ms)     ", "bm25"),
            ("重排 (rerank_ms)        ", "rerank"),
            ("网关检索总计 (search)   ", "gw_search"),
            ("Schema 展开 (describe)  ", "describe"),
            ("下游执行 (call_tool)    ", "call_tool"),
        ):
            st = gateway_timings.get(key)
            if st and st.get("avg_ms") is not None:
                print(f"- {name}: avg={st['avg_ms']}ms, p50={st['p50_ms']}ms, p95={st['p95_ms']}ms")

    bad_cases = [
        r
        for r in results
        if r.get("error")
        or (r["kind"] == "positive" and (not r["hit"] or (mode == "online" and not r["call_hit"])))
        or (r["kind"] == "out_of_scope" and (not r["empty_recall"] or r["called_tools"]))
        or (r["kind"] in {"permission", "tenant"} and r["leaked_tools"])
    ]
    print(f"\n=== Bad Cases ({len(bad_cases)} 条) ===")
    for bc in bad_cases[:20]:
        err_tag = f" | error={bc['error']}" if bc.get("error") else ""
        print(
            f"- [{bc['kind']}] {bc['id']} | trace={bc['trace_id']}{err_tag} | search={bc['search_calls']} | "
            f"recalled={bc['recalled_tools']} | called={bc['called_tools']} | expected={bc['expected_tools']}"
        )


async def run_evaluation(
    *,
    gateway_url: str | None = None,
    limit: int | None = None,
    concurrency: int = 2,
    kinds: set[str] | None = None,
    snapshot_path: Path = SNAPSHOT_PATH,
    save_snapshot: bool = True,
    output_path: Path = REPORT_PATH,
) -> dict[str, Any]:
    settings = get_settings()
    setup_logging(settings.log_level)
    eval_doc = json.loads(EVAL_PATH.read_text(encoding="utf-8"))
    selected = _select_cases(eval_doc["cases"], kinds=kinds, limit=limit)
    case_meta = {c["id"]: c for c in selected}
    results = await _run_cases(selected, gateway_url=gateway_url or settings.gateway_mcp_url, concurrency=concurrency)
    summary = summarize(results)
    gateway_timings = await _collect_gateway_timings([r["trace_id"] for r in results])
    _print_report(summary, gateway_timings, results, mode="online")

    report = {
        "mode": "online",
        "dataset_version": eval_doc["dataset_version"],
        "llm_model": settings.llm_model,
        "gateway_url": gateway_url or settings.gateway_mcp_url,
        "summary": summary,
        "gateway_timings": gateway_timings,
        "results": results,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[OK] 评测报告已保存至 {output_path}")

    if save_snapshot:
        err_tids = [r["trace_id"] for r in results if r.get("error") and not r.get("search_calls")]
        fallback_args = await _fetch_first_search_args_from_call_log(err_tids)
        snapshot = build_search_inputs_snapshot(
            results=results,
            case_meta=case_meta,
            dataset_version=eval_doc["dataset_version"],
            llm_model=settings.llm_model,
            fallback_search_args_by_trace=fallback_args,
        )
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[OK] 已冻结 {snapshot['captured_search_cases']}/{snapshot['total_eval_cases']} 条真实 search_tools 入参快照至 {snapshot_path}")
    return report


async def run_replay_evaluation(
    *,
    snapshot_path: Path = SNAPSHOT_PATH,
    limit: int | None = None,
    concurrency: int = 4,
    kinds: set[str] | None = None,
    policy_overrides: dict[str, Any] | None = None,
    output_path: Path = REPLAY_REPORT_PATH,
) -> dict[str, Any]:
    """复用冻结的真实 search_tools 入参快照直连真实 ToolRetriever 回放评测（不重复调用上层 LLM）。"""
    if not snapshot_path.exists():
        raise FileNotFoundError(f"未找到入参快照: {snapshot_path}，请先运行 --mode online 生成快照。")

    settings = get_settings()
    setup_logging(settings.log_level)
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    selected = _select_cases(snapshot["cases"], kinds=kinds, limit=limit)
    base_policy = load_mcp_servers_config().gateway
    clean_overrides = {k: v for k, v in (policy_overrides or {}).items() if v is not None}
    override_policy = base_policy.model_copy(update=clean_overrides) if clean_overrides else None

    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    reranker = create_reranker(settings)
    retriever = ToolRetriever(pool, redis_client, create_embeddings(settings), reranker, base_policy)
    sem = asyncio.Semaphore(max(1, concurrency))
    timings_bucket: dict[str, list[float]] = {k: [] for k in ("embed_ms", "dense_ms", "bm25_ms", "rerank_ms", "total_ms")}

    async def _replay_one(case: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            trace_id = f"tr_replay_{uuid.uuid4().hex[:12]}"
            sargs = case["search_args"]
            t0 = time.perf_counter()
            exec_res = await retriever.search_tools(
                task=sargs.get("task") or "",
                entity=sargs.get("entity") or "",
                action=sargs.get("action") or "any",
                category=sargs.get("category"),
                identity=RequestIdentity(
                    tenant_id=case["tenant_id"],
                    user_id="u_replay_eval",
                    user_roles=tuple(case["roles"]),
                    trace_id=trace_id,
                ),
                policy_override=override_policy,
                use_cache=False,
            )
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
            for k, bucket in timings_bucket.items():
                if (exec_res.timings_ms or {}).get(k) is not None:
                    bucket.append(float(exec_res.timings_ms[k]))

            recalled, empty_recall = _extract_recalled_from_payload(exec_res.payload)
            expected = set(case["expected_tools"])
            forbidden = set(case.get("forbidden_tools", []))
            rank = next((i for i, name in enumerate(recalled, 1) if name in expected), None)
            return {
                "id": case["id"],
                "kind": case["kind"],
                "query": case["query"],
                "trace_id": trace_id,
                "error": None,
                "search_calls": [sargs],
                "recalled_tools": recalled,
                "called_tools": [],
                "expected_tools": case["expected_tools"],
                "rank": rank,
                "hit": rank is not None,
                "call_hit": False,
                "reciprocal_rank": round(1.0 / rank, 4) if rank else 0.0,
                "empty_recall": empty_recall,
                "leaked_tools": sorted(set(recalled) & forbidden),
                "ttft_ms": None,
                "total_ms": elapsed_ms,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "models": [],
            }

    try:
        results = list(await asyncio.gather(*(_replay_one(c) for c in selected)))
    finally:
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()

    def _stats(vals: list[float]) -> dict[str, float | None]:
        return {"avg_ms": _avg(vals), "p50_ms": _percentile(vals, 0.50), "p95_ms": _percentile(vals, 0.95)}

    gateway_timings = {
        "search_calls": len(results),
        "cache_hits": 0,
        "describe_calls": 0,
        "call_tool_calls": 0,
        "embed": _stats(timings_bucket["embed_ms"]),
        "dense": _stats(timings_bucket["dense_ms"]),
        "bm25": _stats(timings_bucket["bm25_ms"]),
        "rerank": _stats(timings_bucket["rerank_ms"]),
        "gw_search": _stats(timings_bucket["total_ms"]),
        "describe": _stats([]),
        "call_tool": _stats([]),
    }
    summary = summarize(results)
    header = f"- 快照来源: model={snapshot.get('llm_model')} | dataset={snapshot.get('dataset_version')}"
    if clean_overrides:
        header += f"\n- 策略覆盖: {clean_overrides}"
    _print_report(summary, gateway_timings, results, mode="replay", extra_header=header)

    report = {
        "mode": "replay",
        "snapshot_path": str(snapshot_path),
        "snapshot_llm_model": snapshot.get("llm_model"),
        "dataset_version": snapshot.get("dataset_version"),
        "policy_overrides": clean_overrides,
        "summary": summary,
        "gateway_timings": gateway_timings,
        "results": results,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[OK] 回放评测报告已保存至 {output_path}")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="真实 LLM + 无状态 MCP 网关在线评测与快照回放")
    parser.add_argument("--mode", choices=("online", "replay"), default="online", help="online: 真实 LLM 评测并保存快照；replay: 复用快照回放检索")
    parser.add_argument("--gateway-url", default=None, help="网关 Streamable HTTP 地址（online 模式）")
    parser.add_argument("--limit", type=int, default=None, help="抽样条数（默认全量）")
    parser.add_argument("--concurrency", type=int, default=None, help="并发数（online 默认 2，replay 默认 4）")
    parser.add_argument("--kinds", default=None, help="逗号分隔用例类型：positive,out_of_scope,permission,tenant")
    parser.add_argument("--snapshot-path", type=Path, default=SNAPSHOT_PATH, help="search_tools 入参快照路径")
    parser.add_argument("--no-save-snapshot", action="store_true", help="online 模式下不覆盖快照")
    parser.add_argument("--policy-json", default=None, help='[replay] 临时覆盖 GatewayPolicyConfig 的 JSON，如 \'{"min_rerank_score": 0.03, "rrf_top_n": 10}\'')
    parser.add_argument("--output", type=Path, default=None, help="评测报告输出路径")
    args = parser.parse_args()

    ensure_selector_event_loop_on_windows()
    kinds = {k.strip() for k in args.kinds.split(",") if k.strip()} if args.kinds else None

    if args.mode == "online":
        asyncio.run(
            run_evaluation(
                gateway_url=args.gateway_url,
                limit=args.limit,
                concurrency=args.concurrency if args.concurrency is not None else 2,
                kinds=kinds,
                snapshot_path=args.snapshot_path,
                save_snapshot=not args.no_save_snapshot,
                output_path=args.output or REPORT_PATH,
            )
        )
    else:
        overrides = json.loads(args.policy_json) if args.policy_json else None
        asyncio.run(
            run_replay_evaluation(
                snapshot_path=args.snapshot_path,
                limit=args.limit,
                concurrency=args.concurrency if args.concurrency is not None else 4,
                kinds=kinds,
                policy_overrides=overrides,
                output_path=args.output or REPLAY_REPORT_PATH,
            )
        )


if __name__ == "__main__":
    main()
