"""Focused BL-087 action-identity and progress regressions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent_bridge.runtime.adapters.acp import tool_identity
from agent_bridge.runtime.loop_detector import (
    REPETITION_ERROR,
    ActionLoopDetector,
    ActionRepetitionLoop,
    action_signature,
    progress_signature,
)


def _start(call_id: str, tool: str, args: dict) -> dict:
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": call_id,
        "title": tool,
        "rawInput": args,
    }


@pytest.mark.parametrize("iteration", range(10))
def test_six_distinct_read_files_are_not_a_loop(iteration):
    detector = ActionLoopDetector()
    for index, path in enumerate(("A", "B", "C", "D", "E", "F")):
        detector.observe(_start(f"{iteration}-{index}", "read_file", {"path": path}))


def test_six_identical_stalled_actions_trip():
    detector = ActionLoopDetector()
    with pytest.raises(ActionRepetitionLoop, match="repetition loop"):
        for index in range(6):
            detector.observe(
                _start(f"stuck-{index}", "read_file", {"path": "stuck.txt"})
            )


def test_twenty_updates_for_one_tool_call_never_increment_streak():
    detector = ActionLoopDetector()
    detector.observe(_start("long-1", "shell", {"command": "pytest -q"}))
    for index in range(20):
        detector.observe({
            "sessionUpdate": "tool_call_update",
            "toolCallId": "long-1",
            "status": "in_progress",
            "rawOutput": {
                "output_for_prompt": f"test {index} passed",
                "total_bytes": index + 1,
            },
        })


def test_changing_tool_arguments_reset_streak():
    detector = ActionLoopDetector()
    for index, command in enumerate(
        ("git status", "git diff", "pytest -q", "ls", "echo 1", "echo 2")
    ):
        detector.observe(_start(f"cmd-{index}", "shell", {"command": command}))


def test_duplicate_start_event_for_same_call_id_is_not_a_new_action():
    detector = ActionLoopDetector()
    event = _start("same-wire-id", "read_file", {"path": "one.txt"})
    for _ in range(20):
        detector.observe(event)


def test_novel_progress_resets_repeated_action_streak():
    detector = ActionLoopDetector()
    for index in range(12):
        call_id = f"build-{index}"
        detector.observe(_start(call_id, "shell", {"command": "pytest -q"}))
        detector.observe({
            "sessionUpdate": "tool_call_update",
            "toolCallId": call_id,
            "rawOutput": {"output_for_prompt": f"advanced to batch {index}"},
        })


def test_replayed_identical_progress_does_not_mask_stalled_loop():
    detector = ActionLoopDetector()
    with pytest.raises(ActionRepetitionLoop):
        for index in range(6):
            call_id = f"retry-{index}"
            detector.observe(_start(call_id, "read_file", {"path": "stuck.txt"}))
            detector.observe({
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "content": [{"type": "text", "text": "still stuck"}],
            })


def test_signature_is_secret_safe_and_argument_sensitive():
    first = action_signature(_start(
        "a", "shell",
        {"command": "curl -H 'Authorization: Bearer abcdef1234567890' /a"},
    ))
    second = action_signature(_start(
        "b", "shell",
        {"command": "curl -H 'Authorization: Bearer abcdef1234567890' /b"},
    ))
    assert first != second
    assert "abcdef1234567890" not in first
    assert "abcdef1234567890" not in second


def test_truncated_hermes_write_titles_are_not_a_loop():
    """Live Laptop Hermes 2026-09-16: six write_file titles truncated at
    ``Projects\\…`` were hashed as one action and the turn
    was cancelled while writing different YomBot docs.
    """
    detector = ActionLoopDetector()
    truncated = (
        "write_file: C:\\work\\"
        "Projects\\…"
    )
    for index in range(12):
        detector.observe({
            "sessionUpdate": "tool_call",
            "toolCallId": f"tc-hermes-{index}",
            "title": truncated,
        })


def test_identical_full_path_writes_still_trip():
    detector = ActionLoopDetector()
    with pytest.raises(ActionRepetitionLoop):
        for index in range(6):
            detector.observe(_start(
                f"same-{index}",
                "write_file",
                {"path": r"C:\work\sample-project\docs\plan.md"},
            ))


def test_title_only_identity_is_declined():
    detector = ActionLoopDetector()
    # This is the exact old failure mode: no arguments, only six identical
    # display titles.  Without meaningful identity the detector must not guess.
    for index in range(20):
        detector.observe({
            "sessionUpdate": "tool_call",
            "toolCallId": f"weak-{index}",
            "title": "read_file",
        })


def test_acp_adapter_identity_uses_arguments_not_title_or_call_id():
    # Grok 1.0.5 live wire uses target_file for read_file.
    first = _start("wire-a", "read_file", {"target_file": "A.py"})
    second = _start("wire-b", "read_file", {"target_file": "B.py"})
    retry = _start("wire-c", "read_file", {"target_file": "A.py"})
    assert tool_identity(first) != tool_identity(second)
    assert tool_identity(first) == tool_identity(retry)
    assert tool_identity({"title": "read_file", "toolCallId": "weak"}) == ""


def _load_wire(name: str) -> list:
    fixture = Path(__file__).parent / "fixtures" / "p0_runtime" / name
    return json.loads(fixture.read_text(encoding="utf-8"))


def _web_start(call_id: str) -> dict:
    """Grok backend web-search start: title only, no query."""
    return {
        "sessionUpdate": "tool_call",
        "toolCallId": call_id,
        "title": "Web search:",
        "kind": "search",
        "status": "in_progress",
        "rawInput": {"variant": "WebSearch", "backend": True},
    }


def _web_update(call_id: str, query: str, sources: list) -> dict:
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": call_id,
        "title": "Web search:",
        "status": "completed",
        "rawOutput": {
            "action": {"type": "search", "query": query, "sources": sources},
            "status": "completed",
        },
    }


def test_eleven_distinct_web_searches_are_not_a_loop():
    """Native session shape: 11 distinct searches, some starts batched."""
    detector = ActionLoopDetector()
    events = _load_wire("grok_websearch_native_11.json")
    starts = [e for e in events if e.get("sessionUpdate") == "tool_call"]
    assert len(starts) == 11
    for update in events:
        detector.observe(update)


def test_dispatch1_five_then_read_then_six_searches_are_not_a_loop():
    """Dispatch 1 shape: 5 searches, one read, then 6 more searches."""
    detector = ActionLoopDetector()
    events = _load_wire("grok_websearch_dispatch1.json")
    titles = [e.get("title") for e in events if e.get("sessionUpdate") == "tool_call"]
    assert titles[:5] == ["Web search:"] * 5
    assert "read_file" in titles
    assert titles.count("Web search:") == 11
    for update in events:
        detector.observe(update)


def test_same_web_search_with_no_new_results_trips():
    """The same query and the same sources, repeated, is still a loop."""
    detector = ActionLoopDetector()
    same_sources = [{"type": "url", "url": "https://example.test/same"}]
    with pytest.raises(ActionRepetitionLoop) as caught:
        for index in range(6):
            call_id = f"loop-{index}"
            detector.observe(_web_start(call_id))
            detector.observe(_web_update(call_id, "query-same", same_sources))
    assert str(caught.value) == REPETITION_ERROR


def test_web_search_update_action_counts_as_progress():
    """A completion's query and sources are progress, not an empty update."""
    first = _web_update(
        "ws-1", "query-01",
        [{"type": "url", "url": "https://example.test/a"}],
    )
    different_query = _web_update(
        "ws-2", "query-02",
        [{"type": "url", "url": "https://example.test/a"}],
    )
    different_sources = _web_update(
        "ws-3", "query-01",
        [{"type": "url", "url": "https://example.test/b"}],
    )
    assert progress_signature(first)
    assert progress_signature(first) != progress_signature(different_query)
    assert progress_signature(first) != progress_signature(different_sources)
    # The start still has no query. The update is what identifies the search.
    assert action_signature(_web_start("ws-1")) == ""
    assert action_signature(first) != action_signature(different_query)


def test_same_query_with_new_sources_is_not_a_loop():
    detector = ActionLoopDetector()
    for index in range(8):
        call_id = f"fresh-{index}"
        detector.observe(_web_start(call_id))
        detector.observe(_web_update(
            call_id,
            "query-same",
            [{"type": "url", "url": f"https://example.test/hit-{index}"}],
        ))


def _open_page_update(call_id: str, url: str) -> dict:
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": call_id,
        "title": "Web search:",
        "status": "completed",
        "rawOutput": {
            "action": {"type": "open_page", "url": url},
            "status": "completed",
        },
    }


def _find_in_page_update(call_id: str, pattern: str, url: str) -> dict:
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": call_id,
        "title": "Web search:",
        "status": "completed",
        "rawOutput": {
            "action": {"type": "find_in_page", "pattern": pattern, "url": url},
            "status": "completed",
        },
    }


def test_same_open_page_url_with_no_new_result_trips():
    """The same page, opened again with no new url or result, is a loop.

    Cosmetic title, variant, and description must not reset the streak.
    """
    detector = ActionLoopDetector()
    url = "https://example.test/same-page"
    for index in range(5):
        call_id = f"page-{index}"
        update = _open_page_update(call_id, url)
        update["rawOutput"]["action"]["title"] = f"label-{index}"
        update["rawOutput"]["action"]["variant"] = "OpenPage"
        update["rawOutput"]["action"]["description"] = f"open {index}"
        detector.observe(_web_start(call_id))
        detector.observe(update)
    with pytest.raises(ActionRepetitionLoop) as caught:
        detector.observe(_web_start("page-5"))
        detector.observe(_open_page_update("page-5", url))
    assert str(caught.value) == REPETITION_ERROR


def test_distinct_open_page_urls_are_not_a_loop():
    detector = ActionLoopDetector()
    first = _open_page_update("page-0", "https://example.test/page-0")
    second = _open_page_update("page-1", "https://example.test/page-1")
    assert action_signature(first)
    assert action_signature(first) != action_signature(second)
    assert progress_signature(first) != progress_signature(second)
    detector.observe(_web_start("page-0"))
    detector.observe(first)
    detector.observe(_web_start("page-1"))
    detector.observe(second)
    for index in range(2, 8):
        call_id = f"page-{index}"
        detector.observe(_web_start(call_id))
        detector.observe(_open_page_update(
            call_id, f"https://example.test/page-{index}",
        ))


def test_distinct_find_in_page_patterns_are_not_a_loop():
    """A new pattern or url is a new action and new progress."""
    detector = ActionLoopDetector()
    same_url = "https://example.test/page-10"
    first = _find_in_page_update("find-0", "pattern-0", same_url)
    second = _find_in_page_update("find-1", "pattern-1", same_url)
    other_url = _find_in_page_update("find-u", "pattern-0", "https://example.test/other")
    assert action_signature(first)
    assert action_signature(first) != action_signature(second)
    assert action_signature(first) != action_signature(other_url)
    assert progress_signature(first) != progress_signature(second)
    assert progress_signature(first) != progress_signature(other_url)
    for index in range(8):
        call_id = f"find-{index}"
        detector.observe(_web_start(call_id))
        detector.observe(_find_in_page_update(
            call_id, f"pattern-{index}", same_url,
        ))


def test_same_find_in_page_with_no_new_result_trips():
    detector = ActionLoopDetector()
    url = "https://example.test/page-10"
    pattern = "placeholder"
    for index in range(5):
        call_id = f"find-{index}"
        detector.observe(_web_start(call_id))
        detector.observe(_find_in_page_update(call_id, pattern, url))
    with pytest.raises(ActionRepetitionLoop) as caught:
        detector.observe(_web_start("find-5"))
        detector.observe(_find_in_page_update("find-5", pattern, url))
    assert str(caught.value) == REPETITION_ERROR


def test_captured_grok_start_and_progress_shape_does_not_repeat():
    fixture = (
        Path(__file__).parent / "fixtures" / "p0_runtime" / "grok_acp_events.json"
    )
    events = json.loads(fixture.read_text(encoding="utf-8"))
    detector = ActionLoopDetector()
    seen = []
    for event in events:
        update = (event.get("params") or {}).get("update") or {}
        if update.get("sessionUpdate") in {
            "tool_call", "tool_call_update", "tool_call_delta_chunk",
        }:
            seen.append(update["sessionUpdate"])
            detector.observe(update)
    assert seen.count("tool_call") == 1
    assert seen.count("tool_call_update") >= 2
