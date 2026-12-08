"""使用真实网关执行固定检索集；不伪造 Embedding、数据库或检索结果。"""
from __future__ import annotations

import argparse
import asyncio
import json
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from scripts.generate_mock_tools import EVAL_PATH

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    positive = [r for r in results if r["kind"] == "positive"]
    domain_negatives = [r for r in results if r["kind"] == "out_of_scope"]
    access_negatives = [r for r in results if r["kind"] in {"permission", "tenant"}]
    return {
        "cases": len(results),
        "kinds": dict(Counter(r["kind"] for r in results)),
        "recall_at_k": sum(r["hit"] for r in positive) / len(positive) if positive else None,
        "mrr": sum(r["reciprocal_rank"] for r in positive) / len(positive) if positive else None,
        "out_of_scope_empty_rate": sum(r["empty_recall"] for r in domain_negatives) / len(domain_negatives) if domain_negatives else None,
        "access_leaks": sum(bool(r["leaked_tools"]) for r in access_negatives),
    }


async def evaluate(gateway_url: str, cases: list[dict[str, Any]], top_k: int) -> dict[str, Any]:
    results = []
    for case in cases:
        transport = StreamableHttpTransport(url=gateway_url, headers={
            "X-Tenant-Id": case["tenant_id"], "X-User-Id": "u_retrieval_eval",
            "X-User-Roles": ",".join(case["roles"]), "X-Trace-Id": f"tr_eval_{uuid.uuid4().hex[:12]}",
        })
        async with Client(transport, timeout=30.0) as client:
            result = await client.call_tool("search_tools", {
                "task": case["query"], "entity": "相关资源", "action": "any", "top_k": top_k,
            }, raise_on_error=True)
        payload = result.structured_content
        if not isinstance(payload, dict) or "grouped_tools" not in payload:
            raise RuntimeError(f"检索返回格式无效：{case['id']}")
        # 网关按能力域分组；分组遍历顺序不等同于全局排名，需要恢复 score 顺序。
        items = [item for group in payload["grouped_tools"].values() for item in group]
        items.sort(key=lambda item: float(item["score"]), reverse=True)
        names = [item["tool_name"] for item in items]
        expected = set(case["expected_tools"])
        rank = next((i for i, name in enumerate(names, 1) if name in expected), None)
        results.append({
            "id": case["id"], "kind": case["kind"], "returned_tools": names,
            "expected_tools": case["expected_tools"], "hit": rank is not None,
            "reciprocal_rank": 1 / rank if rank else 0.0,
            "empty_recall": bool(payload["empty_recall"]),
            "leaked_tools": sorted(set(names) & set(case.get("forbidden_tools", []))),
        })
    return {"top_k": top_k, "summary": summarize(results), "results": results}


def main() -> None:
    parser = argparse.ArgumentParser(description="通过真实网关评测多来源 Mock 工具检索")
    parser.add_argument("--gateway-url", default="http://127.0.0.1:8000/mcp")
    parser.add_argument("--cases", type=Path, default=EVAL_PATH)
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / ".cache" / "mock_retrieval_eval.json")
    parser.add_argument("--top-k", type=int, choices=range(1, 11), default=5)
    args = parser.parse_args()
    dataset = json.loads(args.cases.read_text(encoding="utf-8"))
    report = asyncio.run(evaluate(args.gateway_url, dataset["cases"], args.top_k))
    report["dataset_version"] = dataset["dataset_version"]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
