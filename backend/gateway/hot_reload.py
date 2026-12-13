"""数据面正式配置装载、版本推送刷新、定期全量核对与本地已发布配置视图。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import numpy as np
import redis.asyncio as aioredis
from loguru import logger
from psycopg_pool import AsyncConnectionPool

from backend.core.database import (
    RUNTIME_CHANGED_CHANNEL, RuntimeVersionState,
    read_runtime_state_from_pg, read_runtime_state_from_redis, sync_runtime_state_to_redis,
)
from backend.core.server_registry import GatewayPolicyConfig, list_registered_servers
from backend.gateway.policy import PolicyEngine
from backend.gateway.retriever import SynonymsConfig, _ToolCorpusEntry, _to_embedding_array, build_corpus_entry, get_synonyms_config


@dataclass(frozen=True)
class PublishedConfigView:
    """数据面单次 PG REPEATABLE READ 快照装载的只读正式配置视图（不含待发候选）。"""

    state: RuntimeVersionState
    servers: Mapping[str, dict[str, Any]]
    tools: Mapping[str, dict[str, Any]]
    policies: tuple[dict[str, Any], ...]
    corpus: tuple[_ToolCorpusEntry, ...]

    def enabled_tools_for_tenant(self, tenant_id: str | None) -> dict[str, str]:
        eff = (tenant_id or "").strip()
        return {
            name: str(rec["category"])
            for name, rec in self.tools.items()
            if rec["is_published"] and rec["in_active_snapshot"] and rec["tool_enabled"] and rec["server_enabled"]
            and (not eff or not rec.get("tenant_ids") or eff in rec["tenant_ids"])
        }


ViewLoaderFn = Callable[..., Awaitable[PublishedConfigView]]


async def load_published_config_view(
    pool: AsyncConnectionPool, *, policy: GatewayPolicyConfig, synonyms: SynonymsConfig, previous_view: PublishedConfigView | None = None
) -> PublishedConfigView:
    """全量读取同一 PG 快照并校验正式配置，仅复用核对后未变的检索语料。"""
    async with pool.connection() as conn:
        async with conn.transaction():
            await conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY;")
            state = await read_runtime_state_from_pg(pool, conn=conn)
            pub_row = await (await conn.execute("SELECT index_version, tool_count FROM published_index_version WHERE index_version = %s;", (state.active_index_version,))).fetchone()
            if pub_row is None:
                raise RuntimeError(f"正式版本校验失败: active_index_version={state.active_index_version} 未登记在 published_index_version 中")

            server_rows = await list_registered_servers(pool, conn=conn)
            tool_rows = await (
                await conn.execute(
                    """
                    SELECT s_idx.tool_name, s_idx.server_name, s_idx.category, t.require_approval,
                           s_idx.effective_description AS description, s_idx.input_schema, s_idx.examples,
                           s_idx.constraints, t.is_published, TRUE AS in_active_snapshot,
                           t.is_enabled AS tool_enabled, s_idx.schema_version, s_idx.embedding,
                           t.cacheable, t.cache_ttl_sec, t.cache_entity_type, t.cache_entity_arg,
                           t.cache_scope, t.tenant_ids, s.is_enabled AS server_enabled, s.transport, s.url, s.timeout_sec
                    FROM tool_index_snapshot s_idx
                    JOIN tool_registry t ON t.tool_name = s_idx.tool_name
                    JOIN mcp_server s ON s.server_name = t.server_name
                    WHERE s_idx.index_version = %s AND s_idx.change_type <> 'disabled' AND t.is_published = TRUE
                    ORDER BY s_idx.tool_name;
                    """,
                    (state.active_index_version,),
                )
            ).fetchall()
            if not tool_rows:
                raise RuntimeError(f"正式版本 {state.active_index_version} 无可用的已发布工具快照，拒绝装载")
            expected_count = int(pub_row.get("tool_count") or 0)
            if expected_count <= 0 or len(tool_rows) != expected_count:
                raise RuntimeError(f"正式版本 {state.active_index_version} 快照完整性校验失败: tool_count={expected_count}，实际 {len(tool_rows)}")
            policy_rows = await (await conn.execute("SELECT subject_type, subject_id, tool_name, effect FROM policy;")).fetchall()

    tools_by_name: dict[str, dict[str, Any]] = {}
    enabled_rows = []
    for row in tool_rows:
        if row["embedding"] is None:
            raise RuntimeError(f"正式版本 {state.active_index_version} 工具 {row['tool_name']} 缺少向量记录")
        rec = {k: v for k, v in row.items() if k != "embedding"}
        tools_by_name[str(rec["tool_name"])] = rec
        if rec["tool_enabled"] and rec["server_enabled"]:
            enabled_rows.append(row)

    if (
        previous_view is not None and previous_view.tools == tools_by_name
        and len(previous_view.corpus) == len(enabled_rows)
        and all(
            entry.tool_name == row["tool_name"] and np.array_equal(entry.embedding, _to_embedding_array(row["embedding"]))
            for entry, row in zip(previous_view.corpus, enabled_rows, strict=True)
        )
    ):
        corpus = previous_view.corpus
    else:
        corpus = tuple(build_corpus_entry(row, synonyms, policy.stripped_fields) for row in enabled_rows)

    return PublishedConfigView(
        state=state, servers={str(r["server_name"]): dict(r) for r in server_rows},
        tools=tools_by_name, policies=tuple(dict(r) for r in policy_rows), corpus=corpus,
    )


class GatewayRuntimeReloader:
    """数据面正式配置装载、推送监听、定期全量核对与无倒退原子切换。"""

    def __init__(
        self, *, pool: AsyncConnectionPool, redis_client: aioredis.Redis, policy: GatewayPolicyConfig,
        policy_engine: PolicyEngine, synonyms: SynonymsConfig | None = None,
        reconcile_interval_sec: float = 15.0, enable_pubsub: bool = True, view_loader: ViewLoaderFn | None = None,
    ) -> None:
        self.pool, self.redis, self.policy, self.policy_engine = pool, redis_client, policy, policy_engine
        self.synonyms = synonyms or get_synonyms_config()
        self.reconcile_interval_sec = max(0.0, float(reconcile_interval_sec))
        self._enable_pubsub = bool(enable_pubsub)
        self._view_loader: ViewLoaderFn = view_loader or load_published_config_view
        self._view: PublishedConfigView | None = None
        self._swap_lock = asyncio.Lock()
        self._fetch_seq = self._applied_seq = 0
        self._pubsub_task: asyncio.Task[None] | None = None
        self._reconcile_task: asyncio.Task[None] | None = None
        self._pubsub_connected = False
        self._last_sync_error: str | None = None

    @property
    def current_view(self) -> PublishedConfigView | None:
        return self._view

    def sync_channel_status(self) -> dict[str, Any]:
        pubsub_ok = (not self._enable_pubsub) or (self._pubsub_connected and self._pubsub_task is not None and not self._pubsub_task.done())
        reconcile_ok = self.reconcile_interval_sec <= 0 or (self._reconcile_task is not None and not self._reconcile_task.done())
        return {
            "pubsub_enabled": self._enable_pubsub,
            "pubsub_connected": self._pubsub_connected if self._enable_pubsub else None,
            "reconcile_interval_sec": self.reconcile_interval_sec,
            "healthy": pubsub_ok and reconcile_ok and self._last_sync_error is None,
            "last_error": self._last_sync_error,
        }

    async def refresh(self, *, reason: str = "notification", heal_redis: bool = False) -> bool:
        """锁外准备并校验新正式配置，持锁单调比较后原子替换本地视图（并发旧通知绝不覆盖新状态）。"""
        self._fetch_seq += 1
        my_seq = self._fetch_seq
        candidate = await self._view_loader(self.pool, policy=self.policy, synonyms=self.synonyms, previous_view=self._view)

        if heal_redis and await read_runtime_state_from_redis(self.redis) != candidate.state:
            await sync_runtime_state_to_redis(self.redis, candidate.state, pool=self.pool, event_type=f"gateway_{reason}", allow_equal=True, allow_rebuild=True)

        async with self._swap_lock:
            cur = self._view
            if cur is not None and (
                candidate.state.registry_version < cur.state.registry_version
                or candidate.state.perm_version < cur.state.perm_version
                or (candidate.state.registry_version == cur.state.registry_version and candidate.state.perm_version == cur.state.perm_version and my_seq < self._applied_seq)
            ):
                logger.warning("拒绝过期或乱序配置刷新 (reason={}, candidate={}, current={})", reason, candidate.state.to_dict(), cur.state.to_dict())
                return False
            changed = cur is None or cur.state != candidate.state or cur.tools != candidate.tools or cur.policies != candidate.policies
            self._view = candidate
            self._applied_seq = max(self._applied_seq, my_seq)
            if changed:
                self.policy_engine.invalidate_local_cache()
                logger.info("数据面正式配置已原子切换 (source={}, active={}, reg={}, perm={}, tools={})", reason, candidate.state.active_index_version, candidate.state.registry_version, candidate.state.perm_version, len(candidate.tools))
            return True

    async def start(self) -> PublishedConfigView:
        """先确认订阅，再装载正式快照；订阅期间到达的通知由同一监听任务依次消费。"""
        if not self._enable_pubsub and self.reconcile_interval_sec <= 0:
            raise ValueError("网关运行配置非法：禁止同时关闭 Redis 推送监听与定期全量核对")
        if self._enable_pubsub:
            await self._start_pubsub()
        else:
            await self.refresh(reason="startup", heal_redis=True)
        if self.reconcile_interval_sec > 0:
            self._reconcile_task = asyncio.create_task(self._reconcile_loop(), name="gateway-config-reconcile")
        assert self._view is not None
        return self._view

    async def _start_pubsub(self) -> None:
        ready = asyncio.get_running_loop().create_future()
        self._pubsub_task = asyncio.create_task(self._listen(ready), name="gateway-config-pubsub")
        try:
            await ready
        except (Exception, asyncio.CancelledError):
            await self.stop()
            raise

    async def _listen(self, ready: asyncio.Future[None]) -> None:
        while True:
            try:
                async with self.redis.pubsub() as pubsub:
                    async with asyncio.timeout(5):
                        await pubsub.subscribe(RUNTIME_CHANGED_CHANNEL)
                        ack = await pubsub.get_message(ignore_subscribe_messages=False, timeout=None)
                    if not ack or ack["type"] != "subscribe" or ack["channel"] != RUNTIME_CHANGED_CHANNEL:
                        raise RuntimeError(f"Redis 未确认运行配置频道订阅: {ack!r}")
                    await self.refresh(reason="reconnect" if ready.done() else "startup", heal_redis=True)
                    self._pubsub_connected = True
                    self._last_sync_error = None
                    if not ready.done():
                        ready.set_result(None)
                    async for msg in pubsub.listen():
                        if msg["type"] == "message":
                            await self.refresh(reason="notification")
                        elif msg["type"] == "subscribe":
                            await self.refresh(reason="reconnect", heal_redis=True)
                    raise ConnectionError("Redis 运行配置订阅流已结束")
            except Exception as exc:
                self._last_sync_error = f"{type(exc).__name__}: {exc}"
                if not ready.done():
                    ready.set_exception(exc)
                    return
                logger.error("网关配置监听失败，保留原视图并于 1s 后重连: {}", self._last_sync_error)
            finally:
                self._pubsub_connected = False
            await asyncio.sleep(1.0)

    async def _reconcile_loop(self) -> None:
        while True:
            await asyncio.sleep(self.reconcile_interval_sec)
            try:
                await self.refresh(reason="reconcile", heal_redis=True)
                self._last_sync_error = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._last_sync_error = f"{type(exc).__name__}: {exc}"
                logger.error("网关定期全量核对失败（保留原正式视图）: {}", self._last_sync_error)

    async def stop(self) -> None:
        self._pubsub_connected = False
        for task in (self._pubsub_task, self._reconcile_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._pubsub_task = self._reconcile_task = None
