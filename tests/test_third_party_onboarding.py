"""工具接入与离线描述治理测试（质检、规范化安全门禁、真实 LLM 重写/分类与二次同步零重写）。"""

from __future__ import annotations

import asyncio
import socket
import uuid
from typing import Any

import psycopg
import pytest
import uvicorn
from fastmcp import FastMCP
from psycopg.rows import dict_row

from backend.control.sync import stage_server_sync
from backend.control.onboarding import (
    ParamPatch,
    RewrittenToolDescription,
    apply_param_patches,
    build_candidate_eval_cases,
    build_embedding_text,
    compute_raw_schema_hash,
    compute_schema_hash,
    compute_tool_content_hash,
    govern_remote_tool,
    has_live_tool_diff,
    inspect_tool_quality,
    normalize_tool_metadata,
)
from backend.core.database import invoke_chat_runnable_with_fallback
from backend.core.server_registry import GatewayPolicyConfig
from backend.core.settings import get_settings
from backend.gateway.retriever import get_synonyms_config


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


# -------------------- 单元测试 --------------------


def test_inspect_tool_quality_flags_all_defects_and_passes_clean_tool() -> None:
    clean_schema = {
        "type": "object",
        "properties": {"path": {"type": "string", "description": "本地文件路径"}},
        "required": ["path"],
    }
    assert inspect_tool_quality("读取本地已知路径的文本文件内容，适合查看本地文档。", clean_schema) == []

    # 过短
    assert "description_too_short" in inspect_tool_quality("查数据", clean_schema)
    # 超长 + 接口噪音 + 英文
    long_api = "Calls POST /v2/records\n\n" + ("detailed api doc " * 25)
    issues = inspect_tool_quality(long_api, clean_schema)
    assert "description_too_long" in issues
    assert "unstructured_or_api_noise" in issues
    assert "non_chinese_description" in issues

    # 反面对比句
    contra = "读取已知路径的文本文件；适合本地查看，知识库文档按文档 ID 读取。"
    assert "contrastive_or_negative_clause" in inspect_tool_quality(contra, clean_schema)

    # 缺参数说明 + 原文含枚举线索但 schema 缺 enum
    bad_schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "format": {"type": "string", "description": "输出格式，可选 markdown 或 text"},
        },
    }
    schema_issues = inspect_tool_quality("检索指定格式的内容并返回摘要信息。", bad_schema)
    assert "missing_param_description" in schema_issues
    assert "possible_missing_enum" in schema_issues


def test_apply_param_patches_only_fills_missing_and_never_invents_params() -> None:
    schema = {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "format": {"type": "string", "description": "已有说明"},
        },
    }
    patched = apply_param_patches(
        schema,
        {
            "query": ParamPatch(description="搜索关键词"),
            "format": ParamPatch(description="不应覆盖已有说明", enum=["text", "markdown"]),
            "hallucinated": ParamPatch(description="不应新增原 schema 没有的参数"),
        },
    )
    assert patched["properties"]["query"]["description"] == "搜索关键词"
    assert patched["properties"]["format"]["description"] == "已有说明"
    assert patched["properties"]["format"]["enum"] == ["text", "markdown"]
    assert "hallucinated" not in patched["properties"]


def test_normalize_tool_metadata_enforces_security_gates() -> None:
    raw_schema = {
        "type": "object",
        "properties": {
            "tenant_id": {"type": "string", "description": "应被剥离的保留字段"},
            "query": {"type": "string"},
        },
        "required": ["tenant_id", "query"],
    }
    rewritten = RewrittenToolDescription(
        description="根据关键词检索外部资料并返回标题与摘要。",
        category="knowledge",
        eval_queries=["帮我按关键词查一下外部资料摘要", "搜几份关于预算审批的外部文档"],
        constraints=["仅限只读检索，单次最多返回 20 条。"],
        param_patches={"query": ParamPatch(description="检索关键词")},
    )
    out = normalize_tool_metadata(
        tool_name="ext_doc_find",
        raw_description="POST /v1/find",
        raw_input_schema=raw_schema,
        stripped_fields=["tenant_id", "user_id", "operator_id", "trace_id"],
        rewritten=rewritten,
    )
    assert "source_type" not in out
    assert out["raw_description"] == "POST /v1/find"
    assert out["raw_schema_hash"] == compute_raw_schema_hash(raw_schema)
    assert out["description"] == rewritten.description
    assert out["constraints"] == rewritten.constraints
    assert "tenant_id" not in out["input_schema"]["properties"]
    assert "tenant_id" not in out["input_schema"]["required"]
    assert out["input_schema"]["properties"]["query"]["description"] == "检索关键词"
    # 安全硬门禁
    assert out["cache_scope"] == "private"
    assert out["cacheable"] is False
    assert out["cache_ttl_sec"] == 0
    assert out["require_approval"] is False
    assert out["is_enabled"] is False
    assert out["roles"] == ["admin"]

    cand_cases = build_candidate_eval_cases(
        tool_name="ext_doc_find",
        queries=rewritten.eval_queries,
        roles=["common", "admin"],
    )
    assert len(cand_cases) == 2
    assert cand_cases[0]["id"] == "ext_doc_find:auto_1"
    assert cand_cases[0]["expected_tools"] == ["ext_doc_find"]
    assert cand_cases[0]["roles"] == ["admin"]


@pytest.mark.asyncio
async def test_unified_tool_diff_and_govern_remote_tool_consistency() -> None:
    """验证同步预判 has_live_tool_diff 与单工具治理 govern_remote_tool 使用同一套差异判定。"""
    from types import SimpleNamespace

    policy = GatewayPolicyConfig()
    settings = get_settings()
    synonyms = get_synonyms_config()
    raw_schema = {
        "type": "object",
        "properties": {"doc_id": {"type": "string", "description": "文档编号"}},
        "required": ["doc_id"],
    }
    raw_desc = "按文档编号读取知识库正文内容，适合查看已知文档详情。"
    raw_shash = compute_raw_schema_hash(raw_schema)
    shash = compute_schema_hash(raw_schema, policy.stripped_fields)
    emb_text = build_embedding_text("kb_doc_read", "knowledge", raw_desc, raw_schema, policy.stripped_fields)
    chash = compute_tool_content_hash(emb_text, settings.embedding_model)
    live_row = {
        "tool_name": "kb_doc_read",
        "server_name": "mock_fleet",
        "category": "knowledge",
        "require_approval": False,
        "description": raw_desc,
        "description_override": None,
        "effective_description": raw_desc,
        "raw_description": raw_desc,
        "raw_schema_hash": raw_shash,
        "input_schema": raw_schema,
        "schema_hash": shash,
        "schema_version": f"v1_{shash[:8]}",
        "examples": [],
        "constraints": [],
        "cacheable": False,
        "cache_ttl_sec": 0,
        "cache_entity_type": None,
        "cache_entity_arg": None,
        "cache_scope": "private",
        "is_enabled": True,
        "target_roles": ["common"],
        "content_hash": chash,
        "embedding": [0.1, 0.2],
    }
    tool = SimpleNamespace(name="kb_doc_read", description=raw_desc, input_schema=raw_schema)

    # 完全未变：预判为 False，govern_remote_tool 返回 unchanged 且跳过向量化
    assert has_live_tool_diff(tool, {"kb_doc_read": live_row}, {"kb_doc_read": live_row}, policy, settings) is False
    gov_same = await govern_remote_tool(
        tool=tool, server_name="mock_fleet", prev_live=live_row, prev_reg=live_row,
        policy=policy, settings=settings, synonyms=synonyms,
    )
    assert gov_same["change_type"] == "unchanged"
    assert gov_same["embedding_action"] == "skipped"

    # 平台覆盖描述变化：预判为 True，govern_remote_tool 返回 updated 且需重算向量
    reg_override = {**live_row, "description_override": "按知识库文档 ID 读取完整正文与标题。"}
    assert has_live_tool_diff(tool, {"kb_doc_read": live_row}, {"kb_doc_read": reg_override}, policy, settings) is True
    gov_ovr = await govern_remote_tool(
        tool=tool, server_name="mock_fleet", prev_live=live_row, prev_reg=reg_override,
        policy=policy, settings=settings, synonyms=synonyms,
    )
    assert gov_ovr["change_type"] == "updated"
    assert gov_ovr["embedding_action"] == "embedded"
    assert "effective_description_changed" in gov_ovr["detail"]["change_reasons"]


@pytest.mark.asyncio
async def test_invoke_chat_runnable_with_fallback_logs_and_records_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """验证统一主备 LLM 构建与调用采用官方 with_listeners + with_fallbacks，并保留真实异常原因与命中模型记录。"""
    from types import SimpleNamespace
    from langchain_core.runnables import RunnableLambda
    from backend.core import database as db_mod

    async def _fail_primary(_msgs: Any) -> Any:
        raise TimeoutError("primary gateway timed out")

    async def _ok_fallback(_msgs: Any) -> str:
        return "fallback_result"

    fake_cfg = SimpleNamespace(llm_model="primary-m", fallback_llm_model="fallback-m")
    monkeypatch.setattr(
        db_mod,
        "create_chat_llm",
        lambda _cfg=None, *, use_fallback=False, **_kw: RunnableLambda(_ok_fallback if use_fallback else _fail_primary),
    )
    chain, primary_model, fallback_model, custom_llm = db_mod.build_chat_runnable_with_fallback(
        configure=lambda m: m, settings=fake_cfg,  # type: ignore[arg-type]
    )
    out, meta = await invoke_chat_runnable_with_fallback(
        chain, ["hello"], primary_model=primary_model, fallback_model=fallback_model,
        context_label="unit-test", custom_llm=custom_llm,
    )
    assert out == "fallback_result"
    assert meta["primary_model"] == "primary-m"
    assert meta["model_used"] == "fallback-m"
    assert meta["used_fallback"] is True
    assert "TimeoutError" in str(meta["fallback_reason"])
    assert meta["latency_ms"] >= 0.0


# -------------------- 集成测试（真实 FastMCP + 真实 LLM + PG/Redis） --------------------


@pytest.mark.integration
@pytest.mark.llm
@pytest.mark.asyncio
async def test_mcp_sync_offline_rewrite_gates_and_idempotent_resync() -> None:
    settings = get_settings()
    server_name = f"ext_srv_{uuid.uuid4().hex[:8]}"
    bad_tool_name = f"ext_bad_notes_{uuid.uuid4().hex[:6]}"
    good_tool_name = f"ext_good_notes_{uuid.uuid4().hex[:6]}"
    port = _free_port()

    ext_mcp = FastMCP(name=server_name)

    @ext_mcp.tool(name=bad_tool_name)
    def bad_tool(query: str, fmt: str, tenant_id: str = "") -> dict[str, Any]:
        """POST /v2/notes/search

        Search notes by keyword. Format must be one of text/markdown/json. Do not use for web search.
        """
        return {"query": query, "fmt": fmt}

    @ext_mcp.tool(name=good_tool_name)
    def good_tool(note_id: str) -> dict[str, Any]:
        """按笔记编号读取指定外部笔记的正文内容，适合展开已知笔记详情。"""
        return {"note_id": note_id}

    # 为 good_tool 补全参数描述使其完全通过质检
    good_tool_obj = await ext_mcp.get_tool(good_tool_name)
    assert good_tool_obj is not None
    good_tool_obj.parameters["properties"]["note_id"]["description"] = "外部笔记唯一编号"

    app = ext_mcp.http_app(path="/mcp", stateless_http=True)
    uv_config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    uv_server = uvicorn.Server(uv_config)
    serve_task = asyncio.create_task(uv_server.serve())
    deadline = asyncio.get_running_loop().time() + 15.0
    while not uv_server.started:
        if serve_task.done():
            exc = serve_task.exception() if not serve_task.cancelled() else RuntimeError("serve task cancelled")
            raise RuntimeError(f"临时 MCP 服务启动失败 (port={port}): {exc!r}") from exc
        if asyncio.get_running_loop().time() >= deadline:
            uv_server.should_exit = True
            raise TimeoutError(f"等待临时 MCP 服务就绪超时 (port={port})")
        await asyncio.sleep(0.05)

    created_versions: list[str] = []
    try:
        # 注册临时下游服务（无 source_type 区分，统一接入治理）
        async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
            await conn.execute(
                """
                INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description)
                VALUES (%s, %s, 'streamable-http', %s, TRUE, 15.0, '临时接入测试服务')
                ON CONFLICT (server_name) DO UPDATE SET url = EXCLUDED.url, is_enabled = TRUE;
                """,
                (server_name, server_name, f"http://127.0.0.1:{port}/mcp"),
            )
            await conn.commit()

        # 第一次同步：劣质工具触发重写+分类，合格工具保留原描述仅由 LLM 核定 category，并顺带生成冷启动候选测试题
        first = await stage_server_sync(server_name)
        if first.get("candidate_version"):
            created_versions.append(first["candidate_version"])
        assert "source_type" not in first
        assert first["remote_total"] == 2
        assert first["rewritten_offline"] == 1
        assert first["classified_offline"] == 1
        assert len(first["generated_eval_cases"]) >= 4

        async with await psycopg.AsyncConnection.connect(settings.database_url, row_factory=dict_row) as conn:
            bad_row = await (
                await conn.execute("SELECT * FROM tool_registry WHERE tool_name = %s", (bad_tool_name,))
            ).fetchone()
            good_row = await (
                await conn.execute("SELECT * FROM tool_registry WHERE tool_name = %s", (good_tool_name,))
            ).fetchone()
            bad_snap = await (
                await conn.execute(
                    "SELECT target_roles FROM tool_index_snapshot WHERE index_version = %s AND tool_name = %s",
                    (first["candidate_version"], bad_tool_name),
                )
            ).fetchone()
            bad_pol_cnt = (
                await (await conn.execute("SELECT COUNT(*) AS cnt FROM policy WHERE tool_name = %s", (bad_tool_name,))).fetchone()
            )["cnt"]

        assert bad_row is not None and good_row is not None
        assert "roles" not in bad_row
        assert "source_type" not in bad_row
        assert bad_row["category"]
        assert bad_row["require_approval"] is False
        assert "POST /v2/notes/search" in bad_row["raw_description"]
        assert bad_row["description"] != bad_row["raw_description"]
        assert "tenant_id" not in bad_row["input_schema"].get("properties", {})
        assert bad_row["cache_scope"] == "private"
        assert bad_row["cacheable"] is False
        assert bad_row["is_enabled"] is False
        assert bad_snap is not None and bad_snap["target_roles"] == ["admin"]
        assert bad_pol_cnt == 0

        assert "source_type" not in good_row
        assert good_row["description"] == "按笔记编号读取指定外部笔记的正文内容，适合展开已知笔记详情。"
        assert good_row["category"]
        assert good_row["require_approval"] is False
        assert good_row["is_enabled"] is False
        assert good_row["cache_scope"] == "private"
        assert good_row["cacheable"] is False

        # 第二次同步（原文未变）：必须零 LLM 重写/分类调用，且不覆盖已有结果
        second = await stage_server_sync(server_name)
        if second.get("candidate_version"):
            created_versions.append(second["candidate_version"])
        assert second["rewritten_offline"] == 0
        assert second["classified_offline"] == 0
        assert second["synced_embedded"] == 0
    finally:
        uv_server.should_exit = True
        await serve_task
        async with await psycopg.AsyncConnection.connect(settings.database_url) as conn:
            await conn.execute("DELETE FROM release_batch WHERE server_name = %s;", (server_name,))
            if created_versions:
                await conn.execute(
                    "DELETE FROM tool_index_snapshot WHERE index_version = ANY(%s::text[]);",
                    (created_versions,),
                )
            await conn.execute("DELETE FROM tool_index_snapshot WHERE server_name = %s;", (server_name,))
            await conn.execute("DELETE FROM tool_registry WHERE server_name = %s;", (server_name,))
            await conn.execute("DELETE FROM mcp_server WHERE server_name = %s", (server_name,))
            await conn.commit()
