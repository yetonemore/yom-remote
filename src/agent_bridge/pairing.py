"""One-time host pairing PIN and hashed device credentials.

The operator generates a short PIN on the machine (`agent-bridge pair`).
The Android app exchanges that PIN once for a long device token, then stores
the token in the phone Keystore. The PIN file is hashed, one-shot, and
short-lived so the long `BRIDGE_AUTH_TOKEN` never has to be typed on a phone.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path

PIN_DIGITS = 8
PIN_TTL_S = 300
PIN_FILE = ".pairing"
DEVICES_FILE = "paired-devices.json"
MAX_DEVICES = 16


def _hash_secret(secret: str, salt: str = "") -> str:
    return hashlib.sha256((salt + secret).encode()).hexdigest()


def _write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)


class PairingStore:
    """File-backed pairing PIN + device-token store under the bridge data dir."""

    def __init__(self, data_dir: str):
        self._dir = Path(data_dir)
        self._pin_path = self._dir / PIN_FILE
        self._devices_path = self._dir / DEVICES_FILE

    def create_pin(self, ttl_s: int = PIN_TTL_S, now: float | None = None) -> str:
        pin = f"{secrets.randbelow(10 ** PIN_DIGITS):0{PIN_DIGITS}d}"
        salt = secrets.token_hex(16)
        created = time.time() if now is None else now
        payload = {
            "salt": salt,
            "pin_hash": _hash_secret(pin, salt),
            "expires_at": created + max(1, int(ttl_s)),
        }
        _write_private(self._pin_path, json.dumps(payload, indent=None))
        return pin

    def verify_pin(self, pin: str, now: float | None = None) -> bool:
        record = self._load_pin()
        if record is None:
            return False
        current = time.time() if now is None else now
        if current >= float(record.get("expires_at", 0)):
            self._clear_pin()
            return False
        candidate = str(pin or "").strip()
        if len(candidate) != PIN_DIGITS or not candidate.isdigit():
            return False
        expected = str(record.get("pin_hash") or "")
        salt = str(record.get("salt") or "")
        actual = _hash_secret(candidate, salt)
        if not expected or not hmac.compare_digest(actual, expected):
            return False
        self._clear_pin()
        return True

    def issue_device_token(self, device_name: str = "") -> str:
        token = secrets.token_urlsafe(32)
        devices = self._load_devices()
        name = " ".join(str(device_name or "").split())[:64]
        devices.append(
            {
                "id": secrets.token_hex(8),
                "name": name,
                "token_hash": _hash_secret(token),
                "created_at": time.time(),
            }
        )
        if len(devices) > MAX_DEVICES:
            devices = devices[-MAX_DEVICES:]
        self._save_devices(devices)
        return token

    def check_device_token(self, token: str) -> bool:
        candidate = str(token or "")
        if not candidate:
            return False
        hashed = _hash_secret(candidate)
        matched = False
        for device in self._load_devices():
            stored = str(device.get("token_hash") or "")
            if stored and hmac.compare_digest(hashed, stored):
                matched = True
                # Keep scanning so comparison cost does not leak which device.
        return matched

    def device_count(self) -> int:
        return len(self._load_devices())

    def revoke_all_devices(self) -> int:
        count = self.device_count()
        if self._devices_path.exists():
            self._devices_path.unlink()
        return count

    def _load_pin(self) -> dict | None:
        try:
            payload = json.loads(self._pin_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        return payload

    def _clear_pin(self) -> None:
        try:
            self._pin_path.unlink()
        except OSError:
            pass

    def _load_devices(self) -> list[dict]:
        try:
            payload = json.loads(self._devices_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return []
        if not isinstance(payload, list):
            return []
        return [item for item in payload if isinstance(item, dict)]

    def _save_devices(self, devices: list[dict]) -> None:
        _write_private(self._devices_path, json.dumps(devices, indent=2) + "\n")
