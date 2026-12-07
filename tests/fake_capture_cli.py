"""Hermetic stand-in for a CLI: dump argv + stdin, emit Codex-shaped JSONL.

Used by ExecutionHost / runner tests. No network. Exit 0.
"""
from __future__ import annotations

import json
import os
import sys

out = os.environ.get("BRIDGE_CAPTURE_OUT", "")
stdin_text = sys.stdin.buffer.read().decode("utf-8")
if out:
    with open(out, "w", encoding="utf-8") as fh:
        fh.write("ARGV=" + json.dumps(sys.argv[1:], ensure_ascii=False) + "\n")
        fh.write("STDIN=" + stdin_text)
        if not stdin_text.endswith("\n"):
            fh.write("\n")

print(
    json.dumps({"type": "thread.started", "thread_id": "tid-capture01"}),
    flush=True,
)
print(
    json.dumps({"type": "item", "item": {"text": "CAPTURE_OK"}}),
    flush=True,
)
print(json.dumps({"type": "turn.completed", "usage": {}}), flush=True)
