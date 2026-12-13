"""真实 LLM + 无状态 MCP 网关端到端在线评测、真实入参采集与影子快照回放。

发布门禁与正式基线编排位于 `backend.control.evaluation.gate`，日常业务操作统一通过控制面 API 与 Web 工作台发起。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.errors import GraphRecursionError
from loguru import logger

from backend.agent.graph import AGENT_SYSTEM_PROMPT, run_agent_turn
from backend.control.evaluation.gate import _avg, _percentile, summarize
from backend.control.release_store import build_retrieval_config_snapshot
from backend.core.database import (
    build_chat_runnable_with_fallback,
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    create_reranker,
    get_runtime_state,
    invoke_chat_runnable_with_fallback,
)
from backend.core.logging import setup_logging
from backend.core.server_registry import load_mcp_servers_config
from backend.core.settings import MOCK_FIXTURES_DIR, PROJECT_ROOT, Settings, get_settings
from backend.gateway.app import get_search_tools_openai_tool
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


async def emit_eval_event(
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
    recalled: list[str] = []
    for payload in _extract_search_tools_payloads(tool_outputs):
        names, _ = _extract_recalled_from_payload(payload)
        for name in names:
            if name not in recalled:
                recalled.append(name)
    return recalled, len(recalled) == 0


def _extract_called_tools(tool_calls: list[dict[str, Any]]) -> list[str]:
    called: list[str] = []
    for tc in tool_calls:
        if tc.get("name") == "call_tool":
            args = tc.get("args") or {}
            if isinstance(args, dict) and args.get("tool_name"):
                called.append(str(args["tool_name"]))
    return called


def select_cases(cases: list[dict[str, Any]], *, kinds: set[str] | None, limit: int | None) -> list[dict[str, Any]]:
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


def write_json_file(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _make_eval_row(
    case: Mapping[str, Any], *, trace_id: str, total_ms: float, error: str | None = None,
    search_calls: list[dict[str, Any]] = (), recalled_tools: list[str] = (), called_tools: list[str] = (),
    empty_recall: bool = True, metrics: Mapping[str, Any] | None = None, extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    expected, forbidden = set(case["expected_tools"]), set(case.get("forbidden_tools", ()))
    recalled_list, called_list = list(recalled_tools), list(called_tools)
    rank = next((i for i, name in enumerate(recalled_list, 1) if name in expected), None)
    m = metrics or {}
    row = {
        "id": case["id"], "kind": case["kind"], "query": case["query"], "trace_id": trace_id, "error": error,
        "search_calls": list(search_calls), "recalled_tools": recalled_list, "called_tools": called_list,
        "expected_tools": case["expected_tools"], "rank": rank, "hit": rank is not None,
        "call_hit": bool(expected & set(called_list)) if expected else False,
        "reciprocal_rank": round(1.0 / rank, 4) if rank else 0.0, "empty_recall": empty_recall,
        "leaked_tools": sorted((set(recalled_list) | set(called_list)) & forbidden),
        "ttft_ms": m.get("ttft_ms"), "total_ms": m.get("total_ms", total_ms),
        "input_tokens": m.get("input_tokens", 0), "output_tokens": m.get("output_tokens", 0),
        "total_tokens": m.get("total_tokens", 0), "models": list(m.get("models") or ()),
    }
    if extra:
        row.update(extra)
    return row


def _build_gateway_timings(
    *, search_calls: int, cache_hits: int = 0, describe_calls: int = 0, call_tool_calls: int = 0,
    buckets: Mapping[str, list[float]], describe_ms: list[float] = (), call_tool_ms: list[float] = (),
) -> dict[str, Any]:
    def _stats(vals: Sequence[float]) -> dict[str, float | None]:
        lst = list(vals)
        return {"avg_ms": _avg(lst), "p50_ms": _percentile(lst, 0.50), "p95_ms": _percentile(lst, 0.95)}

    return {
        "search_calls": search_calls, "cache_hits": cache_hits,
        "describe_calls": describe_calls, "call_tool_calls": call_tool_calls,
        "embed": _stats(buckets.get("embed_ms", ())), "dense": _stats(buckets.get("dense_ms", ())),
        "bm25": _stats(buckets.get("bm25_ms", ())), "rerank": _stats(buckets.get("rerank_ms", ())),
        "gw_search": _stats(buckets.get("total_ms", ())),
        "describe": _stats(describe_ms), "call_tool": _stats(call_tool_ms),
    }


async def _run_cases(
    cases: list[dict[str, Any]],
    *,
    gateway_url: str,
    concurrency: int,
) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _eval_one(case: dict[str, Any]) -> dict[str, Any]:
        async with sem:
            trace_id, t0 = f"tr_eval_{uuid.uuid4().hex[:12]}", time.perf_counter()
            try:
                turn = await run_agent_turn(
                    case["query"], user_id="u_llm_eval", roles=list(_eval_roles_for_case(case)),
                    tenant_id=str(case.get("tenant_id") or DEFAULT_TENANT_ID),
                    trace_id=trace_id, gateway_url=gateway_url, require_approval=False,
                )
            except GraphRecursionError as exc:
                row = _make_eval_row(case, trace_id=trace_id, total_ms=round((time.perf_counter() - t0) * 1000, 2), error=f"GraphRecursionError: {exc}")
            else:
                recalled, empty_recall = _extract_recalled_tools(turn["tool_outputs"])
                row = _make_eval_row(
                    case, trace_id=turn["trace_id"], total_ms=turn["metrics"]["total_ms"],
                    search_calls=[tc["args"] for tc in turn["tool_calls"] if tc.get("name") == "search_tools"],
                    recalled_tools=recalled, called_tools=_extract_called_tools(turn["tool_calls"]),
                    empty_recall=empty_recall, metrics=turn["metrics"],
                )
            return row

    return list(await asyncio.gather(*(_eval_one(c) for c in cases)))


async def _collect_gateway_timings(trace_ids: list[str]) -> dict[str, Any]:
    """按本次评测的 trace_id 从 PostgreSQL call_log 汇总网关 RAG 分段耗时与下游调用耗时。"""
    if not trace_ids:
        return {}
    pool = await create_pg_pool()
    try:
        async with pool.connection() as conn:
            rows = await (await conn.execute("SELECT stage, latency_ms, response_summary FROM call_log WHERE trace_id = ANY(%s);", (trace_ids,))).fetchall()
    finally:
        await pool.close()

    search_rows = [r for r in rows if r["stage"] == "search"]
    desc_rows = [r for r in rows if r["stage"] == "describe"]
    call_rows = [r for r in rows if r["stage"] == "call"]
    buckets: dict[str, list[float]] = {k: [] for k in ("embed_ms", "dense_ms", "bm25_ms", "rerank_ms", "total_ms")}
    cache_hits = 0
    for r in search_rows:
        rs = r["response_summary"] or {}
        cache_hits += int(bool(rs.get("cache_hit")))
        tm = rs.get("timings_ms") or {}
        for k, vals in buckets.items():
            if tm.get(k) is not None:
                vals.append(float(tm[k]))
    return _build_gateway_timings(
        search_calls=len(search_rows), cache_hits=cache_hits, describe_calls=len(desc_rows), call_tool_calls=len(call_rows),
        buckets=buckets,
        describe_ms=[float(r["latency_ms"]) for r in desc_rows if r["latency_ms"] is not None],
        call_tool_ms=[float(r["latency_ms"]) for r in call_rows if r["latency_ms"] is not None],
    )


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


def _log_eval_summary(mode: str, summary: Mapping[str, Any], *, version: str | None = None) -> None:
    logger.info(
        "[eval:{}] ver={} cases={} Recall@1={} Recall@5={} MRR={} oos_empty={} leaks={}",
        mode, version or "-", summary.get("cases"), summary.get("recall_at_1"),
        summary.get("recall_at_k"), summary.get("mrr"), summary.get("out_of_scope_empty_rate"), summary.get("access_leaks"),
    )


async def run_evaluation(
    *, gateway_url: str | None = None, limit: int | None = None, concurrency: int = 2,
    kinds: set[str] | None = None, eval_path: Path = EVAL_PATH, snapshot_path: Path = SNAPSHOT_PATH,
    save_snapshot: bool = True, output_path: Path | None = REPORT_PATH,
) -> dict[str, Any]:
    settings = get_settings()
    setup_logging(settings.log_level)
    if not eval_path.exists():
        raise FileNotFoundError(f"未找到评测题集文件: {eval_path}")
    eval_doc = json.loads(eval_path.read_text(encoding="utf-8"))
    selected = select_cases(eval_doc["cases"], kinds=kinds, limit=limit)
    if not selected:
        raise RuntimeError(f"评测题集为空，无法执行在线评测: {eval_path}")
    eff_gateway_url = gateway_url or settings.gateway_mcp_url
    results = await _run_cases(selected, gateway_url=eff_gateway_url, concurrency=concurrency)
    summary = summarize(results)
    gateway_timings = await _collect_gateway_timings([r["trace_id"] for r in results])
    _log_eval_summary("online", summary)

    err_tids = [r["trace_id"] for r in results if r.get("error") and not r.get("search_calls")]
    snapshot = build_search_inputs_snapshot(
        results=results, case_meta={c["id"]: c for c in selected},
        dataset_version=eval_doc.get("dataset_version", "unknown"), llm_model=settings.llm_model,
        fallback_search_args_by_trace=await _fetch_first_search_args_from_call_log(err_tids),
    )

    report = {
        "mode": "online", "dataset_version": eval_doc.get("dataset_version", "unknown"), "llm_model": settings.llm_model,
        "gateway_url": eff_gateway_url, "summary": summary,
        "gateway_timings": gateway_timings, "results": results, "snapshot": snapshot,
    }
    if output_path is not None:
        write_json_file(output_path, {k: v for k, v in report.items() if k != "snapshot"})
    if save_snapshot:
        if snapshot["captured_search_cases"] <= 0:
            raise RuntimeError("在线评测未采集到任何有效的 search_tools 真实入参，拒绝写入空快照。")
        write_json_file(snapshot_path, snapshot)
        logger.info("已冻结 {}/{} 条真实 search_tools 入参快照至 {}", snapshot["captured_search_cases"], snapshot["total_eval_cases"], snapshot_path)
    return report


def load_eval_cases(path: Path) -> list[dict[str, Any]]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return [dict(item) for item in raw]
    if isinstance(raw, dict) and isinstance(raw.get("cases"), list):
        return [dict(item) for item in raw["cases"]]
    raise ValueError(f"评测集文件格式无效（需为 list 或含 cases 数组的对象）: {path}")


async def capture_missing_search_inputs_via_llm(
    missing_cases: Sequence[Mapping[str, Any]], *, settings: Settings | None = None,
    concurrency: int = 2, llm: Any = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
) -> list[dict[str, Any]]:
    """对冻结快照中缺失的新用例调用真实 LLM 采集 search_tools 入参（直接复用网关真实 search_tools 定义与统一主备链路）。"""
    if not missing_cases:
        return []
    cfg, search_tool_def = settings or get_settings(), get_search_tools_openai_tool()
    runnable, primary_model, fallback_model, custom_llm = build_chat_runnable_with_fallback(
        configure=lambda m: m.bind_tools([search_tool_def]), settings=cfg, llm=llm,
    )
    sem, total, completed = asyncio.Semaphore(max(1, concurrency)), len(missing_cases), 0

    async def _capture_one(case: Mapping[str, Any]) -> dict[str, Any]:
        nonlocal completed
        async with sem:
            query_text = str(case["query"])
            msg, llm_meta = await invoke_chat_runnable_with_fallback(
                runnable, [SystemMessage(content=AGENT_SYSTEM_PROMPT), HumanMessage(content=query_text)],
                primary_model=primary_model, fallback_model=fallback_model,
                context_label=f"新用例采集[case={case.get('id')}]", custom_llm=custom_llm,
            )
            tool_calls = getattr(msg, "tool_calls", None) or []
            raw_args = (tool_calls[0].get("args") or {}) if tool_calls else {}
            sargs = (
                {"task": str(raw_args.get("task") or ""), "entity": str(raw_args.get("entity") or ""), "action": str(raw_args.get("action") or "any"), "category": raw_args.get("category")}
                if isinstance(raw_args, dict) and tool_calls
                else {"task": "", "entity": "", "action": "any", "category": None}
            )
            capture_trace = {**llm_meta, "input": {"user_query": query_text}, "output": {"tool_calls": tool_calls, "search_args": sargs, "skipped_llm_search": not bool(tool_calls)}}
            item = {
                "id": str(case["id"]), "kind": str(case["kind"]), "query": query_text,
                "trace_id": f"tr_cap_{uuid.uuid4().hex[:10]}", "tenant_id": str(case.get("tenant_id") or "t_demo"),
                "roles": list(case.get("roles") or ["common"]), "expected_tools": list(case.get("expected_tools") or []),
                "forbidden_tools": list(case.get("forbidden_tools") or []), "search_args": sargs,
                "source": "llm_incremental_capture", "skipped_llm_search": not bool(tool_calls), "capture_llm_trace": capture_trace,
            }
            completed += 1
            await emit_eval_event(
                on_event, "eval_llm_capture_done",
                message=f"[{completed}/{total}] LLM 采集入参完成: {item['id']} ({llm_meta['model_used']}, {llm_meta['latency_ms']}ms)",
                payload={"completed": completed, "total": total, "case_id": item["id"], "query": query_text, "search_args": sargs, "skipped_llm_search": item["skipped_llm_search"], "capture_llm_trace": capture_trace},
            )
            return item

    return list(await asyncio.gather(*(_capture_one(c) for c in missing_cases)))


def has_replay_input(case: Mapping[str, Any]) -> bool:
    args = case.get("search_args")
    if not isinstance(args, Mapping):
        return False
    if case.get("skipped_llm_search"):
        return case.get("kind") == "out_of_scope"
    return bool(str(args.get("task") or "").strip())


async def resolve_extra_eval_snapshot_cases(
    extra_cases: Sequence[Mapping[str, Any]], *, snapshot_ids: Collection[str],
    cache_path: Path = EXTRA_CAPTURE_CACHE_PATH, capture_missing_with_llm: bool = True,
    settings: Settings | None = None, concurrency: int = 2, capturer: Any = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    capture_summary_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """为不在主快照中的附加评测用例解析真实 LLM 入参（按 id+query 旁路缓存，复测零重复 LLM 调用）。"""
    in_main_ids = [str(c["id"]) for c in extra_cases if str(c["id"]) in snapshot_ids]
    missing_from_main = [c for c in extra_cases if str(c["id"]) not in snapshot_ids]
    cache_hit_cases: list[dict[str, Any]] = []
    llm_captured_cases: list[dict[str, Any]] = []

    if missing_from_main:
        cache_map: dict[tuple[str, str], dict[str, Any]] = {}
        if cache_path.exists():
            for item in json.loads(cache_path.read_text(encoding="utf-8")).get("cases", ()):
                if isinstance(item, dict) and item.get("id") and item.get("query") and item.get("search_args"):
                    cache_map[(str(item["id"]), str(item["query"]))] = item

        uncached: list[Mapping[str, Any]] = []
        for c in missing_from_main:
            hit = cache_map.get((str(c["id"]), str(c["query"])))
            if hit is not None and has_replay_input({**hit, "kind": c["kind"]}):
                cache_hit_cases.append({"id": str(c["id"]), "query": str(c["query"]), "search_args": hit["search_args"], "source": hit.get("source", "cache")})
            else:
                uncached.append(c)

        await emit_eval_event(
            on_event, "eval_cache_check",
            message=f"用例入参缓存检查：命中 {len(cache_hit_cases)} 条，需真实 LLM 采集 {len(uncached)} 条",
            payload={"cache_path": str(cache_path), "total_extra_cases": len(extra_cases), "in_main_snapshot_ids": in_main_ids, "cache_hit_cases": cache_hit_cases, "cache_miss_ids": [str(c["id"]) for c in uncached]},
        )
        if uncached:
            if not capture_missing_with_llm:
                raise RuntimeError(f"附加评测集存在未冻结入参的用例（禁止伪造入参）: {[c['id'] for c in uncached]}")
            cfg = settings or get_settings()
            logger.info("检测到 {} 条新评测用例未命中入参缓存，调用真实 LLM ({}) 采集 search_tools 入参", len(uncached), cfg.llm_model)
            newly = await (capturer or capture_missing_search_inputs_via_llm)(uncached, settings=cfg, concurrency=min(2, max(1, concurrency)), on_event=on_event)
            for item in newly:
                cache_map[(str(item["id"]), str(item["query"]))] = {k: v for k, v in item.items() if k != "capture_llm_trace"}
                llm_captured_cases.append({"id": str(item["id"]), "query": str(item["query"]), "search_args": item["search_args"], "skipped_llm_search": bool(item.get("skipped_llm_search", False)), "capture_llm_trace": item.get("capture_llm_trace")})
            write_json_file(cache_path, {"updated_at": datetime.now(timezone.utc).isoformat(), "llm_model": cfg.llm_model, "cases": list(cache_map.values())})

    if capture_summary_out is not None:
        capture_summary_out.update({
            "cache_path": str(cache_path), "total_extra_cases": len(extra_cases),
            "in_main_snapshot_count": len(in_main_ids), "cache_hit_count": len(cache_hit_cases),
            "llm_captured_count": len(llm_captured_cases), "cache_hit_cases": cache_hit_cases,
            "llm_captured_cases": llm_captured_cases,
        })
    if not missing_from_main:
        return []
    return [
        {
            **cache_map[(str(c["id"]), str(c["query"]))],
            "kind": str(c["kind"]),
            "tenant_id": str(c.get("tenant_id") or cache_map[(str(c["id"]), str(c["query"]))].get("tenant_id") or "t_demo"),
            "roles": list(c.get("roles") or cache_map[(str(c["id"]), str(c["query"]))].get("roles") or ["common"]),
            "expected_tools": list(c.get("expected_tools") or []),
            "forbidden_tools": list(c.get("forbidden_tools") or []),
        }
        for c in missing_from_main
    ]


async def run_replay_evaluation(
    *, snapshot_path: Path = SNAPSHOT_PATH, index_version: str | None = None,
    base_cases_override: Sequence[Mapping[str, Any]] | None = None,
    extra_snapshot_cases: Sequence[Mapping[str, Any]] | None = None,
    limit: int | None = None, concurrency: int = 4, kinds: set[str] | None = None,
    policy_overrides: dict[str, Any] | None = None, output_path: Path | None = REPLAY_REPORT_PATH,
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
            raise FileNotFoundError(f"未找到入参快照: {snapshot_path}，请先在工作台生成正式基线或提供有效快照。")
        snapshot_meta = json.loads(snapshot_path.read_text(encoding="utf-8"))
        raw_base_cases = list(snapshot_meta["cases"])

    base_cases = select_cases(raw_base_cases, kinds=kinds, limit=limit)
    seen_ids = {str(c["id"]) for c in base_cases}
    extra_selected = [dict(c) for c in (extra_snapshot_cases or ()) if str(c["id"]) not in seen_ids and (kinds is None or c["kind"] in kinds)]
    selected = [*base_cases, *extra_selected]

    base_policy = load_mcp_servers_config().gateway
    clean_overrides = {k: v for k, v in (policy_overrides or {}).items() if v is not None}
    override_policy = base_policy.model_copy(update=clean_overrides) if clean_overrides else None
    retrieval_config = build_retrieval_config_snapshot(settings, policy_overrides=clean_overrides)

    pool, redis_client, reranker = await create_pg_pool(settings), await create_redis_client(settings), create_reranker(settings)
    retriever = ToolRetriever(pool, redis_client, create_embeddings(settings), reranker, base_policy, PolicyEngine(pool, redis_client))
    sem = asyncio.Semaphore(max(1, concurrency))
    timings_bucket: dict[str, list[float]] = {k: [] for k in ("embed_ms", "dense_ms", "bm25_ms", "rerank_ms", "total_ms")}
    resolved_ver = (index_version or "").strip() or (await get_runtime_state(pool, redis_client)).active_index_version
    total_cases, completed = len(selected), 0

    await emit_eval_event(
        on_event, "eval_replay_start",
        message=f"开始对版本 {resolved_ver} 回放 {total_cases} 条评测用例（基础 {len(base_cases)} + 附加 {len(extra_selected)}，use_cache=False）",
        payload={"index_version": resolved_ver, "shadow_mode": bool(index_version), "use_cache": False, "total_cases": total_cases, "base_cases_count": len(base_cases), "extra_cases_count": len(extra_selected), "snapshot_path": str(snapshot_path)},
    )

    async def _replay_one(case: dict[str, Any]) -> dict[str, Any]:
        nonlocal completed
        async with sem:
            trace_id, sargs = f"tr_replay_{uuid.uuid4().hex[:12]}", case["search_args"]
            if case.get("skipped_llm_search"):
                row_out = _make_eval_row(case, trace_id=trace_id, total_ms=0.0, extra={"skipped_llm_search": True})
            else:
                t0 = time.perf_counter()
                exec_res = await retriever.search_tools(
                    task=sargs.get("task") or "", entity=sargs.get("entity") or "",
                    action=sargs.get("action") or "any", category=sargs.get("category"),
                    identity=build_replay_identity(case, trace_id=trace_id),
                    policy_override=override_policy, use_cache=False, index_version=index_version,
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000, 2)
                for k, bucket in timings_bucket.items():
                    if (exec_res.timings_ms or {}).get(k) is not None:
                        bucket.append(float(exec_res.timings_ms[k]))
                recalled, empty_recall = _extract_recalled_from_payload(exec_res.payload)
                expected_set = set(case.get("expected_tools") or ())
                compact_diag = [
                    d for d in (exec_res.diagnostics or ())
                    if d.get("selected") or d.get("tool_name") in expected_set
                ]
                row_out = _make_eval_row(
                    case, trace_id=trace_id, total_ms=elapsed_ms, search_calls=[sargs],
                    recalled_tools=recalled, empty_recall=empty_recall, extra={"diagnostics": compact_diag},
                )
            completed += 1
            await emit_eval_event(
                on_event, "eval_replay_progress",
                message=f"[{completed}/{total_cases}] {case['id']} ({case['kind']}) rank={row_out['rank']} elapsed={row_out['total_ms']}ms",
                payload={"completed": completed, "total": total_cases, "case_id": case["id"], "kind": case["kind"], "hit": row_out["hit"], "rank": row_out["rank"], "recalled_tools": row_out["recalled_tools"], "expected_tools": case["expected_tools"], "empty_recall": row_out["empty_recall"], "leaked_tools": row_out["leaked_tools"], "elapsed_ms": row_out["total_ms"]},
            )
            return row_out

    try:
        results = list(await asyncio.gather(*(_replay_one(c) for c in selected)))
    finally:
        await reranker.aclose()
        await redis_client.aclose()
        await pool.close()

    gateway_timings = _build_gateway_timings(search_calls=len(results), buckets=timings_bucket)
    summary = summarize(results)
    _log_eval_summary("replay", summary, version=resolved_ver)
    report = {
        "mode": "replay", "index_version": resolved_ver, "shadow_mode": bool(index_version),
        "snapshot_path": str(snapshot_path), "snapshot_llm_model": snapshot_meta.get("llm_model"),
        "dataset_version": snapshot_meta.get("dataset_version"), "policy_overrides": clean_overrides,
        "retrieval_config": retrieval_config, "executed_cases": selected,
        "summary": summary, "gateway_timings": gateway_timings, "results": results,
    }
    if output_path is not None:
        write_json_file(output_path, {k: v for k, v in report.items() if k != "executed_cases"})
    return report
