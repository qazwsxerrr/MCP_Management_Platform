"""3.4 热更新与 MCP 纳入/重纳入统一 CLI（拉取 → 3.7 质检重写 → 影子快照 → 3.8 门禁 → 原子放行 / 回滚 / 快通道启停 / Watch）。

典型用法：
    # ①②③ 拉取并构建影子快照（不碰线上）
    .venv\\Scripts\\python.exe -m backend.cli.sync --server mock_fleet
    .venv\\Scripts\\python.exe -m backend.cli.sync --server ext_notes --roles common,admin

    # 一键闭环（①②③ → ④ 门禁 → 通过则 ⑤ 放行）
    .venv\\Scripts\\python.exe -m backend.cli.sync --server ext_notes --roles common,admin \\
        --auto-gate --baseline .cache\\baselines\\eval_baseline.json --extra-eval .cache\\eval_sets\\ext_eval.json --auto-promote

    # 驳回后调优描述生成新影子版本
    .venv\\Scripts\\python.exe -m backend.cli.sync --set-override ext_notes_find "按关键词检索外部笔记" --base-version cand_xxx

    # ⑤ 原子放行 / 秒级回滚 / 快通道启停 / 监听通知+轮询
    .venv\\Scripts\\python.exe -m backend.cli.sync --promote cand_xxx
    .venv\\Scripts\\python.exe -m backend.cli.sync --rollback
    .venv\\Scripts\\python.exe -m backend.cli.sync --toggle files_write_text --disable
    .venv\\Scripts\\python.exe -m backend.cli.sync --server mock_fleet --watch --poll-interval 60
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from backend.control.registry import toggle_tool_enabled
from backend.control.release import promote_index_version, rollback_index_version
from backend.control.snapshot import stage_description_override
from backend.control.sync import stage_server_sync, watch_mcp_server
from backend.core.database import ensure_selector_event_loop_on_windows


async def sync_mcp_server(
    server_name: str,
    *,
    force: bool = False,
    disable_missing: bool = False,
    target_roles: Sequence[str] | None = None,
    rewrite_llm: Any = None,
) -> dict[str, Any]:
    """向后兼容入口：拉取下游 tools/list → 3.7 治理 → 构建隔离影子快照（不修改线上 active 版本）。"""
    return await stage_server_sync(
        server_name,
        force=force,
        disable_missing=disable_missing,
        target_roles=target_roles,
        rewrite_llm=rewrite_llm,
    )


def _parse_roles(raw: str | None) -> list[str] | None:
    if not raw or not raw.strip():
        return None
    roles = [r.strip() for r in raw.split(",") if r.strip()]
    return roles or None


async def _run_auto_gate_and_optional_promote(
    *,
    candidate_version: str,
    release_id: str | None = None,
    baseline: Path | None,
    extra_eval: Path | None,
    snapshot_path: Path | None,
    auto_promote: bool,
) -> tuple[bool, dict[str, Any]]:
    from backend.control.evaluation.retrieval import SNAPSHOT_PATH, run_release_gate

    gate_report = await run_release_gate(
        index_version=candidate_version,
        release_id=release_id,
        baseline_path=baseline,
        extra_eval_path=extra_eval,
        snapshot_path=snapshot_path or SNAPSHOT_PATH,
    )
    gate = gate_report["gate"]
    if not gate["passed"] or not gate_report.get("is_release_eligible"):
        return False, {
            "release_id": gate_report.get("release_id") or release_id,
            "candidate_version": candidate_version,
            "eval_run_id": gate_report.get("eval_run_id"),
            "is_release_eligible": gate_report.get("is_release_eligible", False),
            "gate": gate,
            "promoted": None,
        }

    promoted = (
        await promote_index_version(candidate_version, release_id=gate_report.get("release_id") or release_id)
        if auto_promote
        else None
    )
    return True, {
        "release_id": gate_report.get("release_id") or release_id,
        "candidate_version": candidate_version,
        "eval_run_id": gate_report.get("eval_run_id"),
        "is_release_eligible": True,
        "gate": gate,
        "promoted": promoted,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="MCP 3.4 热更新与纳入/重纳入流水线 CLI")
    parser.add_argument("--server", default=None, help="mcp_server 表中的 server_name（如 mock_fleet）")
    parser.add_argument("--force", action="store_true", help="忽略双 hash 强制重算向量并构建影子快照")
    parser.add_argument("--disable-missing", action="store_true", help="在候选快照中将下游消失的工具标记为禁用")
    parser.add_argument("--roles", default=None, help="新接入工具计划开放的角色（逗号分隔，默认 admin，如 common,admin）")
    parser.add_argument("--export-eval", type=Path, default=None, help="导出离线 LLM 自动生成的冷启动候选测试题 JSON 路径（默认写入 .cache/）")

    parser.add_argument("--set-override", nargs=2, metavar=("TOOL_NAME", "DESCRIPTION"), help="设置平台描述覆盖并构建影子版本")
    parser.add_argument("--clear-override", metavar="TOOL_NAME", help="清除平台描述覆盖并构建影子版本")
    parser.add_argument("--base-version", default=None, help="与 --set-override/--clear-override 搭配的基线快照版本")
    parser.add_argument("--release-id", default=None, help="指定 Release 发布批次 ID（用于覆盖调优、评测与发布）")

    parser.add_argument("--refresh-baseline", action="store_true", help="对当前正式版本执行全量基线评测并绑定至 PostgreSQL")
    parser.add_argument("--promote", metavar="INDEX_VERSION", help="按 Release 门禁复核并原子放行指定候选版本到线上数据面")
    parser.add_argument("--rollback", nargs="?", const="", default=None, help="秒级回滚到指定已发布版本（省略则回滚到上一版）")

    parser.add_argument("--toggle", metavar="TOOL_NAME", help="快通道（<5s）启停指定工具")
    toggle_group = parser.add_mutually_exclusive_group()
    toggle_group.add_argument("--enable", action="store_true", help="与 --toggle 配合：启用工具")
    toggle_group.add_argument("--disable", action="store_true", help="与 --toggle 配合：禁用工具")

    parser.add_argument("--watch", action="store_true", help="监听 list_changed 通知 + 定时轮询兜底")
    parser.add_argument("--poll-interval", type=float, default=60.0, help="--watch 模式轮询兜底间隔（秒）")
    parser.add_argument("--max-cycles", type=int, default=None, help="--watch 最大轮次（默认持续运行）")

    parser.add_argument("--auto-gate", action="store_true", help="构建影子版本后自动执行 3.8 评测门禁")
    parser.add_argument("--auto-promote", action="store_true", help="与 --auto-gate 配合：门禁 PASS 后自动放行")
    parser.add_argument("--baseline", type=Path, default=None, help="--auto-gate 基线报告路径")
    parser.add_argument("--extra-eval", type=Path, default=None, help="--auto-gate 附加评测集路径（新工具用例）")
    parser.add_argument("--snapshot-path", type=Path, default=None, help="--auto-gate 真实 LLM 入参快照路径")
    args = parser.parse_args()

    ensure_selector_event_loop_on_windows()

    async def _dispatch() -> int:
        if args.refresh_baseline:
            from backend.control.evaluation.retrieval import SNAPSHOT_PATH, run_formal_baseline_eval

            res = await run_formal_baseline_eval(snapshot_path=args.snapshot_path or SNAPSHOT_PATH)
            print(f"[OK] formal baseline 完成: {json.dumps({k: v for k, v in res.items() if k != 'results'}, ensure_ascii=False)}")
            return 0

        if args.promote:
            res = await promote_index_version(args.promote, release_id=args.release_id)
            print(f"[OK] promote 完成: {json.dumps(res, ensure_ascii=False)}")
            return 0

        if args.rollback is not None:
            res = await rollback_index_version(args.rollback or None)
            print(f"[OK] rollback 完成: {json.dumps(res, ensure_ascii=False)}")
            return 0

        if args.toggle:
            if not args.enable and not args.disable:
                parser.error("--toggle 必须配合 --enable 或 --disable 使用")
            res = await toggle_tool_enabled(args.toggle, enabled=bool(args.enable))
            print(f"[OK] toggle 完成: {json.dumps(res, ensure_ascii=False)}")
            return 0

        if args.set_override or args.clear_override:
            if args.set_override:
                tool_name, desc = args.set_override
            else:
                tool_name, desc = args.clear_override, None
            res = await stage_description_override(
                tool_name, desc, base_version=args.base_version, release_id=args.release_id, operator="cli:sync"
            )
            print(f"[OK] override 影子快照完成: {json.dumps(res, ensure_ascii=False)}")
            if args.auto_gate:
                passed, gate_out = await _run_auto_gate_and_optional_promote(
                    candidate_version=res["candidate_version"],
                    release_id=res.get("release_id") or args.release_id,
                    baseline=args.baseline,
                    extra_eval=args.extra_eval,
                    snapshot_path=args.snapshot_path,
                    auto_promote=args.auto_promote,
                )
                print(f"[{'PASS' if passed else 'BLOCK'}] gate: {json.dumps(gate_out, ensure_ascii=False)}")
                return 0 if passed else 1
            return 0

        if not args.server:
            parser.error("请指定 --server 或 --refresh-baseline / --set-override / --clear-override / --promote / --rollback / --toggle")

        roles = _parse_roles(args.roles)

        if args.watch:
            if args.auto_promote:
                parser.error("--watch 下游变更发现仅接入 04 候选治理流程，严禁配合 --auto-promote 自动发布")

            async def _on_staged(staged: dict[str, Any]) -> None:
                if args.auto_gate and staged.get("candidate_version"):
                    passed, gate_out = await _run_auto_gate_and_optional_promote(
                        candidate_version=staged["candidate_version"],
                        release_id=staged.get("release_id"),
                        baseline=args.baseline,
                        extra_eval=args.extra_eval,
                        snapshot_path=args.snapshot_path,
                        auto_promote=False,
                    )
                    print(f"[{'PASS' if passed else 'BLOCK'}] watch-gate: {json.dumps(gate_out, ensure_ascii=False)}")

            history = await watch_mcp_server(
                args.server,
                poll_interval_sec=args.poll_interval,
                disable_missing=args.disable_missing,
                target_roles=roles,
                max_cycles=args.max_cycles,
                operator="cli:watch",
                on_staged=_on_staged if args.auto_gate else None,
            )
            print(f"[OK] watch 结束" + (f"，共执行 {len(history)} 轮" if args.max_cycles is not None else ""))
            return 0

        default_export = args.export_eval or (Path(".cache/eval_sets") / f"candidate_{args.server}.json")
        res = await stage_server_sync(
            args.server,
            force=args.force,
            disable_missing=args.disable_missing,
            target_roles=roles,
            export_eval_path=default_export,
            release_id=args.release_id,
            operator="cli:sync",
        )
        summary_for_print = {k: v for k, v in res.items() if k not in {"generated_eval_cases", "tool_details"}}
        summary_for_print["generated_eval_count"] = len(res.get("generated_eval_cases") or ())
        summary_for_print["tool_details_count"] = len(res.get("tool_details") or ())
        print(f"[OK] sync_mcp_server 影子构建完成: {json.dumps(summary_for_print, ensure_ascii=False)}")
        if res.get("exported_eval_path"):
            print(f"[INFO] 已导出 {summary_for_print['generated_eval_count']} 条冷启动候选测试题（请人工确认/微调后传给 --extra-eval）: {res['exported_eval_path']}")
        if args.auto_gate and res.get("candidate_version"):
            passed, gate_out = await _run_auto_gate_and_optional_promote(
                candidate_version=res["candidate_version"],
                release_id=res.get("release_id"),
                baseline=args.baseline,
                extra_eval=args.extra_eval,
                snapshot_path=args.snapshot_path,
                auto_promote=args.auto_promote,
            )
            print(f"[{'PASS' if passed else 'BLOCK'}] gate: {json.dumps(gate_out, ensure_ascii=False)}")
            return 0 if passed else 1
        return 0

    sys.exit(asyncio.run(_dispatch()))


if __name__ == "__main__":
    main()
