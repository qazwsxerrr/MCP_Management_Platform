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
