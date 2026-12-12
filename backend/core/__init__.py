"""后端基础设施核心（配置、日志、数据库/缓存连接、表结构与下游服务注册表）。"""

from backend.core.settings import FRONTEND_DIST_DIR, MOCK_FIXTURES_DIR, PROJECT_ROOT, Settings, get_settings

__all__ = ["FRONTEND_DIST_DIR", "MOCK_FIXTURES_DIR", "PROJECT_ROOT", "Settings", "get_settings"]
