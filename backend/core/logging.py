"""结构化日志配置（loguru + contextvars 全局 trace_id）。"""

from __future__ import annotations

import sys
from contextvars import ContextVar
from pathlib import Path

from loguru import logger

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
LOG_FILE_PATH = PROJECT_ROOT / "logs" / "app.log"
trace_id_var: ContextVar[str] = ContextVar("trace_id", default="-")
_configured: bool = False


def set_trace_id(trace_id: str | None) -> None:
    """绑定当前异步上下文的 trace_id。"""
    trace_id_var.set(trace_id.strip() if trace_id and trace_id.strip() else "-")


def get_trace_id() -> str:
    """读取当前异步上下文的 trace_id。"""
    return trace_id_var.get()


def _patch_record(record: dict) -> None:
    record["extra"]["trace_id"] = trace_id_var.get()


def setup_logging(level: str = "INFO") -> None:
    """初始化全局 loguru 格式与 trace_id 注入。"""
    global _configured
    if _configured:
        return

    logger.remove()
    logger.configure(patcher=_patch_record)
    fmt = (
        "<green>{time:YYYY-MM-DD HH:mm:ss.SSS}</green> | "
        "<level>{level: <8}</level> | "
        "trace=<cyan>{extra[trace_id]}</cyan> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - "
        "<level>{message}</level>"
    )
    logger.add(sys.stderr, level=level.upper(), format=fmt, backtrace=False, diagnose=False)
    LOG_FILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    logger.add(
        LOG_FILE_PATH,
        level=level.upper(),
        format=fmt,
        rotation="20 MB",
        retention="7 days",
        encoding="utf-8",
        backtrace=False,
        diagnose=False,
    )
    _configured = True
