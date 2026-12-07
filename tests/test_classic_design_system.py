"""Classic screens on the YOM design system kit (DESIGN-YOM-DESIGN-SYSTEM step 5).

The classic pages take their colour from the kit — ``static/app/schemes.css``
(the 14 schemes on ``[data-scheme=…]``) plus ``static/app/yom-ds.css``
(semantic tokens, density and font scales), applied before first paint by
``boot.js`` — and ``static/style.css`` keeps layout and component shape only.
Scheme, font size and density live in the kit's ``yom-appearance`` store that
``/app/`` shares; the retired ``bridge-theme``/``bridge-font`` keys migrate
once. Layout prefs (toolbar, hand, BTW) stay classic-local.

These guards are source-level and hermetic. The browser layer is
``scripts/ui-check/appearance_probe.py`` (wiring, migration, swatches, the
44 px touch floor), run by the last test here when a Playwright interpreter is
available, and ``scripts/ui-check/ui_sweep.py`` (every screen x every scheme).
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent_bridge.web.app import STATIC_DIR, create_app

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "src" / "agent_bridge" / "web"
CSS = WEB / "static" / "style.css"
KIT = WEB / "static" / "app"
TPL = WEB / "templates"
TOKEN = "test-token"

# Colours a classic declaration may still carry. Masks and shadows are alpha /
# neutral in every scheme; the rest are pre-existing lines that the kit has no
# token for (see the handoff report). Anything else must be a kit token, so a
# new hard-coded colour fails here.
ALLOWED_COLOUR_PROPERTIES = {"mask", "-webkit-mask", "box-shadow"}
ALLOWED_COLOUR_DECLARATIONS = {
    ("background", "rgba(0, 0, 0, 0.6)"),     # modal scrim, both backdrop kinds
    ("background", "rgba(76, 175, 80, 0.1)"),  # warm-dot halo, predates the kit
    ("color", "#1a1200"),                     # confirm-warn text on --orange
    ("color", "#fff"),                        # confirm-warn text on the pressed fill
}

KIT_SCHEME_IDS = [
    "dark", "light", "dracula", "nord", "solarized", "phosphor", "amber", "xt",
    "gruvbox", "catppuccin", "tokyo-night", "monokai", "one-dark", "rose-pine",
]
DENSITIES = ["compact", "default", "comfortable"]

PLAYWRIGHT_PY = Path(os.environ.get("YOMR_PLAYWRIGHT_PY", sys.executable))


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _declarations(css: str):
    """(property, value) for every declaration, comments stripped."""
    body = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return [(m.group(1), m.group(2).strip())
            for m in re.finditer(r"([-a-z0-9]+)\s*:\s*([^;{}]*)", body)]


def _authed(client: TestClient) -> None:
    assert client.get(f"/?token={TOKEN}", follow_redirects=False).status_code == 303


# --- the page loads the kit, in the order that keeps the first paint right ---


@pytest.mark.parametrize("path", ["/", "/files", "/hq/kanban"])
def test_classic_pages_link_the_kit_before_style_css(config, path):
    with TestClient(create_app(config)) as client:
        _authed(client)
        html = client.get(path).text
        order = [html.find(f'href="/static/app/{name}')
                 for name in ("schemes.css", "yom-ds.css")]
        order.append(html.find('src="/static/app/boot.js'))
        order.append(html.find('href="/static/style.css'))
        assert -1 not in order, f"{path} is missing a kit asset: {order}"
        assert order == sorted(order), f"{path} loads the kit out of order: {order}"
        # A module is deferred; a deferred apply means one frame of the wrong
        # scheme, so boot.js stays a classic script.
        assert 'type="module" src="/static/app/boot.js' not in html


def test_token_gate_page_links_the_kit_too(config):
    """The gate renders with style.css, which carries no colour of its own."""
    with TestClient(create_app(config)) as client:
        html = client.get("/").text   # no token -> the gate
        assert "Enter access token" in html
        assert html.find('src="/static/app/boot.js') < html.find('href="/static/style.css')
        assert html.find('href="/static/app/schemes.css') < html.find('src="/static/app/boot.js')


# --- style.css is layout only ---


def test_style_css_has_no_palette_of_its_own():
    css = _read(CSS)
    assert '[data-theme="' not in css, "the classic palette keys moved to the kit"
    root = css.split(":root {", 1)[1].split("}", 1)[0]
    assert "#" not in root and "rgb" not in root, f":root still defines colours:\n{root}"
    # The tokens the kit does not carry stay, so the classic layout is intact.
    for token in ("--radius-pill", "--tap-min", "--ctrl-w", "--ctrl-h", "--ctrl-gap"):
        assert f"{token}:" in root, token


def test_style_css_adds_no_hard_coded_colours():
    literal = re.compile(r"#[0-9a-fA-F]{3,8}\b|\brgba?\([^)]*\)|\bhsla?\([^)]*\)")
    offenders = []
    for prop, value in _declarations(_read(CSS)):
        if not literal.search(value):
            continue
        if prop in ALLOWED_COLOUR_PROPERTIES:
            continue
        if (prop, value) in ALLOWED_COLOUR_DECLARATIONS:
            continue
        offenders.append(f"{prop}: {value}")
    assert not offenders, offenders


def test_every_colour_token_the_classic_css_uses_comes_from_the_kit():
    kit = _read(KIT / "schemes.css") + _read(KIT / "yom-ds.css")
    defined = {prop for prop, _ in _declarations(kit) if prop.startswith("--")}
    defined |= {prop for prop, _ in _declarations(_read(CSS)) if prop.startswith("--")}
    used = set(re.findall(r"var\((--[\w-]+)", _read(CSS)))
    # --vvh is written by connection.js from the visual viewport, not by CSS.
    assert used - defined == {"--vvh"}, sorted(used - defined)


def test_phosphor_amber_and_xt_turn_effects_are_keyed_on_the_scheme():
    css = _read(CSS)
    for scheme in ("phosphor", "amber", "xt"):
        assert f'[data-scheme="{scheme}"] .turn-anim.turn-anim {{' in css, scheme
        assert f'[data-scheme="{scheme}"] .turn-anim.turn-anim::before' in css, scheme
    reduced = css.split("@media (prefers-reduced-motion: reduce) {", 1)[1]
    for scheme in ("phosphor", "amber", "xt"):
        assert f'[data-scheme="{scheme}"] .turn-anim' in reduced, scheme


# --- one stored choice, shared with /app/ ---


def test_legacy_appearance_keys_migrate_once_before_boot():
    base = _read(TPL / "base.html")
    migration = base.split("// One-time move to the YOM design system store", 1)[1]
    migration = migration.split("</script>", 1)[0]
    for legacy in ("bridge-theme", "bridge-font"):
        assert f"localStorage.getItem('{legacy}')" in migration, legacy
        assert f"localStorage.removeItem('{legacy}')" in migration, legacy
    assert "yom-appearance" in migration
    assert "LEGACY_PALETTE_MAP" in migration
    for scheme in KIT_SCHEME_IDS:
        assert f"'{scheme}': '{scheme}'" in migration, scheme
    # A scheme the user already picked in /app/ wins over a stale classic key.
    assert "!defaults.scheme" in migration and "!defaults.font" in migration
    # It has to run before boot.js, or the first paint shows the wrong scheme.
    assert base.index("localStorage.removeItem('bridge-theme')") < base.index(
        'src="/static/app/boot.js')


def test_nothing_writes_the_retired_keys_any_more():
    for path in list(TPL.glob("*.html")) + [WEB / "static" / "connection.js"]:
        body = _read(path)
        for legacy in ("bridge-theme", "bridge-font"):
            assert f"setItem('{legacy}'" not in body, f"{path.name} still writes {legacy}"
    # Layout prefs are classic-local and stay where they were.
    base = _read(TPL / "base.html")
    for kept in ("bridge-toolbar", "bridge-hand", "bridge-btw"):
        assert f"setItem('{kept}'" in base or f"getItem('{kept}'" in base, kept


def test_the_classic_picker_writes_the_kit_store():
    base = _read(TPL / "base.html")
    assert "var APPEARANCE_KEY = 'yom-appearance';" in base
    for fn in ("function setTheme(", "function setScheme(", "function setDensity(",
               "function bumpFont(", "function saveAppearance(",
               "function setAppearanceScope(", "function clearAppearanceOverride("):
        assert fn in base, fn
    # Theme, scheme, font and density write either the global default or the
    # per-machine override in the shared 'yom-appearance' document.
    writers = base.split("function saveAppearance(", 1)[1].split("\n    }", 1)[0]
    assert "saved.default" in writers and "saved.machines" in writers
    for call in ("saveAppearance({ theme: name })",
                 "saveAppearance({ scheme: name })",
                 "saveAppearance({ density: density })",
                 "saveAppearance({ font: next })"):
        assert call in base, call
    # The kit's own limits, so the two UIs cannot disagree about a value.
    assert "var FONT_MIN = 14;" in base and "var FONT_MAX = 22;" in base
    assert re.search(r"var SCHEME_IDS = \[(.*?)\];", base, re.S), "scheme list missing"
    listed = re.findall(r"'([a-z0-9-]+)'", base.split("var SCHEME_IDS = [", 1)[1].split("];", 1)[0])
    assert listed == KIT_SCHEME_IDS
    assert re.findall(r"'([a-z-]+)'", base.split("var DENSITIES = [", 1)[1].split("];", 1)[0]) == DENSITIES
    assert re.findall(r"'([a-z-]+)'", base.split("var THEME_IDS = [", 1)[1].split("];", 1)[0]) == ["classic"]


def test_prefs_offer_every_kit_scheme_and_the_three_densities():
    prefs = _read(TPL / "_prefs.html")
    chips = re.findall(r'class="scheme-chip" data-scheme="([a-z0-9-]+)"', prefs)
    assert chips == KIT_SCHEME_IDS
    assert re.findall(r'data-ui-theme-pick="([a-z]+)"', prefs) == ["classic"]
    assert "setTheme('classic')" in prefs
    assert re.findall(r'data-scope-pick="([a-z]+)"', prefs) == ["default", "machine"]
    assert "setAppearanceScope('default')" in prefs
    assert "setAppearanceScope('machine')" in prefs
    assert 'id="btn-clear-override"' in prefs and "clearAppearanceOverride()" in prefs
    assert 'class="scheme-name-label"' in prefs
    assert re.findall(r'data-density-pick="([a-z]+)"', prefs) == DENSITIES
    for density in DENSITIES:
        assert f"setDensity('{density}')" in prefs, density
    assert "bumpFont(-1)" in prefs and "bumpFont(1)" in prefs
    # The kit's schemes, from the kit's own list: the picker cannot drift.
    kit_css = set(re.findall(r'\[data-scheme="([a-z0-9-]+)"\]', _read(KIT / "schemes.css")))
    assert kit_css == set(chips)
    appearance_js = _read(KIT / "yom-themes" / "kit" / "appearance.js").split(
        "export const SCHEMES", 1)[1].split("];", 1)[0]
    assert set(re.findall(r"\['([a-z0-9-]+)', '", appearance_js)) == set(chips)


def test_open_new_ui_entry_links_to_app_in_same_window(config):
    """Classic menu/settings offers 'Open new UI' (/app/, same window), and
    /app/ offers 'Classic screens' (/, same window)."""
    prefs = _read(TPL / "_prefs.html")
    assert '<a class="btn-row" href="/app/" id="open-new-ui">Open new UI</a>' in prefs
    link_tag = prefs.split('id="open-new-ui"', 1)[0].rsplit("<a", 1)[1]
    assert "target=" not in link_tag
    app_html = _read(KIT / "index.html")
    assert 'href="/" id="link-classic">Classic screens</a>' in app_html
    with TestClient(create_app(config)) as client:
        _authed(client)
        home = client.get("/").text
        assert 'id="open-new-ui"' in home and 'href="/app/"' in home
        r = client.post("/new", data={"agent_id": "grok"}, follow_redirects=False)
        chat_html = client.get(r.headers["location"]).text
        assert 'id="open-new-ui"' in chat_html and 'href="/app/"' in chat_html


def test_green_fg_clears_wcag_aa_on_green_in_every_scheme():
    """Send (.btn-send), Start chat (.new-chat-start-primary), and .badge-active
    put --green-fg text on --green; every scheme must clear 4.5:1."""
    def rel_lum(hex_col: str) -> float:
        h = hex_col.lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        vals = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
        lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in vals]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    def ratio(c1: str, c2: str) -> float:
        l1, l2 = rel_lum(c1), rel_lum(c2)
        hi, lo = max(l1, l2), min(l1, l2)
        return (hi + 0.05) / (lo + 0.05)

    schemes_css = _read(KIT / "schemes.css")
    blocks = re.findall(r'\[data-scheme="([a-z0-9-]+)"\][^\{]*\{([^\}]+)\}', schemes_css)
    assert len(blocks) == 14
    for name, body in blocks:
        tokens = dict(re.findall(r'(--[a-z0-9-]+):\s*([^;]+);', body))
        c = ratio(tokens["--green-fg"].strip(), tokens["--green"].strip())
        assert c >= 4.5, f"{name}: --green-fg on --green is {c:.2f}:1 (< 4.5:1)"


def test_density_control_is_a_plain_button_with_real_text():
    """Density controls must remain readable and tappable in the Android WebView."""
    prefs = _read(TPL / "_prefs.html")
    row = prefs.split("<span>Density</span>", 1)[1].split("</div>", 1)[0]
    for density in DENSITIES:
        chip = row.split(f'data-density-pick="{density}"', 1)[1].split("</button>", 1)[0]
        assert chip.split(">")[-1].strip() == density.capitalize(), chip
    css = _read(CSS)
    for banned in (".density-chip::before", ".density-chip::after",
                   ".scheme-chip::before", ".scheme-chip::after"):
        assert banned not in css, banned
    block = css.split(".density-chip {", 1)[1].split("}", 1)[0]
    assert not re.search(r"font-size:\s*0\s*;", block), block
    assert not re.search(r"margin[^;]*:\s*-", block), block


# --- the kit's tokens drive the classic layout ---


def test_scheme_swatches_preview_from_the_kit_not_from_literals():
    css = _read(CSS)
    assert '[data-scheme-pick=' not in css and '[data-theme-pick=' not in css
    swatch = css.split(".scheme-chip[data-scheme] {", 1)[1].split("}", 1)[0]
    for token in ("var(--bg)", "var(--accent)", "var(--green)", "var(--orange)"):
        assert token in swatch, token
    # The "you are here" ring is captured on the container, which still belongs
    # to the page's scheme: a chip paints its own swatch but never its own ring.
    container = css.split(".scheme-chips {", 1)[1].split("}", 1)[0]
    assert "--chip-ring: var(--accent)" in container
    assert "--chip-edge: var(--border)" in container
    active = css.split(".scheme-chip-active {", 1)[1].split("}", 1)[0]
    assert "var(--chip-ring)" in active and "--accent" not in active


def test_density_scales_the_classic_rows_and_keeps_the_touch_floor():
    css = _read(CSS)
    root = css.split(":root {", 1)[1].split("}", 1)[0]
    for token in ("--row-pad", "--row-pad-sm", "--row-min", "--list-gap", "--sheet-pad"):
        assert f"{token}: calc(" in root or f"{token}: max(" in root, token
        assert "var(--d" in root.split(f"{token}:", 1)[1].split(";", 1)[0], token
    # Compact tightens spacing, never the tap target.
    assert "--row-min: max(var(--tap-min), calc(44px * var(--d, 1)));" in root
    assert "--tap-min: var(--tap, 44px);" in root
    # And the row rules actually read those tokens.
    for selector, token in ((".chat-row-main", "--row-pad"),
                            (".settings-row", "--row-pad"),
                            (".chat-list", "--row-pad-sm"),
                            (".session-row", "--row-pad-sm"),
                            (".selector-row", "--row-min"),
                            (".selector-option", "--row-min"),
                            (".btn-row", "--row-min"),
                            (".modal", "--sheet-pad"),
                            (".messages", "--list-gap")):
        block = css.split(f"\n{selector} {{", 1)[1].split("}", 1)[0]
        assert f"var({token})" in block, selector


def test_classic_body_overrides_the_kit_height():
    """The kit sets html/body to height:100%. The classic body has to stay
    auto-height, or a long chat list is capped at one screen and the sticky
    header's containing block ends there — the header scrolls away."""
    body = _read(CSS).split("\nbody {", 1)[1].split("}", 1)[0]
    assert "height: auto;" in body
    assert "min-height: 100dvh;" in body


def test_active_controls_never_use_accent_as_text_colour():
    """Kit usage rule: --accent is for fills, bars, borders and swatches."""
    css = _read(CSS)
    for selector in (".density-chip-active", ".scheme-chip-active"):
        block = css.split(f"\n{selector} {{", 1)[1].split("}", 1)[0]
        assert not re.search(r"(?<![-\w])color:\s*var\(--accent\)", block), block


def test_text_on_an_accent_fill_uses_the_kit_foreground():
    """--accent-text is tuned per scheme to clear 4.5:1; the legacy --accent-fg
    is white on the dark scheme's blue, which reads 2.6:1."""
    body = re.sub(r"/\*.*?\*/", "", _read(CSS), flags=re.S)
    bad = [sel.strip().splitlines()[-1]
           for sel, decls in re.findall(r"([^{}]+)\{([^{}]*)\}", body)
           if "background: var(--accent)" in decls and "color:" in decls
           and "var(--accent-text)" not in decls]
    assert not bad, bad


def test_links_read_the_kit_link_token():
    """--link is the one accent-family colour the kit tunes to 4.5:1 on every
    background of a scheme; --accent as link text reads 2.5:1 in nord."""
    css = _read(CSS)
    assert "a { color: var(--link); text-decoration: none; }" in css
    assert ".files-breadcrumb a { color: var(--link); }" in css
    assert ".other-bridge-link {\n  color: var(--link);" in css
    assert ".chat-link {\n  color: var(--link) !important;" in css


def test_dimmed_text_and_bubble_code_come_from_tokens_not_opacity():
    """opacity dimming is invisible to a contrast probe and blends to ~3.4:1;
    --text-dim is the kit's tuned dim text. A bare <pre> in a user bubble needs
    the opaque floor the wrapped code blocks already have, or --text sits
    straight on the accent fill at 2.6:1."""
    css = _read(CSS)
    meta = css.split("\n.bubble-meta {", 1)[1].split("}", 1)[0]
    assert "opacity" not in meta and "var(--text-dim)" in meta
    assert ".bubble-user .bubble-meta," in css
    pre = css.split(".bubble-user .bubble-content pre {", 1)[1].split("}", 1)[0]
    assert "var(--pre-bg)" in pre


def test_sweep_probe_reads_color_mix_serialisation():
    """Chromium reports a color-mix() background as color(srgb 0.2 0.4 0.8).
    Read raw, those 0-1 channels score as near-black, so every such background
    reported a false contrast failure."""
    assert "c.startsWith('color(')" in _read(ROOT / "scripts" / "ui-check" / "ui_sweep.py")


# --- the generator that used to derive the kit from these palettes ---


def test_scheme_generator_refuses_now_that_the_kit_is_the_source():
    kit = "src/agent_bridge/web/static/app"
    before = subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain", "--", kit],
        capture_output=True, text=True,
    ).stdout
    r = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "gen_app_schemes.py"), "--check"],
        capture_output=True, text=True,
    )
    assert r.returncode == 2, r.stdout + r.stderr
    assert "source of truth" in r.stdout
    # Compare the tree, so a branch that already edits static/app is not
    # reported as a write by this script.
    after = subprocess.run(
        ["git", "-C", str(ROOT), "status", "--porcelain", "--", kit],
        capture_output=True, text=True,
    ).stdout
    assert after == before, "gen_app_schemes.py wrote to the kit"


# --- machine chips + surface dots (owner ask 2026-10-11) ---


def test_machine_chips_paint_the_monitor_with_real_geometry():
    """The chips at the top of home carry the same small computer the toolbar
    shows next to the machine name. <use href="#icon-monitor"> does not
    reliably inherit fill on mobile WebKit (BL-132/136), so the JS builder
    emits the real children of _monitor_icon.html — and there is only one
    builder, so the phone-saved chips cannot drift from the machine modal's."""
    base = _read(TPL / "base.html")
    builder = base.split("function appendMonitorIcon(host, stateClass) {", 1)[1]
    builder = builder.split("\n    }", 1)[0]
    assert "ms-screen" in builder and "ms-stand" in builder
    assert "viewBox" in builder      # direct children need it to scale to 14px
    assert "#icon-monitor" not in builder
    index = _read(TPL / "index.html")
    strip = index.split("function renderHomeMachines() {", 1)[1].split("\n}", 1)[0]
    assert "appendMonitorIcon(a, 'state-online')" in strip
    assert "#icon-monitor" not in strip
    # The server-rendered "here" chip already used the real-geometry partial.
    assert '{% include "_monitor_icon.html" %}' in index


def test_surface_dot_mode_colours_come_from_the_kit():
    """warm = --success green, headless = --accent blue, matching the Settings
    badges; the retired live/off pair is gone so no chip can pick up both."""
    css = _read(CSS)
    warm = css.split(".dot-mode-warm {", 1)[1].split("}", 1)[0]
    headless = css.split(".dot-mode-headless {", 1)[1].split("}", 1)[0]
    assert warm.strip() == "background: var(--success);"
    assert headless.strip() == "background: var(--accent);"
    assert ".dot-live" not in css and ".dot-off" not in css


def test_surface_dot_keeps_a_word_beside_the_colour():
    """Kit usage rule: --success/--accent are never the only cue. The dot
    carries an accessible name and the chip title says the mode in words."""
    block = _read(TPL / "index.html").split('<div class="machine-surfaces">', 1)[1]
    block = block.split("{% endfor %}", 1)[0]
    assert 'role="img" aria-label="{{ mode }}"' in block
    assert "{{ s.label }} — {{ mode }} ·" in block


# --- browser layer ---


def _playwright_ready() -> bool:
    if not PLAYWRIGHT_PY.is_file():
        return False
    probe = subprocess.run([str(PLAYWRIGHT_PY), "-c", "import playwright.sync_api"],
                           capture_output=True)
    return probe.returncode == 0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_health(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url + "/health", timeout=1) as resp:
                if resp.status == 200:
                    return
        except (urllib.error.URLError, TimeoutError, OSError):
            time.sleep(0.2)
    raise AssertionError(f"the mock server never became healthy at {url}")


@pytest.mark.skipif(
    not _playwright_ready(),
    reason=f"no Playwright interpreter at {PLAYWRIGHT_PY} (set YOMR_PLAYWRIGHT_PY)",
)
def test_classic_appearance_wiring_in_a_browser(tmp_path):
    """Real Chromium: the kit paints the page, the retired keys migrate once,
    and the scheme / density / font controls write the one shared store."""
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "BRIDGE_PROVIDER_MODE": "mock",
        "BRIDGE_DATA_DIR": str(tmp_path / "data"),
    }
    server = subprocess.Popen(
        [sys.executable, str(ROOT / "scripts" / "ui-check" / "slow_mock_app.py"),
         "serve", "--host", "127.0.0.1", "--port", str(port)],
        env=env, cwd=str(tmp_path),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        _wait_health(base)
        r = subprocess.run(
            [str(PLAYWRIGHT_PY), str(ROOT / "scripts" / "ui-check" / "appearance_probe.py"), base],
            capture_output=True, text=True, timeout=300,
        )
        assert r.returncode == 0, (r.stdout or "")[-4000:] + (r.stderr or "")[-2000:]
    finally:
        server.terminate()
        try:
            server.wait(timeout=10)
        except subprocess.TimeoutExpired:
            server.kill()
