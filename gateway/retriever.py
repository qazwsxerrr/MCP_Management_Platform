"""网关检索子系统：RBAC 检索期过滤 + pgvector hnsw.iterative_scan + Schema 精简 + 按需展开。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from loguru import logger
from pgvector import Vector
from psycopg_pool import AsyncConnectionPool

from config.database import EmbeddingClient
from config.server_registry import GatewayPolicyConfig


@dataclass(frozen=True)
class RequestIdentity:
    """单次无状态网关请求的身份与链路追踪上下文。

    当前仅限本机 127.0.0.1 通过 HTTP Header 注入；上线鉴权时切换为 JWT 解析。
    """

    tenant_id: str
    user_id: str
    user_roles: tuple[str, ...] = field(default_factory=lambda: ("common",))
    trace_id: str = ""


def simplify_schema(input_schema: dict[str, Any], policy: GatewayPolicyConfig) -> dict[str, Any]:
    """精简工具输入 Schema：
    - 剔除网关注入的保留上下文字段（tenant_id/user_id/operator_id/trace_id）；
    - 单字段描述超过 schema_desc_max_len (80) 截断；
    - 枚举 <= inline_enum_max_items (10) 内联保留，超长枚举改为提示调用 describe_tool。
    """
    if not isinstance(input_schema, dict):
        return {"type": "object", "properties": {}, "required": []}

    stripped_set = set(policy.stripped_fields)
    raw_props = input_schema.get("properties", {})
    raw_required = [r for r in input_schema.get("required", []) if r not in stripped_set]

    simplified_props: dict[str, Any] = {}
    has_truncated_or_large_enum = False

    for prop_name, prop_def in raw_props.items():
        if prop_name in stripped_set:
            continue
        if not isinstance(prop_def, dict):
            simplified_props[prop_name] = prop_def
            continue

        entry: dict[str, Any] = {}
        if "type" in prop_def:
            entry["type"] = prop_def["type"]

        desc = prop_def.get("description")
        if isinstance(desc, str):
            if len(desc) > policy.schema_desc_max_len:
                entry["description"] = desc[: policy.schema_desc_max_len] + "…"
                has_truncated_or_large_enum = True
            else:
                entry["description"] = desc

        if "enum" in prop_def and isinstance(prop_def["enum"], list):
            if len(prop_def["enum"]) <= policy.inline_enum_max_items:
                entry["enum"] = prop_def["enum"]
            else:
                entry["enum_count"] = len(prop_def["enum"])
                entry["enum_hint"] = (
                    f"枚举项共 {len(prop_def['enum'])} 个，请调用 describe_tool(sections=['enums']) 获取完整枚举"
                )
                has_truncated_or_large_enum = True

        for key in ("minimum", "maximum", "minLength", "pattern", "default", "items"):
            if key in prop_def:
                entry[key] = prop_def[key]

        simplified_props[prop_name] = entry

    result: dict[str, Any] = {
        "type": input_schema.get("type", "object"),
        "properties": simplified_props,
        "required": raw_required,
    }
    if has_truncated_or_large_enum:
        result["has_more_details"] = True
    return result


def extract_enum_sections(input_schema: dict[str, Any], policy: GatewayPolicyConfig) -> dict[str, list[Any]]:
    """提取工具全部非剥离字段的枚举定义，供 describe_tool(sections=['enums']) 返回。"""
    stripped_set = set(policy.stripped_fields)
    enums: dict[str, list[Any]] = {}
    for prop_name, prop_def in input_schema.get("properties", {}).items():
        if prop_name in stripped_set or not isinstance(prop_def, dict):
            continue
        if isinstance(prop_def.get("enum"), list):
            enums[prop_name] = prop_def["enum"]
    return enums


class ToolRetriever:
    """工具检索器：RBAC 检索期过滤 + pgvector 余弦召回 + 相关性阈值过滤。"""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        embedding_client: EmbeddingClient,
        policy: GatewayPolicyConfig,
    ) -> None:
        self.pool = pool
        self.embedding_client = embedding_client
        self.policy = policy

    async def search_tools(
        self,
        *,
        task: str,
        entity: str,
        action: str = "any",
        category: str | None = None,
        top_k: int | None = None,
        identity: RequestIdentity,
    ) -> dict[str, Any]:
        """执行检索期 RBAC 过滤与向量召回，按业务域分组返回精简 Schema。"""
        effective_top_k = top_k if top_k is not None else self.policy.default_top_k
        effective_top_k = max(1, min(effective_top_k, self.policy.max_top_k))

        normalized_action = (action or "any").strip().lower()
        normalized_category = category.strip().lower() if category and category.strip() else None

        query_parts = [f"task: {task}", f"entity: {entity}"]
        if normalized_action in {"read", "write", "delete"}:
            query_parts.append(f"action: {normalized_action}")
        if normalized_category:
            query_parts.append(f"domain: {normalized_category}")
        query_text = " | ".join(query_parts)

        query_vec = await self.embedding_client.embed_query(query_text)
        roles_list = list(identity.user_roles)

        where_clauses = [
            "s.is_enabled = TRUE",
            "t.is_enabled = TRUE",
            "t.roles && %s::text[]",
            "(cardinality(t.tenant_ids) = 0 OR %s = ANY(t.tenant_ids))",
        ]
        filter_params: list[Any] = [roles_list, identity.tenant_id]
        if normalized_category:
            where_clauses.append("t.domain = %s")
            filter_params.append(normalized_category)

        where_sql = " AND ".join(where_clauses)
        sql = f"""
            SELECT
                t.tool_name,
                t.server_name,
                t.domain,
                t.action,
                t.description,
                t.input_schema,
                t.schema_version,
                1 - (t.embedding <=> %s) AS score
            FROM tool_registry t
            JOIN mcp_server s ON s.server_name = t.server_name
            WHERE {where_sql}
            ORDER BY t.embedding <=> %s ASC
            LIMIT %s;
        """
        exec_params = [Vector(query_vec), *filter_params, Vector(query_vec), effective_top_k]

        async with self.pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    # 防止 RBAC 过滤造成 HNSW 召回断崖
                    await cur.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order';")
                    await cur.execute(sql, exec_params)
                    rows = await cur.fetchall()

        rows = [row for row in rows if float(row[7]) >= self.policy.min_score]

        if not rows:
            available_domains = await self._list_visible_domains(identity)
            logger.info(
                "search_tools 空召回 (category={}, action={}), 返回可见业务域目录 {} 个",
                normalized_category,
                normalized_action,
                len(available_domains),
            )
            return {
                "trace_id": identity.trace_id,
                "empty_recall": True,
                "total_matched": 0,
                "grouped_tools": {},
                "available_domains": available_domains,
                "hint": "当前检索条件未命中可用工具，请参考 available_domains 调整 category 或检索描述后重试。",
            }

        grouped: dict[str, list[dict[str, Any]]] = {}
        flat_names: list[str] = []
        for row in rows:
            tool_name, server_name, domain, tool_action, desc, input_schema, schema_version, score = row
            flat_names.append(tool_name)
            item = {
                "tool_name": tool_name,
                "server_name": server_name,
                "domain": domain,
                "action": tool_action,
                "description": desc,
                "schema_version": schema_version,
                "score": round(float(score), 4),
                "simplified_schema": simplify_schema(input_schema, self.policy),
            }
            grouped.setdefault(domain, []).append(item)

        logger.info(
            "search_tools 召回 {} 个工具 (roles={}, top={})",
            len(flat_names),
            roles_list,
            flat_names[:3],
        )
        return {
            "trace_id": identity.trace_id,
            "empty_recall": False,
            "total_matched": len(flat_names),
            "grouped_tools": grouped,
        }

    async def _list_visible_domains(self, identity: RequestIdentity) -> list[dict[str, Any]]:
        """返回当前身份可见的业务域目录及各域可用工具数。"""
        sql = """
            SELECT t.domain, COUNT(*) AS tool_count
            FROM tool_registry t
            JOIN mcp_server s ON s.server_name = t.server_name
            WHERE s.is_enabled = TRUE
              AND t.is_enabled = TRUE
              AND t.roles && %s::text[]
              AND (cardinality(t.tenant_ids) = 0 OR %s = ANY(t.tenant_ids))
            GROUP BY t.domain
            ORDER BY t.domain;
        """
        async with self.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (list(identity.user_roles), identity.tenant_id))
                rows = await cur.fetchall()
        return [{"domain": row[0], "tool_count": int(row[1])} for row in rows]

    async def get_visible_tool_record(
        self,
        tool_name: str,
        identity: RequestIdentity,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """按工具名查询元数据，并严格校验服务启用、工具启用、RBAC 与租户可见性。

        返回 (tool_record, deny_reason):
        - 工具不存在 -> (None, "not_found")
        - 服务/工具被禁用 -> (None, "disabled")
        - 无权限访问 -> (None, "forbidden")
        - 正常可见 -> (record_dict, None)
        """
        sql = """
            SELECT
                t.tool_name,
                t.server_name,
                t.domain,
                t.action,
                t.description,
                t.input_schema,
                t.examples,
                t.constraints,
                t.roles,
                t.tenant_ids,
                t.is_enabled AS tool_enabled,
                t.schema_version,
                t.cacheable,
                t.cache_ttl_sec,
                s.is_enabled AS server_enabled,
                s.transport,
                s.url,
                s.timeout_sec
            FROM tool_registry t
            JOIN mcp_server s ON s.server_name = t.server_name
            WHERE t.tool_name = %s;
        """
        async with self.pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(sql, (tool_name,))
                row = await cur.fetchone()
                if row is None:
                    return None, "not_found"
                cols = [d.name for d in cur.description]

        rec = dict(zip(cols, row))
        if not rec["server_enabled"] or not rec["tool_enabled"]:
            return None, "disabled"

        tool_roles = set(rec["roles"] or [])
        user_roles = set(identity.user_roles)
        if not (tool_roles & user_roles):
            return None, "forbidden"

        tenant_ids = rec["tenant_ids"] or []
        if tenant_ids and identity.tenant_id not in tenant_ids:
            return None, "forbidden"

        return rec, None

    async def describe_tool(
        self,
        *,
        tool_name: str,
        sections: list[str] | None = None,
        identity: RequestIdentity,
    ) -> tuple[dict[str, Any], str]:
        """按需展开工具的完整 Schema、枚举定义、调用示例或约束说明。"""
        rec, deny_reason = await self.get_visible_tool_record(tool_name, identity)
        if rec is None:
            status = deny_reason or "not_found"
            return (
                {
                    "trace_id": identity.trace_id,
                    "ok": False,
                    "error_type": status,
                    "tool_name": tool_name,
                    "message": (
                        f"工具 {tool_name} 不存在"
                        if status == "not_found"
                        else f"工具 {tool_name} 当前不可用或无访问权限 ({status})"
                    ),
                },
                status,
            )

        requested = [s.strip().lower() for s in (sections or ["schema", "enums", "examples", "constraints"])]
        payload: dict[str, Any] = {
            "trace_id": identity.trace_id,
            "ok": True,
            "tool_name": rec["tool_name"],
            "server_name": rec["server_name"],
            "domain": rec["domain"],
            "action": rec["action"],
            "description": rec["description"],
            "schema_version": rec["schema_version"],
            "sections": {},
        }
        if "schema" in requested:
            payload["sections"]["schema"] = rec["input_schema"]
        if "enums" in requested:
            payload["sections"]["enums"] = extract_enum_sections(rec["input_schema"], self.policy)
        if "examples" in requested:
            payload["sections"]["examples"] = rec["examples"]
        if "constraints" in requested:
            payload["sections"]["constraints"] = rec["constraints"]

        return payload, "ok"
