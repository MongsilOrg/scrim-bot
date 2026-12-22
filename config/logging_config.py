import logging
import os
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler

from config.settings import settings


class KSTFormatter(logging.Formatter):
    def formatTime(self, record, datefmt=None):
        # utils.helpers, validators, logging_config 순환 import
        from utils.helpers import KST
        return datetime.fromtimestamp(record.created, tz=KST).strftime('%Y-%m-%d %H:%M:%S')


def _setup_logging() -> None:
    level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    handlers: list[logging.Handler] = [logging.StreamHandler()]

    # supervisord가 stdout을 이미 파일로 저장
    if settings.LOG_FILE and not os.getenv('SUPERVISOR_ENABLED'):
        os.makedirs(os.path.dirname(settings.LOG_FILE) or '.', exist_ok=True)
        handlers.append(RotatingFileHandler(
            settings.LOG_FILE, encoding='utf-8', maxBytes=10 * 1024 * 1024, backupCount=5,
        ))

    formatter = KSTFormatter('%(asctime)s | %(levelname)-7s | %(name)s | %(message)s')
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    for handler in handlers:
        handler.setFormatter(formatter)
        root_logger.addHandler(handler)

    for lib_logger_name in ('discord', 'discord.gateway', 'aiohttp', 'asyncio'):
        logging.getLogger(lib_logger_name).setLevel(logging.ERROR)
    logging.getLogger('discord.http').setLevel(logging.WARNING)


_setup_logging()


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(f'scrim-bot.{name}')


_log_once_at: dict[str, float] = {}


def log_once(key: str, ttl: float = 1800) -> bool:
    now = time.monotonic()
    last = _log_once_at.get(key)
    if last is not None and now - last < ttl:
        return False
    if len(_log_once_at) > 2000:
        for k in [k for k, t in _log_once_at.items() if now - t >= ttl]:
            del _log_once_at[k]
    _log_once_at[key] = now
    return True
