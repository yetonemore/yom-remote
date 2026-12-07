"""Fake stream-json CLI used by warm-session tests.

Speaks the exact NDJSON protocol verified against claude/qodercli:
reads user messages on stdin, answers with a result event per turn.
Stays alive between turns (that is the whole point of warm mode).

Modes (argv[1], default "ok"):
  ok    — init event, then one result per user message: "warm-reply-<n> pid=<pid>"
  error — results with is_error=true
  die   — exit(1) after the first user message, before any result
  sleep — never answer (for timeout/cancel tests)
  quiet_then_ok — silent 0.5s then a result (issue #25 silence≠kill)
  progress — emit assistant ticks every 50ms for ~1s, then result (issue #25)
  usage — result carries the token-usage payload (BL-068; shape verified
          live against claude on Workstation 2026-08-02)
  usage_helpers — init model is Opus; result modelUsage has a bigger
          Sonnet helper plus a haiku background entry (D10)
"""

import json
import os
import sys

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
sid = "fake-warm-sid"

def emit(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()

init_model = "claude-opus-5-5" if mode == "usage_helpers" else "claude-opus-5"
emit({
    "type": "system", "subtype": "init", "session_id": sid,
    "model": init_model,
})

n = 0
for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    n += 1
    if mode == "die":
        sys.stderr.write("fake CLI crashed\n")
        sys.stderr.flush()
        sys.exit(1)
    if mode == "sleep":
        import time
        time.sleep(3600)
    if mode == "quiet_then_ok":
        import time
        time.sleep(0.5)
        emit({
            "type": "result", "is_error": False,
            "result": f"quiet-ok-{n} pid={os.getpid()}",
            "session_id": sid,
        })
        continue
    if mode == "progress":
        import time
        for i in range(20):
            emit({
                "type": "assistant",
                "message": {"content": [{"type": "text", "text": f"tick-{i} "}]},
                "session_id": sid,
            })
            time.sleep(0.05)
        emit({
            "type": "result", "is_error": False,
            "result": f"progress-ok-{n} pid={os.getpid()}",
            "session_id": sid,
        })
        continue
    if mode == "error":
        emit({"type": "result", "is_error": True,
              "result": "fake agent error", "session_id": sid})
        continue
    if mode == "tools":
        emit({
            "type": "assistant",
            "content": [{
                "type": "tool_use",
                "id": "toolu_fake",
                "name": "Bash",
                "input": {"command": "echo fake-warm-tool"},
            }],
            "session_id": sid,
        })
        emit({
            "type": "user",
            "content": [{
                "type": "tool_result",
                "tool_use_id": "toolu_fake",
                "is_error": False,
                "content": "ok",
            }],
            "session_id": sid,
        })
        emit({
            "type": "system",
            "subtype": "permission_denied",
            "tool_name": "Bash",
            "decision_reason_type": "mode",
            "message": "denied by dontAsk",
            "session_id": sid,
        })
        emit({
            "type": "result", "is_error": False,
            "result": f"warm-reply-{n} pid={os.getpid()}", "session_id": sid,
        })
        continue
    if mode == "usage":
        emit({"type": "result", "is_error": False,
              "result": f"warm-reply-{n} pid={os.getpid()}", "session_id": sid,
              "usage": {"input_tokens": 2,
                        "cache_creation_input_tokens": 800,
                        "cache_read_input_tokens": 2000,
                        "output_tokens": 812},
              "modelUsage": {"claude-opus-5": {"contextWindow": 100000}},
              "total_cost_usd": 0.01})
        continue
    if mode == "usage_helpers":
        emit({
            "type": "result", "is_error": False,
            "result": f"warm-reply-{n} pid={os.getpid()}", "session_id": sid,
            "usage": {"input_tokens": 100, "output_tokens": 50,
                      "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0},
            "modelUsage": {
                "claude-haiku-4-5-20251001": {
                    "inputTokens": 12, "outputTokens": 30,
                    "contextWindow": 200000,
                },
                "claude-sonnet-5": {
                    "inputTokens": 50000, "outputTokens": 80000,
                    "contextWindow": 200000,
                },
                "claude-opus-5-5": {
                    "inputTokens": 100, "outputTokens": 50,
                    "contextWindow": 1000000,
                },
            },
            "total_cost_usd": 0.5,
        })
        continue
    emit({"type": "assistant", "session_id": sid})
    emit({"type": "result", "is_error": False,
          "result": f"warm-reply-{n} pid={os.getpid()}", "session_id": sid})
