"""Full-app phone UI sweep: every screen x every theme at a phone viewport.

Real headless Chromium (412x915, DPR 2.625, touch) against the real web app in
mock mode. Seeds chats, then visits each screen/modal by tapping the real
openers. Per view it records: horizontal overflow, elements poking past the
viewport, console/page errors, tiny tap targets, low-contrast text, and a
screenshot. Prints a JSON summary; non-zero exit when any view has findings.
"""
import json, os, sys, time
from playwright.sync_api import sync_playwright

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8781"
OUT = sys.argv[2] if len(sys.argv) > 2 else "shots"
ONLY = os.environ.get("SWEEP_THEMES", "")
os.makedirs(OUT, exist_ok=True)
THEMES = ["dark", "light", "dracula", "nord", "solarized", "phosphor", "amber", "xt", "catppuccin", "gruvbox", "monokai", "one-dark", "rose-pine", "tokyo-night"]
if ONLY:
    THEMES = ONLY.split(",")

LONG = "x" * 180
MD = (
    "Here is a **bold** reply with `inline code`, a link https://example.com/"
    + "a" * 120 + " and a table:\n\n| col a | col b | col c |\n|---|---|---|\n"
    "| " + "wide " * 20 + "| 2 | 3 |\n\n```python\n" + "print('" + "y" * 200 + "')\n```\n\n"
    "- list item one\n- list item two\n\n> a quote\n\n" + LONG
)

PROBE = r"""() => {
  const vw = document.documentElement.clientWidth, vh = window.innerHeight;
  const out = {overflow_x: document.documentElement.scrollWidth - vw, offscreen: [], tiny: [], contrast: []};
  const vis = e => { const s = getComputedStyle(e); if (s.display==='none'||s.visibility==='hidden'||+s.opacity===0) return false;
    const r = e.getBoundingClientRect(); return r.width>0 && r.height>0; };
  const name = e => (e.tagName.toLowerCase() + (e.id?'#'+e.id:'') + (e.className&&typeof e.className==='string'?'.'+e.className.trim().split(/\s+/).slice(0,2).join('.'):'')).slice(0,80);
  const scroller = e => { for (let p=e.parentElement;p;p=p.parentElement){const s=getComputedStyle(p);
    if (/(auto|scroll|hidden|clip)/.test(s.overflowX) && p!==document.documentElement && p!==document.body) return true;} return false; };
  const inOpenScope = e => { const d=[...document.querySelectorAll('dialog[open]')].pop(); return d ? d.contains(e) : !e.closest('dialog'); };
  const parse = c => { const m=c.match(/[\d.]+/g); if(!m) return [0,0,0,0];
    const v=m.map(Number);
    // Chromium serialises color-mix() as color(srgb 0.2 0.4 0.8) — channels are
    // 0-1 there, so reading them raw scores every such background as black.
    return c.startsWith('color(') ? [v[0]*255, v[1]*255, v[2]*255, v.length>3?v[3]:1] : v; };
  const lum = ([r,g,b]) => { const f=v=>{v/=255;return v<=0.03928?v/12.92:Math.pow((v+0.055)/1.055,2.4)}; return 0.2126*f(r)+0.7152*f(g)+0.0722*f(b); };
  const bgOf = e => { for (let p=e;p;p=p.parentElement){const c=parse(getComputedStyle(p).backgroundColor);
      if ((c.length<4||c[3]>0.5) && getComputedStyle(p).backgroundImage==='none') return c;}
    return parse(getComputedStyle(document.body).backgroundColor); };
  for (const e of document.querySelectorAll('body *')) {
    if (!vis(e) || !inOpenScope(e)) continue;
    const r = e.getBoundingClientRect();
    if ((r.right > vw + 1 || r.left < -1) && !scroller(e) && out.offscreen.length < 12)
      out.offscreen.push({el: name(e), left: Math.round(r.left), right: Math.round(r.right)});
    const interactive = e.matches('button, a[href], summary, select, input:not([type=hidden]):not([type=file]), [role=button]');
    if (interactive && (r.height < 24 || r.width < 24) && out.tiny.length < 15 && !e.closest('.md, .bubble-body'))
      out.tiny.push({el: name(e), w: Math.round(r.width), h: Math.round(r.height), text: (e.textContent||e.value||'').trim().slice(0,30)});
    const own = [...e.childNodes].some(n => n.nodeType===3 && n.textContent.trim());
    if (own && out.contrast.length < 15) {
      const s = getComputedStyle(e); const fg = parse(s.color); const bg = bgOf(e);
      const a = lum(fg), b = lum(bg); const ratio = (Math.max(a,b)+0.05)/(Math.min(a,b)+0.05);
      const big = parseFloat(s.fontSize) >= 18.6 || (parseFloat(s.fontSize) >= 14 && +s.fontWeight >= 700);
      if (ratio < (big ? 3 : 4.5) && !(e.disabled || e.closest('[disabled]')))
        out.contrast.push({el: name(e), ratio: Math.round(ratio*100)/100, text: e.textContent.trim().slice(0,30)});
    }
  }
  out.open_dialog = (([...document.querySelectorAll('dialog[open]')].pop())||{}).id || null;
  return out;
}"""


def seed(page):
    """Create chats with markdown, long text, many messages; return ids."""
    ids = {}
    for agent in ("grok", "claude-opus"):
        r = page.request.post(BASE + "/new", form={"agent_id": agent}, max_redirects=0)
        cid = r.headers["location"].rstrip("/").split("/")[-1]
        ids[agent] = cid
    # Stay under the 10-turns-per-60s rate limit so every turn gets a reply.
    for i in range(7):
        txt = MD if i % 3 == 0 else f"message {i} " + ("short" if i % 2 else LONG)
        page.request.post(f"{BASE}/c/{ids['grok']}/send", multipart={"text": txt})
        time.sleep(1.5)
    page.request.post(f"{BASE}/c/{ids['claude-opus']}/send", multipart={"text": "hello"})
    time.sleep(1.2)
    page.request.post(f"{BASE}/c/{ids['claude-opus']}/pin")
    return ids


def look(scheme=None, font=None, density=None):
    """JS that writes the kit's appearance store ('yom-appearance').

    The classic screens read scheme/font/density from the design system kit
    now (DESIGN-YOM-DESIGN-SYSTEM step 5); the old bridge-theme/bridge-font
    keys are only a one-time migration source, so setting them here would
    change nothing. Toolbar placement stays a classic-local key.
    """
    js = ["var s = JSON.parse(localStorage.getItem('yom-appearance') || '{}') || {};",
          "s.default = s.default || {};"]
    if scheme:
        js.append(f"s.default.scheme = '{scheme}';")
    if font:
        js.append(f"s.default.font = {int(font)};")
    if density:
        js.append(f"s.default.density = '{density}';")
    js.append("localStorage.setItem('yom-appearance', JSON.stringify(s));")
    return "".join(js)


def main():
    results, findings = {}, 0
    with sync_playwright() as p:
        br = p.chromium.launch()
        ctx = br.new_context(viewport={"width": 412, "height": 915}, device_scale_factor=2.625,
                             is_mobile=True, has_touch=True)
        page = ctx.new_page()
        errors = []
        page.on("console", lambda m: errors.append(f"console.{m.type}: {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(f"pageerror: {e}"))
        page.goto(BASE + "/")
        ids = seed(page)
        chat = f"{BASE}/c/{ids['grok']}"

        def tap(sel):
            page.locator(sel).first.tap(timeout=4000)
            time.sleep(0.35)

        def esc():
            page.keyboard.press("Escape"); time.sleep(0.2)

        views = [
            ("home", "/", []),
            ("home-settings", "/", [lambda: tap("[onclick*=\"openModal('settings-modal')\"]")]),
            ("home-newchat", "/", [lambda: tap("[onclick*=\"openModal('new-chat-modal')\"]")]),
            ("home-newchat-surface", "/", [lambda: tap("[onclick*=\"openModal('new-chat-modal')\"]"),
                                            lambda: tap("[onclick*=\"toggleNewChatPicker('surface')\"]")]),
            ("home-newchat-folder", "/", [lambda: tap("[onclick*=\"openModal('new-chat-modal')\"]"),
                                           lambda: tap("[onclick*=\"toggleNewChatPicker('folder')\"]")]),
            ("home-machines", "/", [lambda: tap("[onclick*=\"openModal('machines-modal')\"]")]),
            ("home-search", "/", [lambda: (page.fill("#home-search-input", "message"), time.sleep(0.8))]),
            ("chat", chat, []),
            ("chat-menu", chat, [lambda: tap("[onclick*=\"openModal('chat-menu-modal')\"]")]),
            ("chat-machines", chat, [lambda: tap("[onclick*=\"openModal('machines-modal')\"]")]),
            ("chat-attach", chat, [lambda: tap("[onclick*='toggleAttachMenu']")]),
            ("chat-snippets", chat, [lambda: tap("[onclick*='toggleAttachMenu']"),
                                     lambda: tap("[onclick*=\"showSnippets('templates')\"]")]),
            ("chat-typed", chat, [lambda: page.fill("#composer-text", ("long draft line " * 40))]),
            ("chat-short", f"{BASE}/c/{ids['claude-opus']}", []),
            ("files", "/files", []),
            ("files-dir", "/files", [lambda: tap("a[href*='docs']")]),
            ("files-view", "/files", [lambda: tap("a.file-file[onclick*='README']")]),
            ("kanban", "/hq/kanban", []),
            ("fleet", "/fleet", []),
        ]

        for theme in THEMES:
            page.goto(BASE + "/")
            page.evaluate(look(scheme=theme))
            for name, url, steps in views:
                key = f"{theme}/{name}"
                errors.clear()
                rec = {}
                try:
                    page.goto(url if url.startswith("http") else BASE + url)
                    page.wait_for_load_state("networkidle", timeout=8000)
                    time.sleep(0.3)
                    for s in steps:
                        s()
                    rec = page.evaluate(PROBE)
                except Exception as e:  # a broken opener is itself a finding
                    rec = {"step_error": str(e).splitlines()[0][:200]}
                rec["status_url"] = page.url.replace(BASE, "")
                rec["errors"] = list(errors)
                page.screenshot(path=f"{OUT}/{theme}-{name}.png")
                bad = {k: v for k, v in rec.items()
                       if k in ("offscreen", "tiny", "contrast", "errors", "step_error") and v}
                if rec.get("overflow_x", 0) > 0:
                    bad["overflow_x"] = rec["overflow_x"]
                if bad:
                    findings += 1
                    results[key] = bad
        # Toolbar placement + big font, dark scheme, chat screen.
        for tb in ("bottom", "left", "right"):
            page.goto(BASE + "/")
            page.evaluate(look(scheme="dark") + f"localStorage.setItem('bridge-toolbar','{tb}');")
            page.goto(chat); page.wait_for_load_state("networkidle"); time.sleep(0.3)
            rec = page.evaluate(PROBE); page.screenshot(path=f"{OUT}/toolbar-{tb}-chat.png")
            bad = {k: v for k, v in rec.items() if k in ("offscreen", "tiny") and v}
            if rec["overflow_x"] > 0: bad["overflow_x"] = rec["overflow_x"]
            if bad: findings += 1; results[f"toolbar-{tb}/chat"] = bad
        # 22px font across all 14 schemes (home, home-settings, chat) + Stop/Send tappability.
        for theme in THEMES:
            page.goto(BASE + "/")
            page.evaluate(look(scheme=theme, font=22) + "localStorage.setItem('bridge-toolbar','top');")
            for name, url, steps in (
                ("home", "/", []),
                ("home-settings", "/", [lambda: tap("[onclick*=\"openModal('settings-modal')\"]")]),
                ("chat", chat, []),
            ):
                page.goto(url if url.startswith("http") else BASE + url)
                page.wait_for_load_state("networkidle"); time.sleep(0.25)
                for s in steps:
                    s()
                rec = page.evaluate(PROBE)
                page.screenshot(path=f"{OUT}/font22-{theme}-{name}.png")
                if theme == "dark" and name in ("home", "chat"):
                    page.screenshot(path=f"{OUT}/font22-{name}.png")
                bad = {k: v for k, v in rec.items() if k in ("offscreen", "contrast") and v}
                if rec["overflow_x"] > 0: bad["overflow_x"] = rec["overflow_x"]
                if bad: findings += 1; results[f"font22-{theme}/{name}"] = bad

            # Stop and Send must render and be tappable in every scheme at 412x915 / 22px.
            r_new = page.request.post(BASE + "/new", form={"agent_id": "grok"}, max_redirects=0)
            scid = r_new.headers["location"].rstrip("/").split("/")[-1]
            page.goto(f"{BASE}/c/{scid}")
            page.wait_for_load_state("networkidle")
            send_box = page.locator("#send-btn").bounding_box()
            page.fill("#composer-text", f"slow turn {theme}")
            page.locator("#send-btn").tap(timeout=4000)
            page.wait_for_selector("#turn-poll .btn-stop-bubble", state="visible", timeout=5000)
            stop_box = page.locator("#turn-poll .btn-stop-bubble").bounding_box()
            page.locator("#turn-poll .btn-stop-bubble").tap(timeout=4000)
            page.wait_for_selector("#turn-poll .btn-stop-bubble.stop-armed", state="visible", timeout=4000)
            page.screenshot(path=f"{OUT}/stop-send-{theme}.png")
            page.locator("#turn-poll .btn-stop-bubble").tap(timeout=4000)
            page.wait_for_timeout(400)
            if not send_box or send_box["width"] < 24 or send_box["height"] < 24:
                findings += 1
                results[f"stop-send/{theme}"] = {"send_box": send_box}
            if not stop_box or stop_box["width"] < 24 or stop_box["height"] < 24:
                findings += 1
                results[f"stop-send/{theme}"] = {"stop_box": stop_box}
        # Density extremes on the screens whose row rhythm it drives. Font goes
        # back to the default so this pass measures density alone.
        open_settings = lambda: tap("[onclick*=\"openModal('settings-modal')\"]")
        for density in ("compact", "comfortable"):
            page.goto(BASE + "/")
            page.evaluate(look(scheme="dark", font=16, density=density))
            for name, url, steps in (("home", "/", []),
                                     ("home-settings", "/", [open_settings]),
                                     ("chat", chat, [])):
                page.goto(url if url.startswith("http") else BASE + url)
                page.wait_for_load_state("networkidle"); time.sleep(0.3)
                for s in steps:
                    s()
                rec = page.evaluate(PROBE)
                page.screenshot(path=f"{OUT}/density-{density}-{name}.png")
                bad = {k: v for k, v in rec.items()
                       if k in ("offscreen", "tiny", "contrast") and v}
                if rec["overflow_x"] > 0: bad["overflow_x"] = rec["overflow_x"]
                if bad: findings += 1; results[f"density-{density}/{name}"] = bad
        br.close()
    print(json.dumps({"views_with_findings": findings, "findings": results}, indent=1))
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
