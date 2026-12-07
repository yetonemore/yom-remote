"""Server-side operator settings (non-secret) — BL-117 / host-config parity.

Persists under ``data/settings.json`` so the phone can set values without
editing ``.env`` / ``config.yaml`` (gitignored host files). Secrets never
live here — only display / operator UX fields.

Priority for machine nickname (display_name):
  1. settings.json ``machine_name`` (if non-empty) — phone-editable
  2. ``BRIDGE_MACHINE_NAME`` env / config load
  3. OS hostname
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

# Short display labels only — no paths, no control chars.
_NAME_RE = re.compile(r"^[\w .+\-()#]{1,40}$", re.UNICODE)


def settings_path(data_dir: str | Path) -> Path:
    return Path(data_dir).resolve() / "settings.json"


def load_settings(data_dir: str | Path) -> dict[str, Any]:
    path = settings_path(data_dir)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(data_dir: str | Path, data: dict[str, Any]) -> None:
    path = settings_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def get_machine_name(data_dir: str | Path) -> str:
    raw = load_settings(data_dir).get("machine_name", "")
    if not isinstance(raw, str):
        return ""
    return raw.strip()


def set_machine_name(data_dir: str | Path, name: str) -> str:
    """Validate and persist nickname. Empty string clears the override."""
    name = (name or "").strip()
    if name and not _NAME_RE.match(name):
        raise ValueError(
            "nickname must be 1–40 characters: letters, digits, spaces, "
            "._+-()#"
        )
    data = load_settings(data_dir)
    if name:
        data["machine_name"] = name
    else:
        data.pop("machine_name", None)
    save_settings(data_dir, data)
    return name
