# CLI adapter contract

Install and authenticate each CLI independently, as the daemon account. This preview does not promise compatibility with every upstream release. Native help and observed behavior on your installation take precedence over old model names in metadata.

| Kind | Warm path | Headless path | Continuity |
|---|---|---|---|
| `grok` | `grok [--permission-mode MODE] agent ... stdio`, ACP | `grok -p PROMPT --output-format plain` | Native session ID/resume |
| `claude` | stream-json input/output | print mode with stream-json and verbose output | Native session ID/resume |
| `qoder` | `qodercli`, stream-json | print mode with stream-json | Native session ID/resume |
| `codex` | pinned `openai-codex` SDK, app-server | `codex exec [resume ID] --json ... -` | SDK thread/native thread ID; prompt on stdin |
| `goose` | `goose acp` | `goose run -t PROMPT -n SESSION -q --output-format text` | Named session and resume |
| `hermes` | `hermes [-p PROFILE] acp` | `hermes [-p PROFILE] chat -q PROMPT -Q` | Native session ID/resume |
| `agy` | Unsupported | `agy -p PROMPT --output-format stream-json` | Returned conversation ID via `--conversation` |
| `generic` | Unsupported | Fixed configured argv with `{prompt}` argument substitution | None supplied by bridge |

Arguments are passed without shell interpolation. Windows executable/shim resolution and stdin delivery are handled by the process-host layer. A generic command is still operator-trusted code, not an input sandbox.

Model settings are passed through unchanged. Goose model profiles set `GOOSE_MODEL` and use the configured provider (OpenRouter is the bridge fallback for explicitly pinned Goose models). Hermes global profile selection belongs before the subcommand. Antigravity has an upstream print deadline; the bridge supplies a long duration rather than interpreting ordinary quiet time as failure.

Permissions are deliberately not normalized into a universal boolean. Read [SECURITY](../SECURITY.md): conservative defaults can deny tools or wait for native approval; only explicit opt-in enables bridge automatic approval/bypass paths. Extra arguments and native configuration remain operator responsibilities.

Tests use fake ACP/stream-json transports and SDK doubles. Real CLI login, billing, installed model availability and hosted-provider behavior must be checked separately without weakening the default policy.
