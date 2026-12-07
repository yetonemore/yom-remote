"""Timestamped serve logs.

Uvicorn's stock format is ``INFO: message`` with no time. ``agent_bridge``
loggers are not in that config, so they fall through to ``logging.lastResort``
and print the message alone. ``serve-combined.log`` then has no way to tell
an old Telegram DNS flood from a line written today.
"""

from __future__ import annotations

import copy
import logging.config

_DATEFMT = "%Y-%m-%dT%H:%M:%S"


def serve_log_config() -> dict:
    """Uvicorn dictConfig plus an ``agent_bridge`` logger, with timestamps."""
    from uvicorn.config import LOGGING_CONFIG

    cfg = copy.deepcopy(LOGGING_CONFIG)
    cfg["formatters"]["default"]["fmt"] = "%(asctime)s %(levelprefix)s %(message)s"
    cfg["formatters"]["default"]["datefmt"] = _DATEFMT
    cfg["formatters"]["default"]["use_colors"] = False
    cfg["formatters"]["access"]["fmt"] = (
        '%(asctime)s %(levelprefix)s %(client_addr)s - "%(request_line)s" %(status_code)s'
    )
    cfg["formatters"]["access"]["datefmt"] = _DATEFMT
    cfg["formatters"]["access"]["use_colors"] = False
    cfg["loggers"]["agent_bridge"] = {
        "handlers": ["default"],
        "level": "INFO",
        "propagate": False,
    }
    return cfg


def install_serve_logging() -> dict:
    """Apply :func:`serve_log_config` and return it for ``uvicorn.Config``."""
    cfg = serve_log_config()
    logging.config.dictConfig(cfg)
    return cfg
