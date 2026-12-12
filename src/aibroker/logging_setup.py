"""Process logging setup shared by every entry point (api, monitor, agent workers).

The agent workers used to skip it, so the root logger stayed at Python's default WARNING and
every INFO line of the aibroker loggers (run start, gate decisions, exec event key names) was dropped.
"""
from __future__ import annotations

import logging

from aibroker.config import get_settings

LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# These log every request URL at INFO, and some URLs carry a credential (the Telegram Bot API
# puts the bot token in the path, an OAuth callback carries its code). They never go below
# WARNING, whatever LOG_LEVEL says.
_URL_LOGGING_LIBRARIES = ("httpx", "httpcore")


def configure_logging() -> None:
    """Root logging at LOG_LEVEL (env, default INFO); an unknown level name falls back to INFO.
    Request-URL logging of the HTTP client libraries stays off."""
    level = getattr(logging, get_settings().LOG_LEVEL.upper(), logging.INFO)
    logging.basicConfig(level=level, format=LOG_FORMAT)
    for name in _URL_LOGGING_LIBRARIES:
        logging.getLogger(name).setLevel(logging.WARNING)
