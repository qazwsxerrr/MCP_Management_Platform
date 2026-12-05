"""PostgreSQL (pgvector)、Redis 与在线 Embedding 客户端工厂。"""

from __future__ import annotations

import asyncio
import sys
from typing import Sequence

import redis.asyncio as aioredis
from loguru import logger
from openai import AsyncOpenAI
from pgvector.psycopg import register_vector_async
from psycopg_pool import AsyncConnectionPool

from config.settings import Settings, get_settings


def ensure_selector_event_loop_on_windows() -> None:
    """psycopg 3 异步模式在 Windows 上要求 SelectorEventLoop，不支持 ProactorEventLoop。"""
    if sys.platform == "win32":
        policy = asyncio.get_event_loop_policy()
        if not isinstance(policy, asyncio.WindowsSelectorEventLoopPolicy):
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


async def create_pg_pool(
    settings: Settings | None = None,
    *,
    min_size: int = 2,
    max_size: int = 10,
) -> AsyncConnectionPool:
    """创建并打开已注册 pgvector 编解码器的 PostgreSQL 异步连接池。"""
    cfg = settings or get_settings()
    pool = AsyncConnectionPool(
        conninfo=cfg.database_url,
        min_size=min_size,
        max_size=max_size,
        open=False,
        configure=register_vector_async,
    )
    await pool.open(wait=True)
    # 立即执行一次真实连通性验证，失败直接抛异常
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT 1;")
            await cur.fetchone()
    logger.info("PostgreSQL 连接池已就绪 (min={}, max={})", min_size, max_size)
    return pool


async def create_redis_client(settings: Settings | None = None) -> aioredis.Redis:
    """创建 Redis 异步客户端并立即 ping 校验连通性。"""
    cfg = settings or get_settings()
    client = aioredis.from_url(cfg.redis_url, decode_responses=True)
    pong = await client.ping()
    if not pong:
        raise RuntimeError(f"Redis ping 校验失败: {cfg.redis_url}")
    logger.info("Redis 异步客户端已就绪")
    return client


class EmbeddingClient:
    """基于官方 openai.AsyncOpenAI 的在线 Embedding 客户端封装。"""

    def __init__(self, settings: Settings | None = None, *, batch_size: int = 32) -> None:
        cfg = settings or get_settings()
        self.model = cfg.embedding_model
        self.expected_dim = cfg.embedding_dim
        self.batch_size = batch_size
        self._client = AsyncOpenAI(
            api_key=cfg.embedding_api_key,
            base_url=cfg.embedding_base_url,
            timeout=60.0,
            max_retries=2,
        )

    async def embed_texts(self, texts: Sequence[str]) -> list[list[float]]:
        """批量向量化文本并校验返回维度；接口失败直接抛出真实异常。"""
        if not texts:
            return []

        vectors: list[list[float]] = []
        items = list(texts)
        for start in range(0, len(items), self.batch_size):
            batch = items[start : start + self.batch_size]
            resp = await self._client.embeddings.create(
                model=self.model,
                input=batch,
            )
            sorted_data = sorted(resp.data, key=lambda item: item.index)
            for item in sorted_data:
                vec = list(item.embedding)
                if len(vec) != self.expected_dim:
                    raise ValueError(
                        f"Embedding 维度不匹配: 期望 {self.expected_dim}, 实际 {len(vec)} (model={self.model})"
                    )
                vectors.append(vec)
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        """单条查询文本向量化。"""
        result = await self.embed_texts([text])
        return result[0]

    async def aclose(self) -> None:
        await self._client.close()


def create_embedding_client(settings: Settings | None = None) -> EmbeddingClient:
    """创建在线 Embedding 客户端。"""
    return EmbeddingClient(settings=settings)
