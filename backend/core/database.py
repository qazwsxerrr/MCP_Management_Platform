"""PostgreSQL (pgvector + 默认 dict_row)、Redis 副本/通知与在线 Embedding 客户端工厂。

数据归属边界（03 文档）：
- PostgreSQL `gateway_runtime_state` 是正式版本、上一正式版本、`registry_version`、`perm_version` 的唯一权威来源；
- Redis 仅保存可重建的版本副本与变更通知；当副本键因 LRU 淘汰缺失时，从 PostgreSQL 核实并重建；
- Redis/PostgreSQL 真实连接或操作失败必须直接抛出真实异常，严禁静默降级。
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
import json
import sys
import time
from typing import Any

import redis.asyncio as aioredis
from langchain_openai import ChatOpenAI, OpenAIEmbeddings
from loguru import logger
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from backend.core.settings import Settings, get_settings

REGISTRY_VERSION_KEY = "mcp:registry_version"
PERM_VERSION_KEY = "mcp:perm_version"
POLICY_CHANGED_CHANNEL = "mcp:policy_changed"
RUNTIME_CHANGED_CHANNEL = "mcp:runtime_changed"
ACTIVE_INDEX_VERSION_KEY = "mcp:active_index_version"
PREV_INDEX_VERSION_KEY = "mcp:prev_index_version"


@dataclass(frozen=True)
class RuntimeVersionState:
    """网关与控制面共享的正式运行版本状态（以 PostgreSQL gateway_runtime_state 为唯一权威）。"""

    active_index_version: str
    prev_index_version: str | None
    registry_version: int
    perm_version: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_index_version": self.active_index_version,
            "prev_index_version": self.prev_index_version,
            "registry_version": self.registry_version,
            "perm_version": self.perm_version,
        }


class PostCommitSyncError(RuntimeError):
    """PostgreSQL 正式事务已提交生效，但提交后的 Redis 副本刷新或广播通知失败。"""

    def __init__(self, message: str, *, committed_result: dict[str, Any]) -> None:
        super().__init__(message)
        self.committed_result = committed_result


def ensure_selector_event_loop_on_windows() -> None:
    """psycopg 3 异步模式在 Windows 上要求 SelectorEventLoop，不支持 ProactorEventLoop。"""
    if sys.platform == "win32" and not isinstance(
        asyncio.get_event_loop_policy(), asyncio.WindowsSelectorEventLoopPolicy
    ):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


async def create_pg_pool(
    settings: Settings | None = None,
    *,
    min_size: int = 2,
    max_size: int = 10,
) -> AsyncConnectionPool:
    """创建已注册 pgvector 编解码器且默认返回 dict_row 的 PostgreSQL 异步连接池。"""
    cfg = settings or get_settings()
    pool = AsyncConnectionPool(
        conninfo=cfg.database_url,
        min_size=min_size,
        max_size=max_size,
        open=False,
        configure=register_vector_async,
        kwargs={"row_factory": dict_row},
    )
    await pool.open(wait=True)
    async with pool.connection() as conn:
        await conn.execute("SELECT 1;")
    logger.info("PostgreSQL 连接池已就绪 (min={}, max={})", min_size, max_size)
    return pool


async def create_redis_client(settings: Settings | None = None) -> aioredis.Redis:
    """创建 Redis 异步客户端并立即 ping 校验连通性。"""
    cfg = settings or get_settings()
    client = aioredis.from_url(cfg.redis_url, decode_responses=True)
    if not await client.ping():
        raise RuntimeError(f"Redis ping 校验失败: {cfg.redis_url}")
    logger.info("Redis 异步客户端已就绪")
    return client


def create_embeddings(settings: Settings | None = None, *, chunk_size: int = 32) -> OpenAIEmbeddings:
    """构造官方 OpenAIEmbeddings（关闭 tiktoken 预编码并显式使用 float 格式，兼容 BAAI/bge-m3 等非 OpenAI 端点）。"""
    cfg = settings or get_settings()
    return OpenAIEmbeddings(
        model=cfg.embedding_model,
        api_key=cfg.embedding_api_key,
        base_url=cfg.embedding_base_url,
        chunk_size=chunk_size,
        max_retries=2,
        request_timeout=60.0,
        check_embedding_ctx_length=False,
        model_kwargs={"encoding_format": "float"},
    )


def create_reranker(settings: Settings | None = None):
    """构造在线 Cross-Encoder Reranker 客户端（真实调用、出错即停）。"""
    from backend.gateway.reranker import RerankerClient

    cfg = settings or get_settings()
    return RerankerClient(
        api_key=cfg.effective_rerank_api_key,
        base_url=cfg.effective_rerank_base_url,
        model=cfg.rerank_model,
        timeout_sec=cfg.rerank_timeout_sec,
    )


def create_chat_llm(
    settings: Settings | None = None,
    *,
    use_fallback: bool = False,
    temperature: float = 0.0,
    timeout: float | None = None,
    max_retries: int | None = None,
    **kwargs: Any,
) -> ChatOpenAI | None:
    """统一构造主/备 ChatOpenAI 客户端；use_fallback=True 且未配置备模型时返回 None。"""
    cfg = settings or get_settings()
    has_fb = bool(
        cfg.fallback_llm_model.strip() and cfg.fallback_openai_api_key.strip() and cfg.fallback_openai_base_url.strip()
    )
    if use_fallback:
        if not has_fb:
            return None
        return ChatOpenAI(
            model=cfg.fallback_llm_model, api_key=cfg.fallback_openai_api_key, base_url=cfg.fallback_openai_base_url,
            temperature=temperature, timeout=60.0 if timeout is None else timeout,
            max_retries=1 if max_retries is None else max_retries, **kwargs,
        )
    return ChatOpenAI(
        model=cfg.llm_model, api_key=cfg.openai_api_key, base_url=cfg.openai_base_url,
        temperature=temperature, timeout=30.0 if timeout is None else timeout,
        max_retries=(0 if has_fb else 1) if max_retries is None else max_retries, **kwargs,
    )


def build_chat_runnable_with_fallback(
    *, configure: Callable[[Any], Any], settings: Settings | None = None, llm: Any = None,
) -> tuple[Any, str, str | None, bool]:
    """基于 LangChain 官方 with_listeners + with_fallbacks 构建并发安全的主备 Runnable。"""
    cfg = settings or get_settings()
    if llm is not None:
        return configure(llm), str(getattr(llm, "model_name", None) or getattr(llm, "model", None) or cfg.llm_model), None, True
    primary = create_chat_llm(cfg, use_fallback=False)
    assert primary is not None
    fallback = create_chat_llm(cfg, use_fallback=True)
    if fallback is None:
        return configure(primary), cfg.llm_model, None, False

    def _err_summary(run: Any) -> str:
        lines = str(getattr(run, "error", "") or "").strip().splitlines()
        return lines[-1] if lines else "Error"

    def _on_primary_err(run: Any, config: Any) -> None:
        st = (config.get("configurable") or {}).get("_fb")
        if st is not None and st["fallback_reason"] is None:
            st["fallback_reason"] = _err_summary(run)
            logger.error("{} 主 LLM ({}) 失败，显式切换至备模型 ({}): {}", st["label"], st["primary_model"], st["fallback_model"], st["fallback_reason"])

    def _on_fb_start(_run: Any, config: Any) -> None:
        st = (config.get("configurable") or {}).get("_fb")
        if st is not None:
            st["used_fallback"], st["model_used"] = True, st["fallback_model"]

    def _on_fb_err(run: Any, config: Any) -> None:
        st = (config.get("configurable") or {}).get("_fb")
        if st is not None:
            logger.error("{} 备 LLM ({}) 亦失败: {}", st["label"], st["fallback_model"], _err_summary(run))

    runnable = configure(primary).with_listeners(on_error=_on_primary_err).with_fallbacks(
        [configure(fallback).with_listeners(on_start=_on_fb_start, on_error=_on_fb_err)]
    )
    return runnable, cfg.llm_model, cfg.fallback_llm_model, False


async def invoke_chat_runnable_with_fallback(
    runnable: Any, messages: Sequence[Any], *, primary_model: str, fallback_model: str | None, context_label: str, custom_llm: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """执行主备 Runnable 并返回 (输出, {primary_model, model_used, used_fallback, fallback_reason, latency_ms})。"""
    t0 = time.perf_counter()
    st = {"primary_model": primary_model, "fallback_model": fallback_model, "model_used": primary_model, "used_fallback": False, "fallback_reason": None, "label": context_label}
    res = await (runnable.ainvoke(messages) if custom_llm else runnable.ainvoke(messages, config={"configurable": {"_fb": st}}))
    return res, {
        "primary_model": primary_model, "model_used": st["model_used"], "used_fallback": st["used_fallback"],
        "fallback_reason": st["fallback_reason"], "latency_ms": round((time.perf_counter() - t0) * 1000, 2),
    }


def _row_to_runtime_state(row: dict[str, Any] | None) -> RuntimeVersionState:
    if row is None:
        raise RuntimeError(
            "PostgreSQL gateway_runtime_state 缺少正式版本记录，请先核实正式版本并完成显式初始化（严禁猜测版本或自动运行 seed）。"
        )
    active_ver = str(row.get("active_index_version") or "").strip()
    if not active_ver:
        raise RuntimeError("PostgreSQL gateway_runtime_state.active_index_version 为空")
    raw_prev = row.get("prev_index_version")
    prev_ver = str(raw_prev).strip() if raw_prev and str(raw_prev).strip() else None
    return RuntimeVersionState(
        active_index_version=active_ver,
        prev_index_version=prev_ver,
        registry_version=int(row["registry_version"]),
        perm_version=int(row["perm_version"]),
    )


async def read_runtime_state_from_pg(
    pool: AsyncConnectionPool,
    *,
    conn: Any | None = None,
    for_update: bool = False,
) -> RuntimeVersionState:
    """直接从 PostgreSQL 权威表读取当前正式版本与运行版本号（可选行锁用于事务串行化）。"""
    sql = (
        "SELECT active_index_version, prev_index_version, registry_version, perm_version "
        "FROM gateway_runtime_state WHERE id = 1"
        + (" FOR UPDATE;" if for_update else ";")
    )
    if conn is not None:
        row = await (await conn.execute(sql)).fetchone()
    else:
        async with pool.connection() as pooled_conn:
            row = await (await pooled_conn.execute(sql)).fetchone()
    return _row_to_runtime_state(row)


_SYNC_RUNTIME_STATE_LUA = """
local cur_active = redis.call('GET', KEYS[1])
local cur_prev   = redis.call('GET', KEYS[2])
local cur_reg_s  = redis.call('GET', KEYS[3])
local cur_perm_s = redis.call('GET', KEYS[4])

local new_reg       = tonumber(ARGV[3])
local new_perm      = tonumber(ARGV[4])
local allow_equal   = (ARGV[5] == '1')
local allow_rebuild = (ARGV[6] == '1')

local cur_reg  = cur_reg_s  and tonumber(cur_reg_s)  or nil
local cur_perm = cur_perm_s and tonumber(cur_perm_s) or nil

if (cur_reg ~= nil and new_reg < cur_reg) or (cur_perm ~= nil and new_perm < cur_perm) then
    return {0, cur_active or '', cur_prev or '', cur_reg_s or '', cur_perm_s or ''}
end

local all_present = (cur_active ~= false) and (cur_active ~= '')
    and (cur_prev ~= false) and (cur_reg ~= nil) and (cur_perm ~= nil)

if (not all_present) and (not allow_rebuild) then
    return {-1, cur_active or '', cur_prev or '', cur_reg_s or '', cur_perm_s or ''}
end

if all_present and new_reg == cur_reg and new_perm == cur_perm and (not allow_equal) then
    if cur_active == ARGV[1] and (ARGV[7] == '1' or ARGV[9] == '1') then
        if ARGV[7] == '1' then
            redis.call('PUBLISH', ARGV[8], ARGV[4])
        end
        if ARGV[9] == '1' then
            redis.call('PUBLISH', ARGV[10], ARGV[11])
        end
        return {1, cur_active, cur_prev, cur_reg_s, cur_perm_s}
    end
    return {0, cur_active, cur_prev, cur_reg_s, cur_perm_s}
end

redis.call('SET', KEYS[1], ARGV[1])
redis.call('SET', KEYS[2], ARGV[2])
redis.call('SET', KEYS[3], ARGV[3])
redis.call('SET', KEYS[4], ARGV[4])
if ARGV[7] == '1' then
    redis.call('PUBLISH', ARGV[8], ARGV[4])
end
if ARGV[9] == '1' then
    redis.call('PUBLISH', ARGV[10], ARGV[11])
end
return {1, ARGV[1], ARGV[2], ARGV[3], ARGV[4]}
"""


async def read_runtime_state_from_redis(redis_client: aioredis.Redis) -> RuntimeVersionState | None:
    """只读读取 Redis 运行版本副本；任意键缺失或格式损坏返回 None，Redis 真实故障直接抛异常。"""
    raw_active, raw_prev, raw_reg, raw_perm = await redis_client.mget(
        ACTIVE_INDEX_VERSION_KEY,
        PREV_INDEX_VERSION_KEY,
        REGISTRY_VERSION_KEY,
        PERM_VERSION_KEY,
    )
    if (
        raw_active is not None
        and raw_prev is not None
        and raw_reg is not None
        and raw_perm is not None
        and str(raw_active).strip()
        and str(raw_reg).strip().isdigit()
        and str(raw_perm).strip().isdigit()
    ):
        prev_clean = str(raw_prev).strip() or None
        return RuntimeVersionState(
            active_index_version=str(raw_active).strip(),
            prev_index_version=prev_clean,
            registry_version=int(str(raw_reg).strip()),
            perm_version=int(str(raw_perm).strip()),
        )
    return None


async def sync_runtime_state_to_redis(
    redis_client: aioredis.Redis,
    state: RuntimeVersionState,
    *,
    pool: AsyncConnectionPool | None = None,
    notify_policy: bool = False,
    notify_runtime: bool = False,
    event_type: str = "sync",
    allow_equal: bool = False,
    allow_rebuild: bool = False,
) -> bool:
    """原子版本比较后将 PostgreSQL 已提交的权威状态写入 Redis 副本，并按需广播失效通知。

    - 普通增量更新（`allow_rebuild=False`）仅在 4 个版本键均齐全且新版本不倒退时才覆写；
      若检测到任一副本键缺失（LRU 淘汰），绝不拿调用方携带的可能延迟旧状态填空：
      传入 `pool` 时当场回查 PostgreSQL 最新权威状态重建，否则直接拒绝返回 False；
    - 权威重建/初始化（`allow_rebuild=True`）仍保留现存键的单调防倒退校验，避免并发重建倒退；
    - 正常回滚时索引版本回到历史版本，但 `registry_version` 继续单调递增，可正常写入；
    - Redis 调用失败时直接抛出真实异常，严禁吞错。
    """
    runtime_payload = json.dumps({"event": event_type, **state.to_dict()}, ensure_ascii=False)
    res = await redis_client.eval(
        _SYNC_RUNTIME_STATE_LUA,
        4,
        ACTIVE_INDEX_VERSION_KEY,
        PREV_INDEX_VERSION_KEY,
        REGISTRY_VERSION_KEY,
        PERM_VERSION_KEY,
        state.active_index_version,
        state.prev_index_version or "",
        str(state.registry_version),
        str(state.perm_version),
        "1" if allow_equal else "0",
        "1" if allow_rebuild else "0",
        "1" if notify_policy else "0",
        POLICY_CHANGED_CHANNEL,
        "1" if notify_runtime else "0",
        RUNTIME_CHANGED_CHANNEL,
        runtime_payload,
    )
    code = int(res[0]) if res else 0
    if code == 1:
        return True
    if code == -1:
        if pool is not None:
            fresh_state = await read_runtime_state_from_pg(pool)
            logger.warning(
                "普通 Redis 副本更新发现版本键缺失 (event={}), 放弃写入调用方状态(active={}, reg={}, perm={})，"
                "改用 PostgreSQL 最新权威状态重建(active={}, reg={}, perm={})",
                event_type,
                state.active_index_version,
                state.registry_version,
                state.perm_version,
                fresh_state.active_index_version,
                fresh_state.registry_version,
                fresh_state.perm_version,
            )
            return await sync_runtime_state_to_redis(
                redis_client,
                fresh_state,
                notify_policy=notify_policy,
                notify_runtime=notify_runtime,
                event_type=f"{event_type}:rebuild",
                allow_equal=True,
                allow_rebuild=True,
            )
        logger.warning(
            "跳过普通 Redis 副本更新 (event={}): 副本键缺失且未提供 PostgreSQL 权威连接，拒绝用调用方状态(active={}, reg={}, perm={})补齐",
            event_type,
            state.active_index_version,
            state.registry_version,
            state.perm_version,
        )
        return False

    logger.warning(
        "跳过过期或重复的 Redis 运行版本副本写入 (event={}): 尝试写入 active={}, reg={}, perm={}；当前 Redis 为 active={}, reg={}, perm={}",
        event_type,
        state.active_index_version,
        state.registry_version,
        state.perm_version,
        res[1] if res and len(res) > 1 else None,
        res[3] if res and len(res) > 3 else None,
        res[4] if res and len(res) > 4 else None,
    )
    return False


async def resync_runtime_state_to_redis(
    pool: AsyncConnectionPool,
    redis_client: aioredis.Redis,
    *,
    notify_policy: bool = True,
    notify_runtime: bool = True,
) -> RuntimeVersionState:
    """仅从 PostgreSQL 权威状态补同步 Redis 副本并重发通知（不递增版本号、不重新发布、不倒退副本）。"""
    state = await read_runtime_state_from_pg(pool)
    await sync_runtime_state_to_redis(
        redis_client,
        state,
        notify_policy=notify_policy,
        notify_runtime=notify_runtime,
        event_type="resync",
        allow_equal=True,
        allow_rebuild=True,
    )
    logger.info(
        "已从 PostgreSQL 权威状态补同步 Redis 副本: active={}, prev={}, reg={}, perm={}",
        state.active_index_version,
        state.prev_index_version,
        state.registry_version,
        state.perm_version,
    )
    return state


async def get_runtime_state(
    pool: AsyncConnectionPool,
    redis_client: aioredis.Redis,
) -> RuntimeVersionState:
    """读取一致的正式运行版本状态：优先读 Redis 副本；若任一副本键被淘汰缺失则从 PostgreSQL 核实并原子重建。

    严格区分：
    - Redis 连接/调用失败 -> 直接抛出真实异常（绝不静默降级）；
    - Redis 可访问但副本键缺失（值为 None）或格式损坏 -> 查 PostgreSQL 权威表并回填 Redis 副本。
    """
    cached = await read_runtime_state_from_redis(redis_client)
    if cached is not None:
        return cached

    state = await read_runtime_state_from_pg(pool)
    await sync_runtime_state_to_redis(
        redis_client, state, event_type="rebuild", allow_equal=True, allow_rebuild=True
    )
    logger.warning(
        "检测到 Redis 运行版本副本键缺失，已从 PostgreSQL 核实并重建: active={}, prev={}, reg={}, perm={}",
        state.active_index_version,
        state.prev_index_version,
        state.registry_version,
        state.perm_version,
    )
    return state


async def bump_runtime_version_in_tx(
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
    if row is None and not require_state:
        return None
    return _row_to_runtime_state(row)


async def bump_runtime_version(
    pool: AsyncConnectionPool,
    redis_client: aioredis.Redis,
    *,
    bump_registry: bool = False,
    bump_perm: bool = False,
    event_type: str | None = None,
) -> RuntimeVersionState:
    """在 PostgreSQL 事务内递增运行版本号，提交成功后刷新 Redis 副本并按需广播变更事件。"""
    if not bump_registry and not bump_perm:
        raise ValueError("bump_registry 与 bump_perm 不能同时为 False")
    eff_event = event_type or ("policy_bump" if bump_perm and not bump_registry else "registry_bump")
    async with pool.connection() as conn:
        async with conn.transaction():
            new_state = await bump_runtime_version_in_tx(
                conn,
                bump_registry=bump_registry,
                bump_perm=bump_perm,
                require_state=True,
            )
            assert new_state is not None
    try:
        await sync_runtime_state_to_redis(
            redis_client,
            new_state,
            pool=pool,
            notify_policy=bump_perm,
            notify_runtime=True,
            event_type=eff_event,
        )
    except Exception as exc:
        raise PostCommitSyncError(
            f"PostgreSQL 运行版本已提交 (reg={new_state.registry_version}, perm={new_state.perm_version})，"
            f"但 Redis 副本刷新/通知失败: {type(exc).__name__}: {exc}",
            committed_result=new_state.to_dict(),
        ) from exc
    logger.info(
        "已递增并广播权威运行版本号: registry_version={}, perm_version={}",
        new_state.registry_version,
        new_state.perm_version,
    )
    return new_state
