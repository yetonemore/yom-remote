"""Tree-kill helper (BL-026) + markdown-lite bubble markup (BL-028)."""

from __future__ import annotations

from agent_bridge import procs
from agent_bridge.web.markup import (
    WORKING_LINES,
    relative_time,
    render_bubble,
    unglue_agent_lines,
    usage_meta,
    working_line,
)

# -- procs.kill_process_tree ------------------------------------------


class _Proc:
    def __init__(self, pid=4242, returncode=None):
        self.pid = pid
        self.returncode = returncode
        self.kill_calls = 0

    def kill(self):
        self.kill_calls += 1


def test_kill_process_tree_uses_taskkill_on_windows(monkeypatch):
    killed: list[int] = []
    monkeypatch.setattr(procs, "IS_WINDOWS", True)
    monkeypatch.setattr(procs, "_spawn_taskkill", killed.append)

    proc = _Proc()
    procs.kill_process_tree(proc)

    assert killed == [4242]      # whole tree via taskkill /T /F
    assert proc.kill_calls == 1  # plus the direct kill fallback


def test_kill_process_tree_posix_plain_kill(monkeypatch):
    monkeypatch.setattr(procs, "IS_WINDOWS", False)
    monkeypatch.setattr(
        procs, "_spawn_taskkill",
        lambda pid: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    proc = _Proc()
    procs.kill_process_tree(proc)
    assert proc.kill_calls == 1


def test_kill_process_tree_dead_or_missing_proc_is_noop(monkeypatch):
    monkeypatch.setattr(procs, "IS_WINDOWS", True)
    monkeypatch.setattr(
        procs, "_spawn_taskkill",
        lambda pid: (_ for _ in ()).throw(AssertionError("must not run")),
    )
    procs.kill_process_tree(None)
    dead = _Proc(returncode=0)
    procs.kill_process_tree(dead)
    assert dead.kill_calls == 0


def test_kill_process_tree_survives_taskkill_failure(monkeypatch):
    def boom(pid):
        raise OSError("no taskkill here")

    monkeypatch.setattr(procs, "IS_WINDOWS", True)
    monkeypatch.setattr(procs, "_spawn_taskkill", boom)
    proc = _Proc()
    procs.kill_process_tree(proc)  # must not raise
    assert proc.kill_calls == 1


def test_kill_process_tree_skips_taskkill_without_real_pid(monkeypatch):
    """Hermetic fakes have no pid — no taskkill may ever be spawned."""
    monkeypatch.setattr(procs, "IS_WINDOWS", True)
    monkeypatch.setattr(
        procs, "_spawn_taskkill",
        lambda pid: (_ for _ in ()).throw(AssertionError("must not run")),
    )

    class _NoPid:
        returncode = None
        kill_calls = 0

        def kill(self):
            self.kill_calls += 1

    proc = _NoPid()
    procs.kill_process_tree(proc)
    assert proc.kill_calls == 1


# -- web.markup.render_bubble ------------------------------------------


def test_render_bubble_escapes_html():
    out = str(render_bubble("<script>alert(1)</script>"))
    assert "<script>" not in out
    assert "&lt;script&gt;" in out


def test_render_bubble_fenced_code():
    out = str(render_bubble("before\n```py\nx = '<hi>'\n```\nafter"))
    assert '<pre><code class="lang-py">' in out
    assert "x = &#x27;&lt;hi&gt;&#x27;" in out
    assert "before" in out and "after" in out


def test_render_bubble_unclosed_fence_still_renders():
    out = str(render_bubble("```\nno closing fence"))
    assert "<pre><code>" in out


def test_render_bubble_inline_code_and_bold():
    out = str(render_bubble("run `pytest -q` — it is **green**"))
    assert "<code>pytest -q</code>" in out
    assert "<strong>green</strong>" in out


def test_render_bubble_plain_text_untouched():
    assert str(render_bubble("just words")) == "just words"


def test_unglue_agent_lines_splits_stuck_progress():
    raw = (
        "GRK: Checking Server SHA.GRK: Still on old worktree."
        "GRK: Copying the fix to disk."
    )
    out = unglue_agent_lines(raw)
    assert out.count("\n\n") == 2
    assert out.startswith("GRK: Checking Server SHA.")
    html = str(render_bubble(raw))
    assert "Checking Server SHA.\n\nGRK: Still on old worktree." in html


def test_unglue_does_not_split_mid_word():
    assert "BAG:" in unglue_agent_lines("see BAG: later")
    assert "\n\nAG:" not in unglue_agent_lines("see BAG: later")


def test_render_bubble_links_bullets_headings():
    """BL-041: safe links, • bullets, heading emphasis."""
    out = str(render_bubble(
        "# Plan\n- item one\n[docs](https://example.com/a?b=1&c=2)"
    ))
    assert '<strong class="md-h">Plan</strong>' in out
    assert "\u2022 item one" in out
    assert '<a class="chat-link" href="https://example.com/a?b=1&amp;c=2"' in out
    assert ">docs</a>" in out
    assert 'rel="noopener noreferrer"' in out
    assert 'target="_blank"' in out


def test_render_bubble_autolinks_bare_urls():
    out = str(render_bubble("see https://example.com/path, please"))
    assert 'class="chat-link"' in out
    assert 'href="https://example.com/path"' in out
    assert 'target="_blank"' in out
    assert out.endswith("please") or "please" in out


def test_render_bubble_linkifies_url_in_backticks():
    out = str(render_bubble("install `http://127.0.0.3:8888/yom-remote.apk` now"))
    assert 'class="chat-link"' in out
    assert "127.0.0.3:8888" in out
    assert "<code>" not in out or "chat-link" in out


def test_render_bubble_linkifies_www_and_host_paths():
    out = str(render_bubble("see www.example.com/path and github.com/org/repo now"))
    assert 'href="https://www.example.com/path"' in out
    assert 'href="https://github.com/org/repo"' in out
    assert 'class="chat-link"' in out
    assert 'target="_blank"' in out


def test_render_bubble_linkifies_url_inside_fence():
    out = str(render_bubble("```\nhttps://example.com/a\n```"))
    assert 'class="chat-link"' in out
    assert 'href="https://example.com/a"' in out


def test_render_bubble_marks_dates_and_filenames():
    out = str(render_bubble(
        "On 2026-09-17 edit GEMINI.md and ~/.gemini/config.json "
        "see /work/projects and feature/yomr-gui"
    ))
    assert 'class="chat-date"' in out
    assert "2026-09-17" in out
    assert 'class="chat-file"' in out
    assert "GEMINI.md" in out
    assert "~/.gemini/config.json" in out
    assert "/work/projects" in out
    assert "feature/yomr-gui" in out


def test_code_block_has_per_block_copy_control():
    out = str(render_bubble("```py\nprint(1)\n```"))
    assert "btn-copy-block" in out
    assert "Copy code block" in out
    assert "code-block-lang" in out


def test_render_bubble_non_http_link_stays_text():
    """Only http/https URLs become anchors — javascript: stays literal."""
    out = str(render_bubble("[x](javascript:alert(1))"))
    assert "<a " not in out


def test_render_bubble_italic_strike_word_safe():
    out = str(render_bubble("*em* and ~~gone~~ but not 2*3*4"))
    assert "<em>em</em>" in out
    assert "<del>gone</del>" in out
    assert "2*3*4" in out  # mid-word stars stay literal


def test_render_bubble_whole_json_pretty_printed():
    """BL-041: a message that is one JSON blob renders as a pretty <pre>."""
    out = str(render_bubble('{"ok": true, "items": [1, 2]}'))
    assert '<pre><code class="lang-json">' in out
    assert '&quot;ok&quot;: true' in out


def test_render_bubble_json_like_text_not_pretty():
    out = str(render_bubble("{not json at all"))
    assert "<pre>" not in out


def test_render_bubble_inline_code_span_not_mangled():
    """CLD audit §2.8: inline code spans are extracted BEFORE link/bold/italic
    passes so that markdown characters inside <code> are never transformed."""
    # Bold markers inside code must stay literal.
    out = str(render_bubble("use `**not bold**` here"))
    assert "<code>**not bold**</code>" in out
    assert "<strong>" not in out
    # Link syntax inside code must stay literal.
    out2 = str(render_bubble("try `[docs](https://example.com)` for more"))
    assert "<code>[docs](https://example.com)</code>" in out2
    assert "<a " not in out2


def test_render_bubble_markdown_table():
    """BL-052 fix: markdown tables render to HTML <table>."""
    text = "| A | B |\n|---|---|\n| 1 | 2 |"
    out = str(render_bubble(text))
    assert "<table" in out
    assert "<thead" in out
    assert "<tbody" in out
    assert "<th" in out
    assert "<td" in out
    assert ">A<" in out
    assert ">B<" in out
    assert ">1<" in out
    assert ">2<" in out


def test_render_bubble_table_with_text_around():
    """Tables can appear in text with content before/after."""
    text = "Here is a table:\n\n| X | Y |\n|---|---|\n| a | b |\n\nDone."
    out = str(render_bubble(text))
    assert "Here is a table:" in out
    assert "<table" in out
    assert "Done." in out
    assert 'class="md-table-wrap"' in out


def test_render_bubble_collapses_blank_lines_around_blocks():
    """pre-wrap keeps markdown blank lines. Next to a block those paint as
    two or three empty lines. Leave one paragraph gap, and keep the payload."""
    out = str(render_bubble(
        "before\n\n```py\nline one\nline two\n```\n\n"
        "mid\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "- item\n\n> quote"
    ))
    assert 'before\n\n<div class="code-block"' in out
    assert "</div>\nmid\n\n<div class=\"md-table-wrap\">" in out
    assert "</table></div>\n\u2022 item\n\n&gt; quote" in out
    assert "</div>\n\n\n" not in out
    assert "line one\nline two" in out
    # A fence with only a single surrounding break still gets the paragraph gap.
    tight = str(render_bubble("before\n```\ncode\n```\nafter"))
    assert 'before\n\n<div class="code-block"' in tight
    assert "</div>\nafter" in tight
    # Table straight into a code block: no newline between the two boxes.
    pair = str(render_bubble("| A |\n|---|\n| 1 |\n\n```\ncode\n```"))
    assert '</table></div><div class="code-block"' in pair


# -- web.markup.relative_time ------------------------------------------


def test_relative_time_buckets():
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)

    def iso(delta):
        return (now - delta).strftime("%Y-%m-%dT%H:%M:%SZ")

    assert relative_time(iso(timedelta(seconds=10))) == "just now"
    assert relative_time(iso(timedelta(minutes=5))) == "5m ago"
    assert relative_time(iso(timedelta(hours=3))) == "3h ago"
    assert relative_time(iso(timedelta(days=2))) == "2d ago"
    assert relative_time("") == ""
    assert relative_time("garbage") == "garbage"


def test_working_line_rotates():
    assert working_line(0) != working_line(1)
    assert working_line(len(WORKING_LINES)) == working_line(0)


# -- procs.child_env (AB-D35) -----------------------------------------


def test_child_env_marks_the_agent_as_a_bridge_child(monkeypatch):
    """Agents must be able to tell they are running inside the bridge —
    killing AGENT_BRIDGE_PID kills the turn that would deliver their reply."""
    monkeypatch.setattr(procs.os, "getpid", lambda: 1234)

    env = procs.child_env({"PATH": "/usr/bin"})

    assert env["AGENT_BRIDGE_CHILD"] == "1"
    assert env["AGENT_BRIDGE_PID"] == "1234"
    assert env["AGENT_BRIDGE_LEAN"] == "1"
    assert env["PATH"] == "/usr/bin"  # base env is preserved


def test_child_env_copies_os_environ_by_default(monkeypatch):
    monkeypatch.setenv("SOME_TOKEN", "keepme")
    env = procs.child_env()
    assert env["SOME_TOKEN"] == "keepme"
    assert env["AGENT_BRIDGE_CHILD"] == "1"
    # A copy, never a live handle on os.environ.
    env["SOME_TOKEN"] = "changed"
    assert procs.os.environ["SOME_TOKEN"] == "keepme"


def test_goose_short_id_known_and_derived():
    assert procs.goose_short_id("openai/gpt-5.6-luna-pro") == "LUNA"
    assert procs.goose_short_id("z-ai/glm-5.2") == "GPL5"
    assert procs.goose_short_id("deepseek/deepseek-v4-pro") == "DSVP"
    assert procs.goose_short_id("moonshotai/kimi-k2-thinking") == "KIMI"
    # Unknown slug → stable derived short id from the last path segment.
    assert procs.goose_short_id("vendor/cool-model-9") == "COOLMO"
    assert procs.goose_short_id("") == "GSE"


def test_apply_goose_model_env_pins_model_and_identity():
    from agent_bridge.models import AgentProfile

    profile = AgentProfile(
        id="goose-deepseek",
        label="Goose · DeepSeek V4 Pro",
        kind="goose",
        model="deepseek/deepseek-v4-pro",
    )
    env = procs.apply_goose_model_env({"PATH": "/usr/bin"}, profile)
    assert env["GOOSE_MODEL"] == "deepseek/deepseek-v4-pro"
    assert env["GOOSE_PROVIDER"] == "openrouter"
    moim = env["GOOSE_MOIM_MESSAGE_TEXT"]
    assert "deepseek/deepseek-v4-pro" in moim
    # Factual answer pin for "which model are you?" — not prefix-only.
    assert "answer exactly" in moim
    assert "not GLM-5.2" in moim or "not GPL5" in moim
    # Non-goose profiles are left alone.
    grok = AgentProfile(id="grok", label="Grok", kind="grok", model="grok-4.5")
    env2 = procs.apply_goose_model_env({"PATH": "/x"}, grok)
    assert "GOOSE_MODEL" not in env2


def test_with_goose_model_pin_answers_which_model_not_glm():
    from agent_bridge.models import AgentProfile

    profile = AgentProfile(
        id="goose-deepseek",
        label="Goose · DeepSeek V4 Pro",
        kind="goose",
        model="deepseek/deepseek-v4-pro",
    )
    out = procs.with_goose_model_pin(profile, "Which model are you?")
    assert out.startswith("[System — Goose model pin]")
    assert "deepseek/deepseek-v4-pro" in out
    assert "Which model are you?" in out
    # Must instruct the factual OpenRouter slug, and ban GLM mislabel.
    assert "answer must be" in out or "answer exactly" in out.lower()
    assert "Do not say GLM-5.2" in out or "not GLM" in out


def test_with_child_constraint_always_prepends():
    out = procs.with_child_constraint("fix the hang")
    assert out.startswith(procs._CHILD_CONSTRAINT_MARK)
    assert out.endswith("fix the hang")
    # GOOSE audit H-2: always prepend — the old idempotency skip was
    # spoofable (a user message starting with the marker suppressed the ban).
    twice = procs.with_child_constraint(out)
    assert twice.startswith(procs._CHILD_CONSTRAINT_MARK)
    assert twice.count(procs._CHILD_CONSTRAINT_MARK) == 2
    assert twice.endswith("fix the hang")


def test_child_constraint_language_anchor():
    # BL-089: weak-instruction models drifted to Chinese mid-loop; the banner
    # anchors English unless the user writes in another language.
    assert "Always respond in English" in procs.CHILD_CONSTRAINT


# -- BL-068: usage_meta (bubble meta suffix) ---------------------------


def test_usage_meta_context_fullness_headline():
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 2,
        "cache_read_tokens": 2000,
        "cache_creation_tokens": 800,
        "output_tokens": 812,
        "context_tokens": 100000,
    })
    assert usage_meta(payload) == "3% ctx \u00b7 812 out"


def test_usage_meta_compact_output():
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 100,
        "output_tokens": 20324,
        "context_tokens": 0,
    })
    # No context window reported -> no % line; big counts stay compact.
    assert usage_meta(payload) == "20.3k out"


def test_usage_meta_empty_and_invalid():
    assert usage_meta("") == ""
    assert usage_meta("not json") == ""
    assert usage_meta('{"usage_source": ""}') == ""
    # Estimates never render silently — today they are not produced at all.
    assert usage_meta('{"usage_source": "estimate"}') == ""


# -- BL-099: model_id in bubble meta --------------------------------------


def test_usage_meta_model_id_prefix():
    """BL-099: model_id renders as a prefix before context fullness."""
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 2,
        "cache_read_tokens": 2000,
        "cache_creation_tokens": 800,
        "output_tokens": 812,
        "context_tokens": 100000,
        "model_id": "claude-sonnet-4-20250514",
    })
    assert usage_meta(payload) == "claude-sonnet-4-20250514 \u00b7 3% ctx \u00b7 812 out"


def test_usage_meta_model_id_without_context():
    """BL-099: model_id alone with output but no context window."""
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 100,
        "output_tokens": 50,
        "context_tokens": 0,
        "model_id": "grok-4.5",
    })
    assert usage_meta(payload) == "grok-4.5 \u00b7 50 out"


def test_usage_meta_context_over_100_percent_reads_na():
    """BL-120: the CLI's counters are cumulative for the session while
    contextWindow is a per-turn capacity, so the ratio can exceed 100%.
    A confident '2156% ctx' is a fabrication — print n/a instead, and
    never go silent (BL-068/AB-D37)."""
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 76,
        "cache_read_tokens": 4160510,
        "cache_creation_tokens": 152279,
        "output_tokens": 44681,
        "context_tokens": 200000,
        "model_id": "claude-opus-5",
    })
    meta = usage_meta(payload)
    assert "ctx n/a" in meta
    assert "%" not in meta
    assert meta.startswith("claude-opus-5")


def test_usage_meta_context_at_or_under_100_still_shows_percent():
    """BL-120: only the impossible readings are suppressed."""
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 0,
        "cache_read_tokens": 50000,
        "cache_creation_tokens": 0,
        "output_tokens": 100,
        "context_tokens": 100000,
    })
    assert "50% ctx" in usage_meta(payload)


def test_usage_meta_helper_suffix_short_name():
    """D10: helpers render as a dimmed +short suffix after the full primary."""
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 76,
        "cache_read_tokens": 340000,
        "cache_creation_tokens": 0,
        "output_tokens": 200,
        "context_tokens": 1000000,
        "model_id": "claude-opus-5-5",
        "helper_models": ["claude-sonnet-5"],
    })
    meta = usage_meta(payload)
    assert meta.startswith("claude-opus-5-5")
    assert "+sonnet-5" in meta
    assert 'class="bubble-usage-helper"' in meta
    assert "claude-sonnet-5" not in meta  # helper is shortened
    assert "34% ctx" in meta


def test_usage_meta_helper_strips_date_and_bracket():
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 10,
        "output_tokens": 5,
        "context_tokens": 0,
        "model_id": "claude-opus-5-5",
        "helper_models": ["claude-sonnet-4-20250514", "claude-sonnet-5[1m]"],
    })
    meta = usage_meta(payload)
    assert "+sonnet-4" in meta
    assert "+sonnet-5" in meta
    assert "20250514" not in meta
    assert "[1m]" not in meta


def test_usage_meta_no_helpers_unchanged():
    """D10: without helper_models, BL-099 still prints the full model_id."""
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 2,
        "cache_read_tokens": 2000,
        "cache_creation_tokens": 800,
        "output_tokens": 812,
        "context_tokens": 100000,
        "model_id": "claude-sonnet-4-20250514",
    })
    assert usage_meta(payload) == "claude-sonnet-4-20250514 \u00b7 3% ctx \u00b7 812 out"


def test_working_lines_fit_one_line():
    """BL-125: the working line shares a row with the elapsed counter and the
    Stop button. Over ~22 characters the bubble wraps and Stop drops to a
    second row, which is how the old 32-character line broke the layout."""
    from agent_bridge.web.markup import WORKING_LINES

    too_long = [line for line in WORKING_LINES if len(line) > 22]
    assert not too_long, f"working lines too long for one row: {too_long}"
    assert len(WORKING_LINES) >= 8, "keep enough variety that it does not loop visibly"


def test_sparkle_variant_cycles_all_without_repeats():
    """BL-131: the indicator changes every poll tick within one turn. The
    stride walk must visit every variant before repeating any, and must never
    return the same variant twice in a row — a repeat reads as 'frozen',
    which is the exact impression the rotation exists to avoid."""
    from agent_bridge.web.markup import SPARKLE_VARIANTS, sparkle_variant

    n = len(SPARKLE_VARIANTS)
    walk = [sparkle_variant(t) for t in range(n)]
    assert sorted(walk) == sorted(SPARKLE_VARIANTS), f"walk skipped variants: {walk}"
    assert all(a != b for a, b in zip(walk, walk[1:])), f"adjacent repeat: {walk}"


def test_sparkle_variant_is_deterministic_per_tick():
    """Two clients polling the same turn must show the same sparkle, and the
    test suite must not depend on wall-clock timing."""
    from agent_bridge.web.markup import sparkle_variant

    assert sparkle_variant(41) == sparkle_variant(41)
    assert sparkle_variant() in __import__(
        "agent_bridge.web.markup", fromlist=["x"]
    ).SPARKLE_VARIANTS


def test_usage_meta_uses_last_call_context_fill():
    """2026-10-03: the summed counters overshoot the window on any tool-heavy
    turn ("ctx n/a" on every Opus turn). context_used_tokens = the last model
    call's input + cache read + cache creation = what the context holds now."""
    import json

    payload = json.dumps({
        "usage_source": "cli",
        "input_tokens": 76,
        "cache_read_tokens": 4160510,
        "cache_creation_tokens": 152279,
        "output_tokens": 44681,
        "context_tokens": 1000000,
        "context_used_tokens": 230000,
        "model_id": "claude-opus-5-5",
    })
    meta = usage_meta(payload)
    assert "23% ctx" in meta
    assert "n/a" not in meta
