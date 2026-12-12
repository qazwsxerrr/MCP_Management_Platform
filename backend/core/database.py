"""PostgreSQL (pgvector + 默认 dict_row)、Redis 与在线 Embedding 客户端工厂。"""

from __future__ import annotations

import asyncio
import sys

import redis.asyncio as aioredis
from langchain_openai import OpenAIEmbeddings
from loguru import logger
from pgvector.psycopg import register_vector_async
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from backend.core.settings import Settings, get_settings

REGISTRY_VERSION_KEY = "mcp:registry_version"
PERM_VERSION_KEY = "mcp:perm_version"
POLICY_CHANGED_CHANNEL = "mcp:policy_changed"
ACTIVE_INDEX_VERSION_KEY = "mcp:active_index_version"
PREV_INDEX_VERSION_KEY = "mcp:prev_index_version"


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
    """构造官方 OpenAIEmbeddings（关闭 tiktoken 预编码以兼容 BAAI/bge-m3 等非 OpenAI 端点）。"""
    cfg = settings or get_settings()
    return OpenAIEmbeddings(
        model=cfg.embedding_model,
        api_key=cfg.embedding_api_key,
        base_url=cfg.embedding_base_url,
        chunk_size=chunk_size,
        max_retries=2,
        request_timeout=60.0,
        check_embedding_ctx_length=False,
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


async def get_registry_version(redis_client: aioredis.Redis) -> str:
    """读取工具注册表当前版本号（用于检索缓存与 BM25 内存快照逻辑失效）。"""
    val = await redis_client.get(REGISTRY_VERSION_KEY)
    return str(val) if val is not None else "0"


async def bump_registry_version(redis_client: aioredis.Redis) -> int:
    """递增工具注册表版本号，毫秒级逻辑失效所有网关检索缓存与 BM25 快照。"""
    new_ver = int(await redis_client.incr(REGISTRY_VERSION_KEY))
    logger.info("已递增 Redis 工具注册表版本号: {}={}", REGISTRY_VERSION_KEY, new_ver)
    return new_ver


async def get_perm_version(redis_client: aioredis.Redis) -> str:
    """读取权限策略当前版本号（用于本地策略缓存与检索缓存逻辑失效）。"""
    val = await redis_client.get(PERM_VERSION_KEY)
    return str(val) if val is not None else "0"


async def bump_perm_version(redis_client: aioredis.Redis) -> int:
    """递增权限策略版本号并通过 Redis Pub/Sub 广播失效事件。"""
    new_ver = int(await redis_client.incr(PERM_VERSION_KEY))
    await redis_client.publish(POLICY_CHANGED_CHANNEL, str(new_ver))
    logger.info("已递增并广播权限策略版本号: {}={}", PERM_VERSION_KEY, new_ver)
    return new_ver


async def get_active_index_version(redis_client: aioredis.Redis) -> str:
    """读取当前线上生效的影子索引版本号（缺失直接报错，禁止隐式降级）。"""
    val = await redis_client.get(ACTIVE_INDEX_VERSION_KEY)
    if not val or not str(val).strip():
        raise RuntimeError(
            f"Redis 缺少生效索引版本键 {ACTIVE_INDEX_VERSION_KEY}，请先运行 python -m backend.cli.seed 初始化。"
        )
    return str(val).strip()


async def get_prev_index_version(redis_client: aioredis.Redis) -> str | None:
    """读取上一次切流前的生效索引版本号（用于一键回滚）。"""
    val = await redis_client.get(PREV_INDEX_VERSION_KEY)
    return str(val).strip() if val and str(val).strip() else None


async def set_active_index_version(
    redis_client: aioredis.Redis,
    index_version: str,
    *,
    record_previous: bool = True,
) -> tuple[str | None, str]:
    """原子切换 Redis 当前生效索引版本指针，并按需记录上一版本供秒级回滚。"""
    target = index_version.strip()
    if not target:
        raise ValueError("index_version 不能为空")
    old_raw = await redis_client.get(ACTIVE_INDEX_VERSION_KEY)
    old_ver = str(old_raw).strip() if old_raw and str(old_raw).strip() else None
    async with redis_client.pipeline(transaction=True) as pipe:
        if record_previous and old_ver and old_ver != target:
            pipe.set(PREV_INDEX_VERSION_KEY, old_ver)
        pipe.set(ACTIVE_INDEX_VERSION_KEY, target)
        await pipe.execute()
    logger.info("已切换线上生效索引版本: {} -> {}", old_ver or "<none>", target)
    return old_ver, target
