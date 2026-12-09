"""无需数据库、Embedding 或 LLM 的数据集回归测试。"""
from copy import deepcopy
import json
from collections import Counter

import pytest
from jsonschema import Draft202012Validator, ValidationError

from scripts.generate_mock_tools import (
    CONFUSION_PAIRS, DOMAIN_COUNTS, EVAL_PATH, OUTPUT_PATH, SOURCE_PROFILES,
    build_100_mock_tools, build_category_robustness_cases, build_eval_cases, build_multi_intent_cases, validate_tools,
)
from config.server_registry import GatewayPolicyConfig
from gateway.retriever import simplify_schema
from gateway.validator import validate_and_prepare_call
from gateway.retriever import RequestIdentity


def test_dataset_is_reproducible_and_has_cross_source_coverage():
    tools = build_100_mock_tools()
    validate_tools(tools)
    assert json.loads(OUTPUT_PATH.read_text(encoding="utf-8")) == tools
    assert Counter(t["domain"] for t in tools) == DOMAIN_COUNTS
    assert {t["source_profile"] for t in tools} == set(SOURCE_PROFILES)
    assert all(len({t["source_profile"] for t in tools if t["domain"] == d}) >= 2 for d in DOMAIN_COUNTS)
    assert not any(t["tool_name"].startswith(("order_", "finance_", "inventory_")) for t in tools)


@pytest.mark.parametrize("tool", build_100_mock_tools(), ids=lambda t: t["tool_name"])
def test_every_example_passes_the_gateway_validator(tool):
    identity = RequestIdentity(tenant_id="t_demo", user_id="u_test", user_roles=("admin",), trace_id="tr_dataset")
    stripped_fields = GatewayPolicyConfig().stripped_fields
    for example in tool["examples"]:
        outcome = validate_and_prepare_call(
            tool_name=tool["tool_name"], input_schema=tool["input_schema"],
            current_schema_version=tool["schema_version"], expected_schema_version="2.0.0",
            raw_args={**example, "tenant_id": "SPOOFED"}, identity=identity,
            stripped_fields=stripped_fields,
        )
        assert outcome.valid
        assert outcome.clean_args == example
        assert outcome.meta_context["tenant_id"] == "t_demo"
        assert outcome.stripped_reserved_fields == ["tenant_id"]


def test_required_nested_and_ref_constraints_are_enforced():
    tools = {t["tool_name"]: t for t in build_100_mock_tools()}
    for name, bad_args in [
        ("files_write_text", {"path": "/workspace/a.txt"}),
        ("files_share_link_create", {"file_id": "f", "permissions": {"access": "owner", "expires_days": 99}}),
        ("files_batch_move", {"moves": [{"source_path": "/workspace/a"}]}),
        ("media_image_edit", {"image_ref": "mock://a.png", "instruction": "改背景", "region": {"x": 1}}),
    ]:
        assert list(Draft202012Validator(tools[name]["input_schema"]).iter_errors(bad_args)), name


def test_progressive_schema_disclosure_handles_complex_third_party_shapes():
    tools = {t["tool_name"]: t for t in build_100_mock_tools()}
    policy = GatewayPolicyConfig()
    for name in ("files_share_link_create", "media_image_edit"):
        schema = simplify_schema(tools[name]["input_schema"], policy)
        assert schema["has_more_details"] is True
        assert any("schema_hint" in p for p in schema["properties"].values())
    page = simplify_schema(tools["web_page_fetch"]["input_schema"], policy)
    assert page["properties"]["url"]["description"].endswith("…")
    assert page["properties"]["format"]["enum"] == ["text", "markdown"]
    calendar = simplify_schema(tools["calendar_calendars_list"]["input_schema"], policy)
    assert calendar["properties"]["calendar_name"]["enum_count"] == 12
    listing = simplify_schema(tools["files_list"]["input_schema"], policy)
    assert {"page", "page_size"} <= set(listing["properties"])


def test_eval_labels_and_hard_negatives_are_consistent():
    tools = build_100_mock_tools()
    cases = build_eval_cases(tools)
    eval_doc = json.loads(EVAL_PATH.read_text(encoding="utf-8"))
    assert eval_doc["cases"] == cases
    assert eval_doc["multi_intent_cases"] == build_multi_intent_cases()
    assert eval_doc["category_robustness_cases"] == build_category_robustness_cases(tools)
    assert len({c["id"] for c in cases}) == len(cases) == 211
    assert Counter(c["kind"] for c in cases) == {"positive": 200, "out_of_scope": 9, "permission": 1, "tenant": 1}
    by_name = {t["tool_name"]: t for t in tools}
    for c in cases:
        assert "entity" not in c
        assert c["action"] in {"read", "write", "delete", "any"}
        for name in c["expected_tools"]:
            t = by_name[name]
            assert set(c["roles"]) & set(t["roles"])
            assert not t["tenant_ids"] or c["tenant_id"] in t["tenant_ids"]
        assert not set(c.get("hard_negatives", [])) & set(c["expected_tools"])
    for c in [*eval_doc["multi_intent_cases"], *eval_doc["category_robustness_cases"]]:
        assert "entity" not in c
        for name in c["expected_tools"]:
            t = by_name[name]
            assert set(c["roles"]) & set(t["roles"]), f"{c['id']} -> {name}"
            assert not t["tenant_ids"] or c["tenant_id"] in t["tenant_ids"]
    assert len(CONFUSION_PAIRS) == 20
    assert sum(by_name[a]["domain"] != by_name[b]["domain"] for a, b in CONFUSION_PAIRS) >= 4


def test_dataset_validation_rejects_invalid_fixture_and_source():
    tools = deepcopy(build_100_mock_tools())
    tools[0]["source_profile"] = "real_external_provider"
    with pytest.raises(ValueError, match="来源"):
        validate_tools(tools)
    tools = deepcopy(build_100_mock_tools())
    tools[0]["examples"][0] = {}
    with pytest.raises(ValidationError):
        validate_tools(tools)


def test_external_source_tool_naming_inference():
    from scripts.sync_mcp_server import _infer_domain_and_action

    assert _infer_domain_and_action("get_repository_files", "git_service") == ("git_service", "read")
    assert _infer_domain_and_action("code_branch_create", "mock_fleet") == ("code", "write")
    assert _infer_domain_and_action("delete_draft_document", "docs_service") == ("docs_service", "delete")


def test_eval_metrics_keep_retrieval_and_visibility_denominators_separate():
    from scripts.evaluate_mock_retrieval import summarize

    results = [
        {"kind": "positive", "rank": 2, "hit": True, "call_hit": True, "reciprocal_rank": 0.5, "empty_recall": False, "ttft_ms": 120.0, "total_ms": 800.0, "input_tokens": 100, "output_tokens": 50, "total_tokens": 150},
        {"kind": "positive", "rank": None, "hit": False, "call_hit": False, "reciprocal_rank": 0.0, "empty_recall": True, "ttft_ms": 200.0, "total_ms": 1000.0, "input_tokens": 100, "output_tokens": 40, "total_tokens": 140},
        {"kind": "out_of_scope", "empty_recall": True, "called_tools": [], "ttft_ms": 150.0, "total_ms": 600.0, "input_tokens": 90, "output_tokens": 30, "total_tokens": 120},
        {"kind": "out_of_scope", "empty_recall": False, "called_tools": ["code_repository_search"], "ttft_ms": 180.0, "total_ms": 700.0, "input_tokens": 90, "output_tokens": 30, "total_tokens": 120},
        {"kind": "permission", "leaked_tools": []},
        {"kind": "tenant", "leaked_tools": ["knowledge_private_search"]},
    ]
    metrics = summarize(results)
    assert metrics["recall_at_k"] == 0.5
    assert metrics["call_accuracy"] == 0.5
    assert metrics["mrr"] == 0.25
    assert metrics["out_of_scope_empty_rate"] == 0.5
    assert metrics["oos_zero_call_rate"] == 0.5
    assert metrics["access_leaks"] == 1
    assert metrics["total_tokens_total"] == 530


def test_build_search_inputs_snapshot():
    from scripts.evaluate_mock_retrieval import build_search_inputs_snapshot

    results = [
        {
            "id": "web_search:1",
            "kind": "positive",
            "query": "上网查找 MCP",
            "trace_id": "tr_1",
            "search_calls": [{"task": "搜索 MCP", "entity": "网页", "action": "read", "category": None}],
            "expected_tools": ["web_search"],
        },
        {
            "id": "permission:restart",
            "kind": "permission",
            "query": "重启服务",
            "trace_id": "tr_2",
            "error": "GraphRecursionError",
            "search_calls": [],
            "expected_tools": [],
        },
        {
            "id": "web_page_fetch:1",
            "kind": "positive",
            "query": "缺少链接",
            "trace_id": "tr_3",
            "search_calls": [],
            "expected_tools": ["web_page_fetch"],
        },
    ]
    case_meta = {
        "web_search:1": {"tenant_id": "t_demo", "roles": ["common"], "expected_tools": ["web_search"]},
        "permission:restart": {
            "tenant_id": "t_demo",
            "roles": ["common"],
            "expected_tools": [],
            "forbidden_tools": ["ops_service_restart"],
        },
        "web_page_fetch:1": {"tenant_id": "t_demo", "roles": ["common"], "expected_tools": ["web_page_fetch"]},
    }
    snap = build_search_inputs_snapshot(
        results=results,
        case_meta=case_meta,
        dataset_version="2.0.0",
        llm_model="Qwen3.8-27B",
        fallback_search_args_by_trace={
            "tr_2": {"task": "重启服务", "entity": "服务", "action": "write", "category": "ops"}
        },
    )
    assert snap["captured_search_cases"] == 2
    assert snap["skipped_no_search_cases"] == ["web_page_fetch:1"]
    assert snap["cases"][0]["source"] == "agent_turn"
    assert snap["cases"][1]["source"] == "call_log"
    assert snap["cases"][1]["forbidden_tools"] == ["ops_service_restart"]
