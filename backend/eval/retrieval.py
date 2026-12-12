"""真实 LLM + 无状态 MCP 网关端到端在线评测与快照回放脚本。

两阶段评测流程：
1. --mode online（默认）：调用真实 Agent 跑端到端评测，并自动将真实 search_tools 入参冻结为快照；
2. --mode replay：复用快照跳过上层 LLM，直接调用真实 ToolRetriever（Embedding + PG + BM25 + BGE-Reranker），
   支持 --policy-json 临时覆盖检索参数，快速回归调参。

运行方式：
    .venv\\Scripts\\python.exe scripts\\evaluate_mock_retrieval.py
    .venv\\Scripts\\python.exe scripts\\evaluate_mock_retrieval.py --mode replay
    .venv\\Scripts\\python.exe scripts\\evaluate_mock_retrieval.py --mode replay --policy-json '{"min_rerank_score": 0.10, "rrf_top_n": 10}'
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import math
import sys
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.errors import GraphRecursionError
from pydantic import BaseModel, Field

from backend.agent.graph import AGENT_SYSTEM_PROMPT, run_agent_turn
from backend.core.database import (
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    ensure_selector_event_loop_on_windows,
    get_active_index_version,
)
from backend.core.logging import setup_logging
from backend.core.server_registry import load_mcp_servers_config
from backend.core.settings import MOCK_FIXTURES_DIR, PROJECT_ROOT, Settings, get_settings
from backend.gateway.policy import PolicyEngine
from backend.gateway.retriever import RequestIdentity, ToolRetriever

EVAL_PATH = MOCK_FIXTURES_DIR / "mock_tools_eval.json"
REPORT_PATH = PROJECT_ROOT / ".cache" / "llm_e2e_eval.json"
REPLAY_REPORT_PATH = PROJECT_ROOT / ".cache" / "llm_replay_eval.json"
SNAPSHOT_PATH = PROJECT_ROOT / ".cache" / "search_inputs_snapshot.json"
EXTRA_CAPTURE_CACHE_PATH = PROJECT_ROOT / ".cache" / "extra_search_inputs_cache.json"
BASELINES_DIR = PROJECT_ROOT / ".cache" / "baselines"
DEFAULT_BASELINE_PATH = BASELINES_DIR / "eval_baseline.json"


def _eval_roles_for_case(case: Mapping[str, Any]) -> tuple[str, ...]:
    """正例与域外例默认以最高权限 admin 评测全量已启用工具；仅 permission/tenant 负例按用例指定低权限角色检查防泄漏。"""
    if case.get("kind") in {"permission", "tenant"}:
        roles = tuple(str(r).strip() for r in (case.get("roles") or ()) if str(r).strip())
        return roles or ("common",)
    return ("admin",)


def _percentile(values: list[float], p: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, math.ceil(len(ordered) * p) - 1))
    return round(ordered[idx], 2)


def _avg(values: list[float]) -> float | None:
    return round(sum(values) / len(values), 2) if values else None


async def _emit_eval_event(
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None,
    event: str,
    *,
    message: str = "",
    payload: dict[str, Any] | None = None,
) -> None:
    if on_event is None:
        return
    res = on_event({
        "event": event,
        "step": 4,
        "message": message,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "payload": payload or {},
    })
    if inspect.isawaitable(res):
        await res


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
                    user_id="u_llm_eval",
                    roles=list(_eval_roles_for_case(case)),
                    trace_id=trace_id,
                    gateway_url=gateway_url,
                    require_approval=False,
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


class _SearchToolsCaptureSchema(BaseModel):
    """按通用任务能力意图检索当前用户权限可见的下游 MCP 工具（与 gateway.app.search_tools 签名严格一致）。"""

    task: str = Field(
        description=(
            "抽象的通用能力动作描述，只描述“做什么类型的操作”（如“读取网页正文”“检索仓库代码”“搜索公开图片”“查看数据表结构”）；"
            "必须剥离具体业务参数值（如具体搜索关键词、文件名、网址、地名、人名、服务名、ID、日期数字），只保留核心能力词"
        )
    )
    entity: str = Field(
        description="抽象的操作对象类别（如“网页”“本地文件”“代码仓库”“数据表”“日历”“地图地点”），不要填具体实例名称"
    )
    action: Literal["read", "write", "delete", "any"] = Field(
        default="any",
        description="预期动作类型提示，可选 read / write / delete / any",
    )
    category: str | None = Field(
        default=None,
        description="可选能力域/主题线索；不确定时留空",
    )


def _load_eval_cases(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [dict(item) for item in raw]
    if isinstance(raw, dict) and isinstance(raw.get("cases"), list):
        return [dict(item) for item in raw["cases"]]
    raise ValueError(f"评测集文件格式无效（需为 list 或含 cases 数组的对象）: {path}")


async def capture_missing_search_inputs_via_llm(
    missing_cases: Sequence[Mapping[str, Any]],
    *,
    settings: Settings | None = None,
    concurrency: int = 2,
    llm: Any = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
) -> list[dict[str, Any]]:
    """对冻结快照中缺失的新用例调用真实 LLM 采集 search_tools 入参（严禁静态查表伪造；支持显式主备切换并记录真实异常）。"""
    if not missing_cases:
        return []
    from loguru import logger as _logger

    cfg = settings or get_settings()
    model = llm or ChatOpenAI(
        model=cfg.llm_model,
        api_key=cfg.openai_api_key,
        base_url=cfg.openai_base_url,
        temperature=0.0,
        timeout=30.0,
        max_retries=0 if cfg.fallback_llm_model.strip() else 1,
    )
    fallback_model = (
        ChatOpenAI(
            model=cfg.fallback_llm_model,
            api_key=cfg.fallback_openai_api_key,
            base_url=cfg.fallback_openai_base_url,
            temperature=0.0,
            timeout=60.0,
            max_retries=1,
        )
        if llm is None
        and cfg.fallback_llm_model.strip()
        and cfg.fallback_openai_api_key.strip()
        and cfg.fallback_openai_base_url.strip()
        else None
    )
    bound = model.bind_tools([_SearchToolsCaptureSchema])
    bound_fallback = fallback_model.bind_tools([_SearchToolsCaptureSchema]) if fallback_model is not None else None
    sem = asyncio.Semaphore(max(1, concurrency))
    total = len(missing_cases)
    completed = 0

    async def _capture_one(case: Mapping[str, Any]) -> dict[str, Any]:
        nonlocal completed
        async with sem:
            query_text = str(case["query"])
            messages = [
                SystemMessage(content=AGENT_SYSTEM_PROMPT),
                HumanMessage(content=query_text),
            ]
            model_used, used_fallback, fallback_reason = cfg.llm_model, False, None
            t0 = time.perf_counter()
            try:
                msg = await bound.ainvoke(messages)
            except Exception as primary_exc:
                if bound_fallback is None:
                    raise
                fallback_reason = f"{type(primary_exc).__name__}: {primary_exc}"
                _logger.error(
                    "新用例采集主 LLM ({}) 失败，显式切换至备模型 ({}) [case={}]: {}",
                    cfg.llm_model,
                    cfg.fallback_llm_model,
                    case.get("id"),
                    fallback_reason,
                )
                used_fallback = True
                model_used = cfg.fallback_llm_model
                msg = await bound_fallback.ainvoke(messages)
            latency_ms = round((time.perf_counter() - t0) * 1000, 2)
            tool_calls = getattr(msg, "tool_calls", None) or []
            sargs: dict[str, Any] = {"task": "", "entity": "", "action": "any", "category": None}
            if tool_calls:
                raw_args = tool_calls[0].get("args") or {}
                if isinstance(raw_args, dict):
                    sargs = {
                        "task": str(raw_args.get("task") or ""),
                        "entity": str(raw_args.get("entity") or ""),
                        "action": str(raw_args.get("action") or "any"),
                        "category": raw_args.get("category"),
                    }
            capture_trace = {
                "primary_model": cfg.llm_model,
                "model_used": model_used,
                "used_fallback": used_fallback,
                "fallback_reason": fallback_reason,
                "latency_ms": latency_ms,
                "input": {"user_query": query_text},
                "output": {"tool_calls": tool_calls, "search_args": sargs, "skipped_llm_search": not bool(tool_calls)},
            }
            item = {
                "id": str(case["id"]),
                "kind": str(case["kind"]),
                "query": query_text,
                "trace_id": f"tr_cap_{uuid.uuid4().hex[:10]}",
                "tenant_id": str(case.get("tenant_id") or "t_demo"),
                "roles": list(case.get("roles") or ["common"]),
                "expected_tools": list(case.get("expected_tools") or []),
                "forbidden_tools": list(case.get("forbidden_tools") or []),
                "search_args": sargs,
                "source": "llm_incremental_capture",
                "skipped_llm_search": not bool(tool_calls),
                "capture_llm_trace": capture_trace,
            }
            completed += 1
            await _emit_eval_event(
                on_event,
                "eval_llm_capture_done",
                message=f"[{completed}/{total}] LLM 采集入参完成: {item['id']} ({model_used}, {latency_ms}ms)",
                payload={
                    "completed": completed,
                    "total": total,
                    "case_id": item["id"],
                    "query": query_text,
                    "search_args": sargs,
                    "skipped_llm_search": item["skipped_llm_search"],
                    "capture_llm_trace": capture_trace,
                },
            )
            return item

    return list(await asyncio.gather(*(_capture_one(c) for c in missing_cases)))


async def resolve_extra_eval_snapshot_cases(
    extra_cases: Sequence[Mapping[str, Any]],
    *,
    snapshot_ids: Collection[str],
    cache_path: Path = EXTRA_CAPTURE_CACHE_PATH,
    capture_missing_with_llm: bool = True,
    settings: Settings | None = None,
    concurrency: int = 2,
    capturer: Any = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    capture_summary_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """为不在主快照中的附加评测用例解析真实 LLM 入参（按 id+query 旁路缓存，复测零重复 LLM 调用）。"""
    in_main_ids = [str(c["id"]) for c in extra_cases if str(c["id"]) in snapshot_ids]
    missing_from_main = [c for c in extra_cases if str(c["id"]) not in snapshot_ids]
    if not missing_from_main:
        if capture_summary_out is not None:
            capture_summary_out.update({
                "cache_path": str(cache_path),
                "total_extra_cases": len(extra_cases),
                "in_main_snapshot_count": len(in_main_ids),
                "cache_hit_count": 0,
                "llm_captured_count": 0,
                "cache_hit_cases": [],
                "llm_captured_cases": [],
            })
        return []

    cache_map: dict[tuple[str, str], dict[str, Any]] = {}
    if cache_path.exists():
        raw_cache = json.loads(cache_path.read_text(encoding="utf-8"))
        for item in raw_cache.get("cases", ()):
            if isinstance(item, dict) and item.get("id") and item.get("query") and item.get("search_args"):
                cache_map[(str(item["id"]), str(item["query"]))] = item

    cache_hit_cases: list[dict[str, Any]] = []
    uncached: list[Mapping[str, Any]] = []
    for c in missing_from_main:
        key = (str(c["id"]), str(c["query"]))
        if key in cache_map:
            hit_item = cache_map[key]
            cache_hit_cases.append({
                "id": str(c["id"]),
                "query": str(c["query"]),
                "search_args": hit_item["search_args"],
                "source": hit_item.get("source", "cache"),
            })
        else:
            uncached.append(c)

    await _emit_eval_event(
        on_event,
        "eval_cache_check",
        message=f"附加用例入参缓存检查：命中 {len(cache_hit_cases)} 条，需真实 LLM 采集 {len(uncached)} 条",
        payload={
            "cache_path": str(cache_path),
            "total_extra_cases": len(extra_cases),
            "in_main_snapshot_ids": in_main_ids,
            "cache_hit_cases": cache_hit_cases,
            "cache_miss_ids": [str(c["id"]) for c in uncached],
        },
    )

    llm_captured_cases: list[dict[str, Any]] = []
    if uncached:
        if not capture_missing_with_llm:
            raise RuntimeError(f"附加评测集存在未冻结入参的用例（禁止伪造入参）: {[c['id'] for c in uncached]}")
        cfg = settings or get_settings()
        print(f"[INFO] 检测到 {len(uncached)} 条新评测用例未命中入参缓存，调用真实 LLM ({cfg.llm_model}) 采集 search_tools 入参...")
        cap_fn = capturer or capture_missing_search_inputs_via_llm
        newly = await cap_fn(uncached, settings=cfg, concurrency=min(2, max(1, concurrency)), on_event=on_event)
        for item in newly:
            cache_map[(str(item["id"]), str(item["query"]))] = {k: v for k, v in item.items() if k != "capture_llm_trace"}
            llm_captured_cases.append({
                "id": str(item["id"]),
                "query": str(item["query"]),
                "search_args": item["search_args"],
                "skipped_llm_search": bool(item.get("skipped_llm_search", False)),
                "capture_llm_trace": item.get("capture_llm_trace"),
            })
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(
                {
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                    "llm_model": cfg.llm_model,
                    "cases": list(cache_map.values()),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    elif missing_from_main:
        print(f"[INFO] {len(missing_from_main)} 条附加评测用例全部命中旁路入参缓存 ({cache_path})，跳过重复 LLM 采集。")

    if capture_summary_out is not None:
        capture_summary_out.update({
            "cache_path": str(cache_path),
            "total_extra_cases": len(extra_cases),
            "in_main_snapshot_count": len(in_main_ids),
            "cache_hit_count": len(cache_hit_cases),
            "llm_captured_count": len(llm_captured_cases),
            "cache_hit_cases": cache_hit_cases,
            "llm_captured_cases": llm_captured_cases,
        })

    resolved: list[dict[str, Any]] = []
    for c in missing_from_main:
        cached = cache_map[(str(c["id"]), str(c["query"]))]
        resolved.append({
            **cached,
            "kind": str(c["kind"]),
            "tenant_id": str(c.get("tenant_id") or cached.get("tenant_id") or "t_demo"),
            "roles": list(c.get("roles") or cached.get("roles") or ["common"]),
            "expected_tools": list(c.get("expected_tools") or []),
            "forbidden_tools": list(c.get("forbidden_tools") or []),
        })
    return resolved


def evaluate_gate_decision(
    *,
    candidate_summary: Mapping[str, Any],
    baseline_summary: Mapping[str, Any] | None,
    candidate_results: Sequence[Mapping[str, Any]],
    baseline_results: Sequence[Mapping[str, Any]] | None = None,
    added_tools: Collection[str] = (),
    all_eval_cases: Sequence[Mapping[str, Any]] = (),
    min_cases_per_new_tool: int = 2,
    max_mrr_drop: float = 0.02,
) -> dict[str, Any]:
    """3.8 评测门禁纯判定逻辑（严格按设计文档）：冷启动检查 + 零泄漏 + Recall@5 ≥ 基线 + MRR 退化 ≤ 2%。"""
    reasons: list[str] = []
    added_set = {str(t).strip() for t in added_tools if str(t).strip()}

    # 1. 新工具冷启动用例覆盖检查（每个新增工具至少 min_cases_per_new_tool 条正例）
    missing_cold_start: dict[str, int] = {}
    if added_set and min_cases_per_new_tool > 0:
        counts: Counter[str] = Counter()
        for case in all_eval_cases:
            if case.get("kind") == "positive":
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

    # 2. 权限 / 租户零泄漏（一票否决）
    leaks = int(candidate_summary.get("access_leaks") or 0)
    if leaks > 0:
        reasons.append(f"权限/租户负例出现泄漏: access_leaks={leaks}（要求为 0）")

    # 3. 基线对比（严格按 3.8 设计文档：Recall@5 ≥ 基线，MRR 退化 ≤ max_mrr_drop）
    regressed_cases: list[dict[str, Any]] = []
    deltas: dict[str, Any] = {"recall_at_k": None, "mrr": None, "access_leaks": leaks}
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
            deltas["mrr"] = mrr_delta
            if float(base_mrr) - float(cand_mrr) > max_mrr_drop + 1e-9:
                reasons.append(
                    f"MRR 退化超过阈值 {max_mrr_drop}: baseline={base_mrr}, candidate={cand_mrr} (delta={mrr_delta})"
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


async def run_replay_evaluation(
    *,
    snapshot_path: Path = SNAPSHOT_PATH,
    index_version: str | None = None,
    extra_snapshot_cases: Sequence[Mapping[str, Any]] | None = None,
    limit: int | None = None,
    concurrency: int = 4,
    kinds: set[str] | None = None,
    policy_overrides: dict[str, Any] | None = None,
    output_path: Path = REPLAY_REPORT_PATH,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """复用冻结的真实 search_tools 入参快照直连真实 ToolRetriever 回放评测（支持指定影子 index_version，强制 use_cache=False）。"""
    if not snapshot_path.exists():
        raise FileNotFoundError(f"未找到入参快照: {snapshot_path}，请先运行 --mode online 生成快照。")

    settings = get_settings()
    setup_logging(settings.log_level)
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    base_cases = _select_cases(snapshot["cases"], kinds=kinds, limit=limit)
    seen_ids = {str(c["id"]) for c in base_cases}
    extra_selected = [
        dict(c)
        for c in (extra_snapshot_cases or ())
        if str(c["id"]) not in seen_ids and (kinds is None or c["kind"] in kinds)
    ]
    selected = [*base_cases, *extra_selected]

    base_policy = load_mcp_servers_config().gateway
    clean_overrides = {k: v for k, v in (policy_overrides or {}).items() if v is not None}
    override_policy = base_policy.model_copy(update=clean_overrides) if clean_overrides else None

    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    reranker = create_reranker(settings)
    policy_engine = PolicyEngine(pool, redis_client)
    retriever = ToolRetriever(pool, redis_client, create_embeddings(settings), reranker, base_policy, policy_engine)
    sem = asyncio.Semaphore(max(1, concurrency))
    timings_bucket: dict[str, list[float]] = {k: [] for k in ("embed_ms", "dense_ms", "bm25_ms", "rerank_ms", "total_ms")}
    resolved_ver = (index_version or "").strip() or await get_active_index_version(redis_client)
    total_cases = len(selected)
    completed = 0

    await _emit_eval_event(
        on_event,
        "eval_replay_start",
        message=f"开始对版本 {resolved_ver} 回放 {total_cases} 条评测用例（基础 {len(base_cases)} + 附加 {len(extra_selected)}，use_cache=False）",
        payload={
            "index_version": resolved_ver,
            "shadow_mode": bool(index_version),
            "use_cache": False,
            "total_cases": total_cases,
            "base_cases_count": len(base_cases),
            "extra_cases_count": len(extra_selected),
            "snapshot_path": str(snapshot_path),
        },
    )

    async def _replay_one(case: dict[str, Any]) -> dict[str, Any]:
        nonlocal completed
        async with sem:
            trace_id = f"tr_replay_{uuid.uuid4().hex[:12]}"
            sargs = case["search_args"]
            if case.get("skipped_llm_search"):
                row_out = {
                    "id": case["id"], "kind": case["kind"], "query": case["query"], "trace_id": trace_id,
                    "error": None, "search_calls": [], "recalled_tools": [], "called_tools": [],
                    "expected_tools": case["expected_tools"], "rank": None, "hit": False, "call_hit": False,
                    "reciprocal_rank": 0.0, "empty_recall": True, "leaked_tools": [], "ttft_ms": None,
                    "total_ms": 0.0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "models": [],
                }
            else:
                t0 = time.perf_counter()
                exec_res = await retriever.search_tools(
                    task=sargs.get("task") or "",
                    entity=sargs.get("entity") or "",
                    action=sargs.get("action") or "any",
                    category=sargs.get("category"),
                    identity=RequestIdentity(
                        tenant_id=case["tenant_id"],
                        user_id="u_replay_eval",
                        user_roles=_eval_roles_for_case(case),
                        trace_id=trace_id,
                    ),
                    policy_override=override_policy,
                    use_cache=False,
                    index_version=index_version,
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
                for k, bucket in timings_bucket.items():
                    if (exec_res.timings_ms or {}).get(k) is not None:
                        bucket.append(float(exec_res.timings_ms[k]))

                recalled, empty_recall = _extract_recalled_from_payload(exec_res.payload)
                expected = set(case["expected_tools"])
                forbidden = set(case.get("forbidden_tools", []))
                rank = next((i for i, name in enumerate(recalled, 1) if name in expected), None)
                row_out = {
                    "id": case["id"], "kind": case["kind"], "query": case["query"], "trace_id": trace_id,
                    "error": None, "search_calls": [sargs], "recalled_tools": recalled, "called_tools": [],
                    "expected_tools": case["expected_tools"], "rank": rank, "hit": rank is not None, "call_hit": False,
                    "reciprocal_rank": round(1.0 / rank, 4) if rank else 0.0, "empty_recall": empty_recall,
                    "leaked_tools": sorted(set(recalled) & forbidden), "ttft_ms": None, "total_ms": elapsed_ms,
                    "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "models": [],
                }
            completed += 1
            await _emit_eval_event(
                on_event,
                "eval_replay_progress",
                message=f"[{completed}/{total_cases}] {case['id']} ({case['kind']}) rank={row_out['rank']} elapsed={row_out['total_ms']}ms",
                payload={
                    "completed": completed, "total": total_cases, "case_id": case["id"], "kind": case["kind"],
                    "hit": row_out["hit"], "rank": row_out["rank"], "recalled_tools": row_out["recalled_tools"],
                    "expected_tools": case["expected_tools"], "empty_recall": row_out["empty_recall"],
                    "leaked_tools": row_out["leaked_tools"], "elapsed_ms": row_out["total_ms"],
                },
            )
            return row_out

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
    ver_tag = f"shadow={resolved_ver}" if index_version else f"active={resolved_ver}"
    header = f"- 索引版本: {ver_tag} | 快照来源: model={snapshot.get('llm_model')} | dataset={snapshot.get('dataset_version')}"
    if clean_overrides:
        header += f"\n- 策略覆盖: {clean_overrides}"
    _print_report(summary, gateway_timings, results, mode="replay", extra_header=header)

    report = {
        "mode": "replay",
        "index_version": resolved_ver,
        "shadow_mode": bool(index_version),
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


async def _fetch_added_tools_for_snapshot(index_version: str) -> list[str]:
    pool = await create_pg_pool()
    try:
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    """
                    SELECT tool_name
                    FROM tool_index_snapshot
                    WHERE index_version = %s AND change_type = 'added' AND is_enabled = TRUE
                    ORDER BY tool_name;
                    """,
                    (index_version,),
                )
            ).fetchall()
        return [str(r["tool_name"]) for r in rows]
    finally:
        await pool.close()


async def run_release_gate(
    *,
    index_version: str | None = None,
    baseline_path: Path | None = None,
    save_baseline_path: Path | None = None,
    extra_eval_path: Path | None = None,
    snapshot_path: Path = SNAPSHOT_PATH,
    extra_cache_path: Path = EXTRA_CAPTURE_CACHE_PATH,
    limit: int | None = None,
    concurrency: int = 4,
    kinds: set[str] | None = None,
    policy_overrides: dict[str, Any] | None = None,
    output_path: Path = REPLAY_REPORT_PATH,
    min_cases_per_new_tool: int = 2,
    max_mrr_drop: float = 0.02,
    capture_missing_with_llm: bool = True,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """执行 3.8 完整发布前门禁：冷启动检查 → 缺失用例真实 LLM 采集 → 影子索引回放 → 基线对比 → PASS/BLOCK。"""
    settings = get_settings()
    setup_logging(settings.log_level)

    redis_client = await create_redis_client(settings)
    try:
        resolved_ver = (index_version or "").strip() or await get_active_index_version(redis_client)
    finally:
        await redis_client.aclose()

    added_tools = await _fetch_added_tools_for_snapshot(resolved_ver)
    all_eval_cases = _load_eval_cases(EVAL_PATH) if EVAL_PATH.exists() else []
    extra_cases_raw = _load_eval_cases(extra_eval_path) if extra_eval_path is not None else []
    combined_eval_cases = [*all_eval_cases, *extra_cases_raw]

    # 先执行冷启动检查，新工具缺正例时直接快速 BLOCK
    if added_tools and min_cases_per_new_tool > 0:
        pre_gate = evaluate_gate_decision(
            candidate_summary={"access_leaks": 0},
            baseline_summary=None,
            candidate_results=[],
            added_tools=added_tools,
            all_eval_cases=combined_eval_cases,
            min_cases_per_new_tool=min_cases_per_new_tool,
        )
        await _emit_eval_event(
            on_event,
            "gate_cold_start_check",
            message=(
                f"冷启动覆盖检查未通过：{len(pre_gate['missing_cold_start_tools'])} 个新增工具缺少正例"
                if pre_gate["missing_cold_start_tools"]
                else f"冷启动覆盖检查通过：{len(added_tools)} 个新增工具均满足 ≥{min_cases_per_new_tool} 条正例"
            ),
            payload={
                "added_tools": added_tools,
                "missing_cold_start_tools": pre_gate["missing_cold_start_tools"],
                "passed": not bool(pre_gate["missing_cold_start_tools"]),
            },
        )
        if pre_gate["missing_cold_start_tools"]:
            report = {
                "mode": "gate",
                "index_version": resolved_ver,
                "added_tools": added_tools,
                "summary": {},
                "results": [],
                "gate": pre_gate,
            }
            await _emit_eval_event(on_event, "gate_decision", message=f"发布前评测被阻断 (BLOCK): {'; '.join(pre_gate['reasons'])}", payload=pre_gate)
            print(f"\n=== 3.8 发布门禁结果: BLOCK ({resolved_ver}) ===")
            for reason in pre_gate["reasons"]:
                print(f"- [BLOCK] {reason}")
            return report

    if not snapshot_path.exists():
        raise FileNotFoundError(f"未找到入参快照: {snapshot_path}，请先运行 --mode online 生成快照。")
    snapshot_doc = json.loads(snapshot_path.read_text(encoding="utf-8"))
    snapshot_ids = {str(c["id"]) for c in snapshot_doc.get("cases", ())}

    # 对附加评测集中不在冻结快照内的新用例，按红线 4 调真实 LLM 采集并旁路缓存（复测零重复 LLM）
    extra_capture_summary: dict[str, Any] = {}
    captured_extra = await resolve_extra_eval_snapshot_cases(
        extra_cases_raw,
        snapshot_ids=snapshot_ids,
        cache_path=extra_cache_path,
        capture_missing_with_llm=capture_missing_with_llm,
        settings=settings,
        concurrency=concurrency,
        on_event=on_event,
        capture_summary_out=extra_capture_summary,
    )

    report = await run_replay_evaluation(
        snapshot_path=snapshot_path,
        index_version=index_version,
        extra_snapshot_cases=captured_extra,
        limit=limit,
        concurrency=concurrency,
        kinds=kinds,
        policy_overrides=policy_overrides,
        output_path=output_path,
        on_event=on_event,
    )

    baseline_summary: dict[str, Any] | None = None
    baseline_results: list[dict[str, Any]] | None = None
    if baseline_path is not None:
        if not baseline_path.exists():
            raise FileNotFoundError(f"未找到基线评测文件: {baseline_path}")
        baseline_doc = json.loads(baseline_path.read_text(encoding="utf-8"))
        baseline_summary = baseline_doc.get("summary")
        baseline_results = baseline_doc.get("results")

    gate = evaluate_gate_decision(
        candidate_summary=report["summary"],
        baseline_summary=baseline_summary,
        candidate_results=report["results"],
        baseline_results=baseline_results,
        added_tools=added_tools,
        all_eval_cases=combined_eval_cases,
        min_cases_per_new_tool=min_cases_per_new_tool,
        max_mrr_drop=max_mrr_drop,
    )
    report["added_tools"] = added_tools
    report["baseline_path"] = str(baseline_path) if baseline_path else None
    report["baseline_summary"] = baseline_summary
    report["extra_capture_summary"] = extra_capture_summary
    report["gate"] = gate

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    await _emit_eval_event(
        on_event,
        "gate_decision",
        message=f"发布前评测完成: {gate['decision']}" + (f" ({'; '.join(gate['reasons'])})" if gate["reasons"] else ""),
        payload=gate,
    )

    print(f"\n=== 3.8 发布门禁结果: {gate['decision']} (index_version={resolved_ver}) ===")
    print(f"- Deltas: {gate['deltas']} | 新增工具评测: {gate['new_tool_summary']}")
    if gate["reasons"]:
        for reason in gate["reasons"]:
            print(f"- [BLOCK] {reason}")
    if gate["regressed_cases"]:
        print(f"- 退化用例明细 ({len(gate['regressed_cases'])} 条):")
        for rc in gate["regressed_cases"][:15]:
            print(
                f"  * [{rc['kind']}] {rc['id']} | expected={rc['expected_tools']} | "
                f"rank {rc['baseline_rank']} -> {rc['candidate_rank']} | recalled={rc['candidate_recalled']}"
            )

    if save_baseline_path is not None:
        if baseline_path is None or gate["passed"]:
            save_baseline_path.parent.mkdir(parents=True, exist_ok=True)
            save_baseline_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"[OK] 基线快照已保存至 {save_baseline_path}")
        else:
            print(f"[SKIP] 门禁未通过，跳过覆盖基线文件 {save_baseline_path}")

    return report


async def export_anomalies_from_call_log(
    *,
    output_path: Path,
    hours: int = 24,
    limit: int = 100,
) -> dict[str, Any]:
    """从 call_log 导出近 N 小时空召回与检索后未调用的去重真实查询样本，供人工挑入对抗评测集。"""
    pool = await create_pg_pool()
    try:
        async with pool.connection() as conn:
            rows = await (
                await conn.execute(
                    """
                    WITH recent_search AS (
                        SELECT trace_id, tenant_id, user_roles, request_payload, response_summary, created_at
                        FROM call_log
                        WHERE stage = 'search'
                          AND status = 'ok'
                          AND created_at >= NOW() - (%s || ' hours')::interval
                        ORDER BY created_at DESC
                    ),
                    called_traces AS (
                        SELECT DISTINCT trace_id
                        FROM call_log
                        WHERE stage = 'call'
                          AND created_at >= NOW() - (%s || ' hours')::interval
                    )
                    SELECT rs.trace_id, rs.tenant_id, rs.user_roles, rs.request_payload, rs.response_summary,
                           rs.created_at, (ct.trace_id IS NOT NULL) AS has_call
                    FROM recent_search rs
                    LEFT JOIN called_traces ct ON ct.trace_id = rs.trace_id
                    WHERE COALESCE((rs.response_summary->>'empty_recall')::boolean, FALSE) = TRUE
                       OR ct.trace_id IS NULL
                    LIMIT %s;
                    """,
                    (str(hours), str(hours), limit * 3),
                )
            ).fetchall()
    finally:
        await pool.close()

    dedup: dict[tuple[str, str, str, str], dict[str, Any]] = {}
    for row in rows:
        req = row.get("request_payload") or {}
        resp = row.get("response_summary") or {}
        task = str(req.get("task") or "").strip()
        entity = str(req.get("entity") or "").strip()
        action = str(req.get("action") or "any").strip()
        category = str(req.get("category") or "").strip()
        key = (task.lower(), entity.lower(), action.lower(), category.lower())
        if key in dedup:
            continue
        is_empty = bool(resp.get("empty_recall"))
        dedup[key] = {
            "anomaly_type": "empty_recall" if is_empty else "recalled_but_uncalled",
            "trace_id": row["trace_id"],
            "tenant_id": row["tenant_id"],
            "roles": list(row.get("user_roles") or []),
            "search_args": {"task": task, "entity": entity, "action": action, "category": category or None},
            "matched_tools": list(resp.get("matched_tools") or []),
            "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        }
        if len(dedup) >= limit:
            break

    payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "hours": hours,
        "count": len(dedup),
        "samples": list(dedup.values()),
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] 已从 call_log 导出 {len(dedup)} 条异常真实查询样本至 {output_path}")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="真实 LLM + 无状态 MCP 网关在线评测、影子索引回放门禁与异常流量导出")
    parser.add_argument("--mode", choices=("online", "replay"), default="online", help="online: 真实 LLM 评测并保存快照；replay: 复用快照回放检索")
    parser.add_argument("--gateway-url", default=None, help="网关 Streamable HTTP 地址（online 模式）")
    parser.add_argument("--limit", type=int, default=None, help="抽样条数（默认全量）")
    parser.add_argument("--concurrency", type=int, default=None, help="并发数（online 默认 2，replay 默认 4）")
    parser.add_argument("--kinds", default=None, help="逗号分隔用例类型：positive,out_of_scope,permission,tenant")
    parser.add_argument("--snapshot-path", type=Path, default=SNAPSHOT_PATH, help="search_tools 入参快照路径")
    parser.add_argument("--no-save-snapshot", action="store_true", help="online 模式下不覆盖快照")
    parser.add_argument("--policy-json", default=None, help='[replay] 临时覆盖 GatewayPolicyConfig 的 JSON，如 \'{"min_rerank_score": 0.10, "rrf_top_n": 10}\'')
    parser.add_argument("--index-version", default=None, help="[replay] 指定影子索引版本（隔离评测，强制 use_cache=False）")
    parser.add_argument("--extra-eval", type=Path, default=None, help="[replay] 新工具附加评测集 JSON 路径")
    parser.add_argument("--baseline", type=Path, default=None, help="[replay] 基线评测报告路径，开启 PASS/BLOCK 门禁对比")
    parser.add_argument("--save-baseline", type=Path, default=None, help="[replay] 将本次评测结果保存为基线快照")
    parser.add_argument("--min-new-tool-cases", type=int, default=2, help="[replay] 新增工具冷启动最少正例条数（默认 2）")
    parser.add_argument("--max-mrr-drop", type=float, default=0.02, help="[replay] 允许的最大 MRR 退化幅度（默认 0.02）")
    parser.add_argument("--export-from-call-log", type=Path, default=None, help="从 call_log 导出空召回/未调用异常查询样本至指定 JSON")
    parser.add_argument("--hours", type=int, default=24, help="与 --export-from-call-log 配合的时间窗口（小时，默认 24）")
    parser.add_argument("--output", type=Path, default=None, help="评测报告输出路径")
    args = parser.parse_args()

    ensure_selector_event_loop_on_windows()
    if args.export_from_call_log is not None:
        asyncio.run(export_anomalies_from_call_log(output_path=args.export_from_call_log, hours=args.hours))
        return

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
        return

    overrides = json.loads(args.policy_json) if args.policy_json else None
    use_gate = bool(args.index_version or args.baseline or args.save_baseline or args.extra_eval)
    if use_gate:
        report = asyncio.run(
            run_release_gate(
                index_version=args.index_version,
                baseline_path=args.baseline,
                save_baseline_path=args.save_baseline,
                extra_eval_path=args.extra_eval,
                snapshot_path=args.snapshot_path,
                limit=args.limit,
                concurrency=args.concurrency if args.concurrency is not None else 4,
                kinds=kinds,
                policy_overrides=overrides,
                output_path=args.output or REPLAY_REPORT_PATH,
                min_cases_per_new_tool=args.min_new_tool_cases,
                max_mrr_drop=args.max_mrr_drop,
            )
        )
        if not report["gate"]["passed"]:
            sys.exit(1)
    else:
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
