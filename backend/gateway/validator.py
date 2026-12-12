"""参数校验与带外上下文构造（JSON Schema 2020-12 + 保留字段净化 + JSON 字符串容错）。"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.validators import validator_for
from loguru import logger

from backend.gateway.retriever import RequestIdentity, strip_reserved_schema_fields


@dataclass
class ValidationOutcome:
    """参数校验与上下文装配结果。"""

    valid: bool
    clean_args: dict[str, Any]
    meta_context: dict[str, str]
    stripped_reserved_fields: list[str]
    error_payload: dict[str, Any] | None = None


def validate_and_prepare_call(
    *,
    tool_name: str,
    input_schema: dict[str, Any],
    current_schema_version: str,
    raw_args: dict[str, Any] | str | None,
    expected_schema_version: str | None,
    identity: RequestIdentity,
    stripped_fields: Collection[str],
) -> ValidationOutcome:
    """校验 schema_version 与业务参数，净化 Schema 与 args 保留字段并构造纯净 args 与带外 _meta。"""
    meta = {"tenant_id": identity.tenant_id, "user_id": identity.user_id, "trace_id": identity.trace_id}
    reserved = frozenset(stripped_fields)
    effective_schema = strip_reserved_schema_fields(input_schema, reserved)

    def _fail(payload: dict[str, Any], clean: dict[str, Any] | None = None, stripped: list[str] | None = None) -> ValidationOutcome:
        return ValidationOutcome(False, clean or {}, meta, stripped or [], payload)

    if expected_schema_version and expected_schema_version != current_schema_version:
        return _fail({
            "ok": False,
            "error_type": "schema_version_mismatch",
            "tool_name": tool_name,
            "expected_schema_version": expected_schema_version,
            "current_schema_version": current_schema_version,
            "expected_schema": effective_schema,
            "hint": "工具 Schema 版本已更新，请依据 current_schema_version 与 expected_schema 重新构造参数。",
        })

    args: Any
    if raw_args is None:
        args = {}
    elif isinstance(raw_args, str):
        text = raw_args.strip()
        if not text:
            args = {}
        else:
            try:
                args = json.loads(text)
            except json.JSONDecodeError as exc:
                return _fail({
                    "ok": False,
                    "error_type": "validation_error",
                    "tool_name": tool_name,
                    "schema_version": current_schema_version,
                    "errors": [{"path": "$", "message": f"args JSON 字符串解析失败: {exc.msg}", "validator": "json"}],
                    "expected_schema": effective_schema,
                    "hint": "请以合法 JSON 对象格式传入 args。",
                })
    else:
        args = raw_args

    if not isinstance(args, dict):
        return _fail({
            "ok": False,
            "error_type": "validation_error",
            "tool_name": tool_name,
            "schema_version": current_schema_version,
            "errors": [{"path": "$", "message": "args 必须为 JSON 对象 (dict)", "validator": "type"}],
            "expected_schema": effective_schema,
            "hint": "请以 JSON 对象格式传入 args。",
        })

    stripped = [k for k in args if k in reserved]
    clean_args = {k: v for k, v in args.items() if k not in reserved}
    if stripped:
        logger.warning("call_tool({}) 检测到误填保留字段 {}，已剥离并改由带外 _meta 透传", tool_name, stripped)

    validator = validator_for(effective_schema, default=Draft202012Validator)(effective_schema)
    raw_errors = sorted(validator.iter_errors(clean_args), key=lambda e: list(e.path))
    if raw_errors:
        return _fail(
            {
                "ok": False,
                "error_type": "validation_error",
                "tool_name": tool_name,
                "schema_version": current_schema_version,
                "errors": [
                    {"path": ".".join(str(p) for p in err.path) or "$", "message": err.message, "validator": err.validator}
                    for err in raw_errors
                ],
                "expected_schema": effective_schema,
                "hint": "参数校验未通过，请根据 errors 与 expected_schema 修正 args 后重新调用 call_tool。",
            },
            clean_args,
            stripped,
        )

    return ValidationOutcome(True, clean_args, meta, stripped)
