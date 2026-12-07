# Browser recovery harnesses (YomR GUI-recovery slice 1 follow-up)

Reproducible browser evidence harnesses for the GUI-recovery follow-up
(snippet panel on-screen + visible failure handling + controlled Stop proof).
They drive the **real web UI** headless (system Edge via Playwright) against an
**isolated mock bridge** — backend mocked, screenshots genuine.

These are **manual evidence tools, not pytest tests**: no `test_*` naming, so
`pytest` never collects them, and they require a running isolated mock server.
The hermetic pytest guards for the same repairs live in
`tests/test_gui_recovery_slice1.py`.

## Files

| File | Proves |
| --- | --- |
| `snippet_acceptance.py` | Normal-click flow `+ → Prompt bits → Add → Save → list → insert → reload → delete`; load-failure banner + real Retry with cached rows kept; DELETE network/non-2xx failures toasted with the row kept; populated list scrolling + reachable Add at 320×568 and 390×520 |
| `stop_proof.py` | Controlled `can_stop=true` Stop states (active square → armed "Stop turn?" → 3 s disarm → stopping → refused return to the square), run-id/generation fences in DOM and POST query, red-outline slot (not a 44px Send-shaped control; AB-D40 / AB-D41); live delayed fake runtime (HOLD: local sleep child) stopped through ChatService until poll gone + `Turn stopped.`; served-HTML a11y assertions (dialog `aria-labelledby`/`aria-modal`, panel inside `form#composer`) |
| `br_common.py` | Env-driven config, live-port refusal, shared helpers |

No force-clicks and no direct JS-handler invocation are used for any
user-flow click; faults are injected with Playwright route interception and
scenario rows are seeded through the public snippets API (setup, not proof).
`stop_proof.py` renders the shipped `_working.html`/`style.css` and slices
`armStop`/`rearmStopBubble`/`showToast` **verbatim from `chat.html` at run
time**, so the arm/refuse paths under test are the shipping implementation.
Its probe page is generated into a temp file and deleted afterwards. Live
completion starts its own isolated mock (never 8765/8770): a `HOLD:` prompt
registers a cancellable local sleep child, Stop POSTs `/c/{id}/stop`, and
the poll is replaced by the service's `Turn stopped.` bubble.

### Harness environment notes (why the browser is constrained)

- **Service worker neutralized** (`snippet_acceptance.py`): the PWA `sw.js`
  answers fetches itself and `page.route()` cannot intercept SW-handled
  requests, so injected load/delete faults would never reach the page. The
  harness stubs `navigator.serviceWorker.register` in a fresh context — no SW
  ever takes control. Product behaviour is untouched.
- **HTTP cache disabled** (CDP `Network.setCacheDisabled`): `/api/snippets`
  replies carry no cache headers, so a heuristic cache hit would serve the
  second GET from disk and bypass route interception.
- Scenario rows are seeded/deleted through the public snippets API as setup;
  every user-flow click afterwards is a normal Playwright click.

## Prerequisites

- Python venv with `playwright` installed (the repo worktree venv has it) and
  system Edge available (`channel="msedge"`).
- `jinja2` (already a runtime dependency).

## Start an isolated mock bridge

Never point these at the live bridge. Start a sandbox server with its own
config and an **empty** data dir (port must not be 8765):

```powershell
$env:BRIDGE_PROVIDER_MODE = "mock"          # canned agent CLIs, no real agents
$env:BRIDGE_AUTH_TOKEN    = "gui-rec-token" # sandbox-only web token
$env:BRIDGE_HOST          = "127.0.0.1"
$env:BRIDGE_PORT          = "8791"           # any non-8765 port
$env:BRIDGE_DATA_DIR      = "$env:TEMP\yomr-br-data"   # empty temp dir
$env:BRIDGE_MACHINE_NAME  = $env:COMPUTERNAME
$env:BRIDGE_CONFIG_FILE   = "<worktree>\config.yaml"   # sandbox config, gitignored
<worktree>\.venv\Scripts\python.exe -m agent_bridge.cli serve
```

Verify with `GET http://127.0.0.1:8791/health` (expect 200) before driving a
browser. The sandbox `config.yaml` declares mock agent CLIs (at least one with a
`cwd` so the folder picker populates); it is gitignored and never committed.

## Run

```powershell
cd <repo root>
$env:YOMR_MOCK_TOKEN = "gui-rec-token"                 # REQUIRED, no default
# optional:
$env:YOMR_MOCK_BASE_URL = "http://127.0.0.1:8791"      # default shown
$env:YOMR_SHOT_DIR = "<dir>"                           # default: fresh temp dir

.\.venv\Scripts\python.exe tests\browser_recovery\snippet_acceptance.py
.\.venv\Scripts\python.exe tests\browser_recovery\stop_proof.py
```

Both scripts print `PASS`/`FAIL` per check, save screenshots into the shot dir
(path printed at start) and exit non-zero on any failure. `YOMR_MOCK_BASE_URL`
pointing at port **8765 is refused outright** (live bridge guard in
`br_common.py`).

## Expected results (as reviewed by CDX at 69f99d0)

- `snippet_acceptance.py`: all checks PASS (flow, failure handling, populated
  narrow/keyboard scrolling).
- `stop_proof.py`: all checks PASS (four Stop states, fences in DOM + POST,
  ≥44px targets, served-HTML a11y).

Committed evidence from the original run:
`logs/evidence/QDR-GUI-RECOVERY-2026-09-14/after/20-27, 30-33`.
