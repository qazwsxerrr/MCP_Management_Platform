"""在线 Cross-Encoder Reranker 客户端（标准 /v1/rerank，httpx 长连接 + pydantic + tenacity）。"""

from __future__ import annotations

import httpx
from loguru import logger
from pydantic import BaseModel, Field
from tenacity import AsyncRetrying, retry_if_exception_type, stop_after_attempt, wait_exponential


class _RerankResultItem(BaseModel):
    index: int = Field(..., ge=0)
    relevance_score: float


class _RerankResponse(BaseModel):
    results: list[_RerankResultItem]


class _RetryableRerankStatusError(RuntimeError):
    """429 / 5xx 可重试状态码异常。"""


class RerankerClient:
    """面向标准 /v1/rerank 协议（硅基流动 / LiteLLM / vLLM / TEI）的异步客户端。"""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        model: str,
        timeout_sec: float = 30.0,
    ) -> None:
        self.model = model
        self.endpoint = f"{base_url.rstrip('/')}/rerank"
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_sec),
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post_once(self, payload: dict) -> _RerankResponse:
        resp = await self._client.post(self.endpoint, json=payload)
        if resp.status_code == 429 or resp.status_code >= 500:
            body = resp.text[:400]
            logger.warning("Rerank 接口返回可重试状态码 {}: {}", resp.status_code, body)
            raise _RetryableRerankStatusError(f"Rerank 服务暂不可用 ({resp.status_code}): {body}")
        if resp.status_code >= 400:
            body = resp.text[:400]
            raise RuntimeError(f"Rerank 请求失败 ({resp.status_code}) [{self.endpoint}]: {body}")
        return _RerankResponse.model_validate(resp.json())

    async def rerank(self, query: str, documents: list[str], *, top_n: int | None = None) -> list[float]:
        """对 documents 交叉打分，返回与 documents 一一对应的分数列表；异常直接向上抛出。"""
        if not documents:
            return []
        payload: dict = {
            "model": self.model,
            "query": query,
            "documents": documents,
            "top_n": len(documents) if top_n is None else min(top_n, len(documents)),
            "return_documents": False,
        }
        parsed: _RerankResponse | None = None
        async for attempt in AsyncRetrying(
            stop=stop_after_attempt(3),
            wait=wait_exponential(multiplier=0.5, min=0.5, max=3.0),
            retry=retry_if_exception_type((
                httpx.TimeoutException,
                httpx.NetworkError,
                httpx.RemoteProtocolError,
                _RetryableRerankStatusError,
            )),
            reraise=True,
        ):
            with attempt:
                parsed = await self._post_once(payload)

        assert parsed is not None
        if not parsed.results:
            raise RuntimeError(f"Rerank 接口返回空 results (model={self.model}, docs={len(documents)})")

        scores = [0.0] * len(documents)
        seen: set[int] = set()
        for item in parsed.results:
            if not (0 <= item.index < len(documents)):
                raise RuntimeError(f"Rerank 返回越界 index={item.index} (docs={len(documents)})")
            scores[item.index] = float(item.relevance_score)
            seen.add(item.index)

        if len(seen) < min(len(documents), payload["top_n"]):
            raise RuntimeError(
                f"Rerank 返回结果不完整: expected>={min(len(documents), payload['top_n'])}, got={len(seen)}"
            )
        return scores
