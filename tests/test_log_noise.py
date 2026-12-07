"""Serve-log timestamps and Telegram poll-failure collapse."""

from __future__ import annotations

import logging

from uvicorn.logging import DefaultFormatter

from agent_bridge.log_setup import serve_log_config
from agent_bridge.telegram_bot import PollFailureNotice


def test_serve_log_config_timestamps_bridge_and_access():
    cfg = serve_log_config()
    assert "%(asctime)s" in cfg["formatters"]["default"]["fmt"]
    assert "%(asctime)s" in cfg["formatters"]["access"]["fmt"]
    assert cfg["loggers"]["agent_bridge"]["propagate"] is False
    assert "default" in cfg["loggers"]["agent_bridge"]["handlers"]

    default = DefaultFormatter(
        cfg["formatters"]["default"]["fmt"],
        datefmt=cfg["formatters"]["default"]["datefmt"],
        use_colors=False,
    )
    record = logging.LogRecord(
        "agent_bridge.telegram",
        logging.WARNING,
        __file__,
        1,
        "telegram getUpdates failed: getaddrinfo failed",
        (),
        None,
    )
    text = default.format(record)
    assert text[:4].isdigit()
    assert "telegram getUpdates failed: getaddrinfo failed" in text

    assert "client_addr" in cfg["formatters"]["access"]["fmt"]


def test_poll_failure_notice_rate_limits_same_text():
    clock = {"t": 1000.0}
    notice = PollFailureNotice(interval_s=60.0, now=lambda: clock["t"])
    first = notice.note("getaddrinfo failed")
    assert first == "telegram getUpdates failed: getaddrinfo failed"
    assert notice.note("getaddrinfo failed") is None
    clock["t"] += 10
    assert notice.note("getaddrinfo failed") is None
    changed = notice.note("HTTP Error 502: Bad Gateway")
    assert changed == "telegram getUpdates failed: HTTP Error 502: Bad Gateway"
    assert notice.note("HTTP Error 502: Bad Gateway") is None
    clock["t"] += 61
    again = notice.note("HTTP Error 502: Bad Gateway")
    assert again == "telegram getUpdates failed: HTTP Error 502: Bad Gateway (1 similar suppressed)"


def test_poll_failure_notice_resets_after_success():
    notice = PollFailureNotice(interval_s=60.0, now=lambda: 0.0)
    assert notice.note("getaddrinfo failed")
    assert notice.note("getaddrinfo failed") is None
    notice.reset()
    assert notice.note("getaddrinfo failed") == (
        "telegram getUpdates failed: getaddrinfo failed"
    )
