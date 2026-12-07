"""Fake ACP agent CLI for hermetic warm tests (kind=grok).

Speaks a minimal Agent Client Protocol over stdio JSON-RPC:
  initialize → session/new | session/load → session/prompt

Modes (argv[1], default "ok"):
  ok    — multi-turn replies "acp-reply-<n> pid=<pid>"; load keeps history
  error — session/prompt returns JSON-RPC error
  die   — exit after first prompt is received
  sleep — never answer session/prompt (timeout/cancel tests)
  quiet_then_ok — silent 0.5s then a normal reply (issue #25 silence≠kill)
  progress — emit a chunk every 50ms for ~1s, then finish (issue #25)
  perm  — request_permission once, then reply (verifies auto-allow)
  summarise_then_write — summary text, then a write permission that ends
        the turn as cancelled/PermissionRejected (arguments must not leak)
  cancel_after_text — summary text, then a plain cancelled stop (user-style)
  text_then_sleep — emit a summary, then hang until Stop
  repeat — stream the same chunk over and over (BL-087 repetition breaker)
  distinct_tools — six read_file calls with different paths (must survive)
  stalled_tools — six identical new actions (must trip BL-087)
  progress_tool — twenty updates for one long action (must survive)
  changing_tools — one tool title with changing commands (must survive)
"""

from __future__ import annotations

import json
import os
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
session_id = "fake-acp-sid"
turn = 0
loaded = False


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def read_msg() -> dict | None:
    line = sys.stdin.readline()
    if not line:
        return None
    line = line.strip()
    if not line:
        return read_msg()
    return json.loads(line)


def emit_update(update: dict) -> None:
    emit({
        "jsonrpc": "2.0", "method": "session/update",
        "params": {"sessionId": session_id, "update": update},
    })


def finish_tool_fixture(rid: int, text: str = "actions-ok") -> None:
    emit_update({
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": text},
    })
    emit({
        "jsonrpc": "2.0", "id": rid,
        "result": {"stopReason": "end_turn"},
    })


while True:
    msg = read_msg()
    if msg is None:
        break
    method = msg.get("method")
    rid = msg.get("id")
    params = msg.get("params") or {}

    # Notifications (no response)
    if rid is None:
        continue

    if method == "initialize":
        emit({
            "jsonrpc": "2.0", "id": rid,
            "result": {
                "protocolVersion": 1,
                "agentCapabilities": {
                    "loadSession": True,
                    "promptCapabilities": {"image": False},
                },
                "agentInfo": {"name": "fake-acp", "version": "0"},
            },
        })
        continue

    if method == "session/new":
        session_id = "forked-sid" if mode == "load_fail" else "fake-acp-sid"
        turn = 0
        emit({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": session_id}})
        continue

    if method == "session/load":
        if mode == "load_fail":
            emit({
                "jsonrpc": "2.0", "id": rid,
                "error": {"code": -32000, "message": "no such session"},
            })
            continue
        session_id = str(params.get("sessionId") or session_id)
        loaded = True
        # Replay one fake chunk then respond
        emit({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "(history)"},
                },
            },
        })
        emit({"jsonrpc": "2.0", "id": rid, "result": {}})
        continue

    if method == "session/prompt":
        if mode == "die":
            sys.stderr.write("fake acp crashed\n")
            sys.stderr.flush()
            sys.exit(1)
        if mode == "sleep":
            time.sleep(3600)
        if mode == "quiet_then_ok":
            time.sleep(0.5)
        if mode == "progress":
            for i in range(20):
                emit_update({
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"tick-{i} "},
                })
                time.sleep(0.05)
            turn += 1
            emit_update({
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": "progress-ok"},
            })
            emit({
                "jsonrpc": "2.0", "id": rid,
                "result": {"stopReason": "end_turn"},
            })
            continue
        if mode == "tools":
            emit({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "pending_interaction",
                        "kind": "permission",
                    },
                },
            })
            emit({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "tool_call",
                        "toolCallId": "call-1",
                        "title": "run_terminal_command",
                        "rawInput": {"command": "echo fake-tool"},
                    },
                },
            })
            emit({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "interaction_resolved",
                    },
                },
            })
            emit({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "tool_call_update",
                        "toolCallId": "call-1",
                        "title": "run_terminal_command",
                        "status": "completed",
                    },
                },
            })
            emit({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "tool-ok"},
                    },
                },
            })
            emit({
                "jsonrpc": "2.0", "id": rid,
                "result": {"stopReason": "end_turn"},
            })
            continue
        if mode == "distinct_tools":
            for index, path in enumerate(
                ("A.py", "B.py", "C.py", "D.py", "E.py", "F.py")
            ):
                emit_update({
                    "sessionUpdate": "tool_call",
                    "toolCallId": f"read-{index}",
                    "title": "read_file",
                    "rawInput": {"target_file": path},
                })
            finish_tool_fixture(rid)
            continue
        if mode == "stalled_tools":
            for index in range(6):
                emit_update({
                    "sessionUpdate": "tool_call",
                    "toolCallId": f"stuck-{index}",
                    "title": "read_file",
                    "rawInput": {"target_file": "stuck.txt"},
                })
            finish_tool_fixture(rid, "should-not-arrive")
            continue
        if mode == "progress_tool":
            emit_update({
                "sessionUpdate": "tool_call",
                "toolCallId": "long-1",
                "title": "run_terminal_command",
                "rawInput": {"command": "pytest -q"},
            })
            for index in range(20):
                emit_update({
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "long-1",
                    "title": "run_terminal_command",
                    "status": "in_progress",
                    "rawOutput": {
                        "output_for_prompt": f"test {index} passed",
                        "total_bytes": index + 1,
                    },
                })
            finish_tool_fixture(rid)
            continue
        if mode == "changing_tools":
            for index, command in enumerate(
                ("git status", "git diff", "pytest -q", "ls -la", "echo 1", "echo 2")
            ):
                emit_update({
                    "sessionUpdate": "tool_call",
                    "toolCallId": f"shell-{index}",
                    "title": "run_terminal_command",
                    "rawInput": {"command": command},
                })
            finish_tool_fixture(rid)
            continue
        if mode == "repeat":
            # BL-087: a model stuck in a repetition loop — the bridge must
            # cut the turn before this stream ends.
            for _ in range(10):
                emit({
                    "jsonrpc": "2.0", "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text",
                                        "text": "the same paragraph again. "},
                        },
                    },
                })
            emit({
                "jsonrpc": "2.0", "id": rid,
                "result": {"stopReason": "end_turn"},
            })
            continue
        if mode == "error":
            emit({
                "jsonrpc": "2.0", "id": rid,
                "error": {"code": -32000, "message": "fake acp error"},
            })
            continue
        if mode == "summarise_then_write":
            # Read succeeded; the write is the thing that needs permission.
            # Title and rawInput carry the path and body. The reply may
            # name the tool kind only.
            secret = "/tmp/job287-secret-out.txt"
            emit_update({
                "sessionUpdate": "agent_message_chunk",
                "content": {
                    "type": "text",
                    "text": "The report says the launch was nominal.",
                },
            })
            emit({
                "jsonrpc": "2.0", "id": 9001,
                "method": "session/request_permission",
                "params": {
                    "sessionId": session_id,
                    "toolCall": {
                        "toolCallId": "write-1",
                        "kind": "edit",
                        "title": f"Write {secret}",
                        "rawInput": {
                            "path": secret,
                            "content": "SECRET-ARGS-MUST-NOT-LEAK",
                        },
                    },
                    "options": [
                        {"optionId": "allow-once", "name": "Allow",
                         "kind": "allow_once"},
                        {"optionId": "reject-once", "name": "Reject",
                         "kind": "reject_once"},
                    ],
                },
            })
            while True:
                resp = read_msg()
                if resp is None:
                    sys.exit(1)
                if resp.get("id") == 9001:
                    break
            # Live Grok 1.0.70: the category is on this notification's
            # _meta, not on the session/prompt result. The reason text
            # must not be copied into the reply.
            emit({
                "jsonrpc": "2.0",
                "method": "_x.ai/session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "turn_completed",
                        "stop_reason": "cancelled",
                    },
                    "_meta": {
                        "cancellationCategory": "PermissionRejected",
                        "cancellationContext": {
                            "tool_name": "write",
                            "reason": "SECRET-REASON-MUST-NOT-LEAK",
                        },
                    },
                },
            })
            emit({
                "jsonrpc": "2.0", "id": rid,
                "result": {"stopReason": "cancelled"},
            })
            continue
        if mode == "cancel_after_text":
            emit_update({
                "sessionUpdate": "agent_message_chunk",
                "content": {
                    "type": "text",
                    "text": "The report says the launch was nominal.",
                },
            })
            emit({
                "jsonrpc": "2.0", "id": rid,
                "result": {"stopReason": "cancelled"},
            })
            continue
        if mode == "text_then_sleep":
            emit_update({
                "sessionUpdate": "agent_message_chunk",
                "content": {
                    "type": "text",
                    "text": "The report says the launch was nominal.",
                },
            })
            time.sleep(3600)
        if mode == "perm":
            # Server request: client must auto-allow
            emit({
                "jsonrpc": "2.0", "id": 9001,
                "method": "session/request_permission",
                "params": {
                    "sessionId": session_id,
                    "toolCall": {"toolCallId": "t1"},
                    "options": [
                        {"optionId": "allow-once", "name": "Allow", "kind": "allow_once"},
                        {"optionId": "reject-once", "name": "Reject", "kind": "reject_once"},
                    ],
                },
            })
            # Wait for permission response (any msg with id 9001)
            while True:
                resp = read_msg()
                if resp is None:
                    sys.exit(1)
                if resp.get("id") == 9001:
                    break

        turn += 1
        prefix = "loaded-" if loaded and turn == 1 else ""
        text = f"{prefix}acp-reply-{turn} pid={os.getpid()}"
        emit({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {
                "sessionId": session_id,
                "update": {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": "thinking"},
                },
            },
        })
        # Stream reply in two chunks (real grok does this)
        mid = max(1, len(text) // 2)
        for part in (text[:mid], text[mid:]):
            emit({
                "jsonrpc": "2.0", "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": part},
                    },
                },
            })
        emit({
            "jsonrpc": "2.0", "id": rid,
            "result": {"stopReason": "end_turn"},
        })
        continue

    # Unknown method
    emit({
        "jsonrpc": "2.0", "id": rid,
        "error": {"code": -32601, "message": f"unknown {method}"},
    })
