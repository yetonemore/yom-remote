"""Fake `codex exec --json` JSONL stream for hermetic tests."""

from __future__ import annotations

import json
import sys
import time


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


# argv: python fake_codex_cli.py [mode]
mode = sys.argv[1] if len(sys.argv) > 1 else "ok"

emit({"type": "thread.started", "thread_id": "fake-thread-12345678"})
time.sleep(0.05)
emit({"type": "turn.started"})
time.sleep(0.05)
emit({
    "type": "item.completed",
    "item": {"id": "item_0", "type": "agent_message", "text": "preamble"},
})
time.sleep(0.05)
if mode == "sleep":
    time.sleep(3600)
emit({
    "type": "item.started",
    "item": {
        "id": "item_1",
        "type": "command_execution",
        "command": "echo fake-codex",
        "status": "in_progress",
    },
})
time.sleep(0.05)
emit({
    "type": "item.completed",
    "item": {
        "id": "item_1",
        "type": "command_execution",
        "command": "echo fake-codex",
        "status": "completed",
        "exit_code": 0,
        "aggregated_output": "fake-codex\n",
    },
})
time.sleep(0.05)
emit({
    "type": "item.completed",
    "item": {"id": "item_2", "type": "agent_message", "text": "codex-done"},
})
emit({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}})
