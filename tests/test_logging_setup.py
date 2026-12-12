"""Every process entry point configures logging: the agent workers used to skip it, so INFO from
the aibroker loggers (run start, gate decisions, exec event key names) never reached the container log."""
from __future__ import annotations

import logging
from functools import partial

import httpx
import pytest

from aibroker import logging_setup, monitor
from aibroker.agent import run_worker as rw
from aibroker.telemetry import notifier


async def test_run_worker_configures_logging_first(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(rw, "configure_logging", lambda: calls.append("logging"))

    def not_dumpable() -> bool:
        calls.append("dumpable")
        return False                       # stop the harness right after the first step

    monkeypatch.setattr(rw, "set_non_dumpable", not_dumpable)
    with pytest.raises(RuntimeError, match="non-dumpable"):
        await rw.run_worker()
    assert calls == ["logging", "dumpable"]


@pytest.mark.parametrize(("env", "expected"), [("INFO", logging.INFO), ("debug", logging.DEBUG),
                                               ("WARNING", logging.WARNING),
                                               ("no-such-level", logging.INFO)])
def test_configure_logging_uses_log_level(monkeypatch, env, expected):
    seen: dict = {}
    monkeypatch.setattr(logging_setup.get_settings(), "LOG_LEVEL", env)
    monkeypatch.setattr(logging_setup.logging, "basicConfig", lambda **kw: seen.update(kw))
    logging_setup.configure_logging()
    assert seen == {"level": expected, "format": logging_setup.LOG_FORMAT}


@pytest.fixture
def library_log_levels():
    """httpx / httpcore back at "inherit from root" (another import may have muted them)."""
    loggers = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    before = [logger.level for logger in loggers]
    for logger in loggers:
        logger.setLevel(logging.NOTSET)
    yield loggers
    for logger, level in zip(loggers, before, strict=True):
        logger.setLevel(level)


@pytest.mark.parametrize("env", ["INFO", "DEBUG"])
def test_http_client_loggers_stay_above_info(monkeypatch, library_log_levels, env):
    monkeypatch.setattr(logging_setup.get_settings(), "LOG_LEVEL", env)
    monkeypatch.setattr(logging_setup.logging, "basicConfig", lambda **kw: None)
    logging_setup.configure_logging()
    assert [logger.level for logger in library_log_levels] == [logging.WARNING] * 2


async def test_telegram_alert_does_not_log_the_bot_token(monkeypatch, caplog, library_log_levels):
    sent: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    settings = logging_setup.get_settings()
    monkeypatch.setattr(settings, "TELEGRAM_BOT_TOKEN", "42:test-bot-token")
    monkeypatch.setattr(settings, "OWNER_TELEGRAM_ID", 1)
    monkeypatch.setattr(notifier.httpx, "AsyncClient",
                        partial(httpx.AsyncClient, transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(logging_setup.logging, "basicConfig", lambda **kw: None)
    logging_setup.configure_logging()
    with caplog.at_level(logging.INFO):
        await notifier._post("probe")
    assert sent and "test-bot-token" in sent[0]      # the request really went through httpx
    assert "test-bot-token" not in caplog.text


async def test_monitor_uses_the_shared_logging_setup(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(monitor, "configure_logging", lambda: calls.append("logging"))

    async def stop_here() -> None:
        calls.append("engine")
        raise RuntimeError("stop")

    monkeypatch.setattr(monitor, "init_engine", stop_here)
    with pytest.raises(RuntimeError, match="stop"):
        await monitor.main()
    assert calls == ["logging", "engine"]
