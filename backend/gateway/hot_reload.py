"""数据面运行时配置刷新入口（当前托管权限变更通知监听；后续 03/02 阶段接入 PG 权威配置加载、定期全量核对与本地视图切换）。"""

from __future__ import annotations

from backend.gateway.policy import PolicyEngine


class GatewayRuntimeReloader:
    """数据面运行时刷新生命周期管理器。"""

    def __init__(self, *, policy_engine: PolicyEngine) -> None:
        self.policy_engine = policy_engine

    async def start(self) -> None:
        """启动数据面变更通知监听。"""
        await self.policy_engine.start_invalidation_listener()

    async def stop(self) -> None:
        """停止数据面变更通知监听。"""
        await self.policy_engine.stop_invalidation_listener()
