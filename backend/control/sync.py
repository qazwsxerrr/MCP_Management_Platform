"""控制面下游 MCP 同步与监听：tools/list 拉取、双 Hash 差异检测、官方 list_changed 订阅与定时轮询。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from functools import partial
import hashlib
import inspect
import json
import time
from typing import TYPE_CHECKING, Any
import uuid

import redis.asyncio as aioredis
from fastmcp import Client
from fastmcp.client.messages import MessageHandler
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from mcp.client.subscriptions import ListenNotSupportedError, SubscriptionLost
from psycopg_pool import AsyncConnectionPool

from backend.control.onboarding import compute_raw_schema_hash, govern_remote_tool, has_live_tool_diff
from backend.control.registry import managed_control_deps
from backend.control.release_store import (
    complete_release_sync, create_release_batch, fail_release_stage, find_recorded_release, set_release_fingerprint,
)
from backend.control.snapshot import (
    embed_changed_tools, generate_candidate_version, load_sync_baseline_rows, persist_candidate_snapshot,
)
from backend.core.database import read_runtime_state_from_pg
from backend.core.server_registry import (
    MCPServerConfig, get_gateway_policy_config, get_server_by_name, list_registered_servers,
)
from backend.gateway.cache import build_downstream_cache_config
from backend.gateway.retriever import get_synonyms_config

if TYPE_CHECKING:
    from backend.control.api.jobs import GovernanceJobManager


def _supports_list_changed(client: Client) -> bool:
    caps = client.server_capabilities
    return bool(caps and caps.tools and caps.tools.list_changed)


def compute_discovery_fingerprint(
    *, active_version: str, server_name: str, remote_tools: Sequence[Any], disable_missing: bool = False
) -> str:
    """计算下游工具清单在当前正式基线下的确定性指纹（供手动同步与自动发现共用去重）。"""
    canonical = sorted(
        (str(t.name), str(t.description or ""), compute_raw_schema_hash(getattr(t, "input_schema", None) or {"type": "object", "properties": {}}))
        for t in remote_tools
    )
    payload = json.dumps(
        {"active_version": active_version, "server_name": server_name, "disable_missing": bool(disable_missing), "tools": canonical},
        ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


async def _emit(
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None,
    event: str, *, step: int | None = None, message: str = "", payload: dict[str, Any] | None = None,
) -> None:
    if on_event is None:
        return
    res = on_event({"event": event, "step": step, "message": message, "timestamp": datetime.now(timezone.utc).isoformat(), "payload": payload or {}})
    if inspect.isawaitable(res):
        await res


async def stage_server_sync(
    server_name: str, *, force: bool = False, disable_missing: bool = False, target_roles: Sequence[str] | None = None,
    release_id: str | None = None, sync_job_id: str | None = None,
    operator: str = "control_plane", skip_if_unchanged_or_staged: bool = False, rewrite_llm: Any = None,
    on_event: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None, downstream_client: Client | None = None,
    pool: AsyncConnectionPool | None = None, redis_client: aioredis.Redis | None = None, embeddings: OpenAIEmbeddings | None = None,
) -> dict[str, Any]:
    """①②③ 流程编排：拉取 tools/list → onboarding 单工具治理 → snapshot 向量与影子快照落库 → Release 批次持久化。"""
    policy = get_gateway_policy_config()
    async with managed_control_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        settings, eff_pool, _, eff_emb
    ):
        assert eff_emb is not None
        server = await get_server_by_name(eff_pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")
        if not server.is_enabled:
            raise RuntimeError(f"下游服务 {server_name} 当前处于禁用状态 (is_enabled=false)")

        t_fetch = time.perf_counter()
        async with downstream_client or Client(
            server.build_transport(), timeout=server.timeout_sec, cache=build_downstream_cache_config()
        ) as client:
            eff_lc, remote_tools = _supports_list_changed(client), await client.list_tools(cache_mode="refresh")
        eff_fetch_ms = round((time.perf_counter() - t_fetch) * 1000, 2)

        active_version = (await read_runtime_state_from_pg(eff_pool)).active_index_version
        active_rows, registry_rows = await load_sync_baseline_rows(eff_pool, active_version=active_version, server_name=server.server_name)
        fingerprint = compute_discovery_fingerprint(active_version=active_version, server_name=server.server_name, remote_tools=remote_tools, disable_missing=disable_missing)
        remote_names = {str(t.name) for t in remote_tools}
        missing_from_remote = sorted(n for n, r in active_rows.items() if r["server_name"] == server.server_name and n not in remote_names)
        missing_disabled = list(missing_from_remote) if disable_missing else []

        if skip_if_unchanged_or_staged and not force:
            has_cand_diff = bool(missing_disabled) or any(has_live_tool_diff(t, active_rows, registry_rows, policy, settings) for t in remote_tools)
            skip_base = {"skipped": True, "server_name": server.server_name, "active_index_version": active_version, "candidate_version": None, "synced_embedded": 0, "reused_embeddings": 0, "missing_from_remote_tools": missing_from_remote, "list_changed_supported": eff_lc, "fetch_ms": eff_fetch_ms, "discovery_fingerprint": fingerprint}
            if not has_cand_diff and not missing_from_remote:
                return {**skip_base, "reason": "unchanged", "unchanged_skipped": len(remote_tools)}
            existing_rel = await find_recorded_release(eff_pool, server_name=server.server_name, base_version=active_version, fingerprint=fingerprint, include_no_change=not has_cand_diff)
            if existing_rel is not None:
                return {**skip_base, "reason": "already_staged", "release_id": existing_rel}

        if release_id and release_id.strip():
            eff_release_id = release_id.strip()
            await set_release_fingerprint(eff_pool, release_id=eff_release_id, fingerprint=fingerprint)
        else:
            batch = await create_release_batch(eff_pool, server_name=server.server_name, base_version=active_version, sync_job_id=sync_job_id, operator=operator, discovery_fingerprint=fingerprint)
            eff_release_id = str(batch["release_id"])

        try:
            remote_total, synonyms = len(remote_tools), get_synonyms_config()
            logger.info("从下游服务 {} ({}, listChanged={}) 拉取到 {} 个工具", server.server_name, server.url, eff_lc, remote_total)
            await _emit(
                on_event, "downstream_fetched", step=1,
                message=f"已拉取 {remote_total} 个工具（耗时 {eff_fetch_ms}ms，listChanged={eff_lc}）",
                payload={"release_id": eff_release_id, "base_version": active_version, "server_name": server.server_name, "url": server.url, "transport": server.transport, "list_changed_supported": eff_lc, "remote_total": remote_total, "fetch_ms": eff_fetch_ms},
            )

            rewritten_count = classified_count = unchanged_count = 0
            to_embed, reused_changed, added_names, updated_names, schema_bumped_names = [], [], [], [], []
            generated_eval_cases: list[dict[str, Any]] = []
            tool_details: list[dict[str, Any]] = []

            for idx, tool in enumerate(remote_tools, 1):
                tname = str(tool.name)
                async def _on_llm_start(mode: str, issues: list[str], _idx: int = idx, _name: str = tname) -> None:
                    await _emit(on_event, "tool_llm_start", step=2, message=f"[{_idx}/{remote_total}] 正在调用离线 LLM 处理 {_name} ({mode})", payload={"index": _idx, "total": remote_total, "tool_name": _name, "governance_mode": mode, "quality_issues": issues})

                g = await govern_remote_tool(
                    tool=tool, server_name=server.server_name, prev_live=active_rows.get(tname), prev_reg=registry_rows.get(tname),
                    policy=policy, settings=settings, synonyms=synonyms, target_roles=target_roles, force=force, rewrite_llm=rewrite_llm, on_llm_start=_on_llm_start,
                )
                rewritten_count, classified_count = rewritten_count + int(g["rewritten"]), classified_count + int(g["classified"])
                if g["schema_bumped"]:
                    schema_bumped_names.append(tname)
                generated_eval_cases.extend(g["eval_cases"])
                if g["change_type"] == "added":
                    added_names.append(tname)
                elif g["change_type"] == "updated":
                    updated_names.append(tname)
                else:
                    unchanged_count += 1
                if g["embedding_action"] == "reused":
                    reused_changed.append(g["record"])
                elif g["embedding_action"] == "embedded":
                    to_embed.append(g["record"])
                tool_details.append(g["detail"])
                await _emit(on_event, "tool_processed", step=2, message=f"[{idx}/{remote_total}] {tname}: {g['detail']['status_badge']} ({g['detail']['governance_mode']}, embedding={g['embedding_action']})", payload={"index": idx, "total": remote_total, "detail": g["detail"]})

            for name in missing_disabled:
                old_row = active_rows[name]
                miss_detail = {"tool_name": name, "server_name": server.server_name, "change_type": "disabled", "status_badge": "disabled_missing", "change_reasons": ["missing_from_remote"], "governance_mode": "disabled_missing", "category": old_row.get("category") or "", "require_approval": bool(old_row.get("require_approval", False)), "description": old_row.get("description") or ""}
                tool_details.append(miss_detail)
                await _emit(on_event, "tool_processed", step=2, message=f"下游已移除工具 {name}，在待发版本中标记禁用", payload={"index": remote_total, "total": remote_total, "detail": miss_detail})

            changed_records, formal_count, cand_ver, embed_ms = [*to_embed, *reused_changed], len(active_rows), None, 0.0
            if changed_records or missing_disabled:
                embed_ms = await embed_changed_tools(to_embed, embeddings=eff_emb, embedding_model=settings.embedding_model)
                await _emit(on_event, "embedding_done", step=3, message=f"增量向量化完成（新算 {len(to_embed)} 条，复用 {len(reused_changed)} 条，跳过未变 {unchanged_count} 条，耗时 {embed_ms}ms）", payload={"to_embed_count": len(to_embed), "reused_count": len(reused_changed), "skipped_count": unchanged_count, "embedding_model": settings.embedding_model, "embed_ms": embed_ms})
                cand_ver = generate_candidate_version()
                await persist_candidate_snapshot(eff_pool, active_version=active_version, candidate_version=cand_ver, changed_records=changed_records, missing_disabled=missing_disabled, active_rows=active_rows, embedding_model=settings.embedding_model)

            cand_count = formal_count + len(added_names) - len(missing_disabled)
            iso_check = {"candidate_version": cand_ver, "active_index_version_unchanged": active_version, "isolated_new_tools_count": len(added_names)}
            await _emit(
                on_event, "snapshot_staged", step=3,
                message=f"待发版本 {cand_ver} 构建完成（候选 {cand_count} 个工具，线上 {active_version} 保持 {formal_count} 个）" if cand_ver else f"全部 {unchanged_count} 个工具无变化，跳过向量化与待发版本构建（0 LLM / 0 Embedding）",
                payload={"release_id": eff_release_id, "candidate_version": cand_ver, "isolation_check": iso_check},
            )
            summary = {
                "release_id": eff_release_id, "base_version": active_version, "server_name": server.server_name, "discovery_fingerprint": fingerprint,
                "list_changed_supported": eff_lc, "active_index_version": active_version, "candidate_version": cand_ver, "remote_total": remote_total,
                "formal_tool_count": formal_count, "candidate_tool_count": cand_count, "fetch_ms": eff_fetch_ms, "rewritten_offline": rewritten_count,
                "classified_offline": classified_count, "synced_embedded": len(to_embed), "reused_embeddings": len(reused_changed),
                "unchanged_skipped": unchanged_count, "vectors_reused_total": max(0, cand_count - len(to_embed)) if cand_ver else unchanged_count,
                "embedding_model": settings.embedding_model, "embed_ms": embed_ms, "added_tools": added_names, "updated_tools": updated_names,
                "disabled_missing": len(missing_disabled), "disabled_missing_tools": missing_disabled, "missing_from_remote_tools": missing_from_remote,
                "schema_bumped_tools": schema_bumped_names, "generated_eval_cases": generated_eval_cases if cand_ver else [],
                "isolation_check": iso_check, "tool_details": tool_details,
            }
            if cand_ver:
                logger.info("下游服务 {} 影子快照构建完成 (release={} active={} -> cand={})", server.server_name, eff_release_id, active_version, cand_ver)
        except Exception as exc:
            await fail_release_stage(eff_pool, release_id=eff_release_id, stage="sync", error_message=f"{type(exc).__name__}: {exc}")
            raise

        await complete_release_sync(eff_pool, release_id=eff_release_id, summary=summary)
        return summary


class ToolListChangedHandler(MessageHandler):
    """兼容旧握手协议的 FastMCP MessageHandler（接收 notifications/tools/list_changed）。"""

    def __init__(self, event: asyncio.Event, server_name: str) -> None:
        self._event, self._server_name, self.notification_count = event, server_name, 0

    async def on_tool_list_changed(self, message: Any) -> None:
        self.notification_count += 1
        logger.info("收到下游服务 {} 的 list_changed 通知 (#{}), 唤醒同步", self._server_name, self.notification_count)
        self._event.set()


async def watch_mcp_server(
    server_name: str,
    *,
    poll_interval_sec: float = 60.0,
    disable_missing: bool = False,
    target_roles: Sequence[str] | None = None,
    max_cycles: int | None = None,
    on_staged: Callable[[dict[str, Any]], Any | Awaitable[Any]] | None = None,
    rewrite_llm: Any = None,
    operator: str = "downstream_watcher",
    skip_if_unchanged_or_staged: bool = True,
    jobs: GovernanceJobManager | None = None,
    reconnect_on_error: bool | None = None,
    pool: AsyncConnectionPool | None = None,
    redis_client: aioredis.Redis | None = None,
    embeddings: OpenAIEmbeddings | None = None,
) -> list[dict[str, Any]]:
    """统一下游单服务监听：官方 Client.listen() / 旧协议 MessageHandler + 定时轮询 + 去重 + 断线重连。"""
    eff_poll = max(0.1, float(poll_interval_sec))
    eff_reconnect = (max_cycles is None) if reconnect_on_error is None else bool(reconnect_on_error)
    backoff = min(eff_poll, 10.0)

    async with managed_control_deps(pool=pool, redis_client=redis_client, embeddings=embeddings, need_embeddings=True) as (
        _, eff_pool, eff_redis, eff_emb
    ):
        assert eff_emb is not None
        server = await get_server_by_name(eff_pool, server_name)
        if server is None:
            raise ValueError(f"未在 mcp_server 表中找到下游服务: {server_name}")

        results: list[dict[str, Any]] = []
        cycle = 0

        async def _sync_once(client: Client) -> dict[str, Any]:
            sync = partial(
                stage_server_sync, server_name, disable_missing=disable_missing, target_roles=target_roles,
                operator=operator, skip_if_unchanged_or_staged=skip_if_unchanged_or_staged,
                rewrite_llm=rewrite_llm, downstream_client=client,
                pool=eff_pool, redis_client=eff_redis, embeddings=eff_emb,
            )
            if jobs is None:
                return await sync()

            from backend.control.api.jobs import JobConflictError

            job_id = f"job_sync_{uuid.uuid4().hex[:10]}"
            try:
                job = jobs.start_job(
                    job_type="sync", target=server_name, exclusive_key=f"sync:{server_name}", job_id=job_id,
                    runner=lambda emit: sync(sync_job_id=job_id, on_event=emit),
                )
            except JobConflictError:
                return {"skipped": True, "reason": "sync_in_progress", "server_name": server_name, "candidate_version": None}
            assert job.task is not None
            await job.task
            if job.error:
                raise RuntimeError(f"{job.error['error_type']}: {job.error['message']}")
            assert job.result is not None
            return job.result

        while max_cycles is None or cycle < max_cycles:
            changed_event = asyncio.Event()
            handler = ToolListChangedHandler(changed_event, server_name)
            try:
                async with Client(
                    server.build_transport(), timeout=server.timeout_sec,
                    message_handler=handler, cache=build_downstream_cache_config(),
                ) as client, AsyncExitStack() as stack:
                    subscription = None
                    mode = "poll_only"
                    if _supports_list_changed(client):
                        try:
                            stream = await stack.enter_async_context(client.listen(tools_list_changed=True))
                        except ListenNotSupportedError:
                            mode = "message_handler"
                        else:
                            if stream.honored.tools_list_changed:
                                subscription, mode = stream, "listen"

                    notifications = 0
                    while max_cycles is None or cycle < max_cycles:
                        changed_event.clear()
                        summary = await _sync_once(client)
                        cycle += 1
                        summary.update(
                            watch_cycle=cycle, subscription_mode=mode,
                            list_changed_notifications=handler.notification_count + notifications,
                        )
                        if max_cycles is not None:
                            results.append(summary)
                        if summary.get("candidate_version") and on_staged is not None:
                            callback = on_staged(summary)
                            if inspect.isawaitable(callback):
                                await callback
                        if max_cycles is not None and cycle >= max_cycles:
                            break
                        try:
                            async with asyncio.timeout(eff_poll):
                                if subscription is None:
                                    await changed_event.wait()
                                elif await anext(subscription, None) is None:
                                    raise SubscriptionLost(f"{server_name} 工具变更订阅已关闭")
                                else:
                                    notifications += 1
                        except TimeoutError:
                            continue
            except Exception as exc:
                if not eff_reconnect:
                    raise
                logger.warning("下游监听 {} 异常（{:.1f}s 后重试）: {}: {}", server_name, backoff, type(exc).__name__, exc)
                await asyncio.sleep(backoff)

        return results


class DownstreamDiscoveryManager:
    """控制面后台下游发现：仅负责服务清单刷新与单服务 watch_mcp_server 任务启停。"""

    def __init__(
        self, *, pool: AsyncConnectionPool, redis_client: aioredis.Redis, embeddings: OpenAIEmbeddings,
        jobs: GovernanceJobManager | None = None, poll_interval_sec: float = 60.0,
        server_refresh_interval_sec: float = 15.0, initial_delay_sec: float = 0.0,
        server_filter: Sequence[str] | None = None,
    ) -> None:
        self.pool, self.redis, self.embeddings, self.jobs = pool, redis_client, embeddings, jobs
        self.poll_interval_sec = max(0.2, float(poll_interval_sec))
        self.server_refresh_interval_sec = max(0.5, float(server_refresh_interval_sec))
        self.initial_delay_sec = max(0.0, float(initial_delay_sec))
        self.server_filter = set(server_filter) if server_filter is not None else None
        self._supervisor: asyncio.Task[None] | None = None
        self._tasks: dict[str, tuple[str, asyncio.Task[None]]] = {}
        self.running = False

    async def start(self) -> None:
        if self._supervisor is None or self._supervisor.done():
            self.running = True
            self._supervisor = asyncio.create_task(self._supervise(), name="downstream-discovery")

    async def stop(self) -> None:
        self.running = False
        tasks = [t for t in (self._supervisor, *(t for _, t in self._tasks.values())) if t and not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._supervisor = None
        self._tasks.clear()

    async def _supervise(self) -> None:
        if self.initial_delay_sec > 0:
            await asyncio.sleep(self.initial_delay_sec)
        while self.running:
            try:
                desired = {
                    s.server_name: s
                    for s in (MCPServerConfig.model_validate(r) for r in await list_registered_servers(self.pool))
                    if s.is_enabled and (self.server_filter is None or s.server_name in self.server_filter)
                }
                for name in list(self._tasks):
                    sig, task = self._tasks[name]
                    srv = desired.get(name)
                    if srv is None or f"{srv.transport}|{srv.url}|{srv.timeout_sec}" != sig or task.done():
                        task.cancel()
                        self._tasks.pop(name, None)
                for name, srv in desired.items():
                    if name not in self._tasks:
                        sig = f"{srv.transport}|{srv.url}|{srv.timeout_sec}"
                        self._tasks[name] = (
                            sig,
                            asyncio.create_task(
                                watch_mcp_server(
                                    srv.server_name, poll_interval_sec=self.poll_interval_sec, operator="downstream_watcher",
                                    skip_if_unchanged_or_staged=True, jobs=self.jobs, reconnect_on_error=True,
                                    pool=self.pool, redis_client=self.redis, embeddings=self.embeddings,
                                ),
                                name=f"watch-{name}",
                            ),
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.error("下游发现刷新服务清单失败: {}: {}", type(exc).__name__, exc)
            await asyncio.sleep(self.server_refresh_interval_sec)
