"""FastAPI application factory for the Agent-Bridge web chat.

Phone-first, server-rendered with HTMX — same approach as the Conference
engine UI. Token auth middleware: cookie-based after first ?token= visit.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import platform
import secrets
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import Response

from agent_bridge import __version__
from agent_bridge.build_identity import PRODUCT_NAME, capture_build_identity
from agent_bridge.actions import ActionRunner
from agent_bridge.jobs import JobRunner
from agent_bridge.config import BridgeConfig, load_config
from agent_bridge.files import FileBrowser
from agent_bridge.pairing import PairingStore
from agent_bridge.runner import AgentRunner
from agent_bridge.service import ChatService
from agent_bridge.store import ConversationStore
from agent_bridge.uplink import GatewayUplink
from agent_bridge.web.markup import sparkle_variant, relative_time, render_bubble, usage_meta, working_line


def _startup_reap_enabled(provider_mode: str) -> bool:
    """BL-064 live-startup reap. Off under pytest even if the env says on (I-14)."""
    if provider_mode != "live":
        return False
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return os.environ.get("BRIDGE_REAP_ORPHANS", "1") != "0"

log = logging.getLogger("agent_bridge.web.app")

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

COOKIE_NAME = "ab_session"
COOKIE_SECRET_FILE = ".cookie_secret"
# Session cookie lifetime after a successful login. The access token itself
# (BRIDGE_AUTH_TOKEN) never expires; this only controls how often the phone
# browser must re-enter it. 10y is "effectively permanent" for a personal
# Tailscale/LAN bridge — browsers may clamp lower (Chrome ~400d).
COOKIE_MAX_AGE_S = 86400 * 365 * 10

# Shown in place of the reply the dead process never wrote. The `error:`
# prefix is load-bearing: it is what makes the poll offer Retry (BL-029).
ORPHAN_TURN_NOTE = (
    "error: the bridge lost authority over this turn after a restart. "
    "The native worker may still be running as an orphan — this Bridge "
    "cannot adopt it. Resume starts a new worker on the same CLI session. "
    "Retry to continue."
)

# Auth brute-force guard (BL-049): per-client sliding window over failed
# token attempts (POST /auth and ?token=). In-memory only — a restart clears
# it, which is acceptable for a single-machine bridge.
AUTH_MAX_ATTEMPTS = 5
AUTH_WINDOW_S = 60.0
# CLD audit §2.4: cap the failure-tracking dict so a port scan from many IPs
# cannot grow it without bound.  Oldest entries are evicted first.
AUTH_FAILURES_MAX = 1024


def _load_or_create_cookie_secret(data_dir: str) -> str:
    """Per-install secret folded into the session-cookie HMAC (BL-049).

    Persisting it (under the gitignored data dir) keeps cookies valid across
    restarts; deleting/rotating the file revokes every outstanding session
    without changing the access token.
    """
    path = Path(data_dir) / COOKIE_SECRET_FILE
    try:
        secret = path.read_text(encoding="utf-8").strip()
        if secret:
            return secret
    except FileNotFoundError:
        pass
    except OSError:
        # Unreadable file -> fall back to an ephemeral secret this run.
        return secrets.token_hex(32)
    secret = secrets.token_hex(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # GOOSE audit M-3: create with 0o600 where the OS honours it — the
        # secret folds into every session-cookie HMAC.
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(secret)
    except OSError:
        pass  # ephemeral for this run if the dir isn't writable
    return secret

_TOKEN_FORM = """
<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <meta name="theme-color" content="#0f1117">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="{product}">
  <link rel="manifest" href="/static/manifest.webmanifest?v={asset_v}">
  <link rel="apple-touch-icon" href="/static/icon-192.png?v={asset_v}">
  <link rel="icon" sizes="16x16 32x32 48x48" href="/static/favicon.ico?v={asset_v}">
  <title>{product} — Access</title>
  <!-- YOM design system kit ahead of style.css, exactly as in base.html:
       the classic sheet carries no colour of its own, so without the kit this
       gate would paint unstyled. boot.js applies the saved scheme pre-paint. -->
  <link rel="stylesheet" href="/static/app/schemes.css?v={asset_v}">
  <link rel="stylesheet" href="/static/app/yom-ds.css?v={asset_v}">
  <script src="/static/app/boot.js?v={asset_v}"></script>
  <link rel="stylesheet" href="/static/style.css?v={asset_v}">
</head>
<body style="display:flex;align-items:center;justify-content:center;min-height:100dvh">
  <div class="card" style="width:100%;max-width:320px;text-align:center">
    <h1 style="font-size:1.2rem">{product}</h1>
    <p class="text-dim" style="margin-bottom:4px">Machine: <strong>{machine_name}</strong></p>
    <p class="text-dim" style="margin-bottom:16px">Enter access token</p>
    <form method="post" action="/auth">{next_field}
      <input type="password" name="token" placeholder="Token" autofocus
        style="text-align:center">
      <button type="submit">Unlock</button>
    </form>
  </div>
  <script>
    if ('serviceWorker' in navigator) {{
      navigator.serviceWorker.register('/sw.js?v={asset_v}', {{ scope: '/' }}).catch(function () {{}});
    }}
  </script>
</body>
</html>
"""


# Where a successful login may return to. An allowlist, not a free path:
# no open redirect to check. Anything else lands on "/" as before.
_LOGIN_NEXT = ("/app/",)


def _login_next(path: str) -> str:
    return path if path in _LOGIN_NEXT else ""


def _next_field(path: str) -> str:
    nxt = _login_next(path)
    return f'\n      <input type="hidden" name="next" value="{nxt}">' if nxt else ""


class TokenAuthMiddleware(BaseHTTPMiddleware):
    """Simple token gate. Cookie persists after POST /auth (or ?token= link)."""

    def __init__(self, app, auth_token: str, public_url: str = "",
                 cookie_secret: str = "", trusted_proxy: str = "",
                 machine_name: str = "", pairing_store: PairingStore | None = None):
        super().__init__(app)
        self._token_hash = hashlib.sha256(auth_token.encode()).hexdigest()
        self._pairing = pairing_store
        # The cookie stores an HMAC-derived value, never the raw token (AB-9):
        # a leaked cookie jar must not hand out the reusable ?token= secret.
        # A persisted per-install secret is folded in (BL-049) so sessions can
        # be revoked (rotate the secret) without changing the access token.
        self._cookie_value = hmac.new(
            auth_token.encode(),
            b"agent-bridge-cookie-v1:" + cookie_secret.encode(),
            hashlib.sha256,
        ).hexdigest()
        # Mark the cookie Secure when the bridge is fronted by HTTPS.
        # public_url is the config hint; X-Forwarded-Proto is what Caddy
        # actually sends on the live reverse-proxy hop (uvicorn sees http).
        self._force_secure = public_url.startswith("https://")
        # CLD audit §2.3: when the bridge sits behind a known reverse proxy
        # (Tailscale, Caddy, Cloudflare Tunnel), read the real client IP from
        # X-Forwarded-For — but ONLY when the direct connection comes from the
        # configured trusted address.  Empty = disabled (default, direct LAN).
        self._trusted_proxy = trusted_proxy
        # Machine name for the token form (so users can tell which bridge they're looking at)
        self._machine_name = machine_name or platform.node() or "unknown"
        # Per-client failed-attempt timestamps for the /auth brute-force guard.
        self._auth_failures: dict[str, deque[float]] = defaultdict(deque)

    def _check_token(self, token: str) -> bool:
        if not token:
            return False
        candidate = hashlib.sha256(token.encode()).hexdigest()
        if hmac.compare_digest(candidate, self._token_hash):
            return True
        return bool(self._pairing and self._pairing.check_device_token(token))

    def _check_cookie(self, cookie: str) -> bool:
        return hmac.compare_digest(cookie, self._cookie_value)

    def _client_key(self, request: Request) -> str:
        # CLD audit §2.3: when a trusted proxy is configured AND the direct
        # connection comes from it, use the leftmost X-Forwarded-For entry
        # (the original client) instead of the proxy IP.  This prevents all
        # proxied clients from sharing one rate-limit bucket.
        if self._trusted_proxy and request.client:
            if request.client.host == self._trusted_proxy:
                xff = request.headers.get("x-forwarded-for", "")
                if xff:
                    return xff.split(",")[0].strip()
        return request.client.host if request.client else "?"

    def _rate_limited(self, key: str) -> bool:
        """True when this client has too many recent failed attempts."""
        attempts = self._auth_failures[key]
        cutoff = time.monotonic() - AUTH_WINDOW_S
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        return len(attempts) >= AUTH_MAX_ATTEMPTS

    def _record_failure(self, key: str) -> None:
        # CLD audit §2.4: prune oldest entries when the dict grows too large
        # (a port scan from many IPs must not pin memory unbounded).
        if len(self._auth_failures) >= AUTH_FAILURES_MAX:
            oldest_key = min(self._auth_failures,
                             key=lambda k: self._auth_failures[k][0]
                             if self._auth_failures[k] else 0)
            del self._auth_failures[oldest_key]
        self._auth_failures[key].append(time.monotonic())

    def _clear_failures(self, key: str) -> None:
        self._auth_failures.pop(key, None)

    def _cookie_secure(self, request: Request) -> bool:
        if self._force_secure or request.url.scheme == "https":
            return True
        xfp = request.headers.get("x-forwarded-proto", "")
        return xfp.split(",")[0].strip().lower() == "https"

    def _set_session_cookie(self, request: Request, response: Response) -> None:
        response.set_cookie(
            COOKIE_NAME, self._cookie_value,
            httponly=True, samesite="lax", max_age=COOKIE_MAX_AGE_S,
            secure=self._cookie_secure(request),
        )

    def _grant(self, request: Request, location: str) -> Response:
        response = Response(status_code=303)
        response.headers["Location"] = location
        self._set_session_cookie(request, response)
        return response

    def _grant_pair(self, request: Request, token: str) -> JSONResponse:
        response = JSONResponse(
            {
                "ok": True,
                "machine": self._machine_name,
                "token": token,
                "token_type": "device",
            }
        )
        self._set_session_cookie(request, response)
        return response

    async def _read_pair_payload(self, request: Request) -> tuple[str, str]:
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            try:
                data = await request.json()
            except Exception:
                return "", ""
            if not isinstance(data, dict):
                return "", ""
            code = str(data.get("code") or data.get("pin") or "")
            name = str(data.get("device_name") or "")
            return code, name
        form = await request.form()
        return str(form.get("code") or form.get("pin") or ""), str(
            form.get("device_name") or ""
        )

    async def dispatch(self, request: Request, call_next):
        # Uplink calls set this in the ASGI scope. No header can.
        state = request.scope.get("state")
        if isinstance(state, dict) and state.get("via_uplink") is True:
            return _UplinkPass(self.app)

        # Static assets, health, and root service worker stay open.
        # SW must be reachable without auth so installability checks work.
        path = request.url.path
        if (
            path.startswith("/static")
            or path == "/health"
            or path == "/sw.js"
            or path == "/app/sw.js"
            or path == "/fleet"  # BL-140: static shell; data stays behind auth
            or path == "/pair"
            # YomBot on this machine. The handler still requires loopback and
            # the shared secret. The phone token is not that secret.
            or path == "/internal/hq/round-finished"
        ):
            if path != "/pair":
                return await call_next(request)
            if request.method != "POST":
                return await call_next(request)

        client_key = self._client_key(request)
        is_api = (
            request.url.path.startswith("/api/")
            or request.url.path.startswith("/hq/api/")
            or request.url.path == "/pair"
        )

        if request.method == "POST" and request.url.path == "/pair":
            if self._pairing is None:
                return JSONResponse({"error": "pairing unavailable"}, status_code=503)
            if self._rate_limited(client_key):
                return self._too_many(True)
            code, device_name = await self._read_pair_payload(request)
            if code and self._pairing.verify_pin(code):
                self._clear_failures(client_key)
                token = self._pairing.issue_device_token(device_name)
                return self._grant_pair(request, token)
            self._record_failure(client_key)
            return JSONResponse({"error": "invalid pairing code"}, status_code=401)

        # POST login form — token travels in the body, not the URL (S7).
        if request.method == "POST" and request.url.path == "/auth":
            if self._rate_limited(client_key):
                return self._too_many(is_api)
            form = await request.form()
            token = str(form.get("token", ""))
            if token and self._check_token(token):
                self._clear_failures(client_key)
                nxt = _login_next(str(form.get("next", "")))
                return self._grant(request, nxt or "/")
            self._record_failure(client_key)
            if is_api:
                return JSONResponse({"error": "invalid token"}, status_code=401)
            return HTMLResponse(
                _TOKEN_FORM.format(
                    product=PRODUCT_NAME,
                    machine_name=self._machine_name, asset_v=__version__,
                    next_field=_next_field(str(form.get("next", ""))),
                ),
                status_code=401,
            )

        cookie = request.cookies.get(COOKIE_NAME)
        if cookie and self._check_cookie(cookie):
            return await call_next(request)

        # BL-140: a fleet shell on ANOTHER origin can never carry this
        # bridge's SameSite=Lax cookie cross-origin, so the machine API also
        # accepts the access token as a Bearer header. /api/ only — HTML
        # pages stay cookie-gated, and failures feed the same brute-force
        # guard as the token form.
        if is_api:
            auth_header = request.headers.get("authorization", "")
            if auth_header.startswith("Bearer "):
                if self._rate_limited(client_key):
                    return self._too_many(is_api)
                bearer = auth_header[7:].strip()
                if bearer and self._check_token(bearer):
                    self._clear_failures(client_key)
                    return await call_next(request)
                self._record_failure(client_key)
                return JSONResponse(
                    {"error": "authentication required"}, status_code=401
                )

        # ?token= link fallback (handy for phone bookmarks); redirect strips it.
        token_param = request.query_params.get("token")
        if token_param is not None:
            if self._rate_limited(client_key):
                return self._too_many(is_api)
            if self._check_token(token_param):
                self._clear_failures(client_key)
                location = str(request.url.remove_query_params("token"))
                return self._grant(request, location)
            self._record_failure(client_key)

        # CLD audit §2.5: API consumers get JSON, not the HTML login page.
        if is_api:
            return JSONResponse({"error": "authentication required"}, status_code=401)
        # PWA start_url is "/". Chrome Android treats a 401 document as
        # non-installable and "Add to Home screen" becomes a browser shortcut.
        # The login shell is a real app document; keep APIs at 401.
        return HTMLResponse(
            _TOKEN_FORM.format(
                product=PRODUCT_NAME,
                machine_name=self._machine_name, asset_v=__version__,
                next_field=_next_field(request.url.path),
            ),
            status_code=200,
        )

    @staticmethod
    def _too_many(is_api: bool = False) -> Response:
        if is_api:
            resp = JSONResponse(
                {"error": "too many attempts"}, status_code=429,
            )
        else:
            resp = HTMLResponse(
                "<h1>Too many attempts</h1><p>Wait a minute and try again.</p>",
                status_code=429,
            )
        resp.headers["Retry-After"] = str(int(AUTH_WINDOW_S))
        return resp


class _UplinkPass(Response):
    """Run the inner app on the original send channel.

    BaseHTTPMiddleware buffers response bodies in an unbounded memory stream.
    Web streams (SSE, file downloads) must not do that. This response calls
    the next ASGI app with the real send callable so each chunk waits on the
    uplink socket. Reachable only after the via_uplink scope flag is set.
    """

    def __init__(self, downstream):
        super().__init__(content=b"")
        self.downstream = downstream

    async def __call__(self, scope, receive, send):
        await self.downstream(scope, receive, send)


def create_app(
    config: BridgeConfig | None = None,
    skip_auth: bool = False,
    service: ChatService | None = None,
) -> FastAPI:
    """Create and configure the FastAPI app.

    Args:
        config: Bridge config. Loaded from disk if None.
        skip_auth: If True, skip token middleware (for tests).
        service: Pre-built ChatService to share (used by `both` so web and
            Telegram run on ONE store/service/lock map). When omitted the app
            owns its own stack and closes the store on shutdown.
    """
    if config is None:
        config = load_config()

    # GOOSE audit C-1: the CLI refuses a default token on a non-loopback
    # bind, but create_app() is also reached directly (--reload workers,
    # tests, future gateway embedding) — enforce the guard at the factory
    # too so no entry point can serve publicly on "change-me".
    if not skip_auth and config.auth_token in ("change-me", "changeme", ""):
        if config.host not in ("127.0.0.1", "localhost", "::1"):
            raise RuntimeError(
                "BRIDGE_AUTH_TOKEN is still the default — refusing to serve "
                f"on non-loopback host {config.host!r}. Set a real token "
                "in .env first."
            )
        log.warning(
            "BRIDGE_AUTH_TOKEN is the default 'change-me' — loopback only."
        )

    if service is not None:
        store = service.store
        runner = service.runner
        owns_store = False
    else:
        store = ConversationStore(config.db_path)
        runner = AgentRunner(config)
        service = ChatService(config, store, runner)
        owns_store = True

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await store.init()  # idempotent — no-op for a shared, live store
        # One process owns this data dir. Seal open receipts from a dead
        # owner before any admission. A live peer never gets here: the
        # data-dir lock fails first. The Retry note below is unchanged.
        from agent_bridge.instance_lock import BridgeAlreadyRunning

        try:
            await service.start()
        except BridgeAlreadyRunning as exc:
            log.error("%s", exc)
            # aiosqlite's worker thread is not a daemon. Leaving the store
            # open here keeps the process alive after uvicorn decides to
            # exit, so a refused start never actually stops.
            if owns_store:
                await service.aclose()
                await store.close()
            raise
        # Track B C8/M8: per-process boot identity stamped before recovery so
        # interrupt_open_runtime_runs only reclaims THIS instance's rows.
        import os as _os
        import uuid as _uuid
        store.bridge_boot_id = _uuid.uuid4().hex
        store.bridge_pid = _os.getpid()
        # A turn in flight when the previous process died left its user
        # message committed and no reply — the phone polls that forever.
        # Close those out before serving, so every send always ends in a
        # bubble (AB-D35).
        interrupted = await store.interrupt_open_runtime_runs(
            "bridge lost authority; worker survival unknown",
            orphan_possible=True,
        )
        if interrupted:
            log.warning(
                "marked %d in-flight run(s) interrupted (orphan possible): %s",
                len(interrupted), ", ".join(interrupted),
            )
        # Report a child that is still the stored process. Do not adopt it
        # (registry stays empty) and do not kill it here.
        from agent_bridge.orphan_watch import confirm_live_orphans

        confirmed = await confirm_live_orphans(store, interrupted)
        if confirmed:
            log.warning(
                "live orphan child still running (not adopted): %s",
                ", ".join(confirmed),
            )
        # Explicit pid+creation stop is opt-in. Default leaves the child up.
        # Younger than REAP_MIN_AGE_S is never stopped.
        if getattr(config, "orphan_child_stop", False) and confirmed:
            from agent_bridge.orphan_stop import stop_confirmed_orphans

            stopped = await stop_confirmed_orphans(store, confirmed)
            if stopped:
                log.warning(
                    "stopped aged orphan children: %s",
                    ", ".join(str(p) for p in stopped),
                )
        orphans = await store.recover_orphaned_turns(ORPHAN_TURN_NOTE)
        if orphans:
            log.warning(
                "recovered %d turn(s) orphaned by a bridge restart: %s",
                len(orphans), ", ".join(orphans),
            )
        # BL-064: a previous bridge death can leave its warm CLI processes
        # behind (day-old grok trees with MCP subtrees were observed). Reap
        # the orphans ONCE at startup — never periodically (a live turn is
        # indistinguishable from an orphan; see the BL-060 rejection).
        if _startup_reap_enabled(config.provider_mode):
            from agent_bridge import reaper

            reaped = await asyncio.to_thread(reaper.reap_orphan_clis)
            if reaped:
                log.warning(
                    "reaped %d orphan CLI process(es) from a previous"
                    " bridge instance: %s",
                    len(reaped), ", ".join(str(p) for p in reaped),
                )
        await app.state.uplink.start()  # BL-053: connect to gateway if configured
        service.bind_serving_loop(asyncio.get_running_loop())
        yield
        service.bind_serving_loop(None)
        await app.state.uplink.stop()  # BL-053: disconnect uplink
        # Close the Codex SDK app-server client if it was opened.
        from agent_bridge.codex_warm import CodexClientPool
        if CodexClientPool._instance is not None:
            await CodexClientPool._instance.close()
        if owns_store:
            # Honest restart semantics: open runs become interrupted (orphan
            # possible) and the writes are flushed before the store closes.
            service.runtime.interrupt_open_runs(orphan_possible=True)
            await service.runtime.drain_persists(timeout=3.0)
            await service.aclose()  # reap warm CLI processes
            await store.close()

    app = FastAPI(title="Agent-Bridge", version=__version__, lifespan=lifespan)

    if not skip_auth:
        app.add_middleware(
            TokenAuthMiddleware,
            auth_token=config.auth_token,
            public_url=config.public_url,
            cookie_secret=_load_or_create_cookie_secret(config.data_dir),
            trusted_proxy=getattr(config, "trusted_proxy", ""),
            machine_name=config.display_name,
            pairing_store=PairingStore(config.data_dir),
        )

    # BL-140: CORS for the fleet shell — added AFTER the auth middleware so
    # it wraps it: browsers send a preflight OPTIONS before cross-origin
    # API calls, and the CORS layer must answer it before the token gate
    # sees it. Deliberately allow_credentials=False — cross-origin auth is
    # the Bearer header, never the session cookie (no SameSite=None trap).
    # Empty cors_origins keeps the strict same-origin default.
    cors_origins = list(getattr(config, "cors_origins", None) or [])
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=cors_origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
        )

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # PWA: service worker at origin root so default scope is "/" (covers the
    # app). /static/sw.js only scoped to /static/ — Chrome then refuses a real
    # install and "Add to Home Screen" becomes a plain bookmark.
    # BL-140/ChatGPT review §10: strict CSP for the fleet shell — no
    # third-party JS, no plugins, no base-uri hijack. inline scripts/styles
    # are allowed because fleet.html is a single self-contained file; the
    # XSS discipline is textContent-only rendering + no token display.
    # connect-src allows http(s) because the shell talks to multiple bridges.
    FLEET_CSP = (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; "
        "connect-src http: https:; "
        "img-src 'self' data:; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'"
    )

    @app.get("/fleet")
    async def _fleet_shell():
        # BL-140: frontend-only multi-machine shell (up to five bridges).
        # The page itself carries no data — every read/write goes through
        # the authenticated machine API, so serving it without the token
        # gate is the same exposure as /static.
        return FileResponse(
            STATIC_DIR / "fleet.html",
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": FLEET_CSP,
            },
        )

    # Shared YOM UI v0 (AB-D61, DESIGN-YOM-UI §6 P1): one static app that
    # talks only to /api/v1 on this origin. Unlike /fleet it stays behind the
    # session cookie, so an unauthenticated visit gets the login page. Its
    # assets live under /static/app/. Strictest CSP of the three shells: no
    # inline script or style, same-origin connections only. Every fetch
    # directive names 'self' on purpose — the pinned theme bundle ships styles,
    # fonts and two scripts, and a theme may never fetch another host; this
    # header is the backstop behind the kit's own cache validation.
    APP_CSP = (
        "default-src 'self'; "
        "script-src 'self'; "
        "style-src 'self'; "
        "connect-src 'self'; "
        "img-src 'self' data: blob:; "
        "font-src 'self'; "
        "media-src 'self'; "
        "worker-src 'self'; "
        "manifest-src 'self'; "
        "frame-src 'none'; "
        "object-src 'none'; "
        "base-uri 'none'; "
        "form-action 'self'; "
        "frame-ancestors 'none'"
    )

    # The same files are also plain /static/app/* (YOMG and the PWA need
    # them there). Give every response under it the app's CSP, so the static
    # copy of index.html can't be framed or run without it (UI review #8).
    @app.middleware("http")
    async def _shared_app_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/app/"):
            response.headers["Content-Security-Policy"] = APP_CSP
            response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.get("/app")
    async def _shared_app_redirect():
        return RedirectResponse("/app/", status_code=307)

    @app.get("/app/")
    async def _shared_app():
        return FileResponse(
            STATIC_DIR / "app" / "index.html",
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-store",
                "Content-Security-Policy": APP_CSP,
            },
        )

    @app.get("/sw.js")
    async def _service_worker():
        return FileResponse(
            STATIC_DIR / "sw.js",
            media_type="application/javascript; charset=utf-8",
            headers={
                "Service-Worker-Allowed": "/",
                "Cache-Control": "no-cache",
            },
        )

    @app.get("/app/sw.js")
    async def _app_service_worker():
        return FileResponse(
            STATIC_DIR / "app" / "sw.js",
            media_type="application/javascript; charset=utf-8",
            headers={
                "Service-Worker-Allowed": "/app/",
                "Cache-Control": "no-cache",
            },
        )

    app.state.config = config
    app.state.store = store
    app.state.runner = runner
    app.state.service = service
    app.state.action_runner = ActionRunner(store)
    app.state.job_runner = JobRunner(config, store)
    # P1-6: confirm tokens for actions (AB-D28a requires confirm-tap enforcement)
    # Dict[action_id, token] — single-use tokens generated on GET /actions,
    # required by POST /actions/{id}/run. In-memory only.
    app.state.action_confirm_tokens: dict[str, str] = {}
    # BL-052: read-only workspace file browser (Red Lines v2, AB-D28b).
    # Roots come from agent cwd fields in config.yaml.
    app.state.file_browser = FileBrowser(config.workspace_roots)
    # BL-173 P4: loopback Hermes dashboard client (kanban). Tests may replace.
    from agent_bridge.hermes_hq import HermesHqClient, HermesHqError
    try:
        app.state.hermes_hq = HermesHqClient(
            base_url=getattr(config, "hermes_hq_base_url", None) or "http://127.0.0.1:9119",
            token=getattr(config, "hermes_hq_token", "") or "",
        )
    except HermesHqError:
        app.state.hermes_hq = None
    # BL-053: gateway uplink (AB-D29). Optional — disabled when gateway_url empty.
    app.state.uplink = GatewayUplink(config, service, app)
    # Injectable in tests: dict[kind, adapter] for the machine-session index
    # (BL-027). None -> session_index.default_adapters() (real home dirs).
    app.state.session_adapters = None

    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
    templates.env.filters["bubble"] = render_bubble
    templates.env.filters["reltime"] = relative_time
    templates.env.filters["usage_meta"] = usage_meta  # BL-068 bubble meta
    templates.env.globals["working_line"] = working_line
    # BL-131: variant rotates per poll render.
    templates.env.globals["sparkle_variant"] = sparkle_variant
    templates.env.globals["machine_name"] = config.display_name
    # BL-110: true OS hostname separate from nickname (display_name).
    templates.env.globals["hostname"] = platform.node() or "unknown"
    # Bust browser + SW caches when package version advances (stale CSS).
    templates.env.globals["asset_v"] = f"{__version__}-gui20"
    # Process-start identity: do not re-read git HEAD on each request.
    identity = capture_build_identity()
    app.state.build_identity = identity
    templates.env.globals["product_name"] = identity.product
    templates.env.globals["build_sha"] = identity.short_sha
    app.state.templates = templates

    from agent_bridge.web.routes import router
    app.include_router(router)

    # Machine-API v1 (BL-048): versioned JSON seam consumed by the local UI's
    # future clients and the hosted gateway. Same auth gate, no new powers.
    from agent_bridge.web.api import router as api_router
    app.include_router(api_router, prefix="/api/v1")

    # HQ room ring. Not in web/routes.py: that file is owned by the phone UI job.
    from agent_bridge.web.hq_room_notify import router as hq_room_notify_router
    app.include_router(hq_room_notify_router)

    # GOOSE audit 2.3: never leak a raw stack trace to the phone. Unexpected
    # errors become a JSON error body on /api/* and a system-style bubble
    # elsewhere; full detail stays in the server log.
    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.exception("unhandled error on %s %s", request.method,
                      request.url.path)
        if request.url.path.startswith("/api/") or request.url.path.startswith("/hq/api/"):
            return JSONResponse({"error": "internal error"}, status_code=500)
        return HTMLResponse(
            '<div class="bubble bubble-system">error: internal failure — '
            "please retry</div>",
            status_code=500,
        )

    return app
