"""settings.json machine nickname (BL-117) + AB-D48 model helper."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent_bridge.settings_store import (
    get_machine_name,
    load_settings,
    set_machine_name,
)
from agent_bridge.web.routes import _model_id_from_messages


def test_set_and_get_machine_name(tmp_path):
    assert get_machine_name(tmp_path) == ""
    set_machine_name(tmp_path, "Workstation")
    assert get_machine_name(tmp_path) == "Workstation"
    assert load_settings(tmp_path)["machine_name"] == "Workstation"


def test_clear_machine_name(tmp_path):
    set_machine_name(tmp_path, "Laptop")
    set_machine_name(tmp_path, "")
    assert get_machine_name(tmp_path) == ""
    assert "machine_name" not in load_settings(tmp_path)


def test_reject_bad_nickname(tmp_path):
    with pytest.raises(ValueError):
        set_machine_name(tmp_path, "a" * 50)
    with pytest.raises(ValueError):
        set_machine_name(tmp_path, "bad\nname")


def test_model_id_from_messages_prefers_last_cli_agent():
    msgs = [
        SimpleNamespace(role="user", usage_json=""),
        SimpleNamespace(
            role="agent",
            usage_json='{"usage_source":"cli","model_id":"claude-old"}',
        ),
        SimpleNamespace(
            role="agent",
            usage_json='{"usage_source":"cli","model_id":"claude-new"}',
        ),
    ]
    assert _model_id_from_messages(msgs) == "claude-new"


def test_model_id_ignores_non_cli_and_missing():
    msgs = [
        SimpleNamespace(
            role="agent",
            usage_json='{"usage_source":"estimate","model_id":"nope"}',
        ),
        SimpleNamespace(role="agent", usage_json=""),
    ]
    assert _model_id_from_messages(msgs) == ""
