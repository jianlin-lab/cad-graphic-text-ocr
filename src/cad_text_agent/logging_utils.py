"""本地日志配置与过期清理。"""

from __future__ import annotations

import logging
import os
import time
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path
from typing import List, Optional, Union

DEFAULT_RETENTION_DAYS = 180
DEFAULT_LOG_NAME = "cad_text_agent.log"


def cleanup_old_logs(
    log_dir: Union[str, Path],
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: Optional[float] = None,
) -> List[Path]:
    """删除超过保留期的本应用日志，返回已删除文件列表。

    清理范围严格限定为 ``cad_text_agent.log*``，不会碰触目录内其他
    应用的日志。
    """

    days = max(1, int(retention_days))
    directory = Path(log_dir).expanduser().resolve()
    if not directory.exists():
        return []
    cutoff = (time.time() if now is None else now) - days * 24 * 60 * 60
    removed: List[Path] = []
    for path in directory.glob(f"{DEFAULT_LOG_NAME}*"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                removed.append(path)
        except OSError:
            # 日志被其他进程占用时不应阻断主任务。
            continue
    return removed


def configure_logging(
    log_dir: Union[str, Path],
    *,
    level: Union[int, str] = logging.INFO,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    logger_name: str = "cad_text_agent",
    console: bool = False,
) -> logging.Logger:
    """配置每日轮换、最长保留 180 天的本地日志。

    重复调用是幂等的：同一个 logger 不会反复增加处理器。
    """

    days = max(1, int(retention_days))
    directory = Path(log_dir).expanduser().resolve()
    directory.mkdir(parents=True, exist_ok=True)
    cleanup_old_logs(directory, retention_days=days)

    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False
    log_path = (directory / DEFAULT_LOG_NAME).resolve()

    existing_file_handler = next(
        (
            handler
            for handler in logger.handlers
            if isinstance(handler, TimedRotatingFileHandler)
            and Path(handler.baseFilename).resolve() == log_path
        ),
        None,
    )
    formatter = logging.Formatter(
        fmt="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # 同名 logger 被重新配置到另一目录时，关闭旧句柄，避免日志重复
    # 写入与 Windows 上的文件占用。
    for handler in tuple(logger.handlers):
        if (
            isinstance(handler, TimedRotatingFileHandler)
            and Path(handler.baseFilename).resolve() != log_path
        ):
            logger.removeHandler(handler)
            handler.close()
    if existing_file_handler is None:
        file_handler = TimedRotatingFileHandler(
            log_path,
            when="midnight",
            interval=1,
            backupCount=days,
            encoding="utf-8",
            delay=True,
            utc=False,
        )
        file_handler.suffix = "%Y-%m-%d"
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    else:
        existing_file_handler.backupCount = days
        existing_file_handler.setFormatter(formatter)

    if console and not any(
        getattr(handler, "_cad_text_console", False) for handler in logger.handlers
    ):
        console_handler = logging.StreamHandler()
        console_handler._cad_text_console = True  # type: ignore[attr-defined]
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    logger.debug("日志已配置：%s，保留 %s 天", log_path, days)
    return logger


def default_log_directory() -> Path:
    """获取环境变量覆盖后的默认日志目录。"""

    return Path(os.getenv("CAD_TEXT_LOG_DIR", "logs")).expanduser().resolve()


def get_logger(name: str = "cad_text_agent") -> logging.Logger:
    """获取已配置 logger；首次使用时自动建立本地日志。"""

    logger = logging.getLogger(name)
    if not logger.handlers:
        return configure_logging(default_log_directory(), logger_name=name)
    return logger


__all__ = [
    "DEFAULT_LOG_NAME",
    "DEFAULT_RETENTION_DAYS",
    "cleanup_old_logs",
    "configure_logging",
    "default_log_directory",
    "get_logger",
]
