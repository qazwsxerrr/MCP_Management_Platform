"""三层缓存精简组件：本地工具元数据 TTLCache、下游协议 CacheConfig 与结果缓存（含实体标签失效）。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

import redis.asyncio as aioredis
from cachetools import TTLCache
from fastmcp.client.client import CacheConfig

RESULT_CACHE_PREFIX = "mcp:res:v1"
ENTITY_TAG_PREFIX = "mcp:tag"

_INVALIDATE_TAG_LUA = """
local keys = redis.call('SMEMBERS', KEYS[1])
local deleted = 0
for i = 1, #keys, 500 do
    local j = math.min(i + 499, #keys)
    deleted = deleted + redis.call('DEL', unpack(keys, i, j))
end
redis.call('DEL', KEYS[1])
return deleted
"""


def build_downstream_cache_config() -> CacheConfig:
    """构造下游 MCP 元数据拉取协议缓存配置（遵守 ttlMs，强制 share_public=False 防跨租户串数据）。"""
    return CacheConfig(share_public=False, default_ttl_ms=0)


class MetadataLocalCache:
    """第①层：网关本地工具元数据缓存（按需缓存 tool_registry JOIN mcp_server 记录）。"""

    def __init__(self, *, ttl_sec: float = 60.0, maxsize: int = 512) -> None:
        self._enabled = ttl_sec > 0 and maxsize > 0
        self._cache: TTLCache[tuple[str, str], dict[str, Any]] = TTLCache(
            maxsize=max(1, maxsize), ttl=max(1.0, float(ttl_sec))
        )
        self._last_version: str | None = None
        self.hits = 0
        self.misses = 0

    def _sync_version(self, registry_version: str) -> None:
        if self._last_version is not None and self._last_version != registry_version:
            self._cache.clear()
        self._last_version = registry_version

    def get(self, registry_version: str, tool_name: str) -> dict[str, Any] | None:
        if not self._enabled:
            self.misses += 1
            return None
        self._sync_version(registry_version)
        rec = self._cache.get((registry_version, tool_name))
        if rec is None:
            self.misses += 1
            return None
        self.hits += 1
        return dict(rec)

    def set(self, registry_version: str, tool_name: str, record: Mapping[str, Any]) -> None:
        if not self._enabled:
            return
        self._sync_version(registry_version)
        self._cache[(registry_version, tool_name)] = dict(record)

    def clear(self) -> None:
        self._cache.clear()


class ResultCacheManager:
    """第③层：工具调用结果缓存（默认关闭、白名单、五维防泄漏 Key、写后实体标签原子失效）。"""

    def __init__(self, redis_client: aioredis.Redis, *, enabled: bool = True) -> None:
        self.redis = redis_client
        self.enabled = enabled

    def is_cacheable(self, rec: Mapping[str, Any]) -> bool:
        """白名单门禁：总开关开启 + cacheable=true + cache_ttl_sec>0。"""
        return (
            self.enabled
            and bool(rec.get("cacheable"))
            and int(rec.get("cache_ttl_sec") or 0) > 0
        )

    @staticmethod
    def build_key(
        *,
        tenant_id: str,
        user_id: str,
        tool_name: str,
        schema_version: str,
        clean_args: Mapping[str, Any],
        server_url: str | None = None,
    ) -> str:
        """五维防泄漏 Key（含可选路由地址指纹）：tenant + user + tool + schema_version + canonical_args (+ route)。"""
        canonical_args = json.dumps(clean_args, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        args_hash = hashlib.sha256(canonical_args.encode("utf-8")).hexdigest()[:32]
        if server_url and server_url.strip():
            route_hash = hashlib.sha256(server_url.strip().encode("utf-8")).hexdigest()[:12]
            return f"{RESULT_CACHE_PREFIX}:{tenant_id}:{user_id}:{tool_name}:{schema_version}:{route_hash}:{args_hash}"
        return f"{RESULT_CACHE_PREFIX}:{tenant_id}:{user_id}:{tool_name}:{schema_version}:{args_hash}"

    @staticmethod
    def extract_entity_tag(
        *,
        tenant_id: str,
        rec: Mapping[str, Any],
        clean_args: Mapping[str, Any],
    ) -> tuple[str, str] | None:
        """按工具声明的 cache_entity_type / cache_entity_arg 提取实体标签 (label, redis_tag_key)。"""
        entity_type = (rec.get("cache_entity_type") or "").strip()
        entity_arg = (rec.get("cache_entity_arg") or "").strip()
        if not entity_type or not entity_arg:
            return None
        raw_val = clean_args.get(entity_arg)
        if not isinstance(raw_val, (str, int, float)) or isinstance(raw_val, bool):
            return None
        entity_id = str(raw_val).strip()
        if not entity_id:
            return None
        return f"{entity_type}:{entity_id}", f"{ENTITY_TAG_PREFIX}:{tenant_id}:{entity_type}:{entity_id}"

    async def get(self, key: str) -> tuple[bool, Any]:
        """读取结果缓存，返回 (hit, payload)。"""
        raw = await self.redis.get(key)
        if raw is None:
            return False, None
        return True, json.loads(raw)

    async def set(
        self,
        *,
        key: str,
        payload: Any,
        ttl_sec: int,
        tag_key: str | None = None,
    ) -> None:
        """写入结果缓存；如有实体标签则同步登记到标签 Set。"""
        serialized = json.dumps(payload, ensure_ascii=False)
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.set(key, serialized, ex=ttl_sec)
            if tag_key:
                pipe.sadd(tag_key, key)
                pipe.expire(tag_key, ttl_sec + 60)
            await pipe.execute()

    async def invalidate_entity(
        self,
        *,
        tenant_id: str,
        rec: Mapping[str, Any],
        clean_args: Mapping[str, Any],
    ) -> list[str]:
        """非缓存白名单工具调用成功后，若声明了实体标签则原子删除关联结果缓存。"""
        if not self.enabled or bool(rec.get("cacheable")):
            return []
        tag = self.extract_entity_tag(tenant_id=tenant_id, rec=rec, clean_args=clean_args)
        if tag is None:
            return []
        label, tag_key = tag
        await self.redis.eval(_INVALIDATE_TAG_LUA, 1, tag_key)
        return [label]
