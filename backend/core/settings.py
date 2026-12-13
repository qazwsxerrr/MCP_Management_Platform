"""环境变量配置加载（pydantic-settings）。"""

from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
FRONTEND_DIST_DIR = PROJECT_ROOT / "frontend" / "dist"
MOCK_FIXTURES_DIR = PROJECT_ROOT / "mock_fleet" / "fixtures"


class Settings(BaseSettings):
    """全局运行配置。"""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 数据库与缓存
    database_url: str = Field(..., alias="DATABASE_URL")
    database_host_override: str = Field("", alias="DATABASE_HOST_OVERRIDE")
    redis_url: str = Field(..., alias="REDIS_URL")

    # 网关与下游 Mock MCP 地址
    gateway_host: str = Field("127.0.0.1", alias="GATEWAY_HOST")
    gateway_port: int = Field(8000, alias="GATEWAY_PORT")
    gateway_mcp_url: str = Field("http://127.0.0.1:8000/mcp", alias="GATEWAY_MCP_URL")
    mock_mcp_url: str = Field("http://127.0.0.1:8002/mcp", alias="MOCK_MCP_URL")
    downstream_endpoint_overrides: str = Field("", alias="DOWNSTREAM_ENDPOINT_OVERRIDES")
    web_api_host: str = Field("127.0.0.1", alias="WEB_API_HOST")
    web_api_port: int = Field(8005, alias="WEB_API_PORT")
    mcp_servers_config: str = Field("config/mcp_servers.yaml", alias="MCP_SERVERS_CONFIG")

    # 数据面全量核对与控制面下游变更发现周期
    gateway_reconcile_interval_sec: float = Field(15.0, alias="GATEWAY_RECONCILE_INTERVAL_SEC")
    downstream_watch_enabled: bool = Field(True, alias="DOWNSTREAM_WATCH_ENABLED")
    downstream_watch_poll_interval_sec: float = Field(60.0, alias="DOWNSTREAM_WATCH_POLL_INTERVAL_SEC")

    # 主 LLM 配置
    openai_api_key: str = Field(..., alias="OPENAI_API_KEY")
    openai_base_url: str = Field(..., alias="OPENAI_BASE_URL")
    llm_model: str = Field(..., alias="LLM_MODEL")

    # 显式备用 LLM 配置（可选，主模型异常记日志后显式切换）
    fallback_openai_api_key: str = Field("", alias="FALLBACK_OPENAI_API_KEY")
    fallback_openai_base_url: str = Field("", alias="FALLBACK_OPENAI_BASE_URL")
    fallback_llm_model: str = Field("", alias="FALLBACK_LLM_MODEL")

    # 在线 Embedding 模型配置
    embedding_api_key: str = Field(..., alias="EMBEDDING_API_KEY")
    embedding_base_url: str = Field(..., alias="EMBEDDING_BASE_URL")
    embedding_model: str = Field("BAAI/bge-m3", alias="EMBEDDING_MODEL")
    embedding_dim: int = Field(1024, alias="EMBEDDING_DIM")

    # 在线 Rerank 模型配置（未单独设置 API Key / Base URL 时默认复用 Embedding 端点）
    rerank_api_key: str = Field("", alias="RERANK_API_KEY")
    rerank_base_url: str = Field("", alias="RERANK_BASE_URL")
    rerank_model: str = Field("BAAI/bge-reranker-v2-m3", alias="RERANK_MODEL")
    rerank_timeout_sec: float = Field(30.0, alias="RERANK_TIMEOUT_SEC")

    # 同义词与域别名配置路径
    synonyms_config: str = Field("config/synonyms.yaml", alias="SYNONYMS_CONFIG")

    # JWT 认证配置（网关仅需 JWT_JWKS_URI 或 JWT_PUBLIC_KEY / JWT_PUBLIC_KEY_PATH；私钥仅供本地客户端/测试签发）
    jwt_jwks_uri: str = Field("", alias="JWT_JWKS_URI")
    jwt_public_key: str = Field("", alias="JWT_PUBLIC_KEY")
    jwt_public_key_path: str = Field("", alias="JWT_PUBLIC_KEY_PATH")
    jwt_private_key_path: str = Field("", alias="JWT_PRIVATE_KEY_PATH")
    jwt_issuer: str = Field("mcp-management-platform", alias="JWT_ISSUER")
    jwt_audience: str = Field("mcp-gateway", alias="JWT_AUDIENCE")
    jwt_algorithm: str = Field("RS256", alias="JWT_ALGORITHM")
    jwt_token_ttl_sec: int = Field(900, alias="JWT_TOKEN_TTL_SEC")

    # 日志配置
    log_level: str = Field("INFO", alias="LOG_LEVEL")

    @model_validator(mode="after")
    def _apply_database_host_override(self) -> "Settings":
        """容器内按需将 DATABASE_URL 中的本地回环地址替换为容器服务名，避免重复硬编码凭据。"""
        host_override = self.database_host_override.strip()
        if host_override and self.database_url:
            parts = urlsplit(self.database_url)
            if parts.hostname in {"127.0.0.1", "localhost"}:
                auth = ""
                if parts.username is not None:
                    auth = parts.username
                    if parts.password is not None:
                        auth += f":{parts.password}"
                    auth += "@"
                port = f":{parts.port}" if parts.port is not None else ""
                self.database_url = urlunsplit(
                    (parts.scheme, f"{auth}{host_override}{port}", parts.path, parts.query, parts.fragment)
                )
        return self

    def resolve_project_path(self, raw_path: str) -> Path:
        path = Path(raw_path)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path

    @property
    def mcp_servers_config_path(self) -> Path:
        path = Path(self.mcp_servers_config)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path

    @property
    def synonyms_config_path(self) -> Path:
        path = Path(self.synonyms_config)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path

    @property
    def effective_rerank_api_key(self) -> str:
        key = self.rerank_api_key.strip() or self.embedding_api_key.strip()
        if not key:
            raise ValueError("未配置 RERANK_API_KEY（且 EMBEDDING_API_KEY 为空）")
        return key

    @property
    def effective_rerank_base_url(self) -> str:
        url = (self.rerank_base_url.strip() or self.embedding_base_url.strip()).rstrip("/")
        if not url:
            raise ValueError("未配置 RERANK_BASE_URL（且 EMBEDDING_BASE_URL 为空）")
        return url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取单例配置对象。"""
    return Settings()
