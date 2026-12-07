"""Fake Claude/Qoder-shaped stream-json headless CLI for Track B fault tests.

Modes (argv[1]):
  ok          — init → assistant text → result (success)
  no_result   — init → assistant text → exit 0 WITHOUT a result envelope
                (CLD B2 fault: must be typed adapter_failure, never silent ok)
  is_error    — init → result with is_error=true
  text        — plain text stdout (no JSON) — text fallback path
"""

from __future__ import annotations

import json
import sys

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


if mode == "text":
    sys.stdout.write("plain text reply, no json\n")
    sys.stdout.flush()
    sys.exit(0)

emit({
    "type": "system", "subtype": "init",
    "session_id": "trackb-sj-session",
    "permissionMode": "dontAsk",
    "capabilities": ["interrupt_receipt_v1", "msg_lifecycle_v1"],
})

emit({
    "type": "assistant",
    "message": {"content": [{"type": "text", "text": "THE REAL ANSWER"}]},
})

if mode == "no_result":
    sys.stdout.flush()
    sys.exit(0)

if mode == "is_error":
    emit({"type": "result", "is_error": True, "subtype": "error_max",
          "result": "agent says no"})
    sys.exit(0)

emit({"type": "result", "is_error": False, "subtype": "success",
      "result": "THE REAL ANSWER",
      "usage": {"input_tokens": 5, "output_tokens": 3}})
sys.exit(0)
