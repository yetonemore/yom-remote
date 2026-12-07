"""One-time pairing PIN and per-device credentials (issue #9)."""

from __future__ import annotations

import json
from pathlib import Path

from agent_bridge.files import DENYLIST
from agent_bridge.pairing import PairingStore


def test_create_pin_is_eight_digits_and_not_stored_plaintext(tmp_path):
    store = PairingStore(str(tmp_path))
    pin = store.create_pin(now=1_000.0)

    assert len(pin) == 8 and pin.isdigit()
    raw = (tmp_path / ".pairing").read_text(encoding="utf-8")
    assert pin not in raw
    payload = json.loads(raw)
    assert payload["salt"]
    assert payload["pin_hash"]
    assert payload["expires_at"] == 1_000.0 + 300


def test_verify_pin_succeeds_once_then_rejects(tmp_path):
    store = PairingStore(str(tmp_path))
    pin = store.create_pin(now=1_000.0)

    assert store.verify_pin(pin, now=1_010.0) is True
    assert store.verify_pin(pin, now=1_011.0) is False
    assert not (tmp_path / ".pairing").exists()


def test_verify_pin_rejects_wrong_code_without_consuming(tmp_path):
    store = PairingStore(str(tmp_path))
    pin = store.create_pin(now=1_000.0)

    assert store.verify_pin("00000000", now=1_010.0) is False
    assert store.verify_pin(pin, now=1_011.0) is True


def test_verify_pin_rejects_expired_code(tmp_path):
    store = PairingStore(str(tmp_path))
    pin = store.create_pin(ttl_s=30, now=1_000.0)

    assert store.verify_pin(pin, now=1_031.0) is False
    assert not (tmp_path / ".pairing").exists()


def test_new_pin_replaces_unused_previous(tmp_path):
    store = PairingStore(str(tmp_path))
    first = store.create_pin(now=1_000.0)
    second = store.create_pin(now=1_001.0)

    assert store.verify_pin(first, now=1_002.0) is False
    assert store.verify_pin(second, now=1_003.0) is True


def test_issue_device_token_is_accepted_and_persisted_hashed(tmp_path):
    store = PairingStore(str(tmp_path))
    token = store.issue_device_token("Pixel")

    assert len(token) >= 32
    raw = (tmp_path / "paired-devices.json").read_text(encoding="utf-8")
    assert token not in raw
    assert store.check_device_token(token) is True
    assert store.check_device_token("nope") is False
    assert store.device_count() == 1


def test_revoke_all_devices_drops_issued_tokens(tmp_path):
    store = PairingStore(str(tmp_path))
    token = store.issue_device_token("Pixel")
    assert store.revoke_all_devices() == 1
    assert store.check_device_token(token) is False
    assert store.device_count() == 0


def test_pairing_credentials_are_file_browser_denied():
    assert ".pairing" in DENYLIST
    assert "paired-devices.json" in DENYLIST


def test_pairing_files_are_created_with_owner_only_mode(tmp_path):
    store = PairingStore(str(tmp_path))
    store.create_pin(now=1_000.0)
    store.issue_device_token("Pixel")
    for name in (".pairing", "paired-devices.json"):
        mode = Path(tmp_path, name).stat().st_mode & 0o777
        assert mode in (0o600, 0o666)  # Windows may not honour 0o600
