"""网关检索子系统：检索期过滤 + pgvector hnsw.iterative_scan + Schema 精简 + 按需展开。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from langchain_openai import OpenAIEmbeddings
from loguru import logger
from pgvector import Vector
from psycopg_pool import AsyncConnectionPool

from config.server_registry import GatewayPolicyConfig

ActionFilter = Literal["read", "write", "delete", "any"]
DescribeSection = Literal["schema", "enums", "examples", "constraints"]
DEFAULT_DESCRIBE_SECTIONS: tuple[str, ...] = get_args(DescribeSection)

_COMPLEX_SCHEMA_KEYS = ("properties", "$ref", "$dynamicRef", "oneOf", "anyOf", "allOf", "if")
_PASSTHROUGH_SCHEMA_KEYS = (
    "minimum", "maximum", "minLength", "maxLength", "minItems", "maxItems", "pattern", "default", "items",
)


@dataclass(frozen=True)
class RequestIdentity:
    """单次无状态网关请求的身份与链路追踪上下文。"""

    tenant_id: str
    user_id: str
    user_roles: tuple[str, ...] = field(default_factory=lambda: ("common",))
    trace_id: str = ""


def simplify_schema(input_schema: dict[str, Any], policy: GatewayPolicyConfig) -> dict[str, Any]:
    """精简工具输入 Schema：剔除保留上下文字段、截断长描述、折叠超长枚举与复杂嵌套。"""
    if not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}, "required": []}

    stripped_set = set(policy.stripped_fields)
    simplified_props: dict[str, Any] = {}
    has_more = bool(input_schema.get("$defs") or input_schema.get("definitions"))

    for prop_name, prop_def in input_schema.get("properties", {}).items():
        if prop_name in stripped_set:
            continue
        if not isinstance(prop_def, dict):
            simplified_props[prop_name] = prop_def
            continue

        entry: dict[str, Any] = {}
        if any(k in prop_def for k in _COMPLEX_SCHEMA_KEYS):
            entry["schema_hint"] = "调用 describe_tool(sections=['schema']) 获取完整嵌套或引用定义"
            has_more = True
        if "type" in prop_def:
            entry["type"] = prop_def["type"]

        desc = prop_def.get("description")
        if isinstance(desc, str):
            if len(desc) > policy.schema_desc_max_len:
                entry["description"] = desc[: policy.schema_desc_max_len] + "…"
                has_more = True
            else:
                entry["description"] = desc

        enum_vals = prop_def.get("enum")
        if isinstance(enum_vals, list):
            if len(enum_vals) <= policy.inline_enum_max_items:
                entry["enum"] = enum_vals
            else:
                entry["enum_count"] = len(enum_vals)
                entry["enum_hint"] = f"枚举项共 {len(enum_vals)} 个，请调用 describe_tool(sections=['enums']) 获取完整枚举"
                has_more = True

        for key in _PASSTHROUGH_SCHEMA_KEYS:
            if key in prop_def:
                entry[key] = prop_def[key]
        simplified_props[prop_name] = entry

    result: dict[str, Any] = {
        "type": input_schema.get("type", "object"),
        "properties": simplified_props,
        "required": [r for r in input_schema.get("required", []) if r not in stripped_set],
    }
    if has_more:
        result["has_more_details"] = True
    return result


def extract_enum_sections(input_schema: dict[str, Any], policy: GatewayPolicyConfig) -> dict[str, list[Any]]:
    """提取全部非剥离字段的枚举定义，供 describe_tool(sections=['enums']) 返回。"""
    stripped_set = set(policy.stripped_fields)
    return {
        name: prop_def["enum"]
        for name, prop_def in input_schema.get("properties", {}).items()
        if name not in stripped_set and isinstance(prop_def, dict) and isinstance(prop_def.get("enum"), list)
    }


class ToolRetriever:
    """工具检索器：检索期权限过滤 + pgvector 余弦召回 + 相关性阈值过滤。"""

    def __init__(self, pool: AsyncConnectionPool, embeddings: OpenAIEmbeddings, policy: GatewayPolicyConfig) -> None:
        self.pool = pool
        self.embeddings = embeddings
        self.policy = policy

    async def search_tools(
        self,
        *,
        task: str,
        entity: str,
        action: ActionFilter = "any",
        category: str | None = None,
        top_k: int | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        """执行检索期权限过滤与向量召回，按业务域分组返回精简 Schema。"""
        limit = max(1, min(top_k if top_k is not None else self.policy.default_top_k, self.policy.max_top_k))
        norm_action = (action or "any").strip().lower()
        norm_cat = category.strip().lower() if category and category.strip() else None

        query_parts = [f"task: {task}", f"entity: {entity}"]
        if norm_action in {"read", "write", "delete"}:
            query_parts.append(f"action: {norm_action}")
        if norm_cat:
            query_parts.append(f"domain: {norm_cat}")
        query_vec = Vector(await self.embeddings.aembed_query(" | ".join(query_parts)))

        where_clauses = [
            "s.is_enabled = TRUE",
            "t.is_enabled = TRUE",
            "t.roles && %s::text[]",
            "(cardinality(t.tenant_ids) = 0 OR %s = ANY(t.tenant_ids))",
        ]
        filter_params: list[Any] = [list(identity.user_roles), identity.tenant_id]
        if norm_cat:
            where_clauses.append("t.domain = %s")
            filter_params.append(norm_cat)

        sql = f"""
            SELECT t.tool_name, t.server_name, t.domain, t.action, t.description,
                   t.input_schema, t.schema_version, 1 - (t.embedding <=> %s) AS score
            FROM tool_registry t
            JOIN mcp_server s ON s.server_name = t.server_name
            WHERE {' AND '.join(where_clauses)}
            ORDER BY t.embedding <=> %s ASC
            LIMIT %s;
        """
        async with self.pool.connection() as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order';")
                rows = await (await conn.execute(sql, [query_vec, *filter_params, query_vec, limit])).fetchall()

        rows = [r for r in rows if float(r["score"]) >= self.policy.min_score]
        if not rows:
            domains = await self._list_visible_domains(identity)
            logger.info("search_tools 空召回 (category={}, action={}), 可见域 {} 个", norm_cat, norm_action, len(domains))
            return {
                "trace_id": identity.trace_id,
                "empty_recall": True,
                "total_matched": 0,
                "grouped_tools": {},
                "available_domains": domains,
                "hint": "当前检索条件未命中可用工具，请参考 available_domains 调整 category 或检索描述后重试。",
            }

        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            grouped.setdefault(row["domain"], []).append({
                "tool_name": row["tool_name"],
                "server_name": row["server_name"],
                "domain": row["domain"],
                "action": row["action"],
                "description": row["description"],
                "schema_version": row["schema_version"],
                "score": round(float(row["score"]), 4),
                "simplified_schema": simplify_schema(row["input_schema"], self.policy),
            })

        logger.info("search_tools 召回 {} 个工具 (roles={}, top={})", len(rows), list(identity.user_roles), [r["tool_name"] for r in rows[:3]])
        return {"trace_id": identity.trace_id, "empty_recall": False, "total_matched": len(rows), "grouped_tools": grouped}

    async def _list_visible_domains(self, identity: RequestIdentity) -> list[dict[str, Any]]:
        sql = """
            SELECT t.domain, COUNT(*)::int AS tool_count
            FROM tool_registry t
            JOIN mcp_server s ON s.server_name = t.server_name
            WHERE s.is_enabled = TRUE AND t.is_enabled = TRUE
              AND t.roles && %s::text[]
              AND (cardinality(t.tenant_ids) = 0 OR %s = ANY(t.tenant_ids))
            GROUP BY t.domain ORDER BY t.domain;
        """
        async with self.pool.connection() as conn:
            return list(await (await conn.execute(sql, (list(identity.user_roles), identity.tenant_id))).fetchall())

    async def get_visible_tool_record(self, tool_name: str, identity: RequestIdentity) -> tuple[dict[str, Any] | None, str | None]:
        """按工具名查询元数据，并严格校验服务启用、工具启用与角色/租户可见性。"""
        sql = """
            SELECT t.tool_name, t.server_name, t.domain, t.action, t.description,
                   t.input_schema, t.examples, t.constraints, t.roles, t.tenant_ids,
                   t.is_enabled AS tool_enabled, t.schema_version, t.cacheable, t.cache_ttl_sec,
                   s.is_enabled AS server_enabled, s.transport, s.url, s.timeout_sec
            FROM tool_registry t
            JOIN mcp_server s ON s.server_name = t.server_name
            WHERE t.tool_name = %s;
        """
        async with self.pool.connection() as conn:
            rec = await (await conn.execute(sql, (tool_name,))).fetchone()
        if rec is None:
            return None, "not_found"
        if not rec["server_enabled"] or not rec["tool_enabled"]:
            return None, "disabled"
        if not (set(rec["roles"] or []) & set(identity.user_roles)):
            return None, "forbidden"
        if rec["tenant_ids"] and identity.tenant_id not in rec["tenant_ids"]:
            return None, "forbidden"
        return rec, None

    async def describe_tool(
        self,
        *,
        tool_name: str,
        sections: list[DescribeSection] | None = None,
        identity: RequestIdentity,
    ) -> tuple[dict[str, Any], str]:
        """按需展开工具的完整 Schema、枚举定义、调用示例或约束说明。"""
        rec, deny_reason = await self.get_visible_tool_record(tool_name, identity)
        if rec is None:
            status = deny_reason or "not_found"
            msg = f"工具 {tool_name} 不存在" if status == "not_found" else f"工具 {tool_name} 当前不可用或无访问权限 ({status})"
            return {"trace_id": identity.trace_id, "ok": False, "error_type": status, "tool_name": tool_name, "message": msg}, status

        requested = {s.strip().lower() for s in (sections or DEFAULT_DESCRIBE_SECTIONS)}
        section_builders = {
            "schema": lambda: rec["input_schema"],
            "enums": lambda: extract_enum_sections(rec["input_schema"], self.policy),
            "examples": lambda: rec["examples"],
            "constraints": lambda: rec["constraints"],
        }
        return {
            "trace_id": identity.trace_id,
            "ok": True,
            "tool_name": rec["tool_name"],
            "server_name": rec["server_name"],
            "domain": rec["domain"],
            "action": rec["action"],
            "description": rec["description"],
            "schema_version": rec["schema_version"],
            "sections": {k: fn() for k, fn in section_builders.items() if k in requested},
        }, "ok"
