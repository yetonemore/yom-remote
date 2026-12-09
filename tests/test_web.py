"""Web UI — auth gate, pages, HTMX async send flow. TestClient runs lifespan."""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_bridge.config import BridgeConfig
from agent_bridge.models import AgentProfile, TurnResult
from agent_bridge.pairing import PairingStore
from agent_bridge.session_index import ExternalSession
from agent_bridge.store import ConversationStore
from agent_bridge.web.app import COOKIE_NAME, create_app

TOKEN = "test-token"


def _client(config, **kw) -> TestClient:
    return TestClient(create_app(config), **kw)


def _send(client, conv_url: str, text: str):
    return client.post(f"{conv_url}/send", data={"text": text},
                       headers={"HX-Request": "true"})


def _wait_idle(client, conv_url: str, timeout: float = 5.0) -> None:
    """Poll /turn until the background task settles (BL-025 test helper)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if client.get(f"{conv_url}/turn").json()["state"] == "idle":
            return
        time.sleep(0.02)
    raise AssertionError("turn never went idle")


def test_health_is_open(config):
    with _client(config) as client:
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["db_ok"] is True
        # I-8: package version and the startup git commit are on the open
        # probe. Mode, product name, and busy counts stay off it.
        assert body["version"]
        assert body["commit"]
        assert "build" not in body
        assert "product" not in body
        # BL-049 #3: operational detail no longer leaks from the open probe.
        assert "mode" not in body
        assert "warm_sessions" not in body
        assert "busy" not in body
        # Issue #26: host vs bridge, not "machine offline".
        assert body["host_online"] is True
        assert body["bridge"] in ("ok", "degraded")
        assert "loop_ok" in body


def test_index_requires_token(config):
    with _client(config) as client:
        r = client.get("/")
        # 200 login shell: Chrome Android PWA start_url must not be 401.
        assert r.status_code == 200
        assert "Enter access token" in r.text
        assert "ab_session" not in r.cookies


def test_wrong_token_rejected(config):
    with _client(config) as client:
        r = client.get("/?token=wrong")
        assert r.status_code == 200
        assert "Enter access token" in r.text
        assert "ab_session" not in r.cookies


def test_create_app_refuses_default_token_on_public_bind(tmp_path):
    """GOOSE audit C-1: the app factory itself refuses a default token on a
    non-loopback bind — the CLI guard alone misses direct create_app callers
    (--reload workers, tests, future gateway embedding)."""
    cfg = BridgeConfig(
        auth_token="change-me", host="0.0.0.0", data_dir=str(tmp_path / "data"),
    )
    with pytest.raises(RuntimeError, match="default"):
        create_app(cfg)


def test_create_app_default_token_ok_on_loopback(tmp_path):
    """Loopback dev with the default token stays allowed (warn only)."""
    cfg = BridgeConfig(
        auth_token="change-me", host="127.0.0.1", data_dir=str(tmp_path / "data"),
    )
    app = create_app(cfg)  # must not raise
    assert app.title == "Agent-Bridge"


def test_chat_bubble_shows_usage_meta(config):
    """BL-068: CLI-reported usage renders in the bubble meta — context
    fullness as the headline, compact output tokens, never cost."""
    import asyncio
    import json

    async def seed() -> str:
        store = ConversationStore(config.db_path)
        await store.init()
        conv = await store.create_conversation("grok", "web", "usage chat")
        await store.add_message(conv.id, "user", "how full is your context?")
        await store.add_message(
            conv.id, "agent", "reply text",
            usage_json=json.dumps({
                "usage_source": "cli",
                "input_tokens": 2,
                "cache_read_tokens": 2000,
                "cache_creation_tokens": 800,
                "output_tokens": 812,
                "context_tokens": 100000,
            }),
        )
        await store.close()
        return conv.id

    conv_id = asyncio.run(seed())
    with _client(config) as client:
        r = client.get(f"/c/{conv_id}?token={TOKEN}")
        assert r.status_code == 200
        assert "3% ctx" in r.text
        assert "812 out" in r.text
        assert "$" not in r.text  # list-equiv cost never shown as money


def test_token_sets_cookie_and_redirects(config):
    with _client(config, follow_redirects=False) as client:
        r = client.get(f"/?token={TOKEN}")
        assert r.status_code == 303
        assert COOKIE_NAME in r.cookies
        # cookie now grants access
        r2 = client.get("/")
        assert r2.status_code == 200
        assert "Yet One More Remote" in r2.text
        assert "Agent-Bridge" not in r2.text


def test_full_chat_flow(config):
    with _client(config) as client:
        client.get(f"/?token={TOKEN}")  # auth

        # start a conversation with grok
        r = client.post("/new", data={"agent_id": "grok"})
        assert r.status_code == 200
        conv_url = str(r.url)
        assert "/c/" in conv_url

        # HTMX send returns IMMEDIATELY: user bubble + poll placeholder,
        # never the reply itself (BL-025).
        r = _send(client, conv_url, "hello grok")
        assert r.status_code == 200
        assert "hello grok" in r.text
        assert 'id="turn-poll"' in r.text
        assert "[mock:grok]" not in r.text
        after_id = re.search(r"after_id=(\d+)", r.text).group(1)

        # the poll delivers the agent bubble once the background turn lands
        _wait_idle(client, conv_url)
        r = client.get(f"{conv_url}/new?after_id={after_id}")
        assert "[mock:grok] hello grok" in r.text
        assert 'id="turn-poll"' not in r.text  # idle — poller gone

        # chat page shows history (survives reload / phone lock)
        r = client.get(conv_url)
        assert "[mock:grok] hello grok" in r.text


def test_new_with_unknown_agent_redirects_home(config):
    with _client(config, follow_redirects=False) as client:
        client.get(f"/?token={TOKEN}")
        r = client.post("/new", data={"agent_id": "ghost"})
        assert r.status_code == 303
        assert r.headers["location"] == "/"


def test_unknown_conversation_redirects_home(config):
    with _client(config, follow_redirects=False) as client:
        client.get(f"/?token={TOKEN}")
        r = client.get("/c/does-not-exist")
        assert r.status_code == 303


def test_empty_message_is_noop(config):
    with _client(config) as client:
        client.get(f"/?token={TOKEN}")
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        r = client.post(
            f"{conv_url}/send", data={"text": "   "},
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 200
        assert r.text == ""


def test_post_auth_login(config):
    """S7: token travels in the POST body, sets cookie, grants access."""
    with _client(config, follow_redirects=False) as client:
        r = client.post("/auth", data={"token": TOKEN})
        assert r.status_code == 303
        assert COOKIE_NAME in r.cookies
        assert client.get("/").status_code == 200


def test_post_auth_wrong_token(config):
    with _client(config) as client:
        r = client.post("/auth", data={"token": "nope"})
        assert r.status_code == 401
        assert "Enter access token" in r.text


def test_secure_cookie_when_public_url_https(config):
    config.public_url = "https://bridge.example.net"
    with _client(config, follow_redirects=False) as client:
        r = client.post("/auth", data={"token": TOKEN})
        assert "secure" in r.headers["set-cookie"].lower()


def test_secure_cookie_when_forwarded_proto_https(config):
    """Caddy terminates TLS; uvicorn sees http. Honor X-Forwarded-Proto."""
    with _client(config, follow_redirects=False) as client:
        r = client.post(
            "/auth",
            data={"token": TOKEN},
            headers={"X-Forwarded-Proto": "https"},
        )
        assert "secure" in r.headers["set-cookie"].lower()


def test_cookie_never_stores_raw_token(config):
    """AB-9: the session cookie must hold a derived value, not the reusable
    secret — a leaked cookie jar must not hand out ?token= access."""
    with _client(config, follow_redirects=False) as client:
        r = client.post("/auth", data={"token": TOKEN})
        cookie = r.cookies[COOKIE_NAME]
        assert TOKEN not in cookie
        # and the derived value is NOT accepted as a ?token= secret
        fresh = _client(config)
        with fresh:
            r2 = fresh.get(f"/?token={cookie}")
            assert r2.status_code == 200
            assert "Enter access token" in r2.text


def test_auth_rate_limited_after_repeated_failures(config):
    """BL-049 #1: a burst of wrong tokens trips a 429 brute-force guard."""
    with _client(config) as client:
        for _ in range(5):
            assert client.post("/auth", data={"token": "nope"}).status_code == 401
        r = client.post("/auth", data={"token": "nope"})
        assert r.status_code == 429
        assert "Retry-After" in r.headers
        # Even the correct token is refused while the window is hot.
        assert client.post("/auth", data={"token": TOKEN}).status_code == 429


def test_pair_exchanges_pin_for_device_token_and_cookie(config):
    pin = PairingStore(config.data_dir).create_pin()
    with _client(config, follow_redirects=False) as client:
        r = client.post("/pair", json={"code": pin, "device_name": "Pixel"})
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        assert body["token_type"] == "device"
        assert body["token"]
        assert pin not in r.text
        assert COOKIE_NAME in r.cookies
        home = client.get("/")
        assert home.status_code == 200
        assert "Enter access token" not in home.text


def test_pair_device_token_unlocks_bearer_and_auth_form(config):
    pin = PairingStore(config.data_dir).create_pin()
    with _client(config, follow_redirects=False) as client:
        token = client.post("/pair", json={"code": pin, "device_name": "Pixel"}).json()["token"]
    with _client(config) as client:
        r = client.get("/api/v1/machine", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 200
        assert r.json()["online"] is True
    with _client(config, follow_redirects=False) as client:
        r = client.post("/auth", data={"token": token})
        assert r.status_code == 303
        assert COOKIE_NAME in r.cookies


def test_pair_wrong_code_rejected_and_one_time(config):
    pin = PairingStore(config.data_dir).create_pin()
    with _client(config) as client:
        bad = client.post("/pair", json={"code": "00000000"})
        assert bad.status_code == 401
        assert "error" in bad.json()
        assert client.post("/pair", json={"code": pin}).status_code == 200
        assert client.post("/pair", json={"code": pin}).status_code == 401


def test_pair_rate_limited_after_repeated_failures(config):
    PairingStore(config.data_dir).create_pin()
    with _client(config) as client:
        for _ in range(5):
            assert client.post("/pair", json={"code": "00000000"}).status_code == 401
        r = client.post("/pair", json={"code": "00000000"})
        assert r.status_code == 429
        assert "Retry-After" in r.headers


def test_auth_success_clears_failure_counter(config):
    """BL-049 #1: a successful login resets the per-client attempt window."""
    with _client(config, follow_redirects=False) as client:
        for _ in range(4):
            client.post("/auth", data={"token": "nope"})
        assert client.post("/auth", data={"token": TOKEN}).status_code == 303
        # Counter cleared: four fresh wrong tries still don't 429.
        for _ in range(4):
            assert client.post("/auth", data={"token": "nope"}).status_code == 401


def test_cookie_survives_restart_same_secret(config):
    """BL-049 #2: the session cookie is stable across app restarts because the
    per-install secret is persisted under the data dir."""
    with _client(config, follow_redirects=False) as client:
        cookie = client.post("/auth", data={"token": TOKEN}).cookies[COOKIE_NAME]
    restarted = _client(config)
    with restarted:
        restarted.cookies.set(COOKIE_NAME, cookie)
        assert restarted.get("/").status_code == 200


def test_cookie_revoked_when_secret_rotated(config):
    """BL-049 #2: rotating (deleting) the cookie secret revokes outstanding
    sessions without touching the access token."""
    with _client(config, follow_redirects=False) as client:
        cookie = client.post("/auth", data={"token": TOKEN}).cookies[COOKIE_NAME]
    (Path(config.data_dir) / ".cookie_secret").unlink()
    rotated = _client(config)
    with rotated:
        rotated.cookies.set(COOKIE_NAME, cookie)
        r = rotated.get("/")
        assert r.status_code == 200
        assert "Enter access token" in r.text


def test_delete_conversation_route(config):
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = r.headers["location"]
        r = client.post(f"{conv_url}/delete")
        assert r.status_code == 303
        assert client.get(conv_url).status_code == 303  # gone → home redirect


def test_delete_conversation_drops_warm(config):
    """AB-21/AB-6: deleting a chat releases its warm CLI process AND removes
    the rows — all via the locked service.delete_conversation path."""
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = r.headers["location"]
        conv_id = conv_url.rsplit("/", 1)[1]

        dropped: list[str] = []
        service = client.app.state.service

        async def fake_drop(cid):
            dropped.append(cid)

        service.warm.drop = fake_drop
        r = client.post(f"{conv_url}/delete")
        assert r.status_code == 303
        assert dropped == [conv_id]
        assert client.get(conv_url).status_code == 303  # rows gone too


def test_load_earlier_pagination(config, monkeypatch):
    from agent_bridge.web import routes
    monkeypatch.setattr(routes, "PAGE_SIZE", 2)
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        for i in range(3):  # 3 turns → 6 messages
            _send(client, conv_url, f"msg{i}")
            _wait_idle(client, conv_url)  # one turn at a time (BL-025)

        page = client.get(conv_url)
        assert "Load earlier messages" in page.text
        # Scope to the message list — "msg0" is also the conv title in the
        # chat-menu modal below it.
        bubbles = page.text.split('id="messages"', 1)[1]
        bubbles = bubbles.split('id="composer"', 1)[0]
        assert "msg2" in bubbles and "msg0" not in bubbles

        before_id = re.search(r"earlier\?before_id=(\d+)", page.text).group(1)
        earlier = client.get(f"{conv_url}/earlier?before_id={before_id}")
        assert earlier.status_code == 200
        assert "msg1" in earlier.text


async def test_create_app_reuses_shared_service(config, service):
    """C2: `both` passes one service so web + Telegram share store/locks."""
    app = create_app(config, service=service)
    assert app.state.service is service
    assert app.state.store is service.store
    assert app.state.runner is service.runner


def test_stop_route_no_turn_running(config):
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        r = client.post(f"{conv_url}/stop")
        assert r.status_code == 200
        body = r.json()
        assert body["cancelled"] is False


def test_chat_page_shows_warm_badge(config):
    config.agents[0].warm = True
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url))
        # v0.9.2 (BL-095): Session row says "Warm · cold, starts on next message"
        # (capital W); "headless" must not appear for a warm session.
        assert "Warm" in page.text
        assert "Headless" not in page.text


def test_chat_page_headless_session_row(config):
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url))
        # v0.9.2 (BL-095): Session row says "Headless · resumed per turn".
        assert "Headless" in page.text


def test_double_submit_guard(config):
    """While a turn runs, a second send must not persist another message."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        conv_id = conv_url.rsplit("/", 1)[1]
        _send(client, conv_url, "first")
        _wait_idle(client, conv_url)

        service = client.app.state.service
        service.turn_running = lambda cid: True  # pin "running"
        r = _send(client, conv_url, "second")
        assert r.status_code == 200
        assert 'id="turn-poll"' in r.text
        assert "second" not in r.text  # user bubble NOT rendered

        page = client.get(f"{conv_url}/new?after_id=0")
        assert "second" not in page.text  # …and never persisted
        del service.turn_running
        assert conv_id  # silence linters


def test_send_signals_accept_vs_drop(config):
    """The composer must only clear when the message was really taken. An
    accepted send sets HX-Trigger=composerSent; a dropped double-submit sets
    turnBusy instead, so a bare 200 never wipes the user's typed text."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)

        accepted = _send(client, conv_url, "hello")
        assert accepted.headers.get("HX-Trigger") == "composerSent"
        _wait_idle(client, conv_url)

        service = client.app.state.service
        service.turn_running = lambda cid: True  # pin "running"
        dropped = _send(client, conv_url, "blocked")
        assert dropped.headers.get("HX-Trigger") == "turnBusy"
        assert "blocked" not in dropped.text  # still not persisted/rendered
        del service.turn_running


def test_btw_send_queues_while_running(config):
    """BL-034: btw=1 bypasses the double-submit guard. The queued message
    persists, runs right after the current turn (conv lock serializes), and
    the btw response body stays empty — the live poller owns the bubble."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)

        runner = client.app.state.runner
        orig_turn = runner.run_turn

        async def slow_first(profile, prompt, agent_session_id="", on_proc=None):
            if prompt == "first":
                await asyncio.sleep(0.8)  # hold the conv busy briefly
            return await orig_turn(profile, prompt, agent_session_id,
                                   on_proc=on_proc)

        runner.run_turn = slow_first
        _send(client, conv_url, "first")

        r = client.post(f"{conv_url}/send",
                        data={"text": "btw note", "btw": "1"},
                        headers={"HX-Request": "true"})
        assert r.status_code == 200
        assert r.text.strip() == ""  # poller delivers the bubble instead

        _wait_idle(client, conv_url)
        page = client.get(f"{conv_url}/new?after_id=0")
        assert "[mock:grok] first" in page.text
        assert "[mock:grok] btw note" in page.text  # queued turn ran after
        assert page.text.index("[mock:grok] first") < page.text.index(
            "[mock:grok] btw note")  # …and in order


def test_send_with_attachment(config):
    """BL-036: uploads land under data/uploads/<conv_id>/ with a sanitized
    name; only the saved paths join the prompt (single argv element)."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        conv_id = conv_url.rsplit("/", 1)[1]

        r = client.post(
            f"{conv_url}/send", data={"text": "look at this"},
            files=[("files", ("we<ird> name.PNG", b"fakepng", "image/png"))],
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 200
        # File highlighting may split a filename across HTML spans. Assert
        # the rendered text, while the disk assertion below checks storage.
        from html.parser import HTMLParser
        visible = []
        parser = HTMLParser()
        parser.handle_data = visible.append
        parser.feed(r.text)
        assert "we_ird_ name.PNG" in "".join(visible)

        _wait_idle(client, conv_url)
        page = client.get(f"{conv_url}/new?after_id=0")
        assert "Attached files (local paths on the bridge host):" in page.text
        # the mock agent echoed the prompt — it received the path too
        assert "[mock:grok] look at this" in page.text

        uploads = Path(config.data_dir) / "uploads" / conv_id
        saved = list(uploads.iterdir())
        assert len(saved) == 1
        assert saved[0].read_bytes() == b"fakepng"
        assert saved[0].name.endswith("_we_ird_ name.PNG")


def test_attachment_only_message(config):
    """No text + a file is a valid send (textarea is no longer required)."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        r = client.post(
            f"{conv_url}/send", data={"text": ""},
            files=[("files", ("notes.md", b"# hi", "text/markdown"))],
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 200
        _wait_idle(client, conv_url)
        page = client.get(f"{conv_url}/new?after_id=0")
        assert "Attached files" in page.text


def test_attachment_type_rejected(config):
    """Disallowed extensions bounce with an inline note; nothing persists."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        conv_id = conv_url.rsplit("/", 1)[1]
        r = client.post(
            f"{conv_url}/send", data={"text": "run this"},
            files=[("files", ("evil.exe", b"MZ", "application/octet-stream"))],
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 200
        assert "not allowed" in r.text
        page = client.get(f"{conv_url}/new?after_id=0")
        assert "run this" not in page.text  # message never persisted
        assert not (Path(config.data_dir) / "uploads" / conv_id).exists()


def test_attachment_size_capped(config, monkeypatch):
    """Oversized uploads are rejected and cleaned off the disk."""
    from agent_bridge.web import routes as web_routes
    monkeypatch.setattr(web_routes, "MAX_ATTACH_BYTES", 8)
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        conv_id = conv_url.rsplit("/", 1)[1]
        r = client.post(
            f"{conv_url}/send", data={"text": "big"},
            files=[("files", ("big.png", b"x" * 64, "image/png"))],
            headers={"HX-Request": "true"},
        )
        assert r.status_code == 200
        assert "over 0 MB" in r.text
        uploads = Path(config.data_dir) / "uploads" / conv_id
        assert not uploads.exists() or not list(uploads.iterdir())


def test_bubbles_have_copy_button(config):
    """BL-037: user + agent bubbles carry a copy button; system ones don't."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        _send(client, conv_url, "copy me")
        _wait_idle(client, conv_url)
        page = client.get(conv_url)
        assert page.text.count('class="btn-copy"') == 2  # user + agent


def test_chat_page_composer_box_and_prefs(config):
    """BL-038/039: boxed composer, gallery-capable picker, theme/font prefs."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url))
        # composer controls live inside the bordered box
        assert 'class="composer-box"' in page.text
        assert 'id="gallery-input"' in page.text
        assert 'id="files-input"' in page.text
        assert 'for="gallery-input"' in page.text
        assert 'accept="image/*' in page.text
        # appearance prefs present in the chat menu modal
        for scheme in ("dark", "light", "dracula", "nord", "solarized"):
            assert f'class="scheme-chip" data-scheme="{scheme}"' in page.text
        assert "bumpFont(" in page.text


def test_index_settings_have_prefs(config):
    """BL-039: home settings modal exposes the same scheme/font/density controls."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        page = client.get("/")
        assert 'class="scheme-chip" data-scheme="nord"' in page.text
        assert 'class="font-size-label text-dim"' in page.text


def test_failed_turn_offers_retry(config):
    """BL-029: an error bubble comes with a one-tap Retry of the last prompt."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)

        async def failing_turn(profile, prompt, agent_session_id="", on_proc=None):
            return TurnResult(ok=False, reply="", error="CLI exploded")

        client.app.state.runner.run_turn = failing_turn
        _send(client, conv_url, "do the thing")
        _wait_idle(client, conv_url)

        page = client.get(f"{conv_url}/new?after_id=0")
        assert "error: CLI exploded" in page.text
        assert "Retry last message" in page.text
        assert 'value="do the thing"' in page.text


def test_reload_mid_turn_resumes_polling(config):
    """BL-025: a chat page opened while a turn runs carries its own poller."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        service = client.app.state.service
        service.turn_running = lambda cid: True
        page = client.get(conv_url)
        assert 'id="turn-poll"' in page.text
        del service.turn_running
        page = client.get(conv_url)
        assert 'id="turn-poll"' not in page.text


class _FakeAdapter:
    """Injectable machine-session adapter (BL-027, hermetic)."""

    kind = "grok"

    def __init__(self, sessions):
        self._sessions = sessions

    def list_sessions(self, profile, limit=20):
        return self._sessions[:limit]


def _ext(sid="abc123def456", **kw):
    defaults = dict(kind="grok", session_id=sid, cwd="C:\\proj",
                    preview="fix the tests", updated_at="2026-07-29T03:00:00Z",
                    turns=4)
    defaults.update(kw)
    return ExternalSession(**defaults)


def test_machine_sessions_partial(config):
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        client.app.state.session_adapters = {
            "grok": _FakeAdapter([_ext(), _ext(sid="zzz", active_recently=True)])
        }
        r = client.get("/agents/grok/sessions")
        assert r.status_code == 200
        assert "fix the tests" in r.text
        assert "may be open in a TUI" in r.text  # active_recently warning
        assert 'name="session_id" value="abc123def456"' in r.text


def test_machine_sessions_unknown_agent(config):
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.get("/agents/ghost/sessions")
        assert r.status_code == 200
        assert r.text == ""


def test_attach_flow_is_idempotent(config):
    """BL-027: attach binds a conversation to the CLI sid; re-attach reopens
    the SAME conversation — never a second one racing --resume."""
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        data = {"agent_id": "grok", "session_id": "cafe1234beef",
                "title": "fix the tests"}
        r = client.post("/attach", data=data)
        assert r.status_code == 303
        conv_url = r.headers["location"]

        r2 = client.post("/attach", data=data)
        assert r2.headers["location"] == conv_url

        page = client.get(conv_url)
        assert "Attached to existing grok session cafe1234" in page.text

        # attached sessions get flagged in the machine-session list
        client.app.state.session_adapters = {
            "grok": _FakeAdapter([_ext(sid="cafe1234beef")])
        }
        listing = client.get("/agents/grok/sessions")
        assert "attached" in listing.text


def test_attach_rejects_unknown_agent(config):
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/attach", data={"agent_id": "ghost",
                                         "session_id": "x"})
        assert r.headers["location"] == "/"


def test_index_lists_agents_in_modal(config):
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        page = client.get("/")
        assert "new-chat-modal" in page.text
        assert "settings-modal" in page.text
        assert "Grok Build" in page.text
        assert "machine sessions" in page.text


def test_bubble_markdown_rendering(config):
    """BL-028: fenced code becomes <pre><code>, HTML stays escaped."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        _send(client, conv_url, "```py\nprint('hi')\n``` and <b>raw</b>")
        _wait_idle(client, conv_url)
        page = client.get(conv_url)
        assert '<pre><code class="lang-py">' in page.text
        assert "&lt;b&gt;raw&lt;/b&gt;" in page.text
        assert "<b>raw</b>" not in page.text


def test_rename_conversation(config):
    """BL-007/BL-047: rename from the row menu; blank titles are ignored."""
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = r.headers["location"]

        r = client.post(f"{conv_url}/rename", data={"title": "  My build chat  "})
        assert r.status_code == 303
        assert "My build chat" in client.get("/").text

        client.post(f"{conv_url}/rename", data={"title": "   "})
        assert "My build chat" in client.get("/").text  # unchanged

        # over-long titles are clipped to 80 chars
        client.post(f"{conv_url}/rename", data={"title": "x" * 200})
        assert "x" * 80 in client.get("/").text
        assert "x" * 81 not in client.get("/").text


def test_archive_flow(config):
    """BL-047: archive hides a chat from home; the shelf lists + restores it."""
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = r.headers["location"]

        r = client.post(f"{conv_url}/archive")
        assert r.status_code == 303
        home = client.get("/").text
        assert conv_url not in home
        assert "Archived (1)" in home

        shelf = client.get("/?archived=1").text
        assert conv_url in shelf
        assert f"{conv_url}/unarchive" in shelf

        # the chat itself stays reachable while archived
        assert client.get(conv_url).status_code == 200

        client.post(f"{conv_url}/unarchive")
        home = client.get("/").text
        assert conv_url in home
        assert "Archived (" not in home  # empty shelf link disappears


def test_pin_flow(config):
    """BL-083: pinning floats an older chat to the top; unpin restores order."""
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        r1 = client.post("/new", data={"agent_id": "grok"})
        old_url = r1.headers["location"]
        r2 = client.post("/new", data={"agent_id": "grok"})
        new_url = r2.headers["location"]

        # Pin the older chat — it must now precede the newer one.
        r = client.post(f"{old_url}/pin")
        assert r.status_code == 303
        home = client.get("/").text
        assert home.index(old_url) < home.index(new_url)
        assert f"{old_url}/unpin" in home

        # Unpin — back to recency order (newer first).
        client.post(f"{old_url}/unpin")
        home = client.get("/").text
        assert home.index(new_url) < home.index(old_url)


def test_pin_unknown_conversation_redirects(config):
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/c/nope/pin")
        assert r.status_code == 303
        assert r.headers["location"] == "/"


def test_home_rows_use_action_menu(config):
    """BL-047: no naked delete on the list — ⋮ menu + two-step confirm."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_id = str(r.url).rsplit("/", 1)[1]
        home = client.get("/").text
        assert f'row-menu-{conv_id}' in home
        assert f"/c/{conv_id}/rename" in home
        assert f"/c/{conv_id}/archive" in home
        assert "Yes, delete" in home       # in-dialog confirm step
        assert "confirm(" not in home      # no browser confirm() anywhere


def test_chat_menu_has_actions_and_confirm(config):
    """BL-047: the chat ⋮ menu carries the same actions + confirm step."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url)).text
        assert "/rename" in page and "/archive" in page
        assert "Yes, delete" in page
        assert "confirm(" not in page
        # BL-040: scroll preservation + jump-to-latest overlay shipped with it
        assert 'id="jump-latest"' in page
        assert "nearBottom" in page


def test_chat_menu_session_properties(config, tmp_path):
    """BL-044: chat menu shows project name, git branch, and folder."""
    workdir = tmp_path / "MyProject"
    (workdir / ".git").mkdir(parents=True)
    (workdir / ".git" / "HEAD").write_text(
        "ref: refs/heads/feature/v0.4\n", encoding="utf-8")
    config.agents[0].cwd = str(workdir)
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url)).text
        assert "MyProject" in page
        assert 'class="git-branch"' in page and "v0.4" in page
        assert str(workdir) in page  # full folder path shown


def test_chat_menu_no_cwd_hides_properties(config):
    """BL-044: agents without a cwd get no Project/Folder rows."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url)).text
        assert "Folder" not in page
        assert 'class="git-branch"' not in page


def test_git_branch_helper(tmp_path):
    """BL-044: _git_branch reads .git/HEAD without spawning anything."""
    from agent_bridge.web.routes import _git_branch

    assert _git_branch("") == ""
    assert _git_branch(str(tmp_path)) == ""  # no .git at all
    git = tmp_path / ".git"
    git.mkdir()
    (git / "HEAD").write_text("a1b2c3d4e5f6a7b8c9d0", encoding="utf-8")
    assert _git_branch(str(tmp_path)) == "a1b2c3d4"  # detached -> short sha
    (git / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    assert _git_branch(str(tmp_path)) == "main"
    # worktree layout: .git is a file pointing at the real git dir
    wt = tmp_path / "wt"
    wt.mkdir()
    real = tmp_path / "realgit"
    real.mkdir()
    (real / "HEAD").write_text("ref: refs/heads/wt-branch\n", encoding="utf-8")
    (wt / ".git").write_text(f"gitdir: {real}\n", encoding="utf-8")
    assert _git_branch(str(wt)) == "wt-branch"


def test_home_machine_dashboard(config):
    """BL-101/BL-106: machine dashboard collapsed into header + surface chips."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        home = client.get("/").text
        # Machine name is in the header (BL-101), not a separate card.
        assert "home-machine" in home
        assert home.count("surface-chip") >= 2   # grok + claude chips
        assert "surface-off" not in home         # mock mode: everything live
        assert "Grok Build" in home and "Claude Code" in home
        # the archive shelf stays a plain list — no dashboard there
        # (base.html JS may mention .home-machine-state in setMachineState —
        # assert the header element itself is absent, not the substring.)
        shelf = client.get("/?archived=1").text
        assert 'class="home-machine"' not in shelf
        assert "Archived" in shelf


def test_home_dashboard_marks_missing_cli_offline(config):
    """BL-042/BL-101: a surface whose CLI is missing renders as off."""
    config.provider_mode = "live"
    config.agents = [AgentProfile(
        id="ghost", label="Ghost CLI", kind="generic",
        command=["definitely-not-a-real-cli-xyz", "{prompt}"],
    )]
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        home = client.get("/").text
        assert "surface-off" in home
        assert "Ghost CLI" in home
        # Machine is always "online" when it can serve (BL-101 header).
        assert "online" in home


def _surface_chips(html: str) -> dict:
    """Home surface chips: agent id -> {label, mode, html}."""
    chips = {}
    for chunk in html.split('<a href="/?agent=')[1:]:
        body = chunk.split("</a>", 1)[0]
        mode = re.search(r"dot-mode-(warm|headless)", body)
        chips[chunk.split('"', 1)[0]] = {
            "label": body.split("</span>", 1)[1].strip(),
            "mode": mode.group(1) if mode else None,
            "html": body,
        }
    return chips


def _settings_badges(html: str) -> dict:
    """Settings agent rows: label -> warm | headless | missing."""
    badges = {}
    for chunk in html.split('<div class="settings-row">')[1:]:
        body = chunk.split("</div>", 1)[0]
        label = re.search(r"<span>([^<]+)</span>", body)
        badge = re.search(r'badge-\w+">(\w+)</span>', body)
        if label and badge:
            badges[label.group(1).strip()] = badge.group(1)
    return badges


def test_surface_chip_dot_shows_the_run_mode(config):
    """Owner 2026-10-11: the chip dot says warm (green) or headless (blue),
    from the same field the Settings badge reads, with the word kept as a
    text cue — colour is never the only signal."""
    config.agents = [
        AgentProfile(id="grok", label="Grok Build", kind="grok", warm=True),
        AgentProfile(id="claude", label="Claude Code", kind="claude"),
        # warm=true on a kind with no warm backend: routes.py computes the
        # flag, so the badge says headless and the dot must agree.
        AgentProfile(id="plain", label="Plain CLI", kind="generic",
                     command=["definitely-not-a-real-cli-xyz", "{prompt}"],
                     warm=True),
    ]
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        home = client.get("/").text
        chips = _surface_chips(home)
        assert set(chips) == {"grok", "claude", "plain"}
        assert chips["grok"]["mode"] == "warm"
        assert chips["claude"]["mode"] == "headless"
        assert chips["plain"]["mode"] == "headless"
        badges = _settings_badges(home)
        for chip in chips.values():
            assert badges[chip["label"]] == chip["mode"]
            assert f'aria-label="{chip["mode"]}"' in chip["html"]
            assert f'{chip["label"]} — {chip["mode"]}' in chip["html"]


def test_home_rows_no_machine_chip(config):
    """BL-100: per-row machine chip is gone — a bridge is one machine (AB-D44)."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        client.post("/new", data={"agent_id": "grok"})
        home = client.get("/").text
        # The meta-chip was the per-row machine badge; BL-100 removed it.
        assert 'class="meta-chip"' not in home
        # The surface label still renders.
        assert "Grok Build" in home


def test_home_search_filters_by_query(config):
    """BL-078: GET /?q=… renders only matching conversation rows."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r1 = client.post("/new", data={"agent_id": "grok"})
        hit_id = str(r1.url).rsplit("/", 1)[1]
        client.post(f"/c/{hit_id}/rename", data={"title": "Watchdog fix notes"})

        r2 = client.post("/new", data={"agent_id": "grok"})
        miss_id = str(r2.url).rsplit("/", 1)[1]
        client.post(f"/c/{miss_id}/rename", data={"title": "Grocery list"})

        home = client.get("/?q=watchdog").text
        assert f"/c/{hit_id}" in home
        assert f"/c/{miss_id}" not in home
        assert 'name="q"' in home
        assert "watchdog" in home
        assert 'home-search-clear' in home or 'Clear search' in home

        cleared = client.get("/").text
        assert f"/c/{hit_id}" in cleared
        assert f"/c/{miss_id}" in cleared


def test_home_search_matches_message_content(config):
    """BL-078: search also hits last/message body text, not only titles."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        hit_url = str(r.url)
        hit_id = hit_url.rsplit("/", 1)[1]
        client.post(f"/c/{hit_id}/rename", data={"title": "General"})
        _send(client, hit_url, "please inspect the uplink reconnect path")
        _wait_idle(client, hit_url)

        r2 = client.post("/new", data={"agent_id": "grok"})
        miss_id = str(r2.url).rsplit("/", 1)[1]
        client.post(f"/c/{miss_id}/rename", data={"title": "Other"})

        page = client.get("/?q=uplink").text
        assert f"/c/{hit_id}" in page
        assert f"/c/{miss_id}" not in page


# -- CLD audit §2.3: trusted-proxy -------------------------------------------


def test_trusted_proxy_reads_xff(config):
    """CLD audit §2.3: when trusted_proxy matches the direct client,
    _client_key returns the leftmost X-Forwarded-For entry."""
    from agent_bridge.web.app import TokenAuthMiddleware

    class _FakeClient:
        host = "10.0.0.1"

    class _FakeRequest:
        client = _FakeClient()
        headers = {"x-forwarded-for": "203.0.113.50, 10.0.0.1"}

    mw = TokenAuthMiddleware(None, auth_token="x", trusted_proxy="10.0.0.1")
    assert mw._client_key(_FakeRequest()) == "203.0.113.50"


def test_trusted_proxy_ignored_when_not_matching(config):
    """CLD audit §2.3: XFF is ignored when the direct client is not the
    configured trusted proxy (security: XFF is trivially spoofable)."""
    from agent_bridge.web.app import TokenAuthMiddleware

    class _FakeClient:
        host = "127.0.1.50"

    class _FakeRequest:
        client = _FakeClient()
        headers = {"x-forwarded-for": "203.0.113.50"}

    mw = TokenAuthMiddleware(None, auth_token="x", trusted_proxy="10.0.0.1")
    assert mw._client_key(_FakeRequest()) == "127.0.1.50"


# -- CLD audit §2.4: auth_failures pruning ------------------------------------


def test_auth_failures_pruned_when_over_cap(config):
    """CLD audit §2.4: _auth_failures dict is capped so a port scan from
    many IPs cannot grow it without bound."""
    from agent_bridge.web.app import TokenAuthMiddleware, AUTH_FAILURES_MAX

    mw = TokenAuthMiddleware(None, auth_token="x")
    # Fill beyond the cap.
    for i in range(AUTH_FAILURES_MAX + 50):
        mw._record_failure(f"client-{i}")
    assert len(mw._auth_failures) <= AUTH_FAILURES_MAX


# -- CLD audit §2.7: Content-Length pre-check ---------------------------------


def test_send_rejects_oversized_content_length(config):
    """CLD audit §2.7: a Content-Length header over MAX_REQUEST_BYTES is
    rejected before the body is buffered."""
    with _client(config) as client:
        client.get(f"/?token={TOKEN}")
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = str(r.url)
        resp = client.post(
            f"{conv_url}/send",
            data={"text": "hi"},
            headers={
                "HX-Request": "true",
                "content-length": str(200 * 1024 * 1024),  # 200 MB
            },
        )
        assert "over" in resp.text.lower() or "error" in resp.text.lower()


# -- orphaned turn recovery (AB-D35) ----------------------------------


def test_restart_closes_out_a_turn_orphaned_mid_flight(config):
    """The 2026-08-02 grok hangs: an agent restarted the bridge it was
    running inside, so its turn died with the process. The user message was
    already committed; the reply never was, and the phone polled forever.

    On the next boot the bridge must turn that silence into a bubble."""
    store = ConversationStore(config.db_path)

    async def seed() -> str:
        await store.init()
        conv = await store.create_conversation("grok", "web")
        # Exactly the state start_turn leaves before the agent task replies.
        await store.add_message(conv.id, "user", "change the model")
        await store.close()
        return conv.id

    conv_id = asyncio.run(seed())

    with _client(config) as client:
        client.get(f"/?token={TOKEN}")  # auth
        body = client.get(f"/c/{conv_id}/new?after_id=0").text

    assert "lost authority over this turn" in body
    assert "orphan" in body.lower()
    # The poller must stop and offer Retry rather than spin forever.
    assert 'hx-trigger="every 2s"' not in body
    assert "Retry last message" in body


# -- Export conversation (BL-079) ---------------------------------------------


def test_export_conversation(config):
    with _client(config) as client:
        client.get(f"/?token={TOKEN}")

        r = client.post("/new", data={"agent_id": "grok"})
        assert r.status_code == 200
        conv_url = str(r.url)
        conv_id = conv_url.rsplit("/", 1)[-1]

        r = _send(client, conv_url, "hello grok for export")
        assert r.status_code == 200
        _wait_idle(client, conv_url)

        r_export = client.get(f"/c/{conv_id}/export")
        assert r_export.status_code == 200
        assert r_export.headers["content-type"] == "text/markdown; charset=utf-8"
        assert r_export.headers["content-disposition"] == f'attachment; filename="agent-bridge-{conv_id}.md"'
        text = r_export.text
        assert "hello grok for export" in text
        assert "[mock:grok] hello grok for export" in text
        assert "**user** ·" in text
        assert "**agent** ·" in text


def test_export_unknown_conversation_redirects_home(config):
    with _client(config, follow_redirects=False) as client:
        client.get(f"/?token={TOKEN}")
        r = client.get("/c/non-existent-conv-id/export")
        assert r.status_code == 303
        assert r.headers["location"] == "/"


# -- the operator 2026-08-03 UI polish round ----------------------------------------


def test_version_in_settings_is_current(config):
    """the operator 2026-08-03: version must reflect the package __version__.
    The settings modal must never show stale or speculative versions."""
    from agent_bridge import __version__
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        home = client.get("/").text
        assert "Yet One More Remote" in home
        assert __version__ in home
        assert "settings-brand" in home
        # Speculative-next guard, version-relative so a bump never breaks it
        # (it used to hard-code "0.10.0" and died the day we shipped it).
        # Uses packaging.version (PEP 440) so suffixes like 0.10.0rc1 or
        # 0.10.0+local don't crash the int(p) split (ChatGPT review §9).
        from packaging.version import Version
        v = Version(__version__)
        next_minor = f"{v.major}.{v.minor + 1}.0"
        assert next_minor not in home
        assert f"v{v.major}.{v.minor + 1}.0" not in home


def test_actions_live_in_settings_not_header(config, tmp_path):
    """the operator 2026-08-03: no lightning-bolt actions button on the main
    screen; actions render inside the settings modal with a two-step
    inline confirm — no browser confirm() anywhere."""
    from agent_bridge.models import ActionDef

    cfg = BridgeConfig(
        provider_mode="mock", auth_token="test-token",
        data_dir=str(tmp_path / "data-actions"),
        agents=config.agents,
        actions=[ActionDef(
            id="bridge-restart", label="Restart Bridge",
            command=["python", "-c", "print(1)"],
            description="Watchdog recycles the bridge",
            confirm_text="Restart the bridge?",
        )],
    )
    with _client(cfg) as client:
        client.post("/auth", data={"token": TOKEN})
        home = client.get("/").text
        assert "actions-modal" not in home          # the bolt screen is gone
        assert "&#9889;" not in home                # no ⚡ header button
        assert 'id="settings-modal"' in home
        assert "Maintenance" in home
        assert "Restart Bridge" in home
        assert 'data-action-run="bridge-restart"' in home
        assert 'id="action-confirm-bridge-restart"' in home
        assert "Yes, do it" in home                 # inline confirm step
        assert "confirm(" not in home               # no browser confirm()


def test_home_search_field_is_live(config):
    """Live search (the operator 2026-08-03): keystrokes hit /search/chats and
    swap the list region — no GET / form round-trip."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        home = client.get("/").text
        assert 'hx-get="/search/chats"' in home
        assert 'hx-target="#chat-list-region"' in home
        assert 'id="chat-list-region"' in home
        assert 'id="home-search-input"' in home
        assert "home-search-icon" in home
        # The include target must exist even with no surface selected, or
        # htmx logs an error on every keystroke.
        assert 'id="home-search-agent"' in home
        assert 'hx-include="#home-search-agent"' in home
        assert 'name="agent" value=""' in home
        filtered = client.get("/?agent=grok").text
        assert 'id="home-search-agent"' in filtered
        assert 'name="agent" value="grok"' in filtered


def test_search_chats_partial_live_filters(config):
    """GET /search/chats returns just the chat-list region, filtered by q."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r1 = client.post("/new", data={"agent_id": "grok"})
        hit_id = str(r1.url).rsplit("/", 1)[1]
        client.post(f"/c/{hit_id}/rename", data={"title": "Watchdog fix notes"})

        r2 = client.post("/new", data={"agent_id": "grok"})
        miss_id = str(r2.url).rsplit("/", 1)[1]
        client.post(f"/c/{miss_id}/rename", data={"title": "Grocery list"})

        r = client.get("/search/chats?q=watchdog")
        assert r.status_code == 200
        assert f"/c/{hit_id}" in r.text
        assert f"/c/{miss_id}" not in r.text

        # No query = the unfiltered list region.
        r = client.get("/search/chats")
        assert f"/c/{hit_id}" in r.text
        assert f"/c/{miss_id}" in r.text


def test_search_chats_partial_respects_agent_filter(config):
    """The surface-chip filter still applies on top of live search, and a
    filtered list carries the new-chat strip pinned on top."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r1 = client.post("/new", data={"agent_id": "grok"})
        grok_id = str(r1.url).rsplit("/", 1)[1]
        r2 = client.post("/new", data={"agent_id": "claude"})
        claude_id = str(r2.url).rsplit("/", 1)[1]

        r = client.get("/search/chats?agent=grok")
        assert f"/c/{grok_id}" in r.text
        assert f"/c/{claude_id}" not in r.text
        assert "new-chat-strip" in r.text
        assert "New Grok Build chat" in r.text


def test_filtered_home_shows_new_chat_strip(config):
    """the operator 2026-08-03: selecting a surface chip shows a one-tap
    new-chat strip above that surface's chat list."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        client.post("/new", data={"agent_id": "grok"})
        home = client.get("/?agent=grok").text
        assert "new-chat-strip" in home
        assert "New Grok Build chat" in home
        # Unfiltered home has no strip.
        assert "new-chat-strip" not in client.get("/").text


def test_rename_fetch_returns_json(config):
    """In-place rename: with X-Requested-With: fetch the route answers
    JSON so the dialog stays open on the new name (the operator 2026-08-03).
    Plain form posts keep the old redirect behaviour."""
    with _client(config, follow_redirects=False) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        conv_url = r.headers["location"]

        r = client.post(f"{conv_url}/rename", data={"title": "Renamed chat"},
                        headers={"X-Requested-With": "fetch"})
        assert r.status_code == 200
        assert r.json() == {"ok": True, "title": "Renamed chat"}
        assert "Renamed chat" in client.get("/").text

        # Unknown conversation → JSON 400, still no redirect.
        r = client.post("/c/nope/rename", data={"title": "x"},
                        headers={"X-Requested-With": "fetch"})
        assert r.status_code == 400

        r = client.post(f"{conv_url}/rename", data={"title": "Back again"})
        assert r.status_code == 303


def test_btw_button_is_send_styled(config):
    """the operator 2026-08-03 + CLD open decision c: BTW is the send-family
    primary while a turn runs — uppercase with an up arrow, never the
    plain chip that read as 'gone'."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url)).text
        assert 'id="btw-btn"' in page
        assert "btn-send btn-btw" in page
        assert "BTW &#8593;" in page


def test_delete_confirm_rows_are_block_layout(config):
    """the operator 2026-08-03: delete-chat confirm shows the warning on its own
    line with Cancel/Yes actions below — in both the home-row menu and the
    chat menu."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url)).text
        assert "This cannot be undone." in page
        assert 'class="confirm-actions"' in page

        home = client.get("/").text
        assert "This cannot be undone." in home
        assert 'class="confirm-actions"' in home


def test_agent_bubble_without_usage_shows_na(config):
    """BL-068 delta (HANDOFF-v0.10): an agent turn with no CLI-reported
    usage renders a dimmed 'usage n/a' — silence reads as 'feature
    broken', n/a reads as 'this agent does not report usage'."""
    import asyncio

    async def seed() -> str:
        store = ConversationStore(config.db_path)
        await store.init()
        conv = await store.create_conversation("grok", "web", "plain chat")
        await store.add_message(conv.id, "user", "hi")
        await store.add_message(conv.id, "agent", "hello")
        await store.close()
        return conv.id

    conv_id = asyncio.run(seed())
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        page = client.get(f"/c/{conv_id}").text
        assert "usage n/a" in page
        assert "bubble-usage-na" in page
