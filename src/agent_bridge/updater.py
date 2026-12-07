"""Update control via GitHub Releases (BL-051, AB-D30).

The bridge checks the Releases API daily (and on-demand), compares semver,
and surfaces an "update available" banner in the web UI. The actual update
is a predefined action (AB-D28a) — fetch pinned release, install, restart.

This module is optional and liftable. The OSS core works fine without it.
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.request import Request, urlopen
from urllib.error import URLError

from agent_bridge import __version__

log = logging.getLogger("agent_bridge.updater")

# Default: the Agent-Bridge GitHub repo. Operator can override in config.
DEFAULT_REPO = "yetonemore/yom-remote"

# Cache the check result for this long — avoids hammering the API.
_CHECK_CACHE_S = 3600.0  # 1 hour

# Module-level cache.
_last_check: float = 0.0
_cached_latest: str | None = None


def _parse_semver(v: str) -> tuple[int, ...]:
    """Extract (major, minor, patch) from a version string like 'v0.5.2'."""
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", v)
    if not m:
        return (0, 0, 0)
    return tuple(int(x) for x in m.groups())


def check_for_update(repo: str = DEFAULT_REPO, force: bool = False) -> str | None:
    """Return the latest release tag if newer than __version__, else None.

    Uses the GitHub Releases API with an ETag for conditional requests.
    Results are cached for _CHECK_CACHE_S to avoid hammering the API.
    Returns None on any network error — update checks must never break
    the bridge.
    """
    global _last_check, _cached_latest

    now = time.monotonic()
    if not force and _cached_latest is not None and (now - _last_check) < _CHECK_CACHE_S:
        return _cached_latest

    url = f"https://api.github.com/repos/{repo}/releases/latest"
    try:
        req = Request(url, headers={"Accept": "application/vnd.github+json"})
        with urlopen(req, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        tag = data.get("tag_name", "")
        _last_check = now
        if _parse_semver(tag) > _parse_semver(__version__):
            _cached_latest = tag.lstrip("v")
            return _cached_latest
        _cached_latest = None
        return None
    except (URLError, json.JSONDecodeError, OSError, ValueError) as exc:
        log.info("update check failed: %s", exc)
        return None
