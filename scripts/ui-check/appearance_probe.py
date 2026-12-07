"""Classic appearance wiring probe (YOM design system, step 5).

Real headless Chromium at a phone viewport against the classic screens in mock
mode. Proves what a source scan cannot: the kit paints the page, the retired
bridge-theme/bridge-font keys migrate once into 'yom-appearance', the scheme
chips and the density control write that same store, and the swatches resolve
their own scheme's tokens. Prints JSON, exits non-zero on any failure.

    <venv-with-playwright>/bin/python scripts/ui-check/appearance_probe.py <base>
"""
import json
import re
import sys

from playwright.sync_api import sync_playwright

BASE = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8796").rstrip("/")
STORE = "yom-appearance"

# The kit's phosphor accent and nord accent, as Chromium serialises them. Used
# to prove a chip paints its OWN scheme, not the page's.
PHOSPHOR_ACCENT = "rgb(0, 255, 102)"
NORD_ACCENT = "rgb(94, 129, 172)"

checks: dict[str, dict] = {}


def record(name, ok, **detail):
    checks[name] = {"ok": bool(ok), **detail}
    return bool(ok)


def store(page):
    return page.evaluate(f"() => JSON.parse(localStorage.getItem('{STORE}') || 'null')")


def legacy(page):
    return page.evaluate(
        "() => ({theme: localStorage.getItem('bridge-theme'),"
        " font: localStorage.getItem('bridge-font')})"
    )


def state(page):
    return page.evaluate(
        """() => {
      const root = document.documentElement;
      const cs = getComputedStyle(root);
      return {
        scheme: root.dataset.scheme || null,
        density: root.dataset.density || null,
        uiTheme: root.dataset.uiTheme || root.dataset.theme || null,
        fontSize: root.style.fontSize || null,
        bodyBg: getComputedStyle(document.body).backgroundColor,
        surface2: cs.getPropertyValue('--surface-2').trim(),
        accentText: cs.getPropertyValue('--accent-text').trim(),
        tap: cs.getPropertyValue('--tap').trim(),
        rowPad: cs.getPropertyValue('--row-pad').trim(),
      };
    }"""
    )


def open_settings(page):
    page.locator("[onclick*=\"openModal('settings-modal')\"]").first.click()
    page.wait_for_selector("#settings-modal[open]", timeout=5000)


def run() -> int:
    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context(viewport={"width": 412, "height": 915},
                             device_scale_factor=2.625, is_mobile=True, has_touch=True,
                             service_workers="block")
        page = ctx.new_page()
        errors = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}")
                if m.type == "error" else None)

        # One chat, so the home list has a row to measure (and to clone for the
        # long-list check). No turn is run — this only creates the row.
        page.request.post(BASE + "/new", form={"agent_id": "grok"}, max_redirects=0)

        # 1. The kit is linked ahead of the classic sheet, boot.js as a classic
        #    script (a module is deferred → one frame of the wrong scheme).
        page.goto(BASE + "/", wait_until="domcontentloaded")
        html = page.content()
        order = [html.find(x) for x in
                 ('href="/static/app/schemes.css', 'href="/static/app/yom-ds.css',
                  'src="/static/app/boot.js', 'href="/static/style.css')]
        record("kit_linked_before_style",
               all(i >= 0 for i in order) and order == sorted(order),
               order=order)
        record("boot_is_a_classic_script",
               '<script src="/static/app/boot.js' in html
               and 'type="module" src="/static/app/boot.js' not in html)

        # 2. A first visit with no storage paints the kit default.
        page.evaluate("() => localStorage.clear()")
        page.goto(BASE + "/", wait_until="domcontentloaded")
        s = state(page)
        record("defaults_from_kit",
               s["scheme"] == "dark" and s["density"] == "default"
               and s["uiTheme"] == "classic" and s["fontSize"] == "16px"
               and s["bodyBg"] == "rgb(15, 17, 23)" and s["surface2"] != "",
               **s)

        # 3. One-time migration of the retired keys.
        page.evaluate("() => { localStorage.clear();"
                      " localStorage.setItem('bridge-theme', 'phosphor');"
                      " localStorage.setItem('bridge-font', '18'); }")
        page.goto(BASE + "/", wait_until="domcontentloaded")
        s, doc, old = state(page), store(page), legacy(page)
        record("legacy_keys_migrate_once",
               s["scheme"] == "phosphor" and s["fontSize"] == "18px"
               and (doc or {}).get("default", {}).get("scheme") == "phosphor"
               and doc["default"].get("font") == 18
               and old["theme"] is None and old["font"] is None,
               state=s, store=doc, legacy=old)

        # A second load must not re-migrate or resurrect the old keys.
        page.goto(BASE + "/", wait_until="domcontentloaded")
        record("migration_is_idempotent",
               state(page)["scheme"] == "phosphor" and legacy(page)["theme"] is None,
               store=store(page))

        # 4. An explicit choice in the shared store beats a stale legacy key.
        page.evaluate("() => { localStorage.clear();"
                      f" localStorage.setItem('{STORE}',"
                      " JSON.stringify({default: {scheme: 'light'}}));"
                      " localStorage.setItem('bridge-theme', 'xt'); }")
        page.goto(BASE + "/", wait_until="domcontentloaded")
        s = state(page)
        record("shared_store_wins_over_legacy",
               s["scheme"] == "light" and s["bodyBg"] == "rgb(245, 246, 248)", **s)

        # 5. The picker writes the shared store, and a machine override set by
        #    /app/ survives a classic write.
        page.evaluate(f"() => localStorage.setItem('{STORE}', JSON.stringify("
                      "{default: {scheme: 'dark'}, machines: {server: {scheme: 'nord'}}}))")
        page.goto(BASE + "/", wait_until="domcontentloaded")
        open_settings(page)
        page.locator(".scheme-chip[data-scheme='nord']").first.click()
        page.wait_for_timeout(150)
        doc = store(page)
        s = state(page)
        record("scheme_chip_writes_shared_store",
               s["scheme"] == "nord" and doc["default"]["scheme"] == "nord"
               and doc.get("machines", {}).get("server", {}).get("scheme") == "nord",
               state=s, store=doc)
        active = page.evaluate(
            """() => [...document.querySelectorAll('.scheme-chip')]
                 .filter(c => c.classList.contains('scheme-chip-active'))
                 .map(c => c.dataset.scheme)"""
        )
        record("one_active_scheme_chip", active == ["nord"], active=active)

        # 6. Swatches preview their own scheme from kit tokens (no literals):
        #    with the page on nord, the phosphor chip still paints phosphor.
        swatch = page.evaluate(
            """() => getComputedStyle(
                 document.querySelector(".scheme-chip[data-scheme='phosphor']")
               ).backgroundImage"""
        )
        ring = page.evaluate(
            """() => {
                 // A custom property serialises as authored (hex); a colour
                 // property serialises as rgb. Resolve the page accent through
                 // a throwaway element that inherits the page's own scheme.
                 const probe = document.createElement('span');
                 probe.style.color = 'var(--accent)';
                 document.body.appendChild(probe);
                 const pageAccent = getComputedStyle(probe).color;
                 probe.remove();
                 return {
                   ring: getComputedStyle(
                     document.querySelector('.scheme-chip-active')).borderTopColor,
                   pageAccent: pageAccent,
                 };
               }"""
        )
        record("swatch_previews_its_own_scheme",
               "conic-gradient" in swatch and PHOSPHOR_ACCENT in swatch
               and NORD_ACCENT not in swatch,
               swatch=swatch[:160])
        record("active_ring_resolves_to_the_page_accent",
               ring["ring"] and ring["ring"] == ring["pageAccent"], **ring)

        # 7. Density: the control writes the store and moves the classic row
        #    rhythm, while touch targets keep the 44 px floor.
        rows = {}
        for density in ("compact", "default", "comfortable"):
            page.locator(f".density-chip[data-density-pick='{density}']").first.click()
            page.wait_for_timeout(150)
            st = state(page)
            rows[density] = {
                "attr": st["density"],
                "rowPad": st["rowPad"],
                "settingsRowPad": page.evaluate(
                    "() => getComputedStyle(document.querySelector('.settings-row')).paddingTop"),
                "stored": (store(page) or {}).get("default", {}).get("density"),
            }
        record("density_drives_classic_rows",
               rows["compact"]["settingsRowPad"] == "7px"
               and rows["default"]["settingsRowPad"] == "10px"
               and rows["comfortable"]["settingsRowPad"] == "13px"
               and all(rows[d]["attr"] == d and rows[d]["stored"] == d for d in rows),
               rows=rows)

        # Touch floor: at compact density a real tap target still measures
        # 44 px on a touch screen — the kit holds --tap there and --row-min
        # takes the max of the two.
        page.locator(".density-chip[data-density-pick='compact']").first.click()
        page.wait_for_timeout(120)
        page.keyboard.press("Escape")
        page.wait_for_selector("#settings-modal:not([open])", state="attached", timeout=5000)
        page.locator("[onclick*=\"openModal('new-chat-modal')\"]").first.click()
        page.wait_for_selector("#new-chat-modal[open]", timeout=5000)
        floor = page.evaluate(
            """() => {
                 const row = document.querySelector('#new-chat-modal .selector-row');
                 const root = getComputedStyle(document.documentElement);
                 return {
                   density: document.documentElement.dataset.density,
                   tapMin: root.getPropertyValue('--tap-min').trim(),
                   rowHeight: row ? Math.round(row.getBoundingClientRect().height) : null,
                 };
               }"""
        )
        record("touch_floor_holds_at_compact",
               floor["density"] == "compact" and floor["tapMin"] == "44px"
               and (floor["rowHeight"] or 0) >= 44, **floor)

        # 8. Font size steps inside the kit's 14-22 px range and is stored.
        page.keyboard.press("Escape")
        page.wait_for_selector("#new-chat-modal:not([open])", state="attached", timeout=5000)
        open_settings(page)
        page.locator(".font-controls .btn-chip[title='Larger']").first.click()
        page.wait_for_timeout(120)
        after_up = state(page)["fontSize"]
        doc = store(page)
        record("font_step_is_stored",
               after_up == "17px" and doc["default"].get("font") == 17,
               fontSize=after_up, store=doc)

        # 9. The whole choice survives a reload: scheme, font and density come
        #    back from the one shared store.
        page.goto(BASE + "/", wait_until="domcontentloaded")
        home = state(page)
        record("choice_survives_reload",
               home["scheme"] == "nord" and home["fontSize"] == "17px"
               and home["density"] == "compact", **home)

        # 10. A long home list still scrolls under a stuck header. The kit sets
        #     html/body to height:100%; without the classic override the body is
        #     capped at one screen and the sticky header's containing block ends
        #     there, so the header scrolls away (found on this build).
        page.goto(BASE + "/", wait_until="domcontentloaded")
        scroll = page.evaluate(
            """() => {
                 const row = document.querySelector('.chat-row');
                 if (!row) return {error: 'no chat row'};
                 for (let i = 0; i < 40; i++) row.parentElement.appendChild(row.cloneNode(true));
                 window.scrollTo(0, 999999);
                 const last = [...document.querySelectorAll('.chat-row')].pop().getBoundingClientRect();
                 const header = document.querySelector('.app-header').getBoundingClientRect();
                 return {
                   bodyHeight: document.body.clientHeight,
                   scrollable: document.documentElement.scrollHeight - window.innerHeight,
                   scrolledTo: window.scrollY,
                   headerTop: Math.round(header.top),
                   lastRowVisible: last.bottom <= innerHeight + 1 && last.top >= -1,
                 };
               }"""
        )
        record("long_list_keeps_the_header_stuck",
               scroll.get("headerTop", 99) <= 1 and scroll.get("lastRowVisible")
               and scroll.get("bodyHeight", 0) > scroll.get("scrolledTo", 0),
               **scroll)

        # 11. All 14 legacy palette names migrate via LEGACY_PALETTE_MAP.
        all_14 = ["dark", "light", "dracula", "nord", "solarized", "phosphor",
                  "amber", "xt", "gruvbox", "catppuccin", "tokyo-night",
                  "monokai", "one-dark", "rose-pine"]
        mig_results = {}
        for pal in all_14:
            page.evaluate(f"() => {{ localStorage.clear(); localStorage.setItem('bridge-theme', '{pal}'); }}")
            page.goto(BASE + "/", wait_until="domcontentloaded")
            st = state(page)
            doc = store(page) or {}
            mig_results[pal] = (
                st["scheme"] == pal
                and doc.get("default", {}).get("scheme") == pal
                and doc.get("default", {}).get("theme") == "classic"
                and legacy(page)["theme"] is None
            )
        record("all_14_legacy_palettes_migrate",
               all(mig_results.values()),
               migrated=mig_results)

        # 12. Per-machine override: selecting 'This machine' writes
        #     yom-appearance.machines[machineKey], boot.js applies it on reload,
        #     and 'Use the default' clears it.
        page.evaluate("() => localStorage.clear()")
        page.goto(BASE + "/", wait_until="domcontentloaded")
        open_settings(page)
        page.locator(".scheme-chip[data-scheme='light']").first.click()
        page.wait_for_timeout(100)
        page.locator(".scope-chip[data-scope-pick='machine']").first.click()
        page.wait_for_timeout(100)
        page.locator(".scheme-chip[data-scheme='dracula']").first.click()
        page.wait_for_timeout(120)
        doc_over = store(page) or {}
        mkey = page.evaluate("() => location.host")
        record("per_machine_override_writes_machines_key",
               doc_over.get("default", {}).get("scheme") == "light"
               and doc_over.get("machines", {}).get(mkey, {}).get("scheme") == "dracula"
               and state(page)["scheme"] == "dracula",
               machineKey=mkey, store=doc_over)

        page.goto(BASE + "/", wait_until="domcontentloaded")
        record("per_machine_override_applied_on_boot",
               state(page)["scheme"] == "dracula",
               state=state(page))

        open_settings(page)
        hint_visible = page.evaluate("() => !document.getElementById('override-hint').hidden")
        page.locator("#btn-clear-override").first.click()
        page.wait_for_timeout(120)
        doc_cleared = store(page) or {}
        record("clear_machine_override_restores_default",
               hint_visible
               and state(page)["scheme"] == "light"
               and mkey not in (doc_cleared.get("machines") or {}),
               hint_visible=hint_visible, state=state(page), store=doc_cleared)

        # 13. 'Open new UI' in classic Settings opens /app/ in the same window,
        #     and 'Classic screens' in /app/ links back to /.
        open_ui_info = page.evaluate(
            """() => {
                 const a = document.getElementById('open-new-ui');
                 return a ? {
                   href: a.getAttribute('href'),
                   target: a.getAttribute('target'),
                   text: a.textContent.trim(),
                 } : null;
               }"""
        )
        page.locator("#open-new-ui").first.click()
        page.wait_for_url(BASE + "/app/", timeout=5000)
        app_link = page.evaluate(
            """() => {
                 const a = document.getElementById('link-classic');
                 return a ? {
                   href: a.getAttribute('href'),
                   target: a.getAttribute('target'),
                   text: a.textContent.trim(),
                 } : null;
               }"""
        )
        record("open_new_ui_and_classic_round_trip",
               open_ui_info == {"href": "/app/", "target": None, "text": "Open new UI"}
               and page.url.endswith("/app/")
               and app_link == {"href": "/", "target": None, "text": "Classic screens"},
               open_ui=open_ui_info, app_url=page.url, app_link=app_link)

        # 14. /app/ first paint inherits a classic per-machine override stored
        #     under location.host even with main.js blocked (reviewer MEDIUM finding:
        #     default light, machines[location.host]=phosphor, yom-last-machine unset
        #     -> open /app/ with main.js blocked -> first paint must be phosphor).
        page.evaluate(
            f"""() => {{
                 localStorage.clear();
                 const host = location.host;
                 localStorage.setItem('{STORE}', JSON.stringify({{
                   default: {{scheme: 'light'}},
                   machines: {{[host]: {{scheme: 'phosphor'}}}},
                 }}));
                 localStorage.removeItem('yom-last-machine');
               }}"""
        )
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.route(re.compile(r"main\.js"),
                   lambda r: r.fulfill(status=200, content_type="application/javascript", body="// blocked"))
        page.goto(BASE + "/app/", wait_until="domcontentloaded")
        page.unroute(re.compile(r"main\.js"))
        app_fp = page.evaluate(
            """() => ({
                 scheme: document.documentElement.dataset.scheme,
                 bg: getComputedStyle(document.body).backgroundColor,
                 lastMachine: localStorage.getItem('yom-last-machine'),
               })"""
        )
        record("app_first_paint_inherits_classic_machine_override",
               app_fp["scheme"] == "phosphor"
               and app_fp["bg"] == "rgb(5, 10, 5)"
               and app_fp["lastMachine"] == mkey,
               **app_fp)

        record("no_page_errors", not errors, errors=errors[:6])
        br.close()

    failed = [n for n, c in checks.items() if not c["ok"]]
    print(json.dumps({"checks": checks, "failed": failed}, indent=1, default=str))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(run())
