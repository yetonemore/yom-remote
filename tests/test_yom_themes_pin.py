"""The pinned YOM themes bundle in this repo matches its source (design §7).

``yomtheme sync`` copies ``dist/`` into ``static/app/yom-themes/`` and writes
``yom-themes.json`` (bundle version + a sha256 per file). This test is the
tool-side half of that pin, the same idea ``scripts/sync_yom_ds.py`` had for the
four kit files before the engine replaced it:

* hermetic, always runs: every file the pin lists exists here and hashes to
  what the pin says, nothing extra crept into the bundle, the index the loader
  fetches is the one the pin names, and ``/app/`` really links the bundle (in
  the order that keeps the first paint right) instead of loose kit files;
* drift, runs when the yom-themes checkout is reachable (``YOM_THEMES_DIR``,
  defaulting to this machine's workspace copy): ``yomtheme sync --check``
  against this worktree, so an edited copy or a stale pin fails CI instead of
  shipping a tool whose theme engine silently disagrees with its source.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "src" / "agent_bridge" / "web" / "static" / "app"
BUNDLE = APP / "yom-themes"
PIN = BUNDLE / "yom-themes.json"
INDEX = BUNDLE / "themes-index.json"

YOM_THEMES_DIR = Path(os.environ.get(
    "YOM_THEMES_DIR",
    str(ROOT.parent / "yom-themes"),
))


def _pin() -> dict:
    return json.loads(PIN.read_text(encoding="utf-8"))


_BINARY_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".woff", ".woff2"}


def _sha(path: Path) -> str:
    # The pin is the LF git blob. core.autocrlf checks those bytes out as CRLF
    # on Windows; normalizing here compares the blob, not the working-tree ending.
    data = path.read_bytes()
    if path.suffix.lower() not in _BINARY_SUFFIXES:
        data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data).hexdigest()


def test_the_pin_exists_and_names_a_bundle() -> None:
    pin = _pin()
    assert pin["engine"] == 1
    assert len(pin["bundle"]) == 64
    assert pin["bundle_version"] >= 1
    assert pin["files"], "a pin with no files pins nothing"


def test_every_pinned_file_is_here_and_unedited() -> None:
    pin = _pin()
    missing = [n for n in pin["files"] if not (BUNDLE / n).is_file()]
    assert not missing, f"the bundle is missing pinned files: {missing}"
    drifted = [n for n, h in pin["files"].items() if _sha(BUNDLE / n) != h]
    assert not drifted, (
        f"these bundle files differ from the pin — the bundle is the source of "
        f"truth, change it in yom-themes and sync again: {drifted}")


def test_nothing_unpinned_lives_in_the_bundle() -> None:
    pin = _pin()
    have = {p.relative_to(BUNDLE).as_posix() for p in BUNDLE.rglob("*") if p.is_file()}
    extra = sorted(have - set(pin["files"]) - {"yom-themes.json", "themes-index.json"})
    assert not extra, f"files in the bundle the pin does not know: {extra}"


def test_the_index_the_loader_fetches_is_the_pinned_one() -> None:
    pin = _pin()
    index = json.loads(INDEX.read_text(encoding="utf-8"))
    assert index["bundle"] == pin["bundle"]
    assert index["files"] == pin["files"]
    # Every theme the picker can offer resolves to files that are really here.
    for entry in index["themes"]:
        rel = Path(entry["path"].replace("themes/", "", 1))
        for name in entry["files"]:
            assert (BUNDLE / "themes" / rel / name).is_file(), f"{entry['id']}: {name}"


def test_the_app_links_the_bundle_in_paint_order() -> None:
    html = (APP / "index.html").read_text(encoding="utf-8")
    order = [html.find(f'href="/static/app/yom-themes/kit/{n}"')
             for n in ("schemes.css", "yom-ds.css", "app.css", "catalogue.css")]
    order.append(html.find('<link rel="stylesheet" id="yom-theme"'))
    order.append(html.find('src="/static/app/yom-themes/kit/boot.js"'))
    assert -1 not in order, "index.html must link the bundle kit and the theme link"
    assert order == sorted(order), "the kit must load before the theme link and boot.js"
    # boot.js stays a classic script: a deferred module paints one frame late.
    assert 'type="module" src="/static/app/yom-themes/kit/boot.js"' not in html
    assert html.find('src="/static/app/yom-themes/kit/boot.js"') < html.find(
        'type="module" src="/static/app/main.js"')


def test_the_app_tells_boot_what_the_bundle_carries() -> None:
    """boot.js refuses a cached appearance it cannot check against the bundle,
    and the page cannot fetch the index before first paint — so index.html
    names the bundle's theme keys on the boot script tag."""
    html = (APP / "index.html").read_text(encoding="utf-8")
    match = re.search(r'kit/boot\.js"\s+data-yom-theme-ids="([^"]+)"', html)
    assert match, "index.html must give boot.js the bundle's theme keys"
    index = json.loads(INDEX.read_text(encoding="utf-8"))
    keys = [entry["path"].replace("themes/", "", 1) for entry in index["themes"]]
    assert [k.strip() for k in match.group(1).split(",")] == keys, (
        "data-yom-theme-ids disagrees with the pinned themes-index.json; "
        "update index.html when the bundle changes")


def test_no_loose_kit_copy_is_left_for_the_app() -> None:
    """The four files sync_yom_ds.py used to push are gone from static/app/:
    two copies of a design system drift, and the app reads the pinned one."""
    for name in ("app.css", "appearance.js"):
        assert not (APP / name).exists(), f"static/app/{name} supersedes nothing now"
    # The classic screens keep their own pre-engine schemes/yom-ds/boot until
    # P4 moves them onto the bundle; they are named in those files' headers.
    for name in ("schemes.css", "yom-ds.css", "boot.js"):
        assert (APP / name).is_file(), f"the classic screens still need {name}"
        assert "pre-engine copy" in (APP / name).read_text(encoding="utf-8").lower()


def test_sync_yom_ds_is_gone() -> None:
    assert not (ROOT / "scripts" / "sync_yom_ds.py").exists(), (
        "yomtheme sync replaced it; a second sync path would pin two bundles")


@pytest.mark.skipif(
    not (YOM_THEMES_DIR / "tools" / "yomtheme").is_file(),
    reason=f"no yom-themes checkout at {YOM_THEMES_DIR} (set YOM_THEMES_DIR)",
)
def test_the_pinned_copy_has_not_drifted_from_its_source() -> None:
    proc = subprocess.run(
        ["sh", "tools/yomtheme", "sync", str(APP), "--dest", "yom-themes", "--check"],
        cwd=YOM_THEMES_DIR, capture_output=True, text=True, timeout=120,
    )
    assert proc.returncode == 0, (
        f"the bundle in this repo is not what yom-themes dist/ builds:\n"
        f"{proc.stdout}{proc.stderr}\n"
        f"Run: sh tools/yomtheme sync {APP} --dest yom-themes   (in yom-themes)")
    sys.stderr.write(proc.stdout)
