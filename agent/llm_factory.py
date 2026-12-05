"""主备 LLM 构造工厂（ChatOpenAI.with_fallbacks + 真实异常日志回调）。"""

from __future__ import annotations

from typing import Any, Sequence

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables import Runnable
from langchain_core.tools import BaseTool
from langchain_openai import ChatOpenAI
from loguru import logger

from config.settings import Settings, get_settings


class _LLMErrorLoggingCallback(BaseCallbackHandler):
    """记录主模型真实异常日志，确保显式切换至备用模型时可追踪故障原因。"""

    def __init__(self, model_label: str) -> None:
        self.model_label = model_label

    def on_llm_error(self, error: BaseException, **kwargs: Any) -> None:
        logger.error(
            "LLM 调用异常 (model={}): {}: {} — 若已配置备用模型将显式切换",
            self.model_label,
            type(error).__name__,
            error,
        )


def build_chat_model(
    settings: Settings | None = None,
    *,
    tools: Sequence[BaseTool] | None = None,
    temperature: float = 0.0,
) -> Runnable:
    """构造主模型并在配置了备用模型时挂载 with_fallbacks（支持同时 bind_tools）。"""
    cfg = settings or get_settings()

    primary = ChatOpenAI(
        model=cfg.llm_model,
        api_key=cfg.openai_api_key,
        base_url=cfg.openai_base_url,
        temperature=temperature,
        timeout=60.0,
        max_retries=1,
        callbacks=[_LLMErrorLoggingCallback(f"primary:{cfg.llm_model}")],
    )
    primary_runnable: Runnable = primary.bind_tools(tools) if tools else primary

    has_fallback = bool(
        cfg.fallback_llm_model.strip()
        and cfg.fallback_openai_api_key.strip()
        and cfg.fallback_openai_base_url.strip()
    )
    if not has_fallback:
        logger.info("已初始化单 LLM 模型: {}", cfg.llm_model)
        return primary_runnable

    fallback = ChatOpenAI(
        model=cfg.fallback_llm_model,
        api_key=cfg.fallback_openai_api_key,
        base_url=cfg.fallback_openai_base_url,
        temperature=temperature,
        timeout=60.0,
        max_retries=1,
        callbacks=[_LLMErrorLoggingCallback(f"fallback:{cfg.fallback_llm_model}")],
    )
    fallback_runnable: Runnable = fallback.bind_tools(tools) if tools else fallback

    logger.info(
        "已初始化主备 LLM: primary={} -> fallback={}",
        cfg.llm_model,
        cfg.fallback_llm_model,
    )
    return primary_runnable.with_fallbacks([fallback_runnable])
