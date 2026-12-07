# P0 runtime protocol fixtures

Sanitized event shapes captured on Server 2026-08-17 against the live CLIs
installed there. Used by `tests/test_p0_runtime_fixtures.py` so parallel
implementation candidates share one wire-truth set.

Source report: `logs/Probe_P0-Runtime-Protocols-Lifetime_GRK_2026-08-17.md`

These files are **not** a runtime implementation. They document what the
CLIs actually emit. Do not invent `agent_tool_call` — Grok 1.0.4 emits
`tool_call` / `tool_call_update`.
