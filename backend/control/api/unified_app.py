"""供 langgraph.json http.app 挂载的独立控制面应用实例（不含数据面 FastMCP 网关）。"""

from __future__ import annotations

from backend.control.api.app import create_control_app

app = create_control_app()
