"""工具接入与离线描述治理管道（确定性质检 + 结构化重写与分类 + Schema 规范化 + 安全默认门禁）。"""

from __future__ import annotations

import copy
import hashlib
import inspect
import json
import re
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from typing import Any

from fastmcp.utilities.json_schema import dereference_refs
from jsonschema import Draft202012Validator
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from backend.core.database import build_chat_runnable_with_fallback, invoke_chat_runnable_with_fallback
from backend.core.server_registry import GatewayPolicyConfig
from backend.core.settings import Settings, get_settings
from backend.gateway.retriever import (
    SynonymsConfig,
    get_synonyms_config,
    normalize_category,
    split_identifier,
    strip_reserved_schema_fields,
)

EMBEDDING_TEXT_TEMPLATE_VERSION = "v3"


def build_embedding_text(
    tool_name: str,
    category: str,
    description: str,
    input_schema: dict[str, Any],
    stripped_fields: Collection[str] = ("tenant_id", "user_id", "operator_id", "trace_id"),
) -> str:
    """构造精炼高信噪比的索引语义文本（工具名分词 + 业务域 + 核心描述 + 纯净业务参数名）。"""
    stripped_set = set(stripped_fields)
    props = input_schema.get("properties", {}) if isinstance(input_schema, dict) else {}
    param_names = [pname for pname in props if pname not in stripped_set]
    name_parts = " ".join(split_identifier(tool_name))
    params_text = ", ".join(param_names) if param_names else "none"
    return f"tool: {tool_name} ({name_parts}) | category: {category} | description: {description} | params: {params_text}"


def compute_tool_content_hash(embedding_text: str, embedding_model: str) -> str:
    """基于最终向量化文本、模板版本与 Embedding 模型名计算 SHA-256，防止改域/改模板/换模型漏重算。"""
    canonical = json.dumps(
        {
            "template_version": EMBEDDING_TEXT_TEMPLATE_VERSION,
            "embedding_model": embedding_model,
            "embedding_text": embedding_text,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_NOISE_RE = re.compile(r"(```|https?://|\b(?:GET|POST|PUT|DELETE|PATCH)\s+/)")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_ENUM_HINT_RE = re.compile(
    r"(可选|枚举|one of|allowed values|[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+/[a-zA-Z0-9_-]+|\w+\|\w+)",
    re.IGNORECASE,
)
_CONTRASTIVE_OR_NEGATIVE_RE = re.compile(
    r"([，；,][^，。；]*使用[^，。；]{1,16}"
    r"|[，；,][^，。；]*按[^，。；]{1,10}读取"
    r"|[，；,]不(?:返回|修改|执行|生成|提交|发送|递归|创建|重启|取消|读取|搜索)"
    r"|\b(?:do not use|don't use|instead of)\b)",
    re.IGNORECASE,
)

REWRITE_SYSTEM_PROMPT = """你是 MCP 工具元数据整理专家。你的任务是将工具的原始名称、原始描述和输入参数 Schema，离线重写为适合中文向量检索（Embedding）、交叉重排（Reranker）以及 Agent 工具选择的结构化说明。

必须严格遵守以下规则：
1. 忠实原文、禁止扩张能力：只做表达转换，严禁编造原文或 Schema 中不存在的功能、参数、格式、枚举值或默认行为。
2. description 写作规范（面向检索与重排）：
   - 使用 30~70 字自然流畅的中文，结构为「核心动作（可兼顾常见口语动词）+ 操作对象 + 典型适用场景」。
   - 【极其重要】只写本工具能做什么；如果原文末尾有分号/逗号后的对比转折句或否定排除句（例如“知识库文档按文档 ID 读取”“本地文件使用路径读取”“不返回会议标题”“公开网络使用网页搜索”），必须全部删除并移入 constraints，绝对不能保留在 description 中。
   - 严禁照抄 HTTP 路径、JSON 字段列表、代码示例或“工具名：xxx；参数：xxx”等机器格式。
3. constraints 提取规范（面向主模型边界控制）：
   - 将原文中删掉的对比转折句、不适用场景、以及 Schema 中明确存在的限制（如只读/写副作用、必填范围、草稿不发送）放入 constraints。
   - 不要凭空猜测原文和 Schema 之外的限制。
4. param_patches 提取规范（仅在 Schema 缺失时补丁）：
   - 仅当某个业务参数在 Schema 中缺少 description 时，基于原文和参数名补一句简洁中文说明；
   - 仅当原文中明确列举了某个 string 参数的全部可选值、但 Schema 漏写 enum 时，才提取 enum，且必须严格核对参数名一一对应，严禁把某参数的枚举错贴到其它参数（如 ID、编号、路径、关键词）上；原文未明确列出可选值时严禁猜测枚举。
5. category 归类规范（用于平台分类与检索分组）：
   - category：优先从提供的「平台已知业务域列表」中选择最贴切的一个；若均不属于，给出一个简洁的小写英文单词（如 finance、crm、notes）。
6. eval_queries 生成规范（用于 3.8 冷启动评测，导出后由人工确认/微调）：
   - 基于工具能力、参数和示例，生成 2~3 条表达各异的自然口语提问，模拟真实用户向助手提出具体任务需求。
   - 严禁出现工具名（如 `foo_bar`）或原始参数字段名，不要生硬套模板。"""


class ParamPatch(BaseModel):
    """单个参数的可选补丁（仅补齐原 Schema 缺失项，禁止虚构新参数）。"""

    description: str | None = Field(default=None, description="仅原参数缺 description 时填写简洁中文说明")
    enum: list[str] | None = Field(default=None, description="仅原文明确列出可选值且原 Schema 缺 enum 时提取")


class RewrittenToolDescription(BaseModel):
    """离线 LLM 重写的结构化输出（正向描述、边界约束、category 归类与冷启动候选测试题一次产出）。"""

    description: str = Field(
        description="30~70字纯正向中文功能描述：只写本工具核心动作、操作对象与典型使用场景；严禁保留对比转折句或否定排除句"
    )
    category: str = Field(
        description="工具所属单一业务域（优先从平台已知业务域列表中选一个，均不匹配则给简洁英文小写单词）",
    )
    eval_queries: list[str] = Field(
        description="2~3 条不同口语问法的真实用户场景候选测试题（严禁照抄工具名和参数名，供人工确认后做冷启动评测）",
    )
    constraints: list[str] = Field(
        default_factory=list,
        description="从原文和 Schema 提取的能力边界、限制条件与被剥离的对比/不适用说明；禁止编造",
    )
    param_patches: dict[str, ParamPatch] = Field(
        default_factory=dict,
        description="按参数名索引的可选补丁，仅用于补齐原 Schema 缺失的参数说明或原文已明确的枚举值",
    )


def extract_protocol_category(
    tool: Any,
    synonyms: SynonymsConfig | None = None,
) -> str | None:
    """从 MCP 工具原生 meta 提取并归一 category（未声明返回 None）。"""
    meta = getattr(tool, "meta", None)
    if isinstance(meta, Mapping):
        raw_cat = meta.get("category")
        if isinstance(raw_cat, str) and raw_cat.strip():
            return normalize_category(raw_cat, synonyms or get_synonyms_config())
    return None


def compute_raw_schema_hash(raw_schema: Mapping[str, Any]) -> str:
    """计算下游原始 input_schema 的规范化 SHA-256 哈希，用于增量变更判定。"""
    canonical = json.dumps(raw_schema, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_schema_hash(
    input_schema: Mapping[str, Any],
    stripped_fields: Collection[str] = ("tenant_id", "user_id", "operator_id", "trace_id"),
) -> str:
    """计算剥离网关保留字段后的规范化业务 Schema SHA-256，用于驱动 schema_version 递增。"""
    clean = strip_reserved_schema_fields(dict(input_schema), stripped_fields)
    canonical = json.dumps(clean, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_SCHEMA_VER_PREFIX_RE = re.compile(r"^v(\d+)(?:_[0-9a-fA-F]+)?$")
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def bump_schema_version(current_version: str | None, new_schema_hash: str) -> str:
    """按新 schema_hash 自动生成严格递增的新 schema_version（v1_<hash8> -> v2_<hash8>）。"""
    short = new_schema_hash[:8]
    cur = (current_version or "").strip()
    if not cur:
        return f"v1_{short}"
    m_v = _SCHEMA_VER_PREFIX_RE.match(cur)
    if m_v:
        return f"v{int(m_v.group(1)) + 1}_{short}"
    m_sem = _SEMVER_RE.match(cur)
    if m_sem:
        return f"v{int(m_sem.group(1)) + 1}_{short}"
    candidate = f"v2_{short}"
    return candidate if candidate != cur else f"v3_{short}"


def inspect_tool_quality(
    raw_description: str,
    clean_schema: Mapping[str, Any],
) -> list[str]:
    """纯确定性静态质量检查（零 LLM 成本），返回命中的缺陷标签列表。"""
    issues: list[str] = []
    desc = (raw_description or "").strip()

    if len(desc) < 10:
        issues.append("description_too_short")
    elif len(desc) > 300:
        issues.append("description_too_long")

    if "\n\n" in desc or _NOISE_RE.search(desc):
        issues.append("unstructured_or_api_noise")

    if desc and not _CJK_RE.search(desc):
        issues.append("non_chinese_description")

    if desc and _CONTRASTIVE_OR_NEGATIVE_RE.search(desc):
        issues.append("contrastive_or_negative_clause")

    props = clean_schema.get("properties") if isinstance(clean_schema, Mapping) else {}
    if isinstance(props, Mapping):
        if any(isinstance(p, Mapping) and not str(p.get("description") or "").strip() for p in props.values()):
            issues.append("missing_param_description")
        if any(
            isinstance(p, Mapping)
            and p.get("type") == "string"
            and not p.get("enum")
            and _ENUM_HINT_RE.search(f"{p.get('description', '')} {desc}")
            for p in props.values()
        ):
            issues.append("possible_missing_enum")

    return issues


async def rewrite_tool_description_offline(
    *,
    tool_name: str,
    raw_description: str,
    clean_schema: Mapping[str, Any],
    server_name: str = "",
    known_categories: Collection[str] = (),
    examples: Collection[Any] = (),
    issues: Collection[str] = (),
    llm: Any = None,
    settings: Settings | None = None,
    trace_out: dict[str, Any] | None = None,
) -> RewrittenToolDescription:
    """离线调用主 LLM 结构化重写工具描述，并同步产出 category 与冷启动候选测试题。"""
    cfg = settings or get_settings()
    synonyms = get_synonyms_config()
    cats = list(dict.fromkeys(known_categories or synonyms.known_categories))
    issues_text = ", ".join(issues) if issues else "metadata_classification"
    examples_line = f"\n- 调用示例：{json.dumps(list(examples), ensure_ascii=False)}" if examples else ""
    user_msg = (
        f"请整理以下 MCP 工具元数据：\n"
        f"- 工具名：{tool_name}\n"
        f"- 来源服务：{server_name or 'unknown'}\n"
        f"- 平台已知业务域列表：{', '.join(cats)}\n"
        f"- 质检命中问题：{issues_text}\n"
        f"- 原始描述：{raw_description}\n"
        f"- 输入参数 Schema（已剥离保留字段）：{json.dumps(clean_schema, ensure_ascii=False)}"
        f"{examples_line}"
    )
    messages = [SystemMessage(content=REWRITE_SYSTEM_PROMPT), HumanMessage(content=user_msg)]
    runnable, primary_model, fallback_model, custom_llm = build_chat_runnable_with_fallback(
        configure=lambda m: m.with_structured_output(RewrittenToolDescription, method="function_calling"),
        settings=cfg,
        llm=llm,
    )
    result, llm_meta = await invoke_chat_runnable_with_fallback(
        runnable, messages, primary_model=primary_model, fallback_model=fallback_model,
        context_label=f"离线重写[tool={tool_name}]", custom_llm=custom_llm,
    )

    if not isinstance(result, RewrittenToolDescription):
        result = RewrittenToolDescription.model_validate(result)
    if not result.description.strip():
        raise ValueError(f"LLM 重写返回空 description: tool={tool_name}")
    norm_cat = normalize_category(result.category, synonyms) or server_name or "general"
    result.category = norm_cat
    result.eval_queries = list(
        dict.fromkeys(q.strip() for q in result.eval_queries if isinstance(q, str) and q.strip())
    )[:3]
    if trace_out is not None:
        trace_out.update({
            **llm_meta,
            "input": {"system_prompt": REWRITE_SYSTEM_PROMPT, "user_prompt": user_msg},
            "output": result.model_dump(mode="json"),
        })
    return result


def build_candidate_eval_cases(
    *,
    tool_name: str,
    queries: Collection[str],
    roles: Collection[str] = ("admin",),
    tenant_id: str = "t_demo",
) -> list[dict[str, Any]]:
    """将离线 LLM 生成的口语问法封装为标准 --extra-eval 候选正例，默认最高权限覆盖全量工具。"""
    cases: list[dict[str, Any]] = []
    for idx, query in enumerate(dict.fromkeys(q.strip() for q in queries if isinstance(q, str) and q.strip()), 1):
        cases.append({
            "id": f"{tool_name}:auto_{idx}",
            "kind": "positive",
            "query": query,
            "tenant_id": tenant_id,
            "roles": ["admin"],
            "expected_tools": [tool_name],
            "expected_empty": False,
        })
    return cases


_ID_LIKE_PARAM_RE = re.compile(
    r"(?:^|_)(?:id|code|no|num|number|key|token|url|uri|path|query|keyword|sql|text|content)$",
    re.IGNORECASE,
)


def apply_param_patches(
    clean_schema: Mapping[str, Any],
    patches: Mapping[str, ParamPatch],
    *,
    applied_out: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """仅对原 Schema 已存在参数的缺失 description / enum 打补丁，绝不覆盖已有定义、错贴标识符枚举或虚构新参数。"""
    schema = copy.deepcopy(dict(clean_schema))
    props = schema.get("properties")
    if not isinstance(props, dict) or not patches:
        return schema

    for param_name, patch in patches.items():
        prop = props.get(param_name)
        if not isinstance(prop, dict):
            continue
        param_diff: dict[str, Any] = {}
        if patch.description and not str(prop.get("description") or "").strip():
            cleaned_desc = patch.description.strip()
            prop["description"] = cleaned_desc
            param_diff["description"] = cleaned_desc
        if (
            patch.enum
            and prop.get("type") == "string"
            and not prop.get("enum")
            and not _ID_LIKE_PARAM_RE.search(param_name)
        ):
            cleaned_enum = list(dict.fromkeys(str(v).strip() for v in patch.enum if str(v).strip()))
            default_val = prop.get("default")
            if cleaned_enum and (default_val is None or str(default_val) in cleaned_enum):
                prop["enum"] = cleaned_enum
                param_diff["enum"] = cleaned_enum
        if param_diff and applied_out is not None:
            applied_out[param_name] = param_diff
    return schema


def normalize_tool_metadata(
    *,
    tool_name: str,
    raw_description: str,
    raw_input_schema: Mapping[str, Any],
    stripped_fields: Collection[str],
    rewritten: RewrittenToolDescription | None = None,
    existing_constraints: Collection[str] = (),
) -> dict[str, Any]:
    """执行工具 Schema 规范化与安全默认门禁（cache_scope=private、cacheable=False、默认隔离禁用且仅 admin 可见）。"""
    schema_dict = dict(raw_input_schema) if isinstance(raw_input_schema, Mapping) else {"type": "object", "properties": {}}
    Draft202012Validator.check_schema(schema_dict)

    raw_props = set((schema_dict.get("properties") or {}).keys()) if isinstance(schema_dict.get("properties"), Mapping) else set()
    raw_req = set(schema_dict.get("required") or []) if isinstance(schema_dict.get("required"), list) else set()
    stripped_reserved_fields = sorted((raw_props | raw_req) & set(stripped_fields))

    clean_schema = strip_reserved_schema_fields(schema_dict, stripped_fields)
    effective_desc = (rewritten.description.strip() if rewritten else (raw_description or "").strip()) or tool_name

    applied_param_patches: dict[str, dict[str, Any]] = {}
    if rewritten and rewritten.param_patches:
        clean_schema = apply_param_patches(clean_schema, rewritten.param_patches, applied_out=applied_param_patches)
        Draft202012Validator.check_schema(clean_schema)

    merged_constraints = list(
        dict.fromkeys(
            c.strip()
            for c in [*(existing_constraints or ()), *(rewritten.constraints if rewritten else ())]
            if isinstance(c, str) and c.strip()
        )
    )
    return {
        "tool_name": tool_name,
        "description": effective_desc,
        "raw_description": raw_description,
        "raw_schema_hash": compute_raw_schema_hash(schema_dict),
        "input_schema": clean_schema,
        "constraints": merged_constraints,
        "cache_scope": "private",
        "cacheable": False,
        "cache_ttl_sec": 0,
        "require_approval": False,
        "is_enabled": False,
        "roles": ["admin"],
        "stripped_reserved_fields": stripped_reserved_fields,
        "applied_param_patches": applied_param_patches,
    }


def clean_roles(roles: Sequence[str] | None, *, default: Sequence[str] = ("admin",)) -> list[str]:
    return list(dict.fromkeys(str(r).strip() for r in (roles or ()) if str(r).strip())) or list(default)


def _schema_has_refs(schema: Any) -> bool:
    return isinstance(schema, Mapping) and (
        "$defs" in schema or "$ref" in schema or "definitions" in schema
        or any(_schema_has_refs(v) for v in schema.values() if isinstance(v, Mapping))
    )


def is_raw_schema_equivalent(prev: Mapping[str, Any] | None, raw_schema: Mapping[str, Any], raw_schema_hash: str) -> bool:
    """兼容 FastMCP 传输时展开 $defs/$ref 的等价 Schema，避免未变工具误判更新。"""
    if prev is None:
        return False
    if prev.get("raw_schema_hash") == raw_schema_hash:
        return True
    prev_schema = prev.get("input_schema")
    if isinstance(prev_schema, Mapping) and (_schema_has_refs(prev_schema) or _schema_has_refs(raw_schema)):
        try:
            return compute_raw_schema_hash(dereference_refs(copy.deepcopy(dict(prev_schema)))) == compute_raw_schema_hash(
                dereference_refs(copy.deepcopy(dict(raw_schema)))
            )
        except Exception:
            return False
    return False


def is_raw_tool_unchanged(prev: Mapping[str, Any] | None, raw_desc: str, raw_schema: Mapping[str, Any], raw_schema_hash: str) -> bool:
    return bool(prev is not None and prev["raw_description"] == raw_desc and is_raw_schema_equivalent(prev, raw_schema, raw_schema_hash))


def _resolve_description_override(prev_live: Mapping[str, Any] | None, prev_reg: Mapping[str, Any] | None) -> str | None:
    raw_ovr = (prev_reg or {}).get("description_override") or (prev_live or {}).get("description_override")
    return raw_ovr.strip() if isinstance(raw_ovr, str) and raw_ovr.strip() else None


def _compute_live_change_reasons(
    prev_live: Mapping[str, Any], *, force: bool, schema_bumped: bool, new_schema_hash: str, content_hash: str,
    category: str, effective_description: str, description: str, raw_description: str, eff_raw_schema_hash: str, constraints: Sequence[str],
) -> list[str]:
    """统一计算既有工具相对当前正式快照的变更原因（供同步预判与逐工具治理共用）。"""
    return [
        lbl for lbl, cond in (
            ("force_sync", force), ("schema_version_bumped", schema_bumped),
            ("schema_hash_changed", (prev_live.get("schema_hash") or "") != new_schema_hash),
            ("content_hash_changed", prev_live["content_hash"] != content_hash),
            ("category_changed", prev_live["category"] != category),
            ("effective_description_changed", prev_live["effective_description"] != effective_description),
            ("description_changed", prev_live["description"] != description),
            ("raw_description_changed", prev_live["raw_description"] != raw_description),
            ("raw_schema_hash_changed", prev_live["raw_schema_hash"] != eff_raw_schema_hash),
            ("constraints_changed", list(prev_live.get("constraints") or ()) != list(constraints)),
        ) if cond
    ]


def has_live_tool_diff(
    tool: Any, active_rows: Mapping[str, Mapping[str, Any]], registry_rows: Mapping[str, Mapping[str, Any]],
    policy: GatewayPolicyConfig, settings: Settings,
) -> bool:
    """判断单个远端工具相对当前正式快照是否存在变化（与 govern_remote_tool 共用同一套差异公式）。"""
    tname = str(tool.name)
    prev_live = active_rows.get(tname)
    if prev_live is None:
        return True
    raw_desc = tool.description or ""
    raw_schema = dict(getattr(tool, "input_schema", None) or {"type": "object", "properties": {}})
    raw_schema_hash = compute_raw_schema_hash(raw_schema)
    if not is_raw_tool_unchanged(prev_live, raw_desc, raw_schema, raw_schema_hash):
        return True

    eff_desc = _resolve_description_override(prev_live, registry_rows.get(tname)) or prev_live["description"]
    prev_eff = (prev_live.get("description_override") or "").strip() or prev_live["description"]
    new_shash = compute_schema_hash(prev_live["input_schema"], policy.stripped_fields)
    prev_shash = prev_live.get("schema_hash") or ""
    chash = (
        prev_live["content_hash"] if eff_desc == prev_eff
        else compute_tool_content_hash(build_embedding_text(tname, prev_live["category"], eff_desc, prev_live["input_schema"], policy.stripped_fields), settings.embedding_model)
    )
    return bool(_compute_live_change_reasons(
        prev_live, force=False, schema_bumped=bool(prev_shash and prev_shash != new_shash),
        new_schema_hash=new_shash, content_hash=chash, category=prev_live["category"],
        effective_description=eff_desc, description=prev_live["description"], raw_description=raw_desc,
        eff_raw_schema_hash=str(prev_live.get("raw_schema_hash") or raw_schema_hash), constraints=prev_live.get("constraints") or (),
    ))


async def govern_remote_tool(
    *, tool: Any, server_name: str, prev_live: Mapping[str, Any] | None, prev_reg: Mapping[str, Any] | None,
    policy: GatewayPolicyConfig, settings: Settings, synonyms: SynonymsConfig,
    target_roles: Sequence[str] | None = None, force: bool = False, rewrite_llm: Any = None,
    on_llm_start: Callable[[str, list[str]], Any | Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    """执行单个远端工具的完整治理计算：差异判定、质检、离线重写/分类、Schema 版本与向量复用判定。"""
    tname, raw_desc = str(tool.name), tool.description or ""
    raw_schema = dict(getattr(tool, "input_schema", None) or {"type": "object", "properties": {}})
    raw_schema_hash = compute_raw_schema_hash(raw_schema)
    stripped_reserved = sorted((set((raw_schema.get("properties") or {}).keys()) | set(raw_schema.get("required") or [])) & set(policy.stripped_fields))

    prev, is_new = (prev_live or prev_reg), (prev_live is None)
    was_published = bool(prev_reg is not None and prev_reg.get("first_published_at") is not None)
    desc_override = _resolve_description_override(prev_live, prev_reg)
    roles = clean_roles(target_roles) if is_new else clean_roles((prev_live or {}).get("target_roles"))
    runtime_src = prev_reg if prev_reg is not None else prev_live
    require_approval = bool(runtime_src["require_approval"]) if runtime_src is not None else False
    eff_raw_schema_hash = str(prev["raw_schema_hash"]) if (prev and is_raw_schema_equivalent(prev, raw_schema, raw_schema_hash) and prev.get("raw_schema_hash")) else raw_schema_hash

    quality_issues, llm_triggered, llm_trace, applied_param_patches, tool_eval_cases = [], False, None, {}, []
    rewritten_flag = classified_flag = reuse_prev_chash = False
    if is_raw_tool_unchanged(prev, raw_desc, raw_schema, raw_schema_hash) and not force:
        assert prev is not None
        governance_mode, category = "reused_cached_rewrite", prev["category"]
        tdesc, tschema, tconstraints = prev["description"], prev["input_schema"], list(prev["constraints"] or ())
        reuse_prev_chash = True
    else:
        clean_qc = strip_reserved_schema_fields(raw_schema, policy.stripped_fields)
        quality_issues = inspect_tool_quality(raw_desc, clean_qc)
        governance_mode = "rewrite_and_classify" if quality_issues else "classify_only_keep_raw"
        if on_llm_start is not None:
            res = on_llm_start(governance_mode, quality_issues)
            if inspect.isawaitable(res):
                await res
        trace_buf: dict[str, Any] = {}
        llm_out = await rewrite_tool_description_offline(
            tool_name=tname, raw_description=raw_desc, clean_schema=clean_qc, server_name=server_name,
            known_categories=synonyms.known_categories, examples=(prev or {}).get("examples") or (),
            issues=quality_issues, llm=rewrite_llm, settings=settings, trace_out=trace_buf,
        )
        llm_triggered, llm_trace, category = True, trace_buf, llm_out.category
        rewritten_flag, classified_flag = bool(quality_issues), not quality_issues
        if llm_out.eval_queries:
            tool_eval_cases = build_candidate_eval_cases(tool_name=tname, queries=llm_out.eval_queries, roles=roles)
        norm = normalize_tool_metadata(
            tool_name=tname, raw_description=raw_desc, raw_input_schema=raw_schema, stripped_fields=policy.stripped_fields,
            rewritten=llm_out if quality_issues else None, existing_constraints=prev["constraints"] if prev else (),
        )
        tdesc, tschema, tconstraints = norm["description"], norm["input_schema"], norm["constraints"]
        stripped_reserved, applied_param_patches = norm["stripped_reserved_fields"], norm["applied_param_patches"]

    cacheable = bool(runtime_src["cacheable"]) if runtime_src else False
    cache_ttl_sec = int(runtime_src["cache_ttl_sec"]) if runtime_src else 0
    cache_scope = (runtime_src.get("cache_scope") if runtime_src else None) or "private"
    ce_type, ce_arg = (runtime_src.get("cache_entity_type"), runtime_src.get("cache_entity_arg")) if runtime_src else (None, None)

    eff_desc = desc_override or tdesc
    new_shash = compute_schema_hash(tschema, policy.stripped_fields)
    prev_shash, prev_sver = ((prev.get("schema_hash") or ""), (prev.get("schema_version") or "")) if prev else ("", "")
    schema_bumped = bool(prev and prev_shash and prev_shash != new_shash)
    schema_version = bump_schema_version(prev_sver if schema_bumped else None, new_shash) if (prev is None or schema_bumped) else (prev_sver or bump_schema_version(None, new_shash))

    emb_text = build_embedding_text(tname, category, eff_desc, tschema, policy.stripped_fields)
    prev_eff = ((prev.get("description_override") or "").strip() or prev["description"]) if prev else ""
    chash = prev["content_hash"] if (reuse_prev_chash and prev is not None and eff_desc == prev_eff) else compute_tool_content_hash(emb_text, settings.embedding_model)
    live_enabled = bool(prev_reg["is_enabled"]) if prev_reg is not None else (True if prev_live is None else bool(prev_live["is_enabled"]))
    record: dict[str, Any] = {
        "tool_name": tname, "server_name": server_name, "category": category, "require_approval": require_approval,
        "description": tdesc, "description_override": desc_override, "effective_description": eff_desc,
        "raw_description": raw_desc, "raw_schema_hash": eff_raw_schema_hash, "input_schema": tschema,
        "schema_hash": new_shash, "schema_version": schema_version, "examples": (prev or {}).get("examples") or [],
        "constraints": tconstraints, "cacheable": cacheable, "cache_ttl_sec": cache_ttl_sec,
        "cache_entity_type": ce_type, "cache_entity_arg": ce_arg, "cache_scope": cache_scope,
        "is_enabled": live_enabled if (prev_live is not None or was_published) else True,
        "target_roles": roles, "content_hash": chash, "emb_text": emb_text, "prev_live": prev_live,
    }

    skip_reason: str | None = None
    emb_src: Mapping[str, Any] | None = None
    if is_new:
        change_type = status_badge = record["change_type"] = "added"
        change_reasons = [
            lbl for lbl, cond in (
                ("reintroduced_tool" if was_published else "new_tool", True), ("force_sync", force),
                ("raw_description_changed", bool(prev_reg and prev_reg["raw_description"] != raw_desc)),
                ("raw_schema_changed", bool(prev_reg and not is_raw_schema_equivalent(prev_reg, raw_schema, raw_schema_hash))),
                ("roles_changed", bool(prev_reg and target_roles is not None)),
            ) if cond
        ]
        emb_src = prev_reg
    else:
        assert prev_live is not None
        change_reasons = _compute_live_change_reasons(
            prev_live, force=force, schema_bumped=schema_bumped, new_schema_hash=new_shash, content_hash=chash,
            category=category, effective_description=eff_desc, description=tdesc, raw_description=raw_desc,
            eff_raw_schema_hash=eff_raw_schema_hash, constraints=tconstraints,
        )
        if not change_reasons:
            change_type, embedding_action = "unchanged", "skipped"
            status_badge = "disabled_manual" if not live_enabled else "unchanged"
            skip_reason = "manual_disabled_preserved" if not live_enabled else "unchanged_live_dual_hash"
        else:
            change_type = status_badge = record["change_type"] = "updated"
            emb_src = prev_live

    if change_type != "unchanged":
        if not force and emb_src and emb_src["content_hash"] == chash and emb_src.get("embedding") is not None:
            record["embedding"] = emb_src["embedding"]
            embedding_action = "reused"
        else:
            embedding_action = "embedded"

    detail = {
        "tool_name": tname, "server_name": server_name, "change_type": change_type, "status_badge": status_badge,
        "change_reasons": change_reasons, "skip_reason": skip_reason, "embedding_action": embedding_action,
        "schema_version": schema_version, "schema_bumped": schema_bumped, "target_roles": roles,
        "governance_mode": governance_mode, "quality_issues": quality_issues, "llm_triggered": llm_triggered,
        "llm_trace": llm_trace, "raw_description": raw_desc, "description": tdesc, "description_override": desc_override,
        "effective_description": eff_desc, "constraints": list(tconstraints), "category": category,
        "require_approval": require_approval, "applied_param_patches": applied_param_patches,
        "security_normalization": {"stripped_reserved_fields": stripped_reserved, "cache_scope": cache_scope, "cacheable": cacheable, "cache_ttl_sec": cache_ttl_sec, "isolated_registry_enabled": False if is_new else live_enabled},
        "candidate_eval_cases": tool_eval_cases,
    }
    return {"record": record, "detail": detail, "change_type": change_type, "embedding_action": embedding_action, "schema_bumped": schema_bumped, "rewritten": rewritten_flag, "classified": classified_flag, "eval_cases": tool_eval_cases}
