"""PWA manifest + icons + service worker (BL-033)."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agent_bridge.web.app import create_app

TOKEN = "test-token"


def _client(config) -> TestClient:
    return TestClient(create_app(config))


def test_manifest_served(config):
    """Manifest.webmanifest is served with correct content type."""
    with _client(config) as client:
        r = client.get("/static/manifest.webmanifest")
        assert r.status_code == 200
        assert "application/manifest+json" in r.headers["content-type"]
        body = r.json()
        assert body["name"] == "Yet One More Remote"
        assert body["short_name"] == "Remote"
        assert body["start_url"] == "/"
        assert body["scope"] == "/"
        assert body["display"] == "standalone"
        assert len(body["icons"]) >= 2
        purposes = {i.get("purpose") for i in body["icons"]}
        assert "any" in purposes
        assert "maskable" in purposes


def test_icon_192_served(config):
    """192x192 PNG icon is served."""
    with _client(config) as client:
        r = client.get("/static/icon-192.png")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/png"


def test_icon_512_served(config):
    """512x512 PNG icon is served."""
    with _client(config) as client:
        r = client.get("/static/icon-512.png")
        assert r.status_code == 200
        assert r.headers["content-type"] == "image/png"


def test_icon_svg_served(config):
    """SVG icon is served."""
    with _client(config) as client:
        r = client.get("/static/icon.svg")
        assert r.status_code == 200
        assert "image/svg+xml" in r.headers["content-type"]


def test_service_worker_served(config):
    """Service worker is served at origin root so scope covers the app."""
    with _client(config) as client:
        r = client.get("/sw.js")
        assert r.status_code == 200
        assert "javascript" in r.headers["content-type"]
        assert r.headers.get("service-worker-allowed") == "/"
        assert "CACHE_NAME" in r.text
        # bridge-v7+: CSS/JS must not be cache-first only (stale shell bug).
        assert "network-first" in r.text or "isCssOrJs" in r.text
        assert "PRECACHE" in r.text
        # Android Chrome installability: start_url must be offline-capable.
        assert "'/'" in r.text or '"/"' in r.text
        assert "caches.match('/')" in r.text or 'caches.match("/")' in r.text
        # Preserves unified UI app caches on classic activate
        assert "!n.startsWith('bridge-app-')" in r.text
        # Legacy path still exists as static file (not required for install).
        r2 = client.get("/static/sw.js")
        assert r2.status_code == 200


def test_service_worker_never_caches_manifest(config):
    """The manifest must always be read from the origin, never from the SW.

    bridge-v13 precached /static/manifest.webmanifest and served /static/*
    cache-first. A phone that installed v13 then answered every manifest read
    from its own cache, so later manifest changes were invisible to it and
    Chrome kept judging installability on a stale document. Guard both halves:
    not in PRECACHE, and explicitly skipped by the fetch handler.
    """
    with _client(config) as client:
        sw = client.get("/sw.js").text
        precache = sw.split("PRECACHE", 1)[1].split("]", 1)[0]
        assert "manifest.webmanifest" not in precache
        assert "MANIFEST_PATH" in sw


def test_app_service_worker_served(config):
    """App service worker is served with scope restricted to /app/."""
    with _client(config) as client:
        r = client.get("/app/sw.js")
        assert r.status_code == 200
        assert "javascript" in r.headers["content-type"]
        assert r.headers.get("service-worker-allowed") == "/app/"
        assert "bridge-app-v2" in r.text
        assert "CACHE_NAME" in r.text
        assert "PRECACHE" in r.text
        # Never cache API
        assert "url.pathname.startsWith('/api/')" in r.text
        # Fall back to cached /app/ shell
        assert "caches.match('/app/')" in r.text
        # Preserves bridge-v27 cache (cleans up older bridge-app- only)
        assert "startsWith(CACHE_PREFIX)" in r.text
        # Static path also served
        r2 = client.get("/static/app/sw.js")
        assert r2.status_code == 200


def test_manifest_meta_tags_in_html(config):
    """HTML pages include manifest link and icon meta tags."""
    with _client(config) as client:
        # Set auth cookie
        client.cookies.set("ab_session", "dummy")
        r = client.get("/", headers={"Cookie": "ab_session=dummy"})
        # Even if auth fails, check the login page has the tags
        html = r.text
        assert 'rel="manifest"' in html
        assert "manifest.webmanifest" in html
        assert 'rel="apple-touch-icon"' in html
        assert "icon-192.png" in html
        assert "apple-mobile-web-app-capable" in html
        assert 'apple-mobile-web-app-title" content="Yet One More Remote"' in html
        assert "/sw.js" in html
        # Cache-bust query so phones do not keep half-styled shells.
        # Login shell only loads CSS (no htmx); authenticated pages load both.
        assert "style.css?v=" in html


def test_manifest_no_auth_required(config):
    """Static assets + root SW are served without auth."""
    with _client(config) as client:
        # No auth cookie set
        r = client.get("/static/manifest.webmanifest")
        assert r.status_code == 200
        r = client.get("/static/icon-192.png")
        assert r.status_code == 200
        r = client.get("/sw.js")
        assert r.status_code == 200


def test_unauthenticated_start_url_is_200(config):
    """Chrome Android PWA start_url must be a 200 document, not 401."""
    with _client(config) as client:
        r = client.get("/")
        assert r.status_code == 200
        assert 'rel="manifest"' in r.text
        assert "/sw.js" in r.text
        assert "Enter access token" in r.text

