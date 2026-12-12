"""真实 LLM + 无状态 MCP 网关端到端在线评测、影子快照回放与发布门禁执行器。

两阶段评测流程：
1. --mode online（默认）：调用真实 Agent 跑端到端评测，并自动将真实 search_tools 入参冻结为快照；
2. --mode replay：复用快照跳过上层 LLM，直接复用数据面 ToolRetriever（Embedding + PG + BM25 + BGE-Reranker），
   支持指定候选快照 --index-version（强制关闭检索结果缓存）与 --policy-json 临时覆盖参数。

运行方式：
    .venv\\Scripts\\python.exe -m backend.control.evaluation.retrieval
    .venv\\Scripts\\python.exe -m backend.control.evaluation.retrieval --mode replay
    .venv\\Scripts\\python.exe -m backend.control.evaluation.retrieval --mode replay --policy-json '{"min_rerank_score": 0.10, "rrf_top_n": 10}'
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.errors import GraphRecursionError
from pydantic import BaseModel, Field

from backend.agent.graph import AGENT_SYSTEM_PROMPT, run_agent_turn
from backend.control.evaluation.gate import (
    BASELINES_DIR,
    DEFAULT_BASELINE_PATH,
    STANDARD_MAX_MRR_DROP,
    STANDARD_MIN_CASES_PER_NEW_TOOL,
    _avg,
    _percentile,
    evaluate_gate_decision,
    summarize,
)
from backend.control.release import ReleaseConflictError
from backend.control.release_store import (
    build_retrieval_config_snapshot,
    compute_eval_cases_hash,
    fail_release_stage,
    find_release_by_candidate,
    generate_eval_run_id,
    get_formal_baseline,
    merge_eval_cases,
    normalize_eval_case,
    save_eval_run,
    set_release_eval_job,
    update_release_eval_cases,
)
from backend.core.database import (
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    ensure_selector_event_loop_on_windows,
    get_active_index_version,
    read_runtime_state_from_pg,
)
from backend.core.logging import setup_logging
from backend.core.server_registry import load_mcp_servers_config
from backend.core.settings import MOCK_FIXTURES_DIR, PROJECT_ROOT, Settings, get_settings
from backend.gateway.auth import DEFAULT_TENANT_ID
from backend.gateway.policy import PolicyEngine
from backend.gateway.retriever import RequestIdentity, ToolRetriever

EVAL_PATH = MOCK_FIXTURES_DIR / "mock_tools_eval.json"
REPORT_PATH = PROJECT_ROOT / ".cache" / "llm_e2e_eval.json"
REPLAY_REPORT_PATH = PROJECT_ROOT / ".cache" / "llm_replay_eval.json"
SNAPSHOT_PATH = PROJECT_ROOT / ".cache" / "search_inputs_snapshot.json"
EXTRA_CAPTURE_CACHE_PATH = PROJECT_ROOT / ".cache" / "extra_search_inputs_cache.json"


def _eval_roles_for_case(case: Mapping[str, Any]) -> tuple[str, ...]:
    """正例与域外例默认以最高权限 admin 评测全量已启用工具；仅 permission/tenant 负例按用例指定低权限角色检查防泄漏。"""
    if case.get("kind") in {"permission", "tenant"}:
        roles = tuple(str(r).strip() for r in (case.get("roles") or ()) if str(r).strip())
        return roles or ("common",)
    return ("admin",)


def build_replay_identity(
    case: Mapping[str, Any],
    *,
    trace_id: str,
    user_id: str = "u_replay_eval",
) -> RequestIdentity:
    """构造与真实 Replay 评测严格一致的请求身份（tenant_id 遵循用例声明，roles 遵循 _eval_roles_for_case）。"""
    tenant_id = str(case.get("tenant_id") or DEFAULT_TENANT_ID).strip() or DEFAULT_TENANT_ID
    return RequestIdentity(
        tenant_id=tenant_id,
        user_id=user_id,
        user_roles=_eval_roles_for_case(case),
        trace_id=trace_id,
    )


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
                    tenant_id=str(case.get("tenant_id") or DEFAULT_TENANT_ID),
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


async def run_replay_evaluation(
    *,
    snapshot_path: Path = SNAPSHOT_PATH,
    index_version: str | None = None,
    base_cases_override: Sequence[Mapping[str, Any]] | None = None,
    extra_snapshot_cases: Sequence[Mapping[str, Any]] | None = None,
    limit: int | None = None,
    concurrency: int = 4,
    kinds: set[str] | None = None,
    policy_overrides: dict[str, Any] | None = None,
    output_path: Path = REPLAY_REPORT_PATH,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """复用冻结的真实 search_tools 入参直连真实 ToolRetriever 回放评测（支持指定候选 index_version，强制 use_cache=False）。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    if base_cases_override is not None:
        snapshot_meta: dict[str, Any] = {"llm_model": "pg_inherited", "dataset_version": "inherited"}
        raw_base_cases = [dict(c) for c in base_cases_override]
    else:
        if not snapshot_path.exists():
            raise FileNotFoundError(f"未找到入参快照: {snapshot_path}，请先运行 --mode online 生成快照。")
        snapshot_meta = json.loads(snapshot_path.read_text(encoding="utf-8"))
        raw_base_cases = list(snapshot_meta["cases"])

    base_cases = _select_cases(raw_base_cases, kinds=kinds, limit=limit)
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
    retrieval_config = build_retrieval_config_snapshot(settings, policy_overrides=clean_overrides)

    pool = await create_pg_pool(settings)
    redis_client = await create_redis_client(settings)
    reranker = create_reranker(settings)
    policy_engine = PolicyEngine(pool, redis_client)
    retriever = ToolRetriever(pool, redis_client, create_embeddings(settings), reranker, base_policy, policy_engine)
    sem = asyncio.Semaphore(max(1, concurrency))
    timings_bucket: dict[str, list[float]] = {k: [] for k in ("embed_ms", "dense_ms", "bm25_ms", "rerank_ms", "total_ms")}
    resolved_ver = (index_version or "").strip() or await get_active_index_version(pool, redis_client)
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
                    "error": None, "skipped_llm_search": True, "search_calls": [], "recalled_tools": [], "called_tools": [],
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
                    identity=build_replay_identity(case, trace_id=trace_id),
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
    header = f"- 索引版本: {ver_tag} | 快照来源: model={snapshot_meta.get('llm_model')} | dataset={snapshot_meta.get('dataset_version')}"
    if clean_overrides:
        header += f"\n- 策略覆盖: {clean_overrides}"
    _print_report(summary, gateway_timings, results, mode="replay", extra_header=header)

    report = {
        "mode": "replay",
        "index_version": resolved_ver,
        "shadow_mode": bool(index_version),
        "snapshot_path": str(snapshot_path),
        "snapshot_llm_model": snapshot_meta.get("llm_model"),
        "dataset_version": snapshot_meta.get("dataset_version"),
        "policy_overrides": clean_overrides,
        "retrieval_config": retrieval_config,
        "executed_cases": selected,
        "summary": summary,
        "gateway_timings": gateway_timings,
        "results": results,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps({k: v for k, v in report.items() if k != "executed_cases"}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"\n[OK] 回放评测报告已保存至 {output_path}")
    return report


async def _fetch_added_tools_for_snapshot(index_version: str, *, pool: Any = None) -> list[str]:
    own_pool = pool is None
    eff_pool = pool or await create_pg_pool()
    try:
        async with eff_pool.connection() as conn:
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
        if own_pool:
            await eff_pool.close()


async def run_formal_baseline_eval(
    *,
    snapshot_path: Path = SNAPSHOT_PATH,
    save_baseline_path: Path | None = DEFAULT_BASELINE_PATH,
    concurrency: int = 4,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """对当前正式生效版本执行全量基线评测，持久化 release_eval_run 并权威绑定至 published_index_version。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    own_pool = pool is None
    eff_pool = pool or await create_pg_pool(settings)
    try:
        active_ver = (await read_runtime_state_from_pg(eff_pool)).active_index_version
        existing = await get_formal_baseline(eff_pool, active_ver, include_results=False)
        if existing and existing.get("eval_cases"):
            base_cases = [normalize_eval_case(c) for c in existing["eval_cases"]]
        else:
            if not snapshot_path.exists():
                raise FileNotFoundError(f"未找到入参快照: {snapshot_path}，请先运行 --mode online 生成快照。")
            base_cases = [normalize_eval_case(c) for c in (json.loads(snapshot_path.read_text(encoding="utf-8")).get("cases") or ())]
        if not base_cases:
            raise RuntimeError("无法生成正式基线：评测题集为空")
        missing_inputs = [c["id"] for c in base_cases if not isinstance(c.get("search_args"), Mapping)]
        if missing_inputs:
            raise RuntimeError(f"正式基线题集存在缺失真实检索入参的用例（禁止伪造）: {missing_inputs[:10]}")

        out_path = save_baseline_path or DEFAULT_BASELINE_PATH
        report = await run_replay_evaluation(
            snapshot_path=snapshot_path,
            index_version=None,
            base_cases_override=base_cases,
            limit=None,
            concurrency=concurrency,
            output_path=out_path,
            on_event=on_event,
        )
        executed = report.pop("executed_cases", base_cases)
        eval_run_id = generate_eval_run_id("base")
        await save_eval_run(
            eff_pool,
            eval_run={
                "eval_run_id": eval_run_id,
                "release_id": None,
                "run_kind": "formal_baseline",
                "index_version": active_ver,
                "baseline_version": None,
                "baseline_eval_run_id": None,
                "is_release_eligible": False,
                "retrieval_config": report["retrieval_config"],
                "eval_cases_hash": compute_eval_cases_hash(executed),
                "eval_cases": executed,
                "summary": report["summary"],
                "gate": {"decision": "BASELINE", "passed": True, "reasons": []},
                "results": report["results"],
            },
            bind_formal_version=active_ver,
        )
        report.update({"eval_run_id": eval_run_id, "run_kind": "formal_baseline", "index_version": active_ver})
        return report
    finally:
        if own_pool:
            await eff_pool.close()


async def run_release_gate(
    *,
    index_version: str | None = None,
    release_id: str | None = None,
    baseline_path: Path | None = None,
    save_baseline_path: Path | None = None,
    extra_eval_path: Path | None = None,
    extra_eval_cases: Sequence[Mapping[str, Any]] | None = None,
    snapshot_path: Path = SNAPSHOT_PATH,
    extra_cache_path: Path = EXTRA_CAPTURE_CACHE_PATH,
    limit: int | None = None,
    concurrency: int = 4,
    kinds: set[str] | None = None,
    policy_overrides: dict[str, Any] | None = None,
    output_path: Path = REPLAY_REPORT_PATH,
    min_cases_per_new_tool: int = STANDARD_MIN_CASES_PER_NEW_TOOL,
    max_mrr_drop: float = STANDARD_MAX_MRR_DROP,
    capture_missing_with_llm: bool = True,
    job_id: str | None = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    pool: Any = None,
) -> dict[str, Any]:
    """执行 04 完整发布前全量评测门禁：PG 正式基线 + 跨批次累计题集 + 独立 ToolRetriever 回放 + 持久化。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    clean_overrides = {k: v for k, v in (policy_overrides or {}).items() if v is not None}

    own_pool = pool is None
    eff_pool = pool or await create_pg_pool(settings)
    batch: dict[str, Any] | None = None
    eval_job_marked = False
    try:
        active_ver = (await read_runtime_state_from_pg(eff_pool)).active_index_version

        # 显式为当前正式版本生成/刷新基线
        if index_version is None and release_id is None and save_baseline_path is not None:
            if limit is None and kinds is None and not clean_overrides:
                return await run_formal_baseline_eval(
                    snapshot_path=snapshot_path,
                    save_baseline_path=save_baseline_path,
                    concurrency=concurrency,
                    on_event=on_event,
                    pool=eff_pool,
                )
            report = await run_replay_evaluation(
                snapshot_path=snapshot_path, index_version=None, limit=limit,
                concurrency=concurrency, kinds=kinds, policy_overrides=clean_overrides,
                output_path=save_baseline_path, on_event=on_event,
            )
            report.pop("executed_cases", None)
            report.update({"run_kind": "debug_sample", "is_release_eligible": False})
            return report

        # 解析目标候选版本与所属 Release 批次
        if release_id and release_id.strip():
            async with eff_pool.connection() as conn:
                row = await (await conn.execute("SELECT * FROM release_batch WHERE release_id = %s;", (release_id.strip(),))).fetchone()
            if row is None:
                raise ValueError(f"未找到发布批次: {release_id}")
            batch = dict(row)
            resolved_ver = (index_version or "").strip() or str(batch.get("current_candidate_version") or "").strip()
            if not resolved_ver:
                raise ValueError(f"发布批次 {batch['release_id']} 无可评测的候选版本")
        elif index_version and index_version.strip():
            resolved_ver = index_version.strip()
            batch = await find_release_by_candidate(eff_pool, resolved_ver)
        else:
            resolved_ver = active_ver

        if batch is not None and batch["base_version"] != active_ver:
            raise ReleaseConflictError(
                f"批次 {batch['release_id']} 基于旧正式版本 {batch['base_version']}，当前正式版本已推进为 {active_ver}，请重新同步构建"
            )

        ineligible_reasons: list[str] = []
        if batch is None:
            ineligible_reasons.append("未关联有效 Release 发布批次（仅可用于调试）")
        elif batch.get("current_candidate_version") != resolved_ver:
            ineligible_reasons.append(f"候选 {resolved_ver} 不是批次当前候选 ({batch.get('current_candidate_version')})")
        if limit is not None:
            ineligible_reasons.append(f"设置了抽样上限 limit={limit}，抽样结果不可用于发布")
        if kinds is not None:
            ineligible_reasons.append(f"过滤了用例类型 kinds={sorted(kinds)}，非全量评测")
        if clean_overrides:
            ineligible_reasons.append("使用了临时调参 policy_overrides，不可用于发布")
        if min_cases_per_new_tool < STANDARD_MIN_CASES_PER_NEW_TOOL:
            ineligible_reasons.append(f"冷启动最少正例被放宽为 {min_cases_per_new_tool}（要求 ≥{STANDARD_MIN_CASES_PER_NEW_TOOL}）")
        if max_mrr_drop > STANDARD_MAX_MRR_DROP + 1e-9:
            ineligible_reasons.append(f"MRR 降幅阈值被放宽为 {max_mrr_drop}（要求 ≤{STANDARD_MAX_MRR_DROP}）")
        if baseline_path is not None:
            ineligible_reasons.append("显式指定了本地基线文件 baseline_path，不可用于正式发布")

        base_ver = str(batch["base_version"]) if batch is not None else active_ver
        pg_base = await get_formal_baseline(eff_pool, base_ver, include_results=True)
        baseline_summary: dict[str, Any] | None = None
        baseline_results: list[dict[str, Any]] | None = None
        baseline_eval_run_id: str | None = None
        baseline_version: str | None = None
        inherited_cases: list[dict[str, Any]] = []

        if not ineligible_reasons:
            if pg_base is None:
                raise RuntimeError(
                    f"当前正式版本 {base_ver} 尚未生成或绑定正式基线评测，请先对正式版本执行全量基线评测（禁止跳过基线比较或选用任意文件）"
                )
            baseline_summary = pg_base["summary"]
            baseline_results = pg_base["results"]
            baseline_eval_run_id = pg_base["eval_run_id"]
            baseline_version = pg_base["index_version"]
            inherited_cases = [normalize_eval_case(c) for c in (pg_base.get("eval_cases") or ())]
        else:
            if baseline_path is not None and baseline_path.exists():
                bdoc = json.loads(baseline_path.read_text(encoding="utf-8"))
                baseline_summary, baseline_results, baseline_version = bdoc.get("summary"), bdoc.get("results"), bdoc.get("index_version")
            elif pg_base is not None:
                baseline_summary, baseline_results = pg_base["summary"], pg_base["results"]
                baseline_eval_run_id, baseline_version = pg_base["eval_run_id"], pg_base["index_version"]
            else:
                ineligible_reasons.append(f"当前正式版本 {base_ver} 缺少 PostgreSQL 绑定正式基线")
            if pg_base is not None and (baseline_path is None or not baseline_path.exists()):
                inherited_cases = [normalize_eval_case(c) for c in (pg_base.get("eval_cases") or ())]
            elif snapshot_path.exists():
                inherited_cases = [normalize_eval_case(c) for c in (json.loads(snapshot_path.read_text(encoding="utf-8")).get("cases") or ())]

        is_formal_full = len(ineligible_reasons) == 0
        run_kind: Literal["candidate_gate", "debug_sample"] = "candidate_gate" if is_formal_full else "debug_sample"

        if extra_eval_cases is not None:
            batch_extra = [normalize_eval_case(c) for c in extra_eval_cases]
            if batch is not None and is_formal_full and batch["status"] != "published":
                batch = await update_release_eval_cases(eff_pool, release_id=batch["release_id"], cases=batch_extra)
        elif extra_eval_path is not None:
            batch_extra = [normalize_eval_case(c) for c in _load_eval_cases(extra_eval_path)]
            if batch is not None and is_formal_full and batch["status"] != "published":
                batch = await update_release_eval_cases(eff_pool, release_id=batch["release_id"], cases=batch_extra)
        elif batch is not None:
            batch_extra = [normalize_eval_case(c) for c in (batch.get("eval_cases") or ())]
        else:
            batch_extra = []

        if batch is not None and is_formal_full and batch["status"] != "published" and job_id:
            await set_release_eval_job(eff_pool, release_id=batch["release_id"], eval_job_id=job_id)
            eval_job_marked = True

        inherited_ids = {str(c["id"]) for c in inherited_cases}
        merged_planned = merge_eval_cases(inherited_cases, batch_extra)
        eval_cases_hash = compute_eval_cases_hash(merged_planned)
        added_tools = await _fetch_added_tools_for_snapshot(resolved_ver, pool=eff_pool)
        retrieval_config = build_retrieval_config_snapshot(settings, policy_overrides=clean_overrides)

        planned_base = [c for c in merged_planned if c["id"] in inherited_ids]
        planned_new = [c for c in merged_planned if c["id"] not in inherited_ids]
        planned_selected = [*_select_cases(planned_base, kinds=kinds, limit=limit), *[c for c in planned_new if kinds is None or c["kind"] in kinds]]

        async def _finish(
            *,
            summary_obj: dict[str, Any],
            gate_obj: dict[str, Any],
            results_list: list[dict[str, Any]],
            executed_list: list[dict[str, Any]],
            extra_cap: dict[str, Any],
            base_report: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            eligible = bool(is_formal_full and gate_obj["passed"] and baseline_eval_run_id is not None)
            eval_run_id = generate_eval_run_id()
            summary_stored = {
                **summary_obj,
                "baseline_summary": baseline_summary,
                "inherited_case_count": len(inherited_cases),
                "added_case_count": len(planned_new),
            }
            gate_stored = {
                **gate_obj,
                "ineligible_reasons": ineligible_reasons,
                "added_tools": added_tools,
                "extra_capture_summary": extra_cap,
            }
            if batch is not None:
                await save_eval_run(
                    eff_pool,
                    eval_run={
                        "eval_run_id": eval_run_id,
                        "release_id": batch["release_id"],
                        "run_kind": run_kind,
                        "index_version": resolved_ver,
                        "baseline_version": baseline_version,
                        "baseline_eval_run_id": baseline_eval_run_id,
                        "is_release_eligible": eligible,
                        "retrieval_config": retrieval_config,
                        "eval_cases_hash": eval_cases_hash,
                        "eval_cases": executed_list,
                        "summary": summary_stored,
                        "gate": gate_stored,
                        "results": results_list,
                    },
                )
            out = {
                **(base_report or {"mode": "gate", "index_version": resolved_ver}),
                "eval_run_id": eval_run_id,
                "release_id": batch["release_id"] if batch else None,
                "run_kind": run_kind,
                "is_release_eligible": eligible,
                "ineligible_reasons": ineligible_reasons,
                "baseline_version": baseline_version,
                "baseline_eval_run_id": baseline_eval_run_id,
                "baseline_summary": baseline_summary,
                "retrieval_config": retrieval_config,
                "inherited_case_count": len(inherited_cases),
                "added_case_count": len(planned_new),
                "added_tools": added_tools,
                "extra_capture_summary": extra_cap,
                "summary": summary_obj,
                "results": results_list,
                "gate": gate_obj,
            }
            output_path.parent.mkdir(parents=True, exist_ok=True)
            output_path.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            await _emit_eval_event(
                on_event,
                "gate_decision",
                message=f"发布前评测完成: {gate_obj['decision']}" + (f" ({'; '.join(gate_obj['reasons'])})" if gate_obj["reasons"] else ""),
                payload={**gate_obj, "eval_run_id": eval_run_id, "is_release_eligible": eligible},
            )
            print(f"\n=== 04 发布门禁结果: {gate_obj['decision']} (ver={resolved_ver}, eligible={eligible}) ===")
            for reason in gate_obj["reasons"]:
                print(f"- [BLOCK] {reason}")
            return out

        # 1. 冷启动前置检查（核对本轮实际计划执行的题集）
        if added_tools and min_cases_per_new_tool > 0:
            pre_gate = evaluate_gate_decision(
                candidate_summary={"access_leaks": 0}, baseline_summary=None, candidate_results=[],
                added_tools=added_tools, all_eval_cases=planned_selected, min_cases_per_new_tool=min_cases_per_new_tool,
            )
            await _emit_eval_event(
                on_event, "gate_cold_start_check",
                message=(
                    f"冷启动覆盖检查未通过：{len(pre_gate['missing_cold_start_tools'])} 个新增工具缺少有效正例"
                    if pre_gate["missing_cold_start_tools"]
                    else f"冷启动覆盖检查通过：{len(added_tools)} 个新增工具均满足 ≥{min_cases_per_new_tool} 条有效正例"
                ),
                payload={"added_tools": added_tools, "missing_cold_start_tools": pre_gate["missing_cold_start_tools"], "passed": not bool(pre_gate["missing_cold_start_tools"])},
            )
            if pre_gate["missing_cold_start_tools"]:
                return await _finish(summary_obj={}, gate_obj=pre_gate, results_list=[], executed_list=planned_selected, extra_cap={})

        # 2. 对合并题集中缺少真实 search_args 的用例调用真实 LLM 采集
        already_captured = {str(c["id"]) for c in merged_planned if isinstance(c.get("search_args"), Mapping)}
        need_capture = [c for c in merged_planned if str(c["id"]) not in already_captured]
        extra_capture_summary: dict[str, Any] = {}
        captured_list = await resolve_extra_eval_snapshot_cases(
            need_capture, snapshot_ids=already_captured, cache_path=extra_cache_path,
            capture_missing_with_llm=capture_missing_with_llm, settings=settings,
            concurrency=concurrency, on_event=on_event, capture_summary_out=extra_capture_summary,
        )
        captured_by_id = {str(c["id"]): c for c in captured_list}
        merged_ready = [captured_by_id.get(str(c["id"]), c) for c in merged_planned]
        replay_base = [c for c in merged_ready if str(c["id"]) in inherited_ids]
        replay_extra = [c for c in merged_ready if str(c["id"]) not in inherited_ids]

        # 3. 独立 ToolRetriever 全量回放（显式候选版本，强制关闭正式缓存）
        report = await run_replay_evaluation(
            snapshot_path=snapshot_path, index_version=resolved_ver,
            base_cases_override=replay_base, extra_snapshot_cases=replay_extra,
            limit=limit, concurrency=concurrency, kinds=kinds,
            policy_overrides=clean_overrides, output_path=output_path, on_event=on_event,
        )
        executed_cases = report.pop("executed_cases", merged_ready)

        # 4. 门禁判定与持久化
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
            await fail_release_stage(
                eff_pool, release_id=batch["release_id"], stage="eval", error_message=f"{type(exc).__name__}: {exc}"
            )
        raise
    finally:
        if own_pool:
            await eff_pool.close()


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
