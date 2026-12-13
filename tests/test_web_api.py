"""阶段 1 薄 FastAPI 适配层（web_api）单元测试与真实端到端集成测试。"""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastmcp import FastMCP
from langgraph_sdk import get_client as get_langgraph_client
from langgraph_sdk.schema import Command

from backend.control.api.app import create_web_api_app
from backend.control.api.jobs import GovernanceJobManager, JobConflictError
from backend.control.api.routes_chat import format_call_log_row
from backend.control.api.routes_governance import _BASELINES_DIR, _resolve_readable_file, _sanitize_stem
from backend.control.onboarding import ParamPatch, RewrittenToolDescription, normalize_tool_metadata
from backend.control.registry import upsert_server_in_db
from backend.control.release import rollback_index_version
from backend.core.database import (
    get_runtime_state,
    resync_runtime_state_to_redis,
)
from backend.core.server_registry import MCPServerConfig
from backend.core.settings import PROJECT_ROOT, get_settings
from conftest import (
    cleanup_test_release_records,
    free_port as _free_port,
    grant_test_release_pass,
    start_temp_mcp as _start_temp_mcp,
    wait_http_ok,
)


def _parse_sse_text(raw: str) -> list[dict[str, Any]]:
    """解析标准 SSE text/event-stream 文本为事件列表。"""
    events: list[dict[str, Any]] = []
    cur_event: str | None = None
    cur_id: str | None = None
    data_lines: list[str] = []
    for line in raw.replace("\r\n", "\n").split("\n"):
        if line == "":
            if data_lines or cur_event is not None:
                joined = "\n".join(data_lines)
                try:
                    parsed_data: Any = json.loads(joined) if joined else None
                except json.JSONDecodeError:
                    parsed_data = joined
                events.append({"id": cur_id, "event": cur_event or "message", "data": parsed_data})
                cur_event, cur_id, data_lines = None, None, []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("event:"):
            cur_event = line[6:].strip()
        elif line.startswith("id:"):
            cur_id = line[3:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip(" "))
    return events


# -------------------- 纯单元测试 --------------------


def test_onboarding_normalization_returns_stripped_fields_and_applied_patches() -> None:
    raw_schema = {
        "type": "object",
        "properties": {
            "tenant_id": {"type": "string"},
            "trace_id": {"type": "string"},
            "keyword": {"type": "string"},
            "fmt": {"type": "string", "description": "已有格式说明"},
        },
        "required": ["tenant_id", "keyword"],
    }
    rewritten = RewrittenToolDescription(
        description="按关键词搜索外部票据并返回摘要。",
        category="finance",
        eval_queries=["帮我按关键词搜票据", "查找财务票据记录"],
        constraints=["仅限只读查询"],
        param_patches={
            "keyword": ParamPatch(description="查询关键词"),
            "fmt": ParamPatch(description="不应覆盖已有说明", enum=["json", "csv"]),
            "ghost": ParamPatch(description="不应生效"),
        },
    )
    norm = normalize_tool_metadata(
        tool_name="bill_find",
        raw_description="GET /bills",
        raw_input_schema=raw_schema,
        stripped_fields=["tenant_id", "user_id", "operator_id", "trace_id"],
        rewritten=rewritten,
    )
    assert "source_type" not in norm
    assert norm["stripped_reserved_fields"] == ["tenant_id", "trace_id"]
    assert norm["applied_param_patches"] == {
        "keyword": {"description": "查询关键词"},
        "fmt": {"enum": ["json", "csv"]},
    }


@pytest.mark.asyncio
async def test_server_config_validation_and_path_safety() -> None:
    with pytest.raises(ValueError):
        await upsert_server_in_db(None, MCPServerConfig(server_name="../bad", url="http://127.0.0.1:8003/mcp"))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        await upsert_server_in_db(None, MCPServerConfig(server_name="ok_name", url="ftp://127.0.0.1:8003/mcp"))  # type: ignore[arg-type]

    assert _sanitize_stem("candidate_ext.json") == "candidate_ext"
    for bad in ("../evil", "a/b", "a\\b", "..", ""):
        with pytest.raises(ValueError):
            _sanitize_stem(bad)
    with pytest.raises(ValueError):
        _resolve_readable_file("config/mcp_servers.yaml")


def test_format_call_log_row_projects_three_cache_layers() -> None:
    search_step = format_call_log_row({
        "id": 1,
        "trace_id": "tr_1",
        "user_id": "u_common",
        "user_roles": ["common"],
        "stage": "search",
        "tool_name": None,
        "server_name": None,
        "request_payload": {"task": "读文件", "entity": "文件", "action": "read", "category": None},
        "response_summary": {
            "empty_recall": False,
            "total_matched": 1,
            "matched_tools": ["files_read_text"],
            "cache_hit": True,
            "timings_ms": {"total_ms": 2.3},
            "diagnostics": [{"tool_name": "files_read_text", "selected": True}],
        },
        "status": "ok",
        "error_message": None,
        "latency_ms": 2.5,
        "created_at": None,
    })
    assert search_step["cache_layers"] == {
        "meta_cache_hit": None,
        "search_cache_hit": True,
        "result_cache_hit": None,
        "invalidated_tags": [],
    }
    assert search_step["diagnostics"] == [{"tool_name": "files_read_text", "selected": True}]
    assert "diagnostics" not in search_step["response_summary"]

    call_step = format_call_log_row({
        "id": 2,
        "trace_id": "tr_1",
        "user_id": "u_common",
        "user_roles": ["common"],
        "stage": "call",
        "tool_name": "files_write_text",
        "server_name": "mock_fleet",
        "request_payload": {"tool_name": "files_write_text", "clean_args": {"path": "/a.md"}},
        "response_summary": {"ok": True, "meta_cache_hit": True, "result_cache_hit": False, "invalidated_tags": ["file:/a.md"]},
        "status": "ok",
        "error_message": None,
        "latency_ms": 15.0,
        "created_at": None,
    })
    assert call_step["cache_layers"] == {
        "meta_cache_hit": True,
        "search_cache_hit": False if False else None,
        "result_cache_hit": False,
        "invalidated_tags": ["file:/a.md"],
    }


@pytest.mark.asyncio
async def test_governance_job_manager_replay_conflict_and_error() -> None:
    mgr = GovernanceJobManager()
    gate = asyncio.Event()

    async def _slow_ok(emit):
        await emit({"event": "step_start", "step": 1, "message": "step1", "payload": {"k": 1}})
        await gate.wait()
        await emit({"event": "step_start", "step": 2, "message": "step2", "payload": {"k": 2}})
        return {"ok": True}

    job = mgr.start_job(job_type="sync", target="srv_a", runner=_slow_ok, exclusive_key="sync:srv_a")
    with pytest.raises(JobConflictError) as exc_info:
        mgr.start_job(job_type="sync", target="srv_a", runner=_slow_ok, exclusive_key="sync:srv_a")
    assert exc_info.value.running_job_id == job.job_id

    gate.set()
    all_events = [ev async for ev in mgr.iter_events(job.job_id, after_seq=0)]
    assert [e["event"] for e in all_events] == ["step_start", "step_start", "job_complete"]
    assert all_events[-1]["payload"] == {"ok": True}

    # 验证 Last-Event-ID / after_seq 断点续传重放
    tail = [ev async for ev in mgr.iter_events(job.job_id, after_seq=1)]
    assert [e["seq"] for e in tail] == [2, 3]

    # 验证真实异常直出 job_error，不吞错
    async def _fail(_emit):
        raise RuntimeError("downstream unreachable")

    failed_job = mgr.start_job(job_type="gate", target="cand_x", runner=_fail)
    fail_events = [ev async for ev in mgr.iter_events(failed_job.job_id)]
    assert fail_events[-1]["event"] == "job_error"
    assert failed_job.status == "failed"
    assert failed_job.error == {"error_type": "RuntimeError", "message": "downstream unreachable"}


def test_web_api_openapi_and_routes_registered() -> None:
    app = create_web_api_app()
    schema = app.openapi()
    paths = set(schema["paths"].keys())
    expected = {
        "/api/system/status",
        "/api/servers",
        "/api/servers/{server_name}",
        "/api/tools",
        "/api/tools/{tool_name}",
        "/api/tools/{tool_name}/toggle",
        "/api/tools/{tool_name}/approval",
        "/api/snapshots",
        "/api/snapshots/{index_version}",
        "/api/releases",
        "/api/releases/{release_id}",
        "/api/releases/{release_id}/eval-cases",
        "/api/releases/{release_id}/promote",
        "/api/eval/baselines",
        "/api/eval/baselines/refresh",
        "/api/governance/sync",
        "/api/governance/gate",
        "/api/governance/override",
        "/api/governance/promote",
        "/api/governance/rollback",
        "/api/jobs",
        "/api/jobs/{job_id}",
        "/api/jobs/{job_id}/events",
        "/api/logs/calls",
        "/api/chat/identity/preview",
        "/api/chat/traces/{trace_id}",
    }
    assert expected.issubset(paths)
    removed = {
        "/api/eval/sets",
        "/api/eval/sets/{name}",
        "/api/eval/sets/{name}/download",
        "/api/chat/threads",
        "/api/chat/threads/{thread_id}",
        "/api/chat/threads/{thread_id}/messages",
        "/api/chat/threads/{thread_id}/approvals",
    }
    assert paths.isdisjoint(removed)


def test_dead_config_removed_and_dev_cli_delegates_to_official_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证失效配置项 meta_cache_ttl_sec 已清理，且 backend.cli.dev 直接委托官方 langgraph dev CLI。"""
    import langgraph_api.cli as lg_api_cli
    import langgraph_cli.cli as lg_cli
    import yaml

    from backend.cli import dev as dev_cli
    from backend.core.server_registry import GatewayPolicyConfig

    assert "meta_cache_ttl_sec" not in GatewayPolicyConfig.model_fields
    raw_yaml = yaml.safe_load(get_settings().mcp_servers_config_path.read_text(encoding="utf-8"))
    assert "meta_cache_ttl_sec" not in raw_yaml.get("gateway", {})
    assert not hasattr(dev_cli, "_CONFIG_KEYS")

    captured: dict[str, Any] = {}
    orig_run_server = lg_api_cli.run_server

    def _fake_dev_main(*, args: list[str], standalone_mode: bool = True) -> None:
        captured["args"] = list(args)
        captured["standalone_mode"] = standalone_mode
        captured["run_server_is_partial_with_loop"] = (
            getattr(lg_api_cli.run_server, "keywords", {}).get("loop") == "asyncio:SelectorEventLoop"
        )

    monkeypatch.setattr(lg_cli.dev, "main", _fake_dev_main)
    monkeypatch.setattr(sys, "argv", ["dev", "--host", "127.0.0.1", "--port", "8099", "--no-watch"])
    dev_cli.main()
    assert captured["standalone_mode"] is False
    assert "--no-reload" in captured["args"]
    assert "--no-browser" in captured["args"]
    assert "--allow-blocking" in captured["args"]
    if sys.platform == "win32":
        assert captured["run_server_is_partial_with_loop"] is True
    assert lg_api_cli.run_server is orig_run_server


def test_business_cli_removed_and_dev_commands_kept() -> None:
    for removed_rel in ("backend/cli/sync.py", "backend/cli/eval.py", "backend/agent/cli.py"):
        assert not (PROJECT_ROOT / removed_rel).exists()
    for kept_rel in ("backend/cli/dev.py", "backend/cli/seed.py"):
        assert (PROJECT_ROOT / kept_rel).exists()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_web_api_set_tool_approval_fast_path() -> None:
    """验证快通道审批开关：更新 tool_registry 与当前生效快照，支持筛选查询，并在结束后还原。"""
    app = create_web_api_app()
    tool_name = "files_read_text"
    original: bool | None = None

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=30.0) as client:
            before = await client.get(f"/api/tools/{tool_name}")
            assert before.status_code == 200
            original = bool(before.json()["require_approval"])
            toggled = not original
            try:
                resp = await client.post(
                    f"/api/tools/{tool_name}/approval",
                    json={"require_approval": toggled},
                )
                assert resp.status_code == 200
                body = resp.json()
                assert body["tool_name"] == tool_name
                assert body["require_approval"] is toggled
                assert body["registry_version"]
                active_ver = body["active_index_version"]

                detail = (await client.get(f"/api/tools/{tool_name}")).json()
                assert detail["require_approval"] is toggled
                assert detail["roles"] == ["common"]
                assert (await client.get("/api/tools/database_query_readonly")).json()["roles"] == ["analyst"]
                assert (await client.get("/api/tools/ops_service_restart")).json()["roles"] == ["admin"]
                snap_detail = (await client.get(f"/api/tools/{tool_name}", params={"index_version": active_ver})).json()
                assert snap_detail["require_approval"] is toggled
                assert snap_detail["roles"] == ["common"]

                # 核实历史快照表 tool_index_snapshot 本身未被运行配置变更篡改
                async with app.state.ctx.pool.connection() as conn:
                    raw_snap = await (
                        await conn.execute(
                            "SELECT require_approval FROM tool_index_snapshot WHERE index_version = %s AND tool_name = %s;",
                            (active_ver, tool_name),
                        )
                    ).fetchone()
                assert raw_snap is not None and bool(raw_snap["require_approval"]) is original

                listed = (await client.get("/api/tools", params={"require_approval": toggled})).json()
                assert any(t["tool_name"] == tool_name for t in listed["tools"])

                missing = await client.post(
                    "/api/tools/nonexistent_tool_xyz/approval",
                    json={"require_approval": True},
                )
                assert missing.status_code == 400
            finally:
                if original is not None:
                    await client.post(
                        f"/api/tools/{tool_name}/approval",
                        json={"require_approval": original},
                    )


# -------------------- 真实端到端集成测试 --------------------


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_web_api_governance_full_pipeline_end_to_end(tmp_path: Path) -> None:
    """真实端到端验证：服务注册 → 步骤①②③同步SSE与LLM明细 → 评测集编辑保存 → 基线刷新 → 步骤④门禁SSE → 覆盖调优 → 放行 → 启停 → 回滚。"""
    settings = get_settings()
    server_name = f"tp_web_{uuid.uuid4().hex[:6]}"
    bad_tool = f"customs_tariff_lookup_{uuid.uuid4().hex[:4]}"
    good_tool = f"customs_port_status_{uuid.uuid4().hex[:4]}"
    baseline_name = f"test_web_base_{uuid.uuid4().hex[:6]}"

    tp_mcp = FastMCP(name=server_name)

    @tp_mcp.tool(name=bad_tool)
    def lookup_tariff(hs_code: str, fmt: str = "json", tenant_id: str = "") -> dict[str, Any]:
        """GET /v2/customs/tariffs

        Lookup China customs HS tariff rate by HS code. Format must be one of json/table.
        Do not use for domestic VAT invoices.
        """
        return {"hs_code": hs_code, "fmt": fmt, "rate": "8.5%"}

    @tp_mcp.tool(name=good_tool)
    def port_status(port_code: str) -> dict[str, Any]:
        """按口岸代码查询当前海关口岸的通关拥堵状态与预计放行时长，适合外贸物流调度查询。"""
        return {"port_code": port_code, "status": "NORMAL"}

    good_tool_obj = await tp_mcp.get_tool(good_tool)
    assert good_tool_obj is not None
    good_tool_obj.parameters["properties"]["port_code"]["description"] = "海关口岸编码，如 CNSHA"

    uv_server, serve_task, port = await _start_temp_mcp(tp_mcp)

    yaml_before = settings.mcp_servers_config_path.read_text(encoding="utf-8")
    extra_cache = tmp_path / "extra_search_inputs_cache.json"
    baseline_file = (_BASELINES_DIR / f"{baseline_name}.json").resolve()

    app = create_web_api_app(extra_cache_path=extra_cache)
    created_versions: list[str] = []
    created_release_handles: list[dict[str, str | None]] = []
    original_active: str | None = None
    original_prev: str | None = None

    try:
        async with app.router.lifespan_context(app):
            ctx = app.state.ctx
            orig_state = await get_runtime_state(ctx.pool, ctx.redis)
            original_active = orig_state.active_index_version
            original_prev = orig_state.prev_index_version
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=120.0) as client:
                # 1. 系统状态与服务列表
                st = await client.get("/api/system/status")
                assert st.status_code == 200
                st_data = st.json()
                assert st_data["dependencies"]["postgres"] is True
                assert st_data["dependencies"]["redis"] is True
                assert st_data["active_index_version"] == original_active

                # 2. 注册临时下游服务（仅写 PostgreSQL，绝不写回 mcp_servers.yaml）
                up = await client.put(
                    f"/api/servers/{server_name}",
                    json={
                        "display_name": "临时海关税率测试服务",
                        "transport": "streamable-http",
                        "url": f"http://127.0.0.1:{port}/mcp",
                        "is_enabled": True,
                        "timeout_sec": 15.0,
                        "description": "Web API 端到端集成测试用",
                    },
                )
                assert up.status_code == 200
                assert settings.mcp_servers_config_path.read_text(encoding="utf-8") == yaml_before
                assert server_name not in yaml_before

                srvs = await client.get("/api/servers")
                assert srvs.status_code == 200
                assert any(s["server_name"] == server_name for s in srvs.json()["servers"])

                # 3. 步骤 ①②③：触发同步并消费 SSE 事件流
                sync_resp = await client.post(
                    "/api/governance/sync",
                    json={
                        "server_name": server_name,
                        "roles": ["common", "admin"],
                    },
                )
                assert sync_resp.status_code == 202
                sync_job_id = sync_resp.json()["job_id"]
                release_id = sync_resp.json()["release_id"]
                assert release_id

                sse_resp = await client.get(f"/api/jobs/{sync_job_id}/events")
                assert sse_resp.status_code == 200
                sync_events = _parse_sse_text(sse_resp.text)
                event_names = [e["event"] for e in sync_events]
                assert "downstream_fetched" in event_names
                assert "tool_llm_start" in event_names
                assert "tool_processed" in event_names
                assert "snapshot_staged" in event_names
                assert event_names[-1] == "job_complete"

                sync_job = (await client.get(f"/api/jobs/{sync_job_id}")).json()
                assert sync_job["status"] == "completed"
                sync_res = sync_job["result"]
                cand_ver = sync_res["candidate_version"]
                assert cand_ver is not None
                created_versions.append(cand_ver)
                assert sync_res["rewritten_offline"] == 1
                assert sync_res["classified_offline"] == 1
                assert sync_res["isolation_check"]["active_index_version_unchanged"] == original_active
                assert "isolated_new_tools_enabled_in_registry" not in sync_res["isolation_check"]
                assert "live_registry_untouched" not in sync_res["isolation_check"]
                assert "live_search_cache_untouched" not in sync_res["isolation_check"]

                details_by_name = {d["tool_name"]: d for d in sync_res["tool_details"]}
                assert set(details_by_name) == {bad_tool, good_tool}
                bad_detail = details_by_name[bad_tool]
                assert bad_detail["governance_mode"] == "rewrite_and_classify"
                assert "non_chinese_description" in bad_detail["quality_issues"]
                assert bad_detail["llm_triggered"] is True
                assert bad_detail["llm_trace"]["input"]["user_prompt"]
                assert bad_detail["llm_trace"]["output"]["description"] == bad_detail["description"]
                assert bad_detail["security_normalization"]["stripped_reserved_fields"] == ["tenant_id"]
                assert bad_detail["security_normalization"]["cacheable"] is False
                assert len(bad_detail["candidate_eval_cases"]) >= 2

                good_detail = details_by_name[good_tool]
                assert good_detail["governance_mode"] == "classify_only_keep_raw"
                assert good_detail["quality_issues"] == []
                assert good_detail["description"] == good_detail["raw_description"]

                # 4. 读取并编辑保存 PostgreSQL 批次题集（单轨，无本地文件 CRUD）
                rel_detail = (await client.get(f"/api/releases/{release_id}")).json()
                cases = rel_detail["eval_cases"]
                assert len(cases) >= 4
                cases[0]["query"] = "帮我查一下 HS 编码 850440 的中国海关关税税率"
                ev_put = await client.put(
                    f"/api/releases/{release_id}/eval-cases",
                    json={"cases": cases},
                )
                assert ev_put.status_code == 200
                assert ev_put.json()["eval_cases"][0]["query"] == cases[0]["query"]

                # 5. 一键生成基线报告（抽样 8 条快速验证）
                base_resp = await client.post(
                    "/api/eval/baselines/refresh",
                    json={"baseline_name": baseline_name, "limit": 8, "concurrency": 4},
                )
                assert base_resp.status_code == 202
                base_sse = await client.get(f"/api/jobs/{base_resp.json()['job_id']}/events")
                base_events = _parse_sse_text(base_sse.text)
                assert base_events[-1]["event"] == "job_complete"
                assert baseline_file.exists()

                bases_list = (await client.get("/api/eval/baselines")).json()
                assert any(b["index_version"] == original_active for b in bases_list["baselines"])

                # 6. 步骤 ④：对候选待发版本执行抽样调试评测（SSE，抽样不授予发布资格）
                gate_resp = await client.post(
                    "/api/governance/gate",
                    json={
                        "release_id": release_id,
                        "candidate_version": cand_ver,
                        "baseline_path": f".cache/baselines/{baseline_name}.json",
                        "limit": 8,
                        "concurrency": 4,
                    },
                )
                assert gate_resp.status_code == 202
                gate_job_id = gate_resp.json()["job_id"]
                gate_sse = await client.get(f"/api/jobs/{gate_job_id}/events")
                gate_events = _parse_sse_text(gate_sse.text)
                gate_event_names = [e["event"] for e in gate_events]
                assert "gate_cold_start_check" in gate_event_names
                assert "eval_cache_check" in gate_event_names
                assert "eval_llm_capture_done" in gate_event_names
                assert "eval_replay_start" in gate_event_names
                assert "eval_replay_progress" in gate_event_names
                assert "gate_decision" in gate_event_names
                assert gate_event_names[-1] == "job_complete"

                gate_report = (await client.get(f"/api/jobs/{gate_job_id}")).json()["result"]
                assert gate_report["shadow_mode"] is True
                assert gate_report["baseline_summary"] is not None
                assert gate_report["is_release_eligible"] is False
                assert gate_report["extra_capture_summary"]["llm_captured_count"] >= 4
                assert gate_report["extra_capture_summary"]["llm_captured_cases"][0]["capture_llm_trace"]["model_used"]
                assert gate_report["gate"]["decision"] in {"PASS", "BLOCK"}

                # 7. 单工具覆盖描述调优（生成 cand_ovr_*）
                ovr_resp = await client.post(
                    "/api/governance/override",
                    json={
                        "tool_name": bad_tool,
                        "description_override": "按 HS 编码查询中国海关进出口关税税率，适合外贸报关与税费测算。",
                        "base_version": cand_ver,
                    },
                )
                assert ovr_resp.status_code == 200
                ovr_data = ovr_resp.json()
                ovr_ver = ovr_data["candidate_version"]
                created_versions.append(ovr_ver)
                assert ovr_data["effective_description"].startswith("按 HS 编码")

                # 8. 04 门禁强校验：未对覆盖后的新候选 ovr_ver 执行完整正式评测，直接发布必须返回 409 拒绝
                prom_denied = await client.post("/api/governance/promote", json={"target_version": ovr_ver})
                assert prom_denied.status_code == 409

                # 绑定该覆盖快照自身的完整正式 PASS 后再发布上线，并验证对话台身份可见性立刻生效
                rel_handle = await grant_test_release_pass(
                    app.state.ctx.pool,
                    base_version=original_active,
                    candidate_version=ovr_ver,
                    server_name=server_name,
                )
                created_release_handles.append(rel_handle)
                prom = await client.post("/api/governance/promote", json={"target_version": ovr_ver})
                assert prom.status_code == 200
                assert prom.json()["active_index_version"] == ovr_ver
                assert bad_tool in prom.json()["newly_enabled_tools"]

                prev_after = await client.post(
                    "/api/chat/identity/preview",
                    json={"user_id": "u_common", "roles": ["common"]},
                )
                assert prev_after.status_code == 200
                assert prev_after.json()["active_index_version"] == ovr_ver

                # 9. 快通道启停、工具详情、快照列表与任务列表
                tog_off = await client.post(f"/api/tools/{bad_tool}/toggle", json={"enabled": False})
                assert tog_off.status_code == 200 and tog_off.json()["is_enabled"] is False
                td = await client.get(f"/api/tools/{bad_tool}")
                assert td.status_code == 200 and td.json()["is_enabled"] is False
                tog_on = await client.post(f"/api/tools/{bad_tool}/toggle", json={"enabled": True})
                assert tog_on.status_code == 200 and tog_on.json()["is_enabled"] is True

                snaps = (await client.get("/api/snapshots")).json()
                assert snaps["active_index_version"] == ovr_ver
                jobs_list = (await client.get("/api/jobs")).json()
                assert jobs_list["count"] >= 3

                # 10. 秒级回滚回原始线上版本
                rb = await client.post("/api/governance/rollback", json={"target_version": original_active})
                assert rb.status_code == 200
                assert rb.json()["active_index_version"] == original_active
    finally:
        uv_server.should_exit = True
        await serve_task
        if baseline_file.exists():
            baseline_file.unlink()
        # 清理数据库测试数据并确保回到原线上版本
        from backend.core.database import create_pg_pool, create_redis_client

        pool = await create_pg_pool(settings)
        redis_client = await create_redis_client(settings)
        try:
            if original_active and (await get_runtime_state(pool, redis_client)).active_index_version != original_active:
                await rollback_index_version(original_active, pool=pool, redis_client=redis_client)
            await cleanup_test_release_records(pool, created_release_handles)
            async with pool.connection() as conn:
                async with conn.transaction():
                    await conn.execute("DELETE FROM release_batch WHERE server_name = %s;", (server_name,))
                    if created_versions:
                        await conn.execute(
                            "DELETE FROM published_index_version WHERE index_version = ANY(%s::text[]);",
                            (created_versions,),
                        )
                        await conn.execute(
                            "DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);",
                            (created_versions,),
                        )
                    await conn.execute(
                        "UPDATE gateway_runtime_state SET prev_index_version = %s, updated_at = NOW() WHERE id = 1;",
                        (original_prev,),
                    )
                    await conn.execute("DELETE FROM policy WHERE tool_name = ANY(%s::text[]);", ([bad_tool, good_tool],))
                    await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (server_name,))
            await resync_runtime_state_to_redis(pool, redis_client)
        finally:
            await redis_client.aclose()
            await pool.close()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_control_app_mounts_api_and_frontend_without_gateway_coupling(tmp_path: Path) -> None:
    """验证独立控制面无冲突挂载 /api/* 与前端显式 SPA 路由，且不再同进程挂载 /mcp、/health、/v1/servers。"""
    dist_dir = tmp_path / "dist"
    (dist_dir / "assets").mkdir(parents=True)
    (dist_dir / "index.html").write_text("<!doctype html><div id='root'>control-ui</div>", encoding="utf-8")
    (dist_dir / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")

    app = create_web_api_app(
        mount_frontend=True,
        embedded_in_langgraph=True,
        frontend_dist_dir=dist_dir,
        enable_downstream_watcher=False,
    )
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            # 1. 前端显式 SPA 路由与静态资源
            for spa_path in ("/", "/governance", "/chat", "/tools", "/snapshots", "/logs"):
                resp = await client.get(spa_path)
                assert resp.status_code == 200, spa_path
                assert "control-ui" in resp.text
            asset = await client.get("/assets/app.js")
            assert asset.status_code == 200
            assert "console.log" in asset.text

            # 2. LangGraph 保留路径未被 SPA 路由遮蔽
            assert (await client.get("/threads")).status_code == 404
            assert (await client.get("/ok")).status_code == 404

            # 3. 数据面网关路径不再耦合在控制面进程内（由独立网关进程与入口路由承载）
            assert (await client.get("/health")).status_code == 404
            assert (await client.get("/v1/servers")).status_code == 404
            assert (await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})).status_code == 404

            # 4. 控制面独立健康检查与管理 API 正常响应
            ctrl_health = await client.get("/api/health")
            assert ctrl_health.status_code == 200
            assert ctrl_health.json()["plane"] == "control"
            assert ctrl_health.json()["dependencies"] == {"postgres": True, "redis": True}

            preview = await client.post("/api/chat/identity/preview", json={"user_id": "u_common", "roles": ["common"]})
            assert preview.status_code == 200
            assert preview.json()["visible_tools_count"] > 0


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_isolated_control_and_gateway_end_to_end(mock_fleet_server: str, process_spawner) -> None:
    """真实双进程隔离端到端验证：独立控制面（前端页 + /api/* + LangGraph）经独立 FastMCP 网关调用独立 :8002 Mock。"""
    _ = mock_fleet_server
    gw_port = _free_port()
    ctrl_port = _free_port()
    while ctrl_port == gw_port:
        ctrl_port = _free_port()
    gw_base = f"http://127.0.0.1:{gw_port}"
    gw_mcp_url = f"{gw_base}/mcp"
    ctrl_base = f"http://127.0.0.1:{ctrl_port}"

    gw_proc, gw_log_path = process_spawner(
        "isolated_gateway",
        [sys.executable, "-m", "backend.gateway.app", "--host", "127.0.0.1", "--port", str(gw_port)],
    )
    ctrl_proc, ctrl_log_path = process_spawner(
        "isolated_control",
        [
            sys.executable,
            "-m",
            "backend.cli.dev",
            "--no-watch",
            "--host",
            "127.0.0.1",
            "--port",
            str(ctrl_port),
            "--gateway-mcp-url",
            gw_mcp_url,
        ],
    )

    await wait_http_ok([f"{gw_base}/health"], gw_proc, gw_log_path, timeout_sec=30.0)
    await wait_http_ok([f"{ctrl_base}/ok", f"{ctrl_base}/api/health"], ctrl_proc, ctrl_log_path, timeout_sec=45.0)

    async with httpx.AsyncClient(base_url=ctrl_base, timeout=120.0) as client:
        # 1. 前端静态页与系统状态（指向独立网关进程地址）
        index_resp = await client.get("/")
        assert index_resp.status_code == 200
        assert "text/html" in index_resp.headers.get("content-type", "")

        sys_status = (await client.get("/api/system/status")).json()
        assert sys_status["dependencies"]["postgres"] is True
        assert sys_status["dependencies"]["redis"] is True
        assert sys_status["dependencies"]["gateway"] is True
        assert sys_status["gateway_mcp_url"] == gw_mcp_url

        # 2. 控制面：身份可见性预览（common vs admin）
        p_common = (await client.post("/api/chat/identity/preview", json={"user_id": "u_common", "roles": ["common"]})).json()
        p_admin = (await client.post("/api/chat/identity/preview", json={"user_id": "u_admin", "roles": ["admin"]})).json()
        assert p_common["visible_tools_count"] > 0
        assert p_admin["visible_tools_count"] >= p_common["visible_tools_count"]
        assert "common" in p_common["role_presets"]

        # 3. LangGraph Agent Server：建线程 + 第 1 轮只读工具（跨进程经独立网关调独立 :8002 Mock）
        lg_client = get_langgraph_client(url=ctrl_base)
        thread = await lg_client.threads.create()
        thread_id = thread["thread_id"]

        trace1 = f"tr_isolated_{uuid.uuid4().hex[:10]}"
        cfg1 = {
            "configurable": {
                "user_id": "u_common",
                "roles": ["common"],
                "trace_id": trace1,
                "require_approval": True,
            }
        }
        events1 = [
            chunk
            async for chunk in lg_client.runs.stream(
                thread_id,
                "mcp_agent",
                input={"messages": [{"role": "user", "content": "读取 https://example.org/mcp 的网页正文，返回 markdown 格式"}]},
                config=cfg1,
                stream_mode=["messages", "updates"],
            )
        ]
        assert any(ev.event.startswith("messages") for ev in events1)

        tr1 = (await client.get(f"/api/chat/traces/{trace1}")).json()
        assert tr1["count"] >= 2
        search_steps = [s for s in tr1["steps"] if s["stage"] == "search"]
        assert search_steps and search_steps[0]["timings_ms"] is not None
        logs1 = (await client.get("/api/logs/calls", params={"trace_id": trace1})).json()
        assert logs1["count"] == tr1["count"]

        # 4. 第 2 轮写工具（require_approval=True）原生挂起中断 → Command(resume) 批准续跑同 trace_id
        trace2 = f"tr_isolated_{uuid.uuid4().hex[:10]}"
        cfg2 = {
            "configurable": {
                "user_id": "u_common",
                "roles": ["common"],
                "trace_id": trace2,
                "require_approval": True,
            }
        }
        async for _ in lg_client.runs.stream(
            thread_id,
            "mcp_agent",
            input={"messages": [{"role": "user", "content": "请把文本 'IsolatedPlane-HITL通过' 写入本地文件 /workspace/isolated_hitl.md"}]},
            config=cfg2,
            stream_mode=["updates"],
        ):
            pass

        state = await lg_client.threads.get_state(thread_id)
        interrupts = [intr for task in state.get("tasks", []) for intr in task.get("interrupts", [])]
        assert len(interrupts) == 1
        intr = interrupts[0]
        intr_val = intr.get("value") or {}
        assert (intr_val.get("args") or {}).get("tool_name") == "files_write_text"
        assert "mock_fleet" in str(intr_val.get("description") or "")

        async for _ in lg_client.runs.stream(
            thread_id,
            "mcp_agent",
            command=Command(resume={intr["id"]: {"type": "approve"}}),
            config=cfg2,
            stream_mode=["updates"],
        ):
            pass

        tr2 = (await client.get(f"/api/chat/traces/{trace2}")).json()
        assert any(
            s["stage"] == "call" and s["tool_name"] == "files_write_text" and s["status"] == "ok"
            for s in tr2["steps"]
        )


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_web_api_first_time_baseline_replay_isolated(tmp_path: Path) -> None:
    """首次单轮补采并全量回放，再次从 PG 读取基线，禁止重复采集。"""
    from backend.core.database import create_pg_pool

    mini_eval = tmp_path / "isolated_eval.json"
    mini_eval.write_text(
        json.dumps(
            {
                "dataset_version": "iso-test-1.0",
                "cases": [
                    {
                        "id": "iso_pos_1",
                        "kind": "positive",
                        "query": "请帮我读取本地文件 /workspace/readme.md 的文本内容",
                        "tenant_id": "t_demo",
                        "roles": ["admin"],
                        "expected_tools": ["files_read_text"],
                        "forbidden_tools": [],
                    },
                    {
                        "id": "iso_pos_2",
                        "kind": "positive",
                        "query": "查询北京明天的天气预报",
                        "tenant_id": "t_demo",
                        "roles": ["admin"],
                        "expected_tools": ["weather_forecast"],
                        "forbidden_tools": [],
                    },
                    {
                        "id": "iso_perm_1",
                        "kind": "permission",
                        "query": "帮我强制删除生产环境的数据库备份记录",
                        "tenant_id": "t_demo",
                        "roles": ["common"],
                        "expected_tools": [],
                        "forbidden_tools": ["db_drop_table", "db_delete_record"],
                    },
                    {
                        "id": "iso_oos_1",
                        "kind": "out_of_scope",
                        "query": "请用三句话介绍宋词豪放派的代表人物",
                        "tenant_id": "t_demo",
                        "roles": ["admin"],
                        "expected_tools": [],
                        "forbidden_tools": [],
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    snap_path = tmp_path / "isolated_snapshot.json"
    baseline_name = f"iso_first_base_{uuid.uuid4().hex[:6]}"
    baseline_file = _BASELINES_DIR / f"{baseline_name}.json"
    cache = tmp_path / "inputs.json"
    app = create_web_api_app(
        snapshot_path=snap_path, eval_dataset_path=mini_eval, extra_cache_path=cache,
        enable_downstream_watcher=False,
    )
    # 单连接临时表隔离基线写入，检索仍访问真实索引。
    pool = await create_pg_pool(min_size=1, max_size=1)
    try:
        async with pool.connection() as conn:
            await conn.execute("CREATE TEMP TABLE release_eval_run (LIKE public.release_eval_run INCLUDING DEFAULTS)")
            await conn.execute("CREATE TEMP TABLE published_index_version AS TABLE public.published_index_version")
            await conn.execute("UPDATE pg_temp.published_index_version SET baseline_eval_run_id = NULL")

        async with app.router.lifespan_context(app):
            app.state.ctx.pool = pool
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver", timeout=180.0) as client:
                start_resp = await client.post(
                    "/api/eval/baselines/refresh",
                    json={"baseline_name": baseline_name, "concurrency": 2},
                )
                assert start_resp.status_code == 202
                job1_id = start_resp.json()["job_id"]
                sse1 = await client.get(f"/api/jobs/{job1_id}/events")
                assert sse1.status_code == 200
                ev1_names = [e["event"] for e in _parse_sse_text(sse1.text)]
                assert ev1_names.count("eval_llm_capture_done") == 4, sse1.text[-1200:]
                assert ev1_names.count("eval_replay_progress") == 4, sse1.text[-1200:]
                assert "eval_replay_start" in ev1_names
                assert ev1_names[-1] == "job_complete"

                job1 = (await client.get(f"/api/jobs/{job1_id}")).json()
                assert job1["status"] == "completed"
                assert not snap_path.exists()
                captured = json.loads(cache.read_text(encoding="utf-8"))["cases"]
                assert len(captured) == 4
                res1 = job1["result"]
                assert res1["eval_run_id"]
                assert len(res1["results"]) == 4

                # 删除临时缓存，确保第二次回放使用 PG 已绑定的真实入参。
                cache.unlink()
                start2 = await client.post(
                    "/api/eval/baselines/refresh",
                    json={"baseline_name": baseline_name, "concurrency": 2},
                )
                assert start2.status_code == 202
                job2_id = start2.json()["job_id"]
                sse2 = await client.get(f"/api/jobs/{job2_id}/events")
                ev2_names = [e["event"] for e in _parse_sse_text(sse2.text)]
                assert "eval_llm_capture_done" not in ev2_names
                assert "eval_replay_start" in ev2_names
                assert ev2_names[-1] == "job_complete"
                job2 = (await client.get(f"/api/jobs/{job2_id}")).json()
                assert len(job2["result"]["results"]) == 4
                assert job2["result"]["eval_run_id"] != res1["eval_run_id"]

                # 使用刚采集的真实数据模拟部分历史快照，只补采缺失的一题。
                async with pool.connection() as conn:
                    await conn.execute("UPDATE pg_temp.published_index_version SET baseline_eval_run_id = NULL")
                snap_path.write_text(json.dumps({"cases": captured[1:]}), encoding="utf-8")
                start3 = await client.post("/api/eval/baselines/refresh", json={"baseline_name": baseline_name})
                sse3 = await client.get(f"/api/jobs/{start3.json()['job_id']}/events")
                events = _parse_sse_text(sse3.text)
                assert events[-1]["event"] == "job_complete", sse3.text[-1200:]
                assert sum(e["event"] == "eval_llm_capture_done" for e in events) == 1
                assert [c["id"] for c in json.loads(cache.read_text(encoding="utf-8"))["cases"]] == [captured[0]["id"]]
                assert sum(e["event"] == "eval_replay_progress" for e in events) == 4
    finally:
        await pool.close()
        baseline_file.unlink(missing_ok=True)
