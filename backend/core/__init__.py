"""后端公共基础设施核心（配置、日志、数据库/缓存连接、显式初始化 DDL 与只读服务连接类型）。"""

from backend.core.settings import FRONTEND_DIST_DIR, MOCK_FIXTURES_DIR, PROJECT_ROOT, Settings, get_settings

__all__ = ["FRONTEND_DIST_DIR", "MOCK_FIXTURES_DIR", "PROJECT_ROOT", "Settings", "get_settings"]
