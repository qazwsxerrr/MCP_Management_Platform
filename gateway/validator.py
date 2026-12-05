"""参数校验与带外上下文构造（JSON Schema 2020-12 + 保留字段净化）。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.validators import validator_for
from loguru import logger

from gateway.retriever import RequestIdentity

# 严禁模型在业务 args 中伪造或透传的网关保留上下文字段
RESERVED_CONTEXT_FIELDS = frozenset({"tenant_id", "user_id", "operator_id", "trace_id"})


@dataclass
class ValidationOutcome:
    """参数校验与上下文装配结果。"""

    valid: bool
    clean_args: dict[str, Any]
    meta_context: dict[str, str]
    stripped_reserved_fields: list[str]
    error_payload: dict[str, Any] | None = None


def build_out_of_band_meta(identity: RequestIdentity) -> dict[str, str]:
    """构造独立于业务入参的 MCP _meta 带外上下文字典。"""
    return {
        "tenant_id": identity.tenant_id,
        "user_id": identity.user_id,
        "trace_id": identity.trace_id,
    }


def validate_and_prepare_call(
    *,
    tool_name: str,
    input_schema: dict[str, Any],
    current_schema_version: str,
    raw_args: dict[str, Any] | None,
    expected_schema_version: str | None,
    identity: RequestIdentity,
) -> ValidationOutcome:
    """校验 schema_version 与业务参数，剥离误填保留字段，构造纯净 args 与独立 meta。"""
    meta_context = build_out_of_band_meta(identity)

    # 1. 校验 schema_version 一致性（若调用方显式指定）
    if expected_schema_version and expected_schema_version != current_schema_version:
        return ValidationOutcome(
            valid=False,
            clean_args={},
            meta_context=meta_context,
            stripped_reserved_fields=[],
            error_payload={
                "ok": False,
                "error_type": "schema_version_mismatch",
                "tool_name": tool_name,
                "expected_schema_version": expected_schema_version,
                "current_schema_version": current_schema_version,
                "expected_schema": input_schema,
                "hint": "工具 Schema 版本已更新，请依据 current_schema_version 与 expected_schema 重新构造参数。",
            },
        )

    if raw_args is None:
        raw_args = {}
    if not isinstance(raw_args, dict):
        return ValidationOutcome(
            valid=False,
            clean_args={},
            meta_context=meta_context,
            stripped_reserved_fields=[],
            error_payload={
                "ok": False,
                "error_type": "validation_error",
                "tool_name": tool_name,
                "schema_version": current_schema_version,
                "errors": [{"path": "$", "message": "args 必须为 JSON 对象 (dict)", "validator": "type"}],
                "expected_schema": input_schema,
                "hint": "请以 JSON 对象格式传入 args。",
            },
        )

    # 2. 剥离模型可能误填的保留上下文字段，保持发往下游的业务 args 绝对纯净
    stripped: list[str] = []
    clean_args: dict[str, Any] = {}
    for k, v in raw_args.items():
        if k in RESERVED_CONTEXT_FIELDS:
            stripped.append(k)
        else:
            clean_args[k] = v
    if stripped:
        logger.warning(
            "call_tool({}) 检测到模型误填保留字段 {}，已自动剥离并改为带外 _meta 透传",
            tool_name,
            stripped,
        )

    # 3. JSON Schema 2020-12 校验
    validator_cls = validator_for(input_schema, default=Draft202012Validator)
    validator = validator_cls(input_schema)
    raw_errors = sorted(validator.iter_errors(clean_args), key=lambda e: list(e.path))
    if raw_errors:
        formatted_errors = [
            {
                "path": ".".join(str(p) for p in err.path) or "$",
                "message": err.message,
                "validator": err.validator,
            }
            for err in raw_errors
        ]
        return ValidationOutcome(
            valid=False,
            clean_args=clean_args,
            meta_context=meta_context,
            stripped_reserved_fields=stripped,
            error_payload={
                "ok": False,
                "error_type": "validation_error",
                "tool_name": tool_name,
                "schema_version": current_schema_version,
                "errors": formatted_errors,
                "expected_schema": input_schema,
                "hint": "参数校验未通过，请根据 errors 与 expected_schema 修正 args 后重新调用 call_tool。",
            },
        )

    return ValidationOutcome(
        valid=True,
        clean_args=clean_args,
        meta_context=meta_context,
        stripped_reserved_fields=stripped,
    )
