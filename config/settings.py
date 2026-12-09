"""环境变量配置加载（pydantic-settings）。"""

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    """全局运行配置。"""

    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # 数据库与缓存
    database_url: str = Field(..., alias="DATABASE_URL")
    redis_url: str = Field(..., alias="REDIS_URL")

    # 网关与下游 Mock MCP 地址
    gateway_host: str = Field("127.0.0.1", alias="GATEWAY_HOST")
    gateway_port: int = Field(8000, alias="GATEWAY_PORT")
    gateway_mcp_url: str = Field("http://127.0.0.1:8000/mcp", alias="GATEWAY_MCP_URL")
    mock_mcp_url: str = Field("http://127.0.0.1:8002/mcp", alias="MOCK_MCP_URL")
    mcp_servers_config: str = Field("config/mcp_servers.yaml", alias="MCP_SERVERS_CONFIG")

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

    # 日志配置
    log_level: str = Field("INFO", alias="LOG_LEVEL")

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
