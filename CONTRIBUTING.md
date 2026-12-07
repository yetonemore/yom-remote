# Contributing

This Developer Preview welcomes reproducible bug reports and focused patches. Do not include private endpoints, accounts, credentials, transcripts, signing keys or screenshots of personal systems. Report security issues privately using [SECURITY.md](SECURITY.md).

## Development

Use Python 3.11+ and a virtual environment. From the repository root:

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m playwright install chromium
python -m pytest -q
```

On Windows use `.venv/Scripts/python.exe` (and the corresponding activation script if desired). The environment may live outside the repository. Node.js is required for JavaScript-related checks; Android verification needs JDK 17 and SDK platform 36.

To avoid bytecode and pytest-cache artifacts (browser tests still write screenshots):

```sh
PYTHONDONTWRITEBYTECODE=1 python -m pytest -q -p no:cacheprovider
```

Browser tests start isolated loopback mock daemons and use Chromium. Native adapter tests use fake CLI/SDK transports, not paid model calls. Some integration checks need platform-specific tooling; report skips and failures rather than claiming those platforms were verified. Screenshot outputs are test artifacts, not automatically approved documentation assets.

## Patch expectations

- Add a focused regression test for a behavioral bug and observe it fail before the fix.
- Keep changes scoped. Preserve explicit permission boundaries and safe defaults.
- Exercise the real app for UI changes: sign-in, a mock conversation, streaming/Stop, settings, and relevant mobile/desktop layouts. Inspect console errors and screenshots.
- Keep secrets and runtime state outside source control. Use example domains and synthetic fixtures.
- Do not edit the pinned theme bundle casually. Its hash tests and third-party license notices are part of the distribution contract; update upstream/pin metadata together through a reviewed change.
- Update configuration/security/install documentation when behavior changes.
- Include exact test commands, results, limitations and reproduction steps with a patch. API/configuration changes need migration notes.

## Test helpers

`scripts/ui-check/slow_mock_app.py` is a test-only server with authentication disabled. Never deploy it or expose it beyond loopback; use the normal `agent-bridge serve` entrypoint for real use. UI sweep/probe helpers operate on synthetic test data. Android tests/build commands are documented in [android/README.md](android/README.md).

## Licensing

Preserve LICENSE, NOTICE, THIRD_PARTY_NOTICES.md and TRADEMARKS.md. Contributions should be compatible with Apache-2.0 and must identify any third-party material and its required notices. Do not resolve an unknown upstream license by assuming it is covered by the main repository license.
