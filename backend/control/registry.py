"""控制面服务注册与运行配置写入（PostgreSQL 为唯一权威，不再写回 YAML；运行配置快通道不触发向量重算）。"""

from __future__ import annotations

from contextlib import asynccontextmanager
import re
from typing import Any, Literal

import redis.asyncio as aioredis
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from psycopg_pool import AsyncConnectionPool

from backend.core.database import (
    PostCommitSyncError,
    RuntimeVersionState,
    create_embeddings,
    create_pg_pool,
    create_redis_client,
    read_runtime_state_from_pg,
    sync_runtime_state_to_redis,
)
from backend.core.logging import setup_logging
from backend.core.server_registry import (
    MCPServerConfig,
    MCPServersFileConfig,
    load_mcp_servers_config,
)
from backend.core.settings import get_settings

_SERVER_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$")
_UNSET = object()


@asynccontextmanager
async def managed_control_deps(
    *,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
    need_embeddings: bool = False,
):
    """控制面任务公共基础设施上下文：复用外部连接池/客户端，或在独立调用时按需创建并释放。"""
    settings = get_settings()
    setup_logging(settings.log_level)
    eff_pool = pool or await create_pg_pool(settings)
    eff_redis = redis_client or await create_redis_client(settings)
    eff_emb = embeddings if (embeddings is not None or not need_embeddings) else create_embeddings(settings)
    try:
        yield settings, eff_pool, eff_redis, eff_emb
    finally:
        if redis_client is None:
            await eff_redis.aclose()
        if pool is None:
            await eff_pool.close()


async def _bump_runtime_version_in_tx(
    conn: Any,
    *,
    bump_registry: bool = False,
    bump_perm: bool = False,
    require_state: bool = True,
) -> RuntimeVersionState | None:
    """在当前 PostgreSQL 事务内串行递增运行版本号并返回最新权威状态。"""
    reg_delta = 1 if bump_registry else 0
    perm_delta = 1 if bump_perm else 0
    row = await (
        await conn.execute(
            """
            UPDATE gateway_runtime_state
            SET registry_version = registry_version + %s,
                perm_version = perm_version + %s,
                updated_at = NOW()
            WHERE id = 1
            RETURNING active_index_version, prev_index_version, registry_version, perm_version;
            """,
            (reg_delta, perm_delta),
        )
    ).fetchone()
    if row is None:
        if require_state:
            raise RuntimeError("PostgreSQL gateway_runtime_state 未初始化，无法提交运行版本变更")
        return None
    raw_prev = row.get("prev_index_version")
    return RuntimeVersionState(
        active_index_version=str(row["active_index_version"]).strip(),
        prev_index_version=str(raw_prev).strip() if raw_prev and str(raw_prev).strip() else None,
        registry_version=int(row["registry_version"]),
        perm_version=int(row["perm_version"]),
    )


async def _sync_after_commit(
    pool: AsyncConnectionPool,
    redis_client: aioredis.Redis | None,
    state: RuntimeVersionState | None,
    *,
    committed_result: dict[str, Any],
    notify_policy: bool = False,
    notify_runtime: bool = True,
    event_type: str = "runtime_config",
) -> None:
    if redis_client is None or state is None:
        return
    try:
        await sync_runtime_state_to_redis(
            redis_client,
            state,
            pool=pool,
            notify_policy=notify_policy,
            notify_runtime=notify_runtime,
            event_type=event_type,
        )
    except Exception as exc:
        raise PostCommitSyncError(
            f"PostgreSQL 运行配置变更已提交生效 (reg={state.registry_version}, perm={state.perm_version})，"
            f"但 Redis 副本刷新或通知失败，请恢复 Redis 后补同步: {type(exc).__name__}: {exc}",
            committed_result=committed_result,
        ) from exc


async def import_servers_from_yaml(
    pool: AsyncConnectionPool,
    config: MCPServersFileConfig | None = None,
    *,
    overwrite: bool = False,
) -> list[MCPServerConfig]:
    """仅供显式初始化（backend.cli.seed）从静态 YAML 导入种子服务；默认不覆盖数据库已有动态配置。"""
    cfg = config or load_mcp_servers_config()
    if overwrite:
        sql = """
            INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (server_name) DO UPDATE SET
                display_name = EXCLUDED.display_name,
                transport = EXCLUDED.transport,
                url = EXCLUDED.url,
                is_enabled = EXCLUDED.is_enabled,
                timeout_sec = EXCLUDED.timeout_sec,
                description = EXCLUDED.description,
                updated_at = NOW();
        """
    else:
        sql = """
            INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
            ON CONFLICT (server_name) DO NOTHING;
        """
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                for s in cfg.servers:
                    await cur.execute(
                        sql,
                        (
                            s.server_name,
                            s.display_name or s.server_name,
                            s.transport,
                            s.url,
                            s.is_enabled,
                            s.timeout_sec,
                            s.description,
                        ),
                    )
    logger.info("已从静态 YAML 导入 {} 个初始 MCP 服务至 PostgreSQL (overwrite={})", len(cfg.servers), overwrite)
    return cfg.servers


async def upsert_server_in_db(
    pool: AsyncConnectionPool,
    server: MCPServerConfig,
    *,
    redis_client: aioredis.Redis | None = None,
) -> MCPServerConfig:
    """校验并新增/更新下游 MCP 服务：仅写 PostgreSQL 并原子递增 registry_version，绝不回写 YAML。"""
    name = server.server_name.strip()
    url = server.url.strip()
    if not _SERVER_NAME_RE.match(name):
        raise ValueError(f"server_name 格式非法: {server.server_name}")
    if not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError(f"下游 MCP URL 必须以 http:// 或 https:// 开头: {server.url}")
    if server.timeout_sec <= 0:
        raise ValueError(f"timeout_sec 必须大于 0: {server.timeout_sec}")
    clean = server.model_copy(
        update={
            "server_name": name,
            "display_name": (server.display_name or "").strip() or name,
            "url": url,
            "description": (server.description or "").strip(),
        }
    )

    sql = """
        INSERT INTO mcp_server (server_name, display_name, transport, url, is_enabled, timeout_sec, description, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
        ON CONFLICT (server_name) DO UPDATE SET
            display_name = EXCLUDED.display_name,
            transport = EXCLUDED.transport,
            url = EXCLUDED.url,
            is_enabled = EXCLUDED.is_enabled,
            timeout_sec = EXCLUDED.timeout_sec,
            description = EXCLUDED.description,
            updated_at = NOW();
    """
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute(
                sql,
                (
                    clean.server_name,
                    clean.display_name,
                    clean.transport,
                    clean.url,
                    clean.is_enabled,
                    clean.timeout_sec,
                    clean.description,
                ),
            )
            new_state = await _bump_runtime_version_in_tx(
                conn, bump_registry=True, bump_perm=False, require_state=False
            )

    await _sync_after_commit(
        pool,
        redis_client,
        new_state,
        committed_result={"server": clean.model_dump(mode="json"), **(new_state.to_dict() if new_state else {})},
        notify_policy=False,
        notify_runtime=True,
        event_type="server_upsert",
    )
    logger.info("已更新 PostgreSQL mcp_server: {} (url={}, enabled={})", clean.server_name, clean.url, clean.is_enabled)
    return clean


async def delete_server_in_db(
    pool: AsyncConnectionPool,
    server_name: str,
    *,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """注销未承载正式工具且不被正式/可回滚/候选快照引用的 MCP 服务：仅操作 PostgreSQL，绝不写 YAML。"""
    name = server_name.strip()
    if not _SERVER_NAME_RE.match(name):
        raise ValueError(f"server_name 格式非法: {server_name}")

    async with pool.connection() as conn:
        async with conn.transaction():
            state_row = await (
                await conn.execute(
                    "SELECT active_index_version, prev_index_version FROM gateway_runtime_state WHERE id = 1 FOR UPDATE;"
                )
            ).fetchone()
            protected_versions = {
                str(v).strip()
                for v in (
                    state_row["active_index_version"] if state_row else None,
                    state_row["prev_index_version"] if state_row else None,
                )
                if v and str(v).strip()
            }

            reg_row = await (
                await conn.execute(
                    """
                    SELECT COUNT(*) FILTER (WHERE is_published)::int AS pub_cnt,
                           COUNT(*) FILTER (WHERE is_published AND is_enabled)::int AS enabled_cnt
                    FROM tool_registry
                    WHERE server_name = %s;
                    """,
                    (name,),
                )
            ).fetchone()
            if reg_row and (int(reg_row["pub_cnt"]) > 0 or int(reg_row["enabled_cnt"]) > 0):
                raise ValueError(
                    f"服务 {name} 仍有 {reg_row['pub_cnt']} 个正式已发布工具 / {reg_row['enabled_cnt']} 个启用中工具，请先停用或回滚后再注销"
                )

            ref_snaps = await (
                await conn.execute(
                    """
                    SELECT s.index_version, (p.index_version IS NOT NULL) AS is_published_ver
                    FROM (SELECT DISTINCT index_version FROM tool_index_snapshot WHERE server_name = %s) s
                    LEFT JOIN published_index_version p ON p.index_version = s.index_version
                    ORDER BY s.index_version;
                    """,
                    (name,),
                )
            ).fetchall()
            protected_refs = [
                str(r["index_version"])
                for r in ref_snaps
                if bool(r["is_published_ver"]) or str(r["index_version"]) in protected_versions
            ]
            if protected_refs:
                raise ValueError(
                    f"服务 {name} 仍被正式或可回滚历史快照引用，禁止注销: {protected_refs}"
                )
            cand_refs = [str(r["index_version"]) for r in ref_snaps]
            if cand_refs:
                raise ValueError(
                    f"服务 {name} 仍被未发布候选快照引用，请先删除对应候选快照后再注销: {cand_refs}"
                )
            pending_batches = await (
                await conn.execute(
                    "SELECT release_id FROM release_batch WHERE server_name = %s AND status IN ('syncing', 'staged');",
                    (name,),
                )
            ).fetchall()
            if pending_batches:
                raise ValueError(
                    f"服务 {name} 仍有未完成的发布批次引用，禁止注销: {[r['release_id'] for r in pending_batches]}"
                )

            await conn.execute(
                "DELETE FROM policy WHERE tool_name IN (SELECT tool_name FROM tool_registry WHERE server_name = %s);",
                (name,),
            )
            await conn.execute("DELETE FROM tool_registry WHERE server_name = %s;", (name,))
            cur = await conn.execute("DELETE FROM mcp_server WHERE server_name = %s;", (name,))
            if cur.rowcount == 0:
                raise FileNotFoundError(f"未找到服务: {name}")
            new_state = await _bump_runtime_version_in_tx(
                conn, bump_registry=True, bump_perm=False, require_state=False
            )

    result: dict[str, Any] = {
        "server_name": name,
        "deleted": True,
        "registry_version": new_state.registry_version if new_state else None,
    }
    await _sync_after_commit(
        pool,
        redis_client,
        new_state,
        committed_result=result,
        notify_policy=False,
        notify_runtime=True,
        event_type="server_delete",
    )
    logger.info("已从 PostgreSQL 注销下游 MCP 服务: {}", name)
    return result


async def toggle_tool_enabled(
    tool_name: str,
    *,
    enabled: bool,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：启停已正式发布工具的运行开关，不改历史快照、不重算向量；禁止将未发布候选工具提前上线。"""
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await read_runtime_state_from_pg(eff_pool, conn=conn, for_update=True)
                row = await (
                    await conn.execute(
                        "SELECT is_published, is_enabled FROM tool_registry WHERE tool_name = %s FOR UPDATE;",
                        (tool_name,),
                    )
                ).fetchone()
                if row is None:
                    raise ValueError(f"tool_registry 中不存在工具: {tool_name}")
                if not bool(row["is_published"]):
                    raise ValueError(
                        f"工具 {tool_name} 尚未正式发布，禁止通过普通启停接口提前上线或修改运行状态"
                    )
                await conn.execute(
                    "UPDATE tool_registry SET is_enabled = %s, updated_at = NOW() WHERE tool_name = %s;",
                    (bool(enabled), tool_name),
                )
                new_state = await _bump_runtime_version_in_tx(conn, bump_registry=True, bump_perm=False)
                assert new_state is not None

        result = {
            "tool_name": tool_name,
            "is_enabled": bool(enabled),
            "active_index_version": new_state.active_index_version,
            "registry_version": new_state.registry_version,
        }
        await _sync_after_commit(
            eff_pool,
            eff_redis,
            new_state,
            committed_result=result,
            notify_policy=False,
            notify_runtime=True,
            event_type="tool_toggle",
        )
        return result


async def set_tool_require_approval(
    tool_name: str,
    *,
    require_approval: bool,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：独立更新工具人工审批配置，不修改历史快照、无需重算向量。"""
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await read_runtime_state_from_pg(eff_pool, conn=conn, for_update=True)
                cur = await conn.execute(
                    "UPDATE tool_registry SET require_approval = %s, updated_at = NOW() WHERE tool_name = %s;",
                    (bool(require_approval), tool_name),
                )
                if cur.rowcount == 0:
                    raise ValueError(f"tool_registry 中不存在工具: {tool_name}")
                new_state = await _bump_runtime_version_in_tx(conn, bump_registry=True, bump_perm=False)
                assert new_state is not None

        result = {
            "tool_name": tool_name,
            "require_approval": bool(require_approval),
            "active_index_version": new_state.active_index_version,
            "registry_version": new_state.registry_version,
        }
        await _sync_after_commit(
            eff_pool,
            eff_redis,
            new_state,
            committed_result=result,
            notify_policy=False,
            notify_runtime=True,
            event_type="tool_approval",
        )
        return result


async def set_tool_cache_config(
    tool_name: str,
    *,
    cacheable: bool,
    cache_ttl_sec: int | None = None,
    cache_entity_type: Any = _UNSET,
    cache_entity_arg: Any = _UNSET,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：独立更新工具结果缓存白名单配置，不改历史快照、不重算向量。"""
    if cache_ttl_sec is not None and int(cache_ttl_sec) < 0:
        raise ValueError(f"cache_ttl_sec 不能为负数: {cache_ttl_sec}")
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await read_runtime_state_from_pg(eff_pool, conn=conn, for_update=True)
                row = await (
                    await conn.execute(
                        """
                        SELECT cache_ttl_sec, cache_entity_type, cache_entity_arg
                        FROM tool_registry
                        WHERE tool_name = %s FOR UPDATE;
                        """,
                        (tool_name,),
                    )
                ).fetchone()
                if row is None:
                    raise ValueError(f"tool_registry 中不存在工具: {tool_name}")

                next_ttl = int(cache_ttl_sec) if cache_ttl_sec is not None else (0 if not cacheable else int(row["cache_ttl_sec"]))
                next_etype = row["cache_entity_type"] if cache_entity_type is _UNSET else cache_entity_type
                next_earg = row["cache_entity_arg"] if cache_entity_arg is _UNSET else cache_entity_arg
                await conn.execute(
                    """
                    UPDATE tool_registry
                    SET cacheable = %s,
                        cache_ttl_sec = %s,
                        cache_entity_type = %s,
                        cache_entity_arg = %s,
                        updated_at = NOW()
                    WHERE tool_name = %s;
                    """,
                    (bool(cacheable), next_ttl, next_etype, next_earg, tool_name),
                )
                new_state = await _bump_runtime_version_in_tx(conn, bump_registry=True, bump_perm=False)
                assert new_state is not None

        result = {
            "tool_name": tool_name,
            "cacheable": bool(cacheable),
            "cache_ttl_sec": next_ttl,
            "cache_entity_type": next_etype,
            "cache_entity_arg": next_earg,
            "active_index_version": new_state.active_index_version,
            "registry_version": new_state.registry_version,
        }
        await _sync_after_commit(
            eff_pool,
            eff_redis,
            new_state,
            committed_result=result,
            notify_policy=False,
            notify_runtime=True,
            event_type="tool_cache_config",
        )
        return result


async def set_tool_policy(
    *,
    subject_type: Literal["platform", "role", "user"],
    subject_id: str,
    tool_name: str,
    effect: Literal["allow", "deny"],
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：在 PostgreSQL 事务内写入权限策略并递增 perm_version，提交后刷新 Redis 并广播。"""
    clean_sid = subject_id.strip()
    clean_tool = tool_name.strip()
    if not clean_sid or not clean_tool:
        raise ValueError("subject_id 与 tool_name 不能为空")
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await read_runtime_state_from_pg(eff_pool, conn=conn, for_update=True)
                await conn.execute(
                    """
                    INSERT INTO policy (subject_type, subject_id, tool_name, effect, updated_at)
                    VALUES (%s, %s, %s, %s, NOW())
                    ON CONFLICT (subject_type, subject_id, tool_name) DO UPDATE SET
                        effect = EXCLUDED.effect,
                        updated_at = NOW();
                    """,
                    (subject_type, clean_sid, clean_tool, effect),
                )
                new_state = await _bump_runtime_version_in_tx(conn, bump_registry=False, bump_perm=True)
                assert new_state is not None

        result = {
            "subject_type": subject_type,
            "subject_id": clean_sid,
            "tool_name": clean_tool,
            "effect": effect,
            "perm_version": new_state.perm_version,
        }
        await _sync_after_commit(
            eff_pool,
            eff_redis,
            new_state,
            committed_result=result,
            notify_policy=True,
            notify_runtime=True,
            event_type="policy_upsert",
        )
        return result


async def delete_tool_policy(
    *,
    subject_type: Literal["platform", "role", "user"],
    subject_id: str,
    tool_name: str,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
) -> dict[str, Any]:
    """快通道（< 5s）：在 PostgreSQL 事务内撤销权限策略并递增 perm_version，提交后刷新 Redis 并广播。"""
    clean_sid = subject_id.strip()
    clean_tool = tool_name.strip()
    async with managed_control_deps(pool=pool, redis_client=redis_client) as (_, eff_pool, eff_redis, _):
        async with eff_pool.connection() as conn:
            async with conn.transaction():
                await read_runtime_state_from_pg(eff_pool, conn=conn, for_update=True)
                cur = await conn.execute(
                    "DELETE FROM policy WHERE subject_type = %s AND subject_id = %s AND tool_name = %s;",
                    (subject_type, clean_sid, clean_tool),
                )
                deleted = int(cur.rowcount or 0)
                new_state = await _bump_runtime_version_in_tx(conn, bump_registry=False, bump_perm=True)
                assert new_state is not None

        result = {
            "subject_type": subject_type,
            "subject_id": clean_sid,
            "tool_name": clean_tool,
            "deleted": deleted,
            "perm_version": new_state.perm_version,
        }
        await _sync_after_commit(
            eff_pool,
            eff_redis,
            new_state,
            committed_result=result,
            notify_policy=True,
            notify_runtime=True,
            event_type="policy_delete",
        )
        return result
