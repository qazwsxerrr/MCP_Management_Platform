"""控制面发布与回滚：候选快照原子放行至正式注册表、权限对账与秒级无损回滚。"""

from __future__ import annotations

from typing import Any

import redis.asyncio as aioredis
from psycopg_pool import AsyncConnectionPool

from backend.control.registry import managed_control_deps
from backend.control.snapshot import REG_COLS, prune_old_snapshots
from backend.core.database import (
    bump_perm_version,
    bump_registry_version,
    get_prev_index_version,
    set_active_index_version,
)

_PROMOTE_REG_SQL = (
    f"INSERT INTO tool_registry ({', '.join(REG_COLS)}, updated_at) "
    f"SELECT {', '.join(REG_COLS)}, NOW() "
    f"FROM tool_index_snapshot WHERE index_version = %s "
    f"ON CONFLICT (tool_name) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in REG_COLS[1:])
    + ", updated_at = NOW();"
)


async def _apply_snapshot_to_registry(
    pool: AsyncConnectionPool, *, target_version: str
) -> tuple[int, list[str], int, int]:
    """在单事务内直接由 PG 将目标快照原子同步到 tool_registry，并对账该版本精确角色 policy。"""
    async with pool.connection() as conn:
        meta_rows = await (
            await conn.execute(
                "SELECT tool_name, is_enabled, change_type FROM tool_index_snapshot WHERE index_version = %s;",
                (target_version,),
            )
        ).fetchall()
        if not meta_rows:
            raise ValueError(f"tool_index_snapshot 中不存在版本: {target_version}")

        enabled_names = [r["tool_name"] for r in meta_rows if bool(r["is_enabled"])]
        newly_enabled = [r["tool_name"] for r in meta_rows if r["change_type"] == "added" and bool(r["is_enabled"])]
        async with conn.transaction():
            await conn.execute(_PROMOTE_REG_SQL, (target_version,))
            del_cur = await conn.execute(
                "DELETE FROM policy p "
                "WHERE p.subject_type = 'role' AND p.effect = 'allow' "
                "AND p.tool_name <> '*' AND p.tool_name NOT LIKE '%%:*' "
                "AND NOT EXISTS ("
                "SELECT 1 FROM tool_index_snapshot s "
                "WHERE s.index_version = %s AND s.tool_name = p.tool_name AND p.subject_id = ANY(s.target_roles)"
                ");",
                (target_version,),
            )
            ins_cur = await conn.execute(
                "INSERT INTO policy (subject_type, subject_id, tool_name, effect, updated_at) "
                "SELECT 'role', role_id, s.tool_name, 'allow', NOW() "
                "FROM tool_index_snapshot s, UNNEST(s.target_roles) AS role_id "
                "WHERE s.index_version = %s AND s.is_enabled = TRUE AND role_id <> 'admin' "
                "ON CONFLICT (subject_type, subject_id, tool_name) DO UPDATE "
                "SET effect = 'allow', updated_at = NOW() WHERE policy.effect <> 'allow';",
                (target_version,),
            )
            if enabled_names:
                await conn.execute(
                    "UPDATE tool_registry SET is_enabled = FALSE, updated_at = NOW() "
                    "WHERE is_enabled = TRUE AND NOT (tool_name = ANY(%s::text[]));",
                    (enabled_names,),
                )
            else:
                await conn.execute("UPDATE tool_registry SET is_enabled = FALSE, updated_at = NOW() WHERE is_enabled = TRUE;")
        return len(meta_rows), newly_enabled, int(ins_cur.rowcount or 0), int(del_cur.rowcount or 0)


async def promote_index_version(
    target_version: str,
    *,
    keep_recent_versions: int = 5,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """⑤ 原子放行影子版本到数据面：同步 tool_registry + 对账 policy + 切版本指针 + 递增版本号。"""
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        total, newly_enabled, pol_upserted, pol_deleted = await _apply_snapshot_to_registry(
            eff_pool, target_version=target_version
        )
        prev_ver, new_ver = await set_active_index_version(eff_redis, target_version, record_previous=True)
        reg_ver = await bump_registry_version(eff_redis)
        perm_ver = await bump_perm_version(eff_redis) if (pol_upserted + pol_deleted) > 0 else None
        pruned = await prune_old_snapshots(eff_pool, protected=[new_ver, prev_ver or ""], keep_recent=keep_recent_versions)
        return {
            "previous_version": prev_ver,
            "active_index_version": new_ver,
            "promoted_tools": total,
            "newly_enabled_tools": newly_enabled,
            "policies_upserted": pol_upserted,
            "policies_deleted": pol_deleted,
            "registry_version": reg_ver,
            "perm_version": perm_ver,
            "pruned_old_versions": pruned,
        }


async def rollback_index_version(
    target_version: str | None = None,
    *,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """秒级无损回滚到指定（或上一）历史版本：零重算 Embedding，完整还原向量/描述/Schema/policy。"""
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        resolved = (target_version or "").strip() or (await get_prev_index_version(eff_redis) or "")
        if not resolved:
            raise ValueError("未指定回滚目标版本，且 Redis 中无 mcp:prev_index_version 记录")
        total, _, pol_upserted, pol_deleted = await _apply_snapshot_to_registry(eff_pool, target_version=resolved)
        prev_ver, new_ver = await set_active_index_version(eff_redis, resolved, record_previous=True)
        reg_ver = await bump_registry_version(eff_redis)
        perm_ver = await bump_perm_version(eff_redis) if (pol_upserted + pol_deleted) > 0 else None
        return {
            "rolled_back_from": prev_ver,
            "active_index_version": new_ver,
            "restored_tools": total,
            "policies_upserted": pol_upserted,
            "policies_deleted": pol_deleted,
            "registry_version": reg_ver,
            "perm_version": perm_ver,
        }
