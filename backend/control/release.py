"""控制面统一正式提交机制（发布与回滚共用单事务边界，供后续 04 Release 批次与门禁直接复用）。

核心不变式（03 文档）：
1. 单 PostgreSQL 事务内 `FOR UPDATE` 锁定 `gateway_runtime_state`，串行完成版本校验、并发冲突检测、
   重复提交拦截、正式定义与正式成员更新、新工具首次授权/回滚移除清理、活动/上一版本切换及单调版本递增；
2. 严禁覆写已发布工具的最新运行配置（`is_enabled`、`require_approval`、`cacheable`、`cache_ttl_sec`、
   `cache_entity_*`、`cache_scope`、`tenant_ids`）与既有工具的 `policy` 权限记录；
3. PostgreSQL 事务提交成功后，才更新 Redis 版本副本并发送变更广播；若 PG 已提交而 Redis 失败，
   显式抛出 `PostCommitSyncError` 并附带已提交结果，恢复后仅需调用 `resync_runtime_state_to_redis` 补同步。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any, Literal

import redis.asyncio as aioredis
from loguru import logger
from psycopg_pool import AsyncConnectionPool

from backend.control.registry import managed_control_deps
from backend.control.release_store import resolve_and_verify_release_in_tx
from backend.control.snapshot import REG_COLS, prune_old_snapshots
from backend.core.database import (
    PostCommitSyncError,
    RuntimeVersionState,
    read_runtime_state_from_pg,
    sync_runtime_state_to_redis,
)

# 仅属于「工具定义」的列：发布/回滚时允许从目标快照同步到 tool_registry 读副本；
# 运行配置（is_enabled / require_approval / cacheable / cache_ttl_sec / cache_entity_* / cache_scope / tenant_ids）
# 归控制面运行配置独立维护，历史快照严禁覆盖已有正式工具的运行配置！
DEF_COLS = (
    "server_name",
    "category",
    "description",
    "description_override",
    "raw_description",
    "raw_schema_hash",
    "input_schema",
    "schema_hash",
    "schema_version",
    "examples",
    "constraints",
    "content_hash",
    "embedding",
)

_COMMIT_REG_SQL = (
    f"INSERT INTO tool_registry ({', '.join(REG_COLS)}, first_published_at, updated_at) "
    f"SELECT {', '.join('TRUE' if c in {'is_published', 'is_enabled'} else c for c in REG_COLS)}, NOW(), NOW() "
    f"FROM tool_index_snapshot "
    f"WHERE index_version = %s AND change_type <> 'disabled' "
    f"ON CONFLICT (tool_name) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in DEF_COLS)
    + ", is_published = TRUE, "
    + "is_enabled = CASE WHEN tool_registry.first_published_at IS NULL THEN TRUE ELSE tool_registry.is_enabled END, "
    + "first_published_at = COALESCE(tool_registry.first_published_at, NOW()), "
    + "updated_at = NOW();"
)


class ReleaseConflictError(RuntimeError):
    """正式提交发生并发冲突、基线过期或重复提交时抛出（对应 HTTP 409）。"""


class DuplicateCommitError(ReleaseConflictError):
    """目标版本已是当前正式生效版本，拒绝重复提交。"""


class ReleaseGateBlockedError(ReleaseConflictError):
    """候选版本未满足发布批次与全量评测门禁资格，后端统一拒绝发布（对应 HTTP 409）。"""

    def __init__(
        self,
        message: str,
        *,
        reasons: list[str] | None = None,
        release_id: str | None = None,
        target_version: str | None = None,
    ) -> None:
        super().__init__(message)
        self.reasons = reasons or [message]
        self.release_id = release_id
        self.target_version = target_version


PreCommitCheckFn = Callable[[Any, RuntimeVersionState, str], Awaitable[None]]


async def commit_published_version(
    *,
    action: Literal["promote", "rollback"],
    target_version: str | None = None,
    expected_active_version: str | None = None,
    release_id: str | None = None,
    notes: str = "",
    keep_recent_versions: int | None = 5,
    pre_commit_check: PreCommitCheckFn | None = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """发布与回滚共用的唯一正式提交入口（在单 PostgreSQL 事务内串行执行 Release 门禁复核与正式切流）。"""
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (settings, eff_pool, eff_redis, _):
        resolved_release_id = release_id.strip() if release_id and release_id.strip() else None
        bound_eval_run_id: str | None = None
        restored_baseline_eval_run_id: str | None = None
        locked_batch: dict[str, Any] | None = None

        async with eff_pool.connection() as conn:
            async with conn.transaction():
                # 1. 串行行锁读取当前权威运行版本状态
                current_state = await read_runtime_state_from_pg(eff_pool, conn=conn, for_update=True)

                # 2. 解析目标版本与关联 Release 批次
                eligible_ok = True
                block_reasons: list[str] = []
                verified_eval: dict[str, Any] | None = None
                if action == "rollback":
                    resolved_target = (target_version or "").strip() or (current_state.prev_index_version or "")
                    if not resolved_target:
                        raise ValueError("未指定回滚目标版本，且 PostgreSQL 中无上一正式版本记录")
                else:
                    if not (target_version and target_version.strip()) and not resolved_release_id:
                        raise ValueError("target_version 与 release_id 不能同时为空")
                    locked_batch, resolved_target, eligible_ok, block_reasons, verified_eval = (
                        await resolve_and_verify_release_in_tx(
                            conn,
                            pool=eff_pool,
                            current_state=current_state,
                            target_version=target_version,
                            release_id=resolved_release_id,
                            settings=settings,
                        )
                    )
                    if not resolved_target:
                        raise ReleaseGateBlockedError(
                            "；".join(block_reasons) or f"发布批次 {resolved_release_id} 无待发候选版本，禁止发布",
                            reasons=block_reasons,
                            release_id=resolved_release_id,
                        )
                    if locked_batch is not None:
                        resolved_release_id = str(locked_batch["release_id"])

                # 3. 拦截重复提交与并发基线过期
                if resolved_target == current_state.active_index_version:
                    raise DuplicateCommitError(
                        f"目标版本 {resolved_target} 已是当前正式生效版本，拒绝重复提交"
                    )
                if (
                    expected_active_version is not None
                    and expected_active_version.strip()
                    and expected_active_version.strip() != current_state.active_index_version
                ):
                    raise ReleaseConflictError(
                        f"并发发布冲突或正式基线已变更：期望当前正式版本为 {expected_active_version.strip()}，"
                        f"实际当前正式版本为 {current_state.active_index_version}"
                    )

                # 4. 校验目标快照存在且满足动作资格
                snap_rows = await (
                    await conn.execute(
                        """
                        SELECT tool_name, is_enabled, change_type, base_index_version
                        FROM tool_index_snapshot
                        WHERE index_version = %s;
                        """,
                        (resolved_target,),
                    )
                ).fetchall()
                if not snap_rows:
                    raise ValueError(f"tool_index_snapshot 中不存在版本: {resolved_target}")

                if action == "rollback":
                    pub_row = await (
                        await conn.execute(
                            "SELECT index_version, baseline_eval_run_id FROM published_index_version WHERE index_version = %s;",
                            (resolved_target,),
                        )
                    ).fetchone()
                    if pub_row is None:
                        raise ValueError(
                            f"目标版本 {resolved_target} 从未正式发布，禁止作为回滚目标"
                        )
                    restored_baseline_eval_run_id = pub_row.get("baseline_eval_run_id")
                else:
                    missing_base_tools = [
                        str(r["tool_name"])
                        for r in snap_rows
                        if not r.get("base_index_version") or not str(r["base_index_version"]).strip()
                    ]
                    if missing_base_tools:
                        raise ReleaseConflictError(
                            f"候选版本 {resolved_target} 有 {len(missing_base_tools)} 条记录缺少明确的正式基线 "
                            f"(base_index_version)，拒绝发布，请基于当前正式版本 {current_state.active_index_version} 重新构建"
                        )
                    recorded_bases = sorted({str(r["base_index_version"]).strip() for r in snap_rows})
                    if len(recorded_bases) != 1:
                        raise ReleaseConflictError(
                            f"候选版本 {resolved_target} 记录了多个不一致的基线版本 {recorded_bases}，拒绝发布"
                        )
                    if recorded_bases[0] != current_state.active_index_version:
                        raise ReleaseConflictError(
                            f"候选版本 {resolved_target} 基于旧正式版本 {recorded_bases[0]} 构建，"
                            f"当前正式版本已推进为 {current_state.active_index_version}，拒绝旧候选覆盖新状态"
                        )

                    # 4b. 04 统一 Release 批次与全量评测门禁资格复核（全入口强制校验）
                    if locked_batch is None or not eligible_ok or verified_eval is None:
                        if locked_batch and str(locked_batch.get("base_version") or "") != current_state.active_index_version:
                            raise ReleaseConflictError("；".join(block_reasons))
                        raise ReleaseGateBlockedError(
                            "发布资格复核未通过：" + "；".join(block_reasons),
                            reasons=block_reasons,
                            release_id=resolved_release_id,
                            target_version=resolved_target,
                        )
                    bound_eval_run_id = str(verified_eval["eval_run_id"])

                # 5. 预留扩展点：04 阶段在同事务内校验 Release 批次、评测资格并更新批次状态
                if pre_commit_check is not None:
                    await pre_commit_check(conn, current_state, resolved_target)

                # 6. 计算正式成员集合差异
                target_member_names = sorted(
                    str(r["tool_name"]) for r in snap_rows if r["change_type"] != "disabled"
                )
                prev_pub_rows = await (
                    await conn.execute(
                        "SELECT tool_name FROM tool_registry WHERE is_published = TRUE FOR UPDATE;"
                    )
                ).fetchall()
                prev_published_set = {str(r["tool_name"]) for r in prev_pub_rows}
                target_member_set = set(target_member_names)
                newly_published_tools = sorted(target_member_set - prev_published_set)
                removed_tools = sorted(prev_published_set - target_member_set)

                # 7. 原子更新正式定义与正式成员标记（保留已有工具的 is_enabled / require_approval / cacheable 等运行配置）
                if target_member_names:
                    await conn.execute(_COMMIT_REG_SQL, (resolved_target,))
                if removed_tools:
                    # 工具退出正式集合时仅置 is_published = FALSE，保留管理员维护的 is_enabled 等运行配置
                    await conn.execute(
                        """
                        UPDATE tool_registry
                        SET is_published = FALSE, updated_at = NOW()
                        WHERE is_published = TRUE AND tool_name = ANY(%s::text[]);
                        """,
                        (removed_tools,),
                    )

                # 8. 最小作用域权限更新：发布仅追加本批新增工具的初始授权（绝不覆盖显式 deny 或旧工具权限）；
                #    回滚仅清理本次退出正式集合的新增工具角色授权（绝不恢复无关旧授权）。
                pol_upserted = 0
                pol_deleted = 0
                if action == "promote" and newly_published_tools:
                    ins_cur = await conn.execute(
                        """
                        INSERT INTO policy (subject_type, subject_id, tool_name, effect, updated_at)
                        SELECT 'role', role_id, s.tool_name, 'allow', NOW()
                        FROM tool_index_snapshot s, UNNEST(s.target_roles) AS role_id
                        WHERE s.index_version = %s
                          AND s.change_type <> 'disabled'
                          AND s.tool_name = ANY(%s::text[])
                          AND role_id <> 'admin'
                        ON CONFLICT (subject_type, subject_id, tool_name) DO NOTHING;
                        """,
                        (resolved_target, newly_published_tools),
                    )
                    pol_upserted = int(ins_cur.rowcount or 0)
                elif action == "rollback" and removed_tools:
                    del_cur = await conn.execute(
                        """
                        DELETE FROM policy
                        WHERE subject_type = 'role'
                          AND effect = 'allow'
                          AND tool_name = ANY(%s::text[]);
                        """,
                        (removed_tools,),
                    )
                    pol_deleted = int(del_cur.rowcount or 0)

                # 9. 原子切换正式版本指针、单调递增运行版本号，并记录已发布历史
                perm_delta = 1 if (pol_upserted + pol_deleted) > 0 else 0
                next_state_row = await (
                    await conn.execute(
                        """
                        UPDATE gateway_runtime_state
                        SET active_index_version = %s,
                            prev_index_version = %s,
                            registry_version = registry_version + 1,
                            perm_version = perm_version + %s,
                            updated_at = NOW()
                        WHERE id = 1
                        RETURNING active_index_version, prev_index_version, registry_version, perm_version;
                        """,
                        (resolved_target, current_state.active_index_version, perm_delta),
                    )
                ).fetchone()
                assert next_state_row is not None
                new_state = RuntimeVersionState(
                    active_index_version=str(next_state_row["active_index_version"]).strip(),
                    prev_index_version=(
                        str(next_state_row["prev_index_version"]).strip()
                        if next_state_row.get("prev_index_version")
                        else None
                    ),
                    registry_version=int(next_state_row["registry_version"]),
                    perm_version=int(next_state_row["perm_version"]),
                )

                if action == "promote":
                    await conn.execute(
                        """
                        INSERT INTO published_index_version (
                            index_version, previous_version, commit_action, release_id,
                            baseline_eval_run_id, promoted_at, last_activated_at, tool_count, notes
                        )
                        VALUES (%s, %s, 'promote', %s, %s, NOW(), NOW(), %s, %s)
                        ON CONFLICT (index_version) DO UPDATE SET
                            previous_version = EXCLUDED.previous_version,
                            release_id = COALESCE(EXCLUDED.release_id, published_index_version.release_id),
                            baseline_eval_run_id = COALESCE(EXCLUDED.baseline_eval_run_id, published_index_version.baseline_eval_run_id),
                            last_activated_at = NOW(),
                            tool_count = EXCLUDED.tool_count,
                            notes = CASE WHEN EXCLUDED.notes <> '' THEN EXCLUDED.notes ELSE published_index_version.notes END;
                        """,
                        (
                            resolved_target,
                            current_state.active_index_version,
                            resolved_release_id,
                            bound_eval_run_id,
                            len(target_member_names),
                            notes.strip(),
                        ),
                    )
                    if locked_batch is not None:
                        await conn.execute(
                            "UPDATE release_batch SET status = 'published', published_at = NOW(), last_error = NULL WHERE release_id = %s;",
                            (resolved_release_id,),
                        )
                else:
                    await conn.execute(
                        """
                        UPDATE published_index_version
                        SET last_activated_at = NOW(),
                            tool_count = %s
                        WHERE index_version = %s;
                        """,
                        (len(target_member_names), resolved_target),
                    )

        # 10. PostgreSQL 事务已成功提交 -> 刷新 Redis 副本并广播变更通知
        committed_result: dict[str, Any] = {
            "commit_action": action,
            "release_id": resolved_release_id,
            "eval_run_id": bound_eval_run_id,
            "restored_baseline_eval_run_id": restored_baseline_eval_run_id,
            "previous_version": current_state.active_index_version,
            "rolled_back_from": current_state.active_index_version if action == "rollback" else None,
            "active_index_version": new_state.active_index_version,
            "promoted_tools": len(target_member_names),
            "restored_tools": len(target_member_names),
            "newly_enabled_tools": newly_published_tools,
            "removed_tools": removed_tools,
            "policies_upserted": pol_upserted,
            "policies_deleted": pol_deleted,
            "registry_version": new_state.registry_version,
            "perm_version": new_state.perm_version if perm_delta > 0 else None,
            "current_perm_version": new_state.perm_version,
            "pruned_old_versions": 0,
        }
        try:
            await sync_runtime_state_to_redis(
                eff_redis,
                new_state,
                pool=eff_pool,
                notify_policy=perm_delta > 0,
                notify_runtime=True,
                event_type=action,
            )
        except Exception as exc:
            logger.error(
                "PostgreSQL 正式提交已生效 (action={}, {} -> {}, reg={}, perm={})，但 Redis 副本同步/通知失败: {}",
                action,
                current_state.active_index_version,
                new_state.active_index_version,
                new_state.registry_version,
                new_state.perm_version,
                exc,
            )
            raise PostCommitSyncError(
                f"PostgreSQL 正式提交已成功生效 (action={action}, active={new_state.active_index_version}, "
                f"registry_version={new_state.registry_version}, perm_version={new_state.perm_version})，"
                f"但 Redis 副本刷新或通知失败，请恢复 Redis 后仅执行补同步（切勿重复提交）: {type(exc).__name__}: {exc}",
                committed_result=committed_result,
            ) from exc

        if action == "promote" and keep_recent_versions is not None:
            pruned = await prune_old_snapshots(
                eff_pool,
                protected=[new_state.active_index_version, new_state.prev_index_version or ""],
                keep_recent=keep_recent_versions,
            )
            committed_result["pruned_old_versions"] = pruned

        logger.info(
            "正式版本提交完成: action={} {} -> {} | members={} | added={} | removed={} | reg={} | perm={}",
            action,
            current_state.active_index_version,
            new_state.active_index_version,
            len(target_member_names),
            len(newly_published_tools),
            len(removed_tools),
            new_state.registry_version,
            new_state.perm_version,
        )
        return committed_result


async def promote_index_version(
    target_version: str | None = None,
    *,
    expected_active_version: str | None = None,
    release_id: str | None = None,
    notes: str = "",
    keep_recent_versions: int = 5,
    pre_commit_check: PreCommitCheckFn | None = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """⑤ 正式发布入口：委托统一正式提交机制完成原子切流。"""
    return await commit_published_version(
        action="promote",
        target_version=target_version,
        expected_active_version=expected_active_version,
        release_id=release_id,
        notes=notes,
        keep_recent_versions=keep_recent_versions,
        pre_commit_check=pre_commit_check,
        pool=pool,
        redis_client=redis_client,
    )


async def rollback_index_version(
    target_version: str | None = None,
    *,
    expected_active_version: str | None = None,
    notes: str = "",
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """秒级无损回滚入口：委托统一正式提交机制，校验目标曾正式发布且不覆盖最新运行配置。"""
    return await commit_published_version(
        action="rollback",
        target_version=target_version,
        expected_active_version=expected_active_version,
        notes=notes,
        keep_recent_versions=None,
        pool=pool,
        redis_client=redis_client,
    )
