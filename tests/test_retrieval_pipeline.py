"""四阶段检索算法、Reranker 客户端与三工具参数校验纯单元测试（无需外部 DB/Redis/API）。"""

from __future__ import annotations

import json

import httpx
import numpy as np
import pytest

from config.server_registry import GatewayPolicyConfig
from gateway.reranker import RerankerClient
from gateway.retriever import (
    DEFAULT_DESCRIBE_SECTIONS,
    RequestIdentity,
    compute_rrf_scores,
    filter_and_rank_reranked_candidates,
    get_synonyms_config,
    normalize_category,
    select_with_mmr,
    simplify_schema,
    split_identifier,
    strip_reserved_schema_fields,
    tokenize_text,
)
from gateway.validator import validate_and_prepare_call


def test_identifier_splitting_category_aliases_and_synonym_expansion() -> None:
    synonyms = get_synonyms_config()
    assert split_identifier("code_pull_request_diff") == ["code", "pull", "request", "diff"]
    assert split_identifier("getOrderById") == ["get", "order", "by", "id"]

    assert normalize_category("file", synonyms) == "files"
    assert normalize_category("本地文件", synonyms) == "files"
    assert normalize_category("DB", synonyms) == "database"
    assert normalize_category("文档库", synonyms) == "knowledge"
    assert normalize_category("代码仓库", synonyms) == "code"
    assert normalize_category("运维服务", synonyms) == "ops"
    assert normalize_category("仓库", synonyms) == "仓库"
    assert normalize_category("服务", synonyms) == "服务"
    assert normalize_category("   ", synonyms) is None
    assert normalize_category("unknown_domain", synonyms) == "unknown_domain"

    # 正例：缩写与复合短语单向扩展实际命中
    tokens_pos = tokenize_text(
        "查一下代码仓库最近的 PR、拉取请求、Git 提交，顺便做文字识别和运维服务排查",
        synonyms,
        expand_synonyms=True,
    )
    assert "repo" in tokens_pos
    assert "repository" in tokens_pos
    assert "pull" in tokens_pos
    assert "request" in tokens_pos
    assert "commit" in tokens_pos
    assert "ocr" in tokens_pos
    assert "ops" in tokens_pos
    assert "service" in tokens_pos

    # 反例：单向映射不反向污染，且多义泛词保留原词、不扩到无关研发/运维词
    tokens_oos = tokenize_text(
        "查询仓库商品库存、查看商品目录、提交请假审批表单并联系售后服务",
        synonyms,
        expand_synonyms=True,
    )
    assert "仓库" in tokens_oos
    assert "目录" in tokens_oos
    assert "提交" in tokens_oos
    assert "服务" in tokens_oos
    for noisy in ("repo", "repository", "list", "commit", "commits", "ops", "service"):
        assert noisy not in tokens_oos

    # 单向验证：英文目标词不反向扩展为中文短语
    tokens_reverse = tokenize_text("list request service", synonyms, expand_synonyms=True)
    assert "目录" not in tokens_reverse
    assert "拉取请求" not in tokens_reverse
    assert "运维服务" not in tokens_reverse


def test_rrf_fusion_prefers_dual_path_overlap() -> None:
    scores = compute_rrf_scores(
        dense_ranks={"tool_a": 1, "tool_b": 2, "tool_c": 5},
        bm25_ranks={"tool_b": 1, "tool_d": 2},
        rrf_k=60,
        dense_weight=1.0,
        bm25_weight=1.0,
    )
    assert scores["tool_b"] > scores["tool_a"]
    assert scores["tool_a"] > scores["tool_d"] > scores["tool_c"]


def test_threshold_filtering_happens_before_action_and_category_bonus() -> None:
    """严格验证：低相关/域外候选不能因为 action + category 命中加权而被强行抬过 min_rerank_score 门槛。"""
    policy = GatewayPolicyConfig(
        default_top_k=5,
        min_rerank_score=0.25,
        relative_cutoff_ratio=0.40,
        action_match_bonus=0.05,
        category_match_bonus=0.05,
        enable_mmr=False,
    )
    candidates = [
        {
            "tool_name": "out_of_scope_candidate",
            "domain": "files",
            "action": "write",
            "rerank_score": 0.21,  # 原始分 0.21 < 0.25，即使 +0.10 也绝不能过线
            "rrf_score": 0.03,
            "embedding": np.array([1.0, 0.0], dtype=np.float32),
        }
    ]
    selected, diagnostics = filter_and_rank_reranked_candidates(
        candidates, norm_action="write", canonical_category="files", policy=policy
    )
    assert selected == []
    assert diagnostics[0]["drop_reason"] == "below_rerank_threshold"
    assert diagnostics[0]["selected"] is False


def test_mild_bonus_breaks_ties_without_overriding_strong_semantic_winner() -> None:
    policy = GatewayPolicyConfig(
        default_top_k=5,
        min_rerank_score=0.25,
        relative_cutoff_ratio=0.40,
        action_match_bonus=0.25,
        category_match_bonus=0.25,
        enable_mmr=False,
    )
    # 场景 1：AI 误传 category="files"，但 knowledge_search 语义分明显更高，依然排第一
    candidates_wrong_cat = [
        {
            "tool_name": "knowledge_search",
            "domain": "knowledge",
            "action": "read",
            "rerank_score": 0.90,
            "rrf_score": 0.03,
            "embedding": np.array([1.0, 0.0], dtype=np.float32),
        },
        {
            "tool_name": "files_search",
            "domain": "files",
            "action": "read",
            "rerank_score": 0.70,
            "rrf_score": 0.03,
            "embedding": np.array([0.0, 1.0], dtype=np.float32),
        },
        {
            "tool_name": "long_tail_noise",
            "domain": "files",
            "action": "read",
            "rerank_score": 0.30,  # < 0.90 * 0.40 = 0.36 -> relative_drop_cutoff
            "rrf_score": 0.01,
            "embedding": np.array([0.5, 0.5], dtype=np.float32),
        },
    ]
    selected, all_diags = filter_and_rank_reranked_candidates(
        candidates_wrong_cat, norm_action="read", canonical_category="files", policy=policy
    )
    assert [c["tool_name"] for c in selected] == ["knowledge_search", "files_search"]
    by_name = {d["tool_name"]: d for d in all_diags}
    assert by_name["long_tail_noise"]["drop_reason"] == "relative_drop_cutoff"
    # Logit 空间偏置严格落在 (0, 1) 内，不产生顶部 1.0 截断
    assert 0.90 < by_name["knowledge_search"]["adjusted_score"] < 1.0

    # 场景 2：语义分接近（0.81 vs 0.80）时，category_match_bonus 作为可控平局打破器生效
    candidates_tie = [
        {
            "tool_name": "web_search",
            "domain": "web",
            "action": "read",
            "rerank_score": 0.81,
            "rrf_score": 0.03,
            "embedding": np.array([1.0, 0.0], dtype=np.float32),
        },
        {
            "tool_name": "knowledge_search",
            "domain": "knowledge",
            "action": "read",
            "rerank_score": 0.80,
            "rrf_score": 0.03,
            "embedding": np.array([0.0, 1.0], dtype=np.float32),
        },
    ]
    selected_tie, _ = filter_and_rank_reranked_candidates(
        candidates_tie, norm_action="read", canonical_category="knowledge", policy=policy
    )
    assert [c["tool_name"] for c in selected_tie] == ["knowledge_search", "web_search"]

    # 场景 3：低分段不暴力放大（0.02 命中双偏置 +0.50 后仍 < 0.04，而非固定加法放大数倍）
    low_policy = GatewayPolicyConfig(
        default_top_k=5,
        min_rerank_score=0.01,
        relative_cutoff_ratio=0.05,
        action_match_bonus=0.25,
        category_match_bonus=0.25,
        enable_mmr=False,
    )
    selected_low, _ = filter_and_rank_reranked_candidates(
        [
            {
                "tool_name": "low_candidate",
                "domain": "files",
                "action": "read",
                "rerank_score": 0.02,
                "rrf_score": 0.01,
                "embedding": np.array([1.0, 0.0], dtype=np.float32),
            }
        ],
        norm_action="read",
        canonical_category="files",
        policy=low_policy,
    )
    assert 0.02 < selected_low[0]["adjusted_score"] < 0.04


def test_mmr_promotes_diverse_candidate_over_near_duplicate() -> None:
    scores = [0.95, 0.88, 0.86]
    embeddings = [
        np.array([1.0, 0.0], dtype=np.float32),
        np.array([0.999, 0.04], dtype=np.float32),  # 几乎与第 0 个完全重合
        np.array([0.0, 1.0], dtype=np.float32),     # 互补正交工具
    ]
    chosen = select_with_mmr(scores, embeddings, top_k=2, mmr_lambda=0.85)
    assert chosen == [0, 2]


def test_schema_stripping_simplify_and_call_validator_string_args() -> None:
    assert DEFAULT_DESCRIBE_SECTIONS == ("enums", "constraints")
    policy = GatewayPolicyConfig()
    raw_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "tenant_id": {"type": "string", "description": "租户 ID"},
            "url": {"type": "string", "format": "uri", "description": "网页地址"},
            "fields": {
                "type": "array",
                "items": {"type": "object", "properties": {"k": {"type": "string"}}, "required": ["k"]},
            },
        },
        "required": ["tenant_id", "url"],
        "additionalProperties": False,
    }
    stripped = strip_reserved_schema_fields(raw_schema, policy.stripped_fields)
    assert "tenant_id" not in stripped["properties"]
    assert stripped["required"] == ["url"]

    simplified = simplify_schema(raw_schema, policy)
    assert simplified["properties"]["url"]["format"] == "uri"
    assert simplified["has_more_details"] is True
    assert "schema_hint" in simplified["properties"]["fields"]
    assert simplified["properties"]["fields"]["items"] == {"type": "object"}

    identity = RequestIdentity(tenant_id="t_demo", user_id="u_1", user_roles=("common",), trace_id="tr_unit")
    # 即使下游 schema 错误地把 tenant_id 写进 required，且 args 传入 JSON 字符串，也能净化校验通过
    ok_res = validate_and_prepare_call(
        tool_name="demo_tool",
        input_schema=raw_schema,
        current_schema_version="2.0.0",
        raw_args=json.dumps({"url": "https://example.org", "tenant_id": "SPOOF"}),
        expected_schema_version="2.0.0",
        identity=identity,
        stripped_fields=policy.stripped_fields,
    )
    assert ok_res.valid is True
    assert ok_res.clean_args == {"url": "https://example.org"}
    assert ok_res.stripped_reserved_fields == ["tenant_id"]

    # 非法 JSON 字符串应明确返回 validation_error
    bad_json = validate_and_prepare_call(
        tool_name="demo_tool",
        input_schema=raw_schema,
        current_schema_version="2.0.0",
        raw_args="{broken",
        expected_schema_version="2.0.0",
        identity=identity,
        stripped_fields=policy.stripped_fields,
    )
    assert bad_json.valid is False
    assert bad_json.error_payload["error_type"] == "validation_error"


@pytest.mark.asyncio
async def test_reranker_client_retry_and_validation_with_mock_transport() -> None:
    attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(503, text="temporary overload")
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": 1, "relevance_score": 0.92},
                    {"index": 0, "relevance_score": 0.15},
                ]
            },
        )

    client = RerankerClient(api_key="test-key", base_url="https://mock.local/v1", model="BAAI/bge-reranker-v2-m3")
    await client.aclose()
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        scores = await client.rerank("query", ["doc0", "doc1"])
        assert attempts["n"] == 2
        assert scores == [0.15, 0.92]
    finally:
        await client.aclose()

    # 400 立即失败且带服务端错误体
    def bad_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, text='{"message":"invalid model"}')

    bad_client = RerankerClient(api_key="test-key", base_url="https://mock.local/v1", model="bad-model")
    await bad_client.aclose()
    bad_client._client = httpx.AsyncClient(transport=httpx.MockTransport(bad_handler))
    try:
        with pytest.raises(RuntimeError, match="invalid model"):
            await bad_client.rerank("query", ["doc0"])
    finally:
        await bad_client.aclose()
