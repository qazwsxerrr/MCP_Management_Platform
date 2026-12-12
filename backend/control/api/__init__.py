"""MCP 管理平台控制面管理接口（FastAPI 路由、后台任务与统一入口）。"""

from backend.control.api.app import create_web_api_app

__all__ = ["create_web_api_app"]
