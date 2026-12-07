"""BL-140 fleet shell — /fleet page, Bearer API auth, CORS gate (max 5
machines is enforced client-side; the server only exposes the seam).

Hermetic like the rest of the suite: mock provider mode, TestClient, no
network. CORS preflight goes through starlette's CORSMiddleware.
"""

from __future__ import annotations

import textwrap

from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig, load_config
from agent_bridge.web.app import create_app

TOKEN = "test-token"
SHELL_ORIGIN = "http://shell.example:8765"


def _client(config) -> TestClient:
    return TestClient(create_app(config))


def test_fleet_page_is_open_without_token(config):
    """The shell is a static page with zero data — same exposure as /static.
    Every read/write still goes through the authenticated machine API."""
    with _client(config) as client:
        r = client.get("/fleet")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert "Fleet" in r.text
        # The five-machine registry is client-side only.
        assert "agent-bridge-fleet-v1" in r.text
        assert r.headers.get("cache-control") == "no-store"


def test_api_bearer_token_grants_access(config):
    with _client(config) as client:
        r = client.get("/api/v1/machine",
                       headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200
        assert r.json()["online"] is True


def test_api_bearer_wrong_token_rejected(config):
    with _client(config) as client:
        r = client.get("/api/v1/machine",
                       headers={"Authorization": "Bearer nope"})
        assert r.status_code == 401
        # A bare or malformed header still gets the plain JSON 401.
        r2 = client.get("/api/v1/machine",
                        headers={"Authorization": "Basic abc"})
        assert r2.status_code == 401


def test_bearer_does_not_unlock_html_pages(config):
    """HTML surfaces stay cookie-gated: the Bearer seam is /api/ only, so a
    leaked token in a browser history cannot render the chat pages."""
    with _client(config) as client:
        r = client.get("/", headers={"Authorization": f"Bearer {TOKEN}"})
        # PWA fix (ae491e2): login shell returns 200 so Chrome Android can
        # install. The Bearer header must not grant access — the login form
        # is still shown (no session cookie, no chat content).
        assert r.status_code == 200
        assert "Enter access token" in r.text


def test_cors_preflight_allowed_when_configured(config):
    config.cors_origins = [SHELL_ORIGIN]
    with _client(config) as client:
        # Preflight must be answered by the CORS layer BEFORE the token gate.
        r = client.options(
            "/api/v1/machine",
            headers={
                "Origin": SHELL_ORIGIN,
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == SHELL_ORIGIN
        # Cross-origin auth is the Bearer header, never the session cookie.
        assert r.headers.get("access-control-allow-credentials") != "true"

        # And the real cross-origin call carries the CORS headers too.
        r2 = client.get("/api/v1/machine",
                        headers={"Origin": SHELL_ORIGIN,
                                 "Authorization": f"Bearer {TOKEN}"})
        assert r2.status_code == 200
        assert r2.headers["access-control-allow-origin"] == SHELL_ORIGIN


def test_cors_rejects_unlisted_origin(config):
    config.cors_origins = [SHELL_ORIGIN]
    with _client(config) as client:
        r = client.options(
            "/api/v1/machine",
            headers={
                "Origin": "http://evil.example",
                "Access-Control-Request-Method": "GET",
            },
        )
        # Starlette answers 400 to a preflight from an origin we did not list.
        assert r.status_code == 400
        assert "access-control-allow-origin" not in {
            k.lower() for k in r.headers
        }


def test_cors_absent_by_default(config):
    """Empty cors_origins keeps the strict same-origin default — no CORS
    middleware, no accidental cross-origin API surface."""
    assert config.cors_origins == []
    with _client(config) as client:
        r = client.get("/api/v1/machine",
                       headers={"Origin": SHELL_ORIGIN,
                                "Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200
        assert "access-control-allow-origin" not in {
            k.lower() for k in r.headers
        }


def test_cors_origins_env_parsed(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(textwrap.dedent("""
        agents: []
    """), encoding="utf-8")
    monkeypatch.setenv(
        "BRIDGE_CORS_ORIGINS",
        f"{SHELL_ORIGIN}/, https://other.example , ,",
    )
    # Hermetic env file — the repo's real .env must never bleed into tests.
    cfg = load_config(config_path=str(cfg_file),
                      env_path=str(tmp_path / "missing.env"))
    # Trailing slashes stripped, blanks dropped, order kept.
    assert cfg.cors_origins == [SHELL_ORIGIN, "https://other.example"]


def test_warm_cap_default_unlimited(tmp_path, monkeypatch):
    """BL-141: the shipped default drops the hard warm-session cap — the
    idle reaper is the only bound unless the operator opts back in."""
    monkeypatch.delenv("BRIDGE_WARM_MAX_SESSIONS", raising=False)
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("agents: []\n", encoding="utf-8")
    cfg = load_config(config_path=str(cfg_file),
                      env_path=str(tmp_path / "missing.env"))
    assert cfg.warm_max_sessions == 0


# -- ChatGPT review §10 behavior tests ----------------------------------------


def test_unauthorized_cross_origin_has_cors_headers(config):
    """ChatGPT checklist: an unauthorized cross-origin API response still
    receives CORS headers so the fleet shell's JS can read the 401 body.
    Without CORS headers on the error, the browser treats it as a network
    failure and the shell cannot present a meaningful message."""
    config.cors_origins = [SHELL_ORIGIN]
    with _client(config) as client:
        # Cross-origin request with Origin header but no Bearer, no cookie.
        r = client.get("/api/v1/machine",
                       headers={"Origin": SHELL_ORIGIN})
        assert r.status_code == 401
        assert r.headers.get("access-control-allow-origin") == SHELL_ORIGIN
        assert "error" in r.json()  # JS-readable body


def test_bearer_required_when_no_cookie_cross_origin(config):
    """ChatGPT checklist: cookie-only remote fetch is not valid fleet auth.
    CORS has allow_credentials=False (verified in preflight test above),
    so browsers never attach the SameSite=Lax session cookie to a
    cross-origin fetch. Server-side, the API accepts either a valid cookie
    OR a Bearer token — but cross-origin, only the Bearer can arrive.
    This test proves the invariant: no cookie + no Bearer = 401, and a
    valid Bearer does work."""
    config.cors_origins = [SHELL_ORIGIN]
    with _client(config) as client:
        # No cookie, no Bearer — simulates what a cross-origin browser
        # fetch looks like (allow_credentials=False strips cookies).
        r = client.get("/api/v1/machine",
                       headers={"Origin": SHELL_ORIGIN})
        assert r.status_code == 401
        # A valid Bearer DOES work cross-origin.
        r2 = client.get("/api/v1/machine",
                        headers={"Origin": SHELL_ORIGIN,
                                 "Authorization": f"Bearer {TOKEN}"})
        assert r2.status_code == 200


def test_forgetting_machine_token_cuts_access(config):
    """ChatGPT checklist: Forget Machine removes registry entry AND token.
    Removal is client-side (localStorage), but the server-side invariant
    is: without a valid Bearer token, the API is unreachable. After
    'forget', the token is gone from localStorage, so the next API call
    has no Authorization header and gets 401."""
    with _client(config) as client:
        # With token: access works.
        r = client.get("/api/v1/machine",
                       headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.status_code == 200
        # After "forget" (token removed), no Authorization header → 401.
        r2 = client.get("/api/v1/machine")
        assert r2.status_code == 401


def test_fleet_page_has_strict_csp(config):
    """ChatGPT checklist: verify strict CSP on /fleet — no third-party JS,
    no plugins, no base-uri hijack."""
    with _client(config) as client:
        r = client.get("/fleet")
        assert r.status_code == 200
        csp = r.headers.get("content-security-policy", "")
        assert "object-src 'none'" in csp
        assert "base-uri 'none'" in csp
        assert "default-src 'self'" in csp
        # No unsafe-eval anywhere.
        assert "unsafe-eval" not in csp
        # connect-src allows cross-bridge fetch.
        assert "connect-src" in csp
