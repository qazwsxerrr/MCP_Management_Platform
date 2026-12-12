"""数据面运行时配置刷新入口（托管权限/运行时变更广播监听与本地缓存即时失效；后续 02 阶段补充定期全量核对）。"""

from __future__ import annotations

from backend.gateway.cache import MetadataLocalCache
from backend.gateway.policy import PolicyEngine


class GatewayRuntimeReloader:
    """数据面运行时刷新生命周期管理器。"""

    def __init__(
        self,
        *,
        policy_engine: PolicyEngine,
        metadata_cache: MetadataLocalCache | None = None,
    ) -> None:
        self.policy_engine = policy_engine
        self.metadata_cache = metadata_cache

    def _on_runtime_changed(self) -> None:
        if self.metadata_cache is not None:
            self.metadata_cache.clear()

    async def start(self) -> None:
        """启动数据面变更通知监听（同时监听权限策略与运行时版本变更频道）。"""
        await self.policy_engine.start_invalidation_listener(on_runtime_changed=self._on_runtime_changed)

    async def stop(self) -> None:
        """停止数据面变更通知监听。"""
        await self.policy_engine.stop_invalidation_listener()
