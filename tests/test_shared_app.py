"""Shared YOM UI v0 (AB-D61): /app/ shell, its assets, and the scheme file.

The page is cookie-gated like the hosted UI (unlike /fleet), carries a strict
CSP, and its JS only renders with textContent — checked here by source scan
because the suite has no browser. Visual checks: scripts/ui-check/app_sweep.py.
"""

from __future__ import annotations

import re
from pathlib import Path

from fastapi.testclient import TestClient

from agent_bridge.web.app import STATIC_DIR, create_app

TOKEN = "test-token"
ROOT = Path(__file__).resolve().parents[1]
APP_DIR = STATIC_DIR / "app"


def _authed(client: TestClient) -> None:
    r = client.get(f"/?token={TOKEN}", follow_redirects=False)
    assert r.status_code == 303


def _blocks_the_world(csp: str) -> None:
    """Nothing external, in any fetch directive.

    The theme bundle ships styles, fonts and scripts and a theme may never
    fetch another host; this header is the backstop behind the kit's own cache
    validation (CLD handoff 2026-10-11, CSP backstop).
    """
    for directive in ("default-src 'self';", "script-src 'self';", "style-src 'self';",
                      "connect-src 'self';", "font-src 'self';", "media-src 'self';",
                      "worker-src 'self';", "img-src 'self' data: blob:;"):
        assert directive in csp, f"{directive} missing from {csp}"
    assert "unsafe-inline" not in csp and "unsafe-eval" not in csp
    assert not re.search(r"(?:^|[\s;])(?:https?:|\*)", csp), f"remote source in {csp}"


def test_app_requires_login(config):
    with TestClient(create_app(config)) as client:
        r = client.get("/app/", follow_redirects=False)
        assert "app/main.js" not in r.text
        r = client.get("/app/", headers={"Authorization": f"Bearer {TOKEN}"})
        assert "app/main.js" not in r.text  # Bearer is /api/ only


def test_app_served_with_strict_csp(config):
    with TestClient(create_app(config)) as client:
        _authed(client)
        r = client.get("/app/")
        assert r.status_code == 200
        assert "text/html" in r.headers["content-type"]
        assert r.headers["cache-control"] == "no-store"
        csp = r.headers["content-security-policy"]
        _blocks_the_world(csp)
        assert "frame-ancestors 'none'" in csp
        # No inline script or style the CSP would block.
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", r.text)
        assert "<style" not in r.text and " style=" not in r.text
        r = client.get("/app", follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == "/app/"


def test_app_assets_exist_and_are_public(config):
    html = (APP_DIR / "index.html").read_text(encoding="utf-8")
    refs = re.findall(r'(?:src|href)="(/static/app/[^"]+)"', html)
    assert refs, "index.html links its assets"
    with TestClient(create_app(config)) as client:
        for ref in refs:
            assert client.get(ref).status_code == 200, ref
        for name in ("api.js", "md.js", "yom-themes/kit/appearance.js",
                     "yom-themes/kit/appearance.global.js"):
            assert client.get(f"/static/app/{name}").status_code == 200


def test_app_js_never_uses_html_sinks():
    """Agent output must never become markup: DOM is built with textContent.
    Covers the pinned bundle as well — it ships inside static/app/."""
    for js in sorted(APP_DIR.rglob("*.js")):
        src = js.read_text(encoding="utf-8")
        for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML",
                     "document.write", "eval(", "new Function"):
            assert sink not in src, f"{js.name} uses {sink}"


def test_app_uses_only_v1_api():
    """The shared UI talks only to the headless API, so it works the same
    through YOMG's /m/{machine}/api/v1 route."""
    src = (APP_DIR / "api.js").read_text(encoding="utf-8")
    for path in re.findall(r"call\('\w+', `([^`]+)`", src) + re.findall(r"call\('\w+', '([^']+)'", src):
        assert path.startswith("/"), path
    main = (APP_DIR / "main.js").read_text(encoding="utf-8")
    assert "fetch(" not in main, "main.js goes through api.js"


def test_schemes_match_the_picker_list():
    """The picker list lives in the bundle's appearance.js now. Two palettes
    ship on purpose — the bundle's schemes.css for /app/ and the pre-engine
    copy for the classic screens until P4 — and both must offer exactly the
    schemes the picker lists: no tool may offer a scheme the kit cannot paint,
    or paint one no tool can reach."""
    bundle = APP_DIR / "yom-themes" / "kit"
    appearance = (bundle / "appearance.js").read_text(encoding="utf-8")
    block = appearance.split("export const SCHEMES", 1)[1].split("];", 1)[0]
    listed = set(re.findall(r"\['([a-z0-9-]+)', '", block))
    assert len(listed) == 14
    for palette in (bundle / "schemes.css", APP_DIR / "schemes.css"):
        names = set(re.findall(r'\[data-scheme="([a-z0-9-]+)"\]',
                               palette.read_text(encoding="utf-8")))
        assert names == listed, f"{palette.name} disagrees with the picker list"


def test_login_from_app_returns_to_app(config):
    with TestClient(create_app(config)) as client:
        page = client.get("/app/")
        assert 'name="next" value="/app/"' in page.text
        r = client.post("/auth", data={"token": TOKEN, "next": "/app/"},
                        follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/app/"


def test_login_next_is_allowlisted(config):
    with TestClient(create_app(config)) as client:
        assert 'name="next"' not in client.get("/").text
        for bad in ("//evil.example/", "https://evil.example/", "/c/x", "/app/../x"):
            r = client.post("/auth", data={"token": TOKEN, "next": bad},
                            follow_redirects=False)
            assert r.headers["location"] == "/", bad
        # A wrong token keeps the return target on the retry form.
        r = client.post("/auth", data={"token": "nope", "next": "/app/"})
        assert r.status_code == 401 and 'value="/app/"' in r.text


def test_meta_lists_attachment_types(config):
    from agent_bridge.web import routes

    with TestClient(create_app(config)) as client:
        r = client.get("/api/v1/meta", headers={"Authorization": f"Bearer {TOKEN}"})
        assert r.json()["limits"]["attach_exts"] == sorted(routes.ATTACH_EXTS)


def test_poll_is_a_complete_delta_in_pages(config):
    """More new rows than a page come back oldest-first in pages with
    has_more, never newest-only (shared-UI review #3)."""
    import asyncio

    from agent_bridge.store import ConversationStore

    with TestClient(create_app(config)) as client:
        h = {"Authorization": f"Bearer {TOKEN}"}
        conv = client.post("/api/v1/conversations", json={"agent_id": "grok"}, headers=h).json()
        store: ConversationStore = client.app.state.store
        for i in range(7):
            client.portal.call(store.add_message, conv["id"], "user", f"m{i}")
        got, after = [], 0
        while True:
            r = client.get(f"/api/v1/conversations/{conv['id']}/messages",
                           params={"after_id": after, "limit": 3}, headers=h).json()
            got += [m["content"] for m in r["messages"]]
            if not r["has_more"]:
                break
            after = r["messages"][-1]["id"]
        assert got == [f"m{i}" for i in range(7)]
        assert r["last_message_id"] == client.get(
            f"/api/v1/conversations/{conv['id']}/messages", headers=h).json()["last_message_id"]


def test_static_copy_of_app_carries_csp(config):
    with TestClient(create_app(config)) as client:
        for path in ("/static/app/index.html", "/static/app/main.js",
                     "/static/app/yom-themes/kit/boot.js",
                     "/static/app/yom-themes/themes/classic/theme.json"):
            r = client.get(path)
            assert r.status_code == 200
            _blocks_the_world(r.headers["content-security-policy"])
            assert r.headers["x-frame-options"] == "DENY"
        assert "content-security-policy" not in client.get("/static/style.css").headers


def test_every_scheme_reads_at_4_5_to_1():
    """Text, dim text and links clear 4.5:1 on bg/surface/surface2 in every
    scheme, resolved the way the browser does (scheme over :root)."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("gen", ROOT / "scripts" / "gen_app_schemes.py")
    g = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(g)
    css = (APP_DIR / "schemes.css").read_text(encoding="utf-8")
    base, bad = {}, []
    for name, body in re.findall(r'\[data-scheme="([a-z0-9-]+)"\][^{]*\{(.*?)\}', css, re.S):
        decl = {k: v.split("/*")[0].strip() for k, v in re.findall(r"(--[a-z0-9-]+):\s*([^;]+);", body)}
        if name == "dark":
            base = decl
        vals = {**base, **decl}
        for tok in ("--text", "--text-dim", "--link"):
            for back in ("--bg", "--surface", "--surface2"):
                fg, bg = g._rgb(vals.get(tok, "")), g._rgb(vals.get(back, ""))
                if fg and bg and g.contrast(fg, bg) < 4.5:
                    bad.append((name, tok, back, round(g.contrast(fg, bg), 2)))
    assert not bad, bad
