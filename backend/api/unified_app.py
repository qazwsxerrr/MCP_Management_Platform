"""供 langgraph.json http.app 挂载的 4 合 1 统一平台应用实例。"""

from __future__ import annotations

from backend.core.settings import get_settings
from backend.gateway.auth import ensure_dev_keypair
from backend.api.app import create_unified_app

_settings = get_settings()
if _settings.jwt_private_key_path.strip() and _settings.jwt_public_key_path.strip():
    ensure_dev_keypair(
        _settings.resolve_project_path(_settings.jwt_private_key_path.strip()),
        _settings.resolve_project_path(_settings.jwt_public_key_path.strip()),
    )

app = create_unified_app()
