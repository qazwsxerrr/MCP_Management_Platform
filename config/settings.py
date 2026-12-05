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

    # 日志配置
    log_level: str = Field("INFO", alias="LOG_LEVEL")

    @property
    def mcp_servers_config_path(self) -> Path:
        path = Path(self.mcp_servers_config)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        return path


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取单例配置对象。"""
    return Settings()
