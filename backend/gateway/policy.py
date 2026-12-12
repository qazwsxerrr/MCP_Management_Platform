"""权限策略引擎：policy 表工具可见性合并、visible_tools_hash 与 Redis 变更广播失效。"""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import redis.asyncio as aioredis
from cachetools import TTLCache
from loguru import logger
from psycopg_pool import AsyncConnectionPool

from backend.core.database import (
    POLICY_CHANGED_CHANNEL,
    RUNTIME_CHANGED_CHANNEL,
    RuntimeVersionState,
    get_runtime_state,
)


@dataclass(frozen=True)
class EffectivePermissions:
    """单个请求身份在当前策略版本下生效的可见工具集。"""

    visible_tools: frozenset[str]
    visible_tools_hash: str
    perm_version: str


def _matches_tool(pattern: str, tool_name: str, category: str) -> bool:
    if pattern == "*" or pattern == tool_name:
        return True
    if pattern.endswith(":*"):
        return category == pattern[:-2]
    return False


def evaluate_effective_permissions(
    enabled_tools: Mapping[str, str],
    policies: Sequence[Mapping[str, Any]],
    *,
    user_id: str,
    roles: Sequence[str],
    perm_version: str = "0",
) -> EffectivePermissions:
    """按 platform -> role -> user 顺序计算可见工具集（同级冲突 deny 优先）。"""
    role_set = {r.strip() for r in roles if r and r.strip()}
    platform_rows: list[Mapping[str, Any]] = []
    role_rows: list[Mapping[str, Any]] = []
    user_rows: list[Mapping[str, Any]] = []

    for row in policies:
        stype = str(row["subject_type"])
        sid = str(row["subject_id"])
        if stype == "platform" and sid == "*":
            platform_rows.append(row)
        elif stype == "role" and sid in role_set:
            role_rows.append(row)
        elif stype == "user" and sid == user_id:
            user_rows.append(row)

    visible: set[str] = set()
    for tool_name, category in enabled_tools.items():
        p_matched = [r for r in platform_rows if _matches_tool(str(r["tool_name"]), tool_name, category)]
        if any(r["effect"] == "deny" for r in p_matched):
            continue

        r_matched = [r for r in role_rows if _matches_tool(str(r["tool_name"]), tool_name, category)]
        u_matched = [r for r in user_rows if _matches_tool(str(r["tool_name"]), tool_name, category)]

        role_allowed = (
            False
            if any(r["effect"] == "deny" for r in r_matched)
            else any(r["effect"] == "allow" for r in r_matched)
        )
        if any(r["effect"] == "deny" for r in u_matched):
            is_allowed = False
        elif any(r["effect"] == "allow" for r in u_matched):
            is_allowed = True
        else:
            is_allowed = role_allowed

        if is_allowed:
            visible.add(tool_name)

    visible_frozen = frozenset(visible)
    digest = hashlib.sha256(",".join(sorted(visible_frozen)).encode("utf-8")).hexdigest()[:16]
    return EffectivePermissions(
        visible_tools=visible_frozen,
        visible_tools_hash=digest,
        perm_version=perm_version,
    )


class PolicyEngine:
    """负责加载正式工具集合与 policy 表、缓存可见工具集并监听 Redis 策略/运行时失效广播。"""

    def __init__(
        self,
        pool: AsyncConnectionPool,
        redis_client: aioredis.Redis,
        *,
        cache_ttl_sec: float = 5.0,
    ) -> None:
        self.pool = pool
        self.redis = redis_client
        self._cache: TTLCache[tuple[str, str, str, str, str, tuple[str, ...]], EffectivePermissions] = TTLCache(
            maxsize=512, ttl=cache_ttl_sec
        )
        self._pubsub_task: asyncio.Task[None] | None = None

    def invalidate_local_cache(self) -> None:
        self._cache.clear()

    async def start_invalidation_listener(
        self,
        *,
        on_runtime_changed: Callable[[], None] | None = None,
    ) -> None:
        """启动 Redis Pub/Sub 监听，收到权限或运行时版本变更广播后立即清空本地缓存。"""
        if self._pubsub_task is not None and not self._pubsub_task.done():
            return

        async def _listen() -> None:
            pubsub = self.redis.pubsub()
            await pubsub.subscribe(POLICY_CHANGED_CHANNEL, RUNTIME_CHANGED_CHANNEL)
            try:
                async for msg in pubsub.listen():
                    if msg.get("type") == "message":
                        self.invalidate_local_cache()
                        if on_runtime_changed is not None:
                            on_runtime_changed()
                        logger.info(
                            "收到变更广播 (channel={}, payload={})，已清空本地策略/元数据缓存",
                            msg.get("channel"),
                            msg.get("data"),
                        )
            except asyncio.CancelledError:
                raise
            finally:
                await pubsub.unsubscribe(POLICY_CHANGED_CHANNEL, RUNTIME_CHANGED_CHANNEL)
                await pubsub.aclose()

        self._pubsub_task = asyncio.create_task(_listen(), name="policy-invalidation-listener")

    async def stop_invalidation_listener(self) -> None:
        if self._pubsub_task is None:
            return
        self._pubsub_task.cancel()
        try:
            await self._pubsub_task
        except asyncio.CancelledError:
            pass
        self._pubsub_task = None

    async def resolve_permissions(
        self,
        *,
        user_id: str,
        roles: Sequence[str],
        tenant_id: str | None = None,
        runtime_state: RuntimeVersionState | None = None,
    ) -> EffectivePermissions:
        """按当前正式版本 + registry_version + perm_version + tenant_id 解析并缓存身份生效权限。"""
        sorted_roles = tuple(sorted({r.strip() for r in roles if r and r.strip()}))
        eff_tenant = (tenant_id or "").strip()
        state = runtime_state or await get_runtime_state(self.pool, self.redis)
        registry_version = str(state.registry_version)
        perm_version = str(state.perm_version)
        cache_key = (
            state.active_index_version,
            registry_version,
            perm_version,
            eff_tenant,
            user_id,
            sorted_roles,
        )

        cached = self._cache.get(cache_key)
        if cached is not None:
            return cached

        if eff_tenant:
            tools_sql = """
                SELECT s_idx.tool_name, s_idx.category
                FROM tool_index_snapshot s_idx
                JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                JOIN mcp_server s ON s.server_name = t.server_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND t.is_published = TRUE
                  AND t.is_enabled = TRUE
                  AND s.is_enabled = TRUE
                  AND (cardinality(t.tenant_ids) = 0 OR %s = ANY(t.tenant_ids));
            """
            tools_params: tuple[Any, ...] = (state.active_index_version, eff_tenant)
        else:
            tools_sql = """
                SELECT s_idx.tool_name, s_idx.category
                FROM tool_index_snapshot s_idx
                JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                JOIN mcp_server s ON s.server_name = t.server_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND t.is_published = TRUE
                  AND t.is_enabled = TRUE
                  AND s.is_enabled = TRUE;
            """
            tools_params = (state.active_index_version,)
        policy_sql = """
            SELECT subject_type, subject_id, tool_name, effect
            FROM policy
            WHERE (subject_type = 'platform' AND subject_id = '*')
               OR (subject_type = 'role' AND subject_id = ANY(%s::text[]))
               OR (subject_type = 'user' AND subject_id = %s);
        """
        async with self.pool.connection() as conn:
            tool_rows = await (await conn.execute(tools_sql, tools_params)).fetchall()
            policy_rows = await (await conn.execute(policy_sql, (list(sorted_roles), user_id))).fetchall()

        enabled_tools = {r["tool_name"]: r["category"] for r in tool_rows}
        effective = evaluate_effective_permissions(
            enabled_tools,
            policy_rows,
            user_id=user_id,
            roles=sorted_roles,
            perm_version=perm_version,
        )
        self._cache[cache_key] = effective
        return effective

    async def resolve_permissions_for_snapshot(
        self,
        *,
        index_version: str,
        user_id: str,
        roles: Sequence[str],
        tenant_id: str | None = None,
    ) -> EffectivePermissions:
        """在影子版本中隔离计算可见工具集：仅对尚未正式发布的新工具叠加 target_roles，已发布工具严格遵循最新运行配置与 policy。"""
        sorted_roles = tuple(sorted({r.strip() for r in roles if r and r.strip()}))
        eff_tenant = (tenant_id or "").strip()
        if eff_tenant:
            snapshot_sql = """
                SELECT s_idx.tool_name, s_idx.category, s_idx.change_type, s_idx.target_roles,
                       (t.first_published_at IS NOT NULL) AS live_published
                FROM tool_index_snapshot s_idx
                JOIN mcp_server ms ON ms.server_name = s_idx.server_name
                LEFT JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND ms.is_enabled = TRUE
                  AND (
                      (t.first_published_at IS NOT NULL AND t.is_enabled = TRUE)
                      OR (t.first_published_at IS NULL AND s_idx.is_enabled = TRUE)
                  )
                  AND (t.tenant_ids IS NULL OR cardinality(t.tenant_ids) = 0 OR %s = ANY(t.tenant_ids));
            """
            snap_params: tuple[Any, ...] = (index_version, eff_tenant)
        else:
            snapshot_sql = """
                SELECT s_idx.tool_name, s_idx.category, s_idx.change_type, s_idx.target_roles,
                       (t.first_published_at IS NOT NULL) AS live_published
                FROM tool_index_snapshot s_idx
                JOIN mcp_server ms ON ms.server_name = s_idx.server_name
                LEFT JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                WHERE s_idx.index_version = %s
                  AND s_idx.change_type <> 'disabled'
                  AND ms.is_enabled = TRUE
                  AND (
                      (t.first_published_at IS NOT NULL AND t.is_enabled = TRUE)
                      OR (t.first_published_at IS NULL AND s_idx.is_enabled = TRUE)
                  );
            """
            snap_params = (index_version,)
        policy_sql = """
            SELECT subject_type, subject_id, tool_name, effect
            FROM policy
            WHERE (subject_type = 'platform' AND subject_id = '*')
               OR (subject_type = 'role' AND subject_id = ANY(%s::text[]))
               OR (subject_type = 'user' AND subject_id = %s);
        """
        async with self.pool.connection() as conn:
            snap_rows = await (await conn.execute(snapshot_sql, snap_params)).fetchall()
            policy_rows = await (await conn.execute(policy_sql, (list(sorted_roles), user_id))).fetchall()

        enabled_tools: dict[str, str] = {}
        effective_policies: list[Mapping[str, Any]] = list(policy_rows)
        for row in snap_rows:
            tname = str(row["tool_name"])
            enabled_tools[tname] = str(row["category"])
            if not bool(row["live_published"]):
                for target_role in row.get("target_roles") or ():
                    role_name = str(target_role).strip()
                    if role_name:
                        effective_policies.append({
                            "subject_type": "role",
                            "subject_id": role_name,
                            "tool_name": tname,
                            "effect": "allow",
                        })

        return evaluate_effective_permissions(
            enabled_tools,
            effective_policies,
            user_id=user_id,
            roles=sorted_roles,
            perm_version=f"shadow:{index_version}",
        )
