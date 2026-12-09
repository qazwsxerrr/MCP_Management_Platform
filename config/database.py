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

from config.settings import Settings, get_settings
from gateway.reranker import RerankerClient

REGISTRY_VERSION_KEY = "mcp:registry_version"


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


def create_reranker(settings: Settings | None = None) -> RerankerClient:
    """构造在线 Cross-Encoder Reranker 客户端（真实调用、出错即停）。"""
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
