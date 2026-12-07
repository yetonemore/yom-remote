"""Snippets API — BL-055: templates and prompt bits CRUD."""

from __future__ import annotations

from fastapi.testclient import TestClient

from agent_bridge.web.app import create_app

TOKEN = "test-token"


def _client(config) -> TestClient:
    return TestClient(create_app(config))


def test_snippets_list_empty(config):
    """Fresh install: no snippets yet."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.get("/api/snippets")
        assert r.status_code == 200
        body = r.json()
        assert body == {"templates": [], "bits": []}


def test_snippets_create_template(config):
    """Create a prompt template."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post(
            "/api/snippets",
            json={
                "kind": "templates",
                "name": "Code review",
                "text": "Review this code:\n{{code}}",
            },
        )
        assert r.status_code == 200
        body = r.json()
        assert body["name"] == "Code review"
        assert body["text"] == "Review this code:\n{{code}}"
        assert "id" in body
        assert len(body["id"]) == 8

        # list shows it
        r = client.get("/api/snippets")
        assert len(r.json()["templates"]) == 1
        assert r.json()["templates"][0]["name"] == "Code review"


def test_snippets_create_bit(config):
    """Create a prompt bit (reusable fragment)."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post(
            "/api/snippets",
            json={"kind": "bits", "name": "Python prefix", "text": "```python"},
        )
        assert r.status_code == 200
        body = r.json()
        assert body["name"] == "Python prefix"

        r = client.get("/api/snippets")
        assert len(r.json()["bits"]) == 1


def test_snippets_delete(config):
    """Delete a snippet by id."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post(
            "/api/snippets",
            json={"kind": "templates", "name": "Temp", "text": "do thing"},
        )
        snippet_id = r.json()["id"]

        r = client.delete(f"/api/snippets/templates/{snippet_id}")
        assert r.status_code == 200
        assert r.json() == {"ok": True}

        r = client.get("/api/snippets")
        assert len(r.json()["templates"]) == 0


def test_snippets_delete_not_found(config):
    """Deleting a non-existent snippet returns 404."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.delete("/api/snippets/templates/doesntexist")
        assert r.status_code == 404
        assert r.json()["error"] == "not found"


def test_snippets_invalid_kind_rejected(config):
    """Unknown snippet kind returns 400."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post(
            "/api/snippets",
            json={"kind": "invalid", "name": "Bad", "text": "nope"},
        )
        assert r.status_code == 400
        assert "unknown snippet kind" in r.json()["error"]


def test_snippets_empty_text_rejected(config):
    """Blank text is rejected."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post(
            "/api/snippets",
            json={"kind": "templates", "name": "Empty", "text": "   "},
        )
        assert r.status_code == 400
        assert "must not be empty" in r.json()["error"]


def test_snippets_update_preserves_id_and_bumps_rev(config):
    """BL-164: edit is in-place; id stays, rev increments."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        created = client.post(
            "/api/snippets",
            json={"kind": "bits", "name": "Keep me", "text": "original body"},
        ).json()
        snippet_id = created["id"]
        assert created["rev"] == 1

        updated = client.put(
            f"/api/snippets/bits/{snippet_id}",
            json={"name": "Keep me", "text": "edited body", "rev": 1},
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["id"] == snippet_id
        assert body["text"] == "edited body"
        assert body["rev"] == 2

        listed = client.get("/api/snippets").json()
        assert len(listed["bits"]) == 1
        assert listed["bits"][0]["id"] == snippet_id
        assert listed["bits"][0]["text"] == "edited body"


def test_snippets_update_conflict_is_truthful(config):
    """Stale rev must 409 with the current row — no silent clobber."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        created = client.post(
            "/api/snippets",
            json={"kind": "templates", "name": "Race", "text": "v1"},
        ).json()
        snippet_id = created["id"]
        first = client.put(
            f"/api/snippets/templates/{snippet_id}",
            json={"name": "Race", "text": "v2", "rev": 1},
        )
        assert first.status_code == 200
        stale = client.put(
            f"/api/snippets/templates/{snippet_id}",
            json={"name": "Race", "text": "lost", "rev": 1},
        )
        assert stale.status_code == 409
        err = stale.json()
        assert "updated elsewhere" in err["error"]
        assert err["current"]["text"] == "v2"
        listed = client.get("/api/snippets").json()["templates"]
        assert listed[0]["text"] == "v2"


def test_snippets_update_missing_is_404(config):
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.put(
            "/api/snippets/bits/no-such",
            json={"name": "x", "text": "y", "rev": 0},
        )
        assert r.status_code == 404
        assert r.json()["error"] == "not found"


def test_snippets_legacy_file_without_rev_is_editable(config, tmp_path):
    """Existing saved data without rev survives and can be edited."""
    from pathlib import Path

    data_dir = Path(config.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "snippets.json").write_text(
        '{"templates": [], "bits": [{"id": "legacy01", "name": "Old", "text": "keep"}]}',
        encoding="utf-8",
    )
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        listed = client.get("/api/snippets").json()
        assert listed["bits"][0]["id"] == "legacy01"
        assert listed["bits"][0]["text"] == "keep"
        r = client.put(
            "/api/snippets/bits/legacy01",
            json={"name": "Old", "text": "keep and edit", "rev": 0},
        )
        assert r.status_code == 200
        assert r.json()["id"] == "legacy01"
        assert r.json()["text"] == "keep and edit"


def test_snippet_store_concurrent_updates_one_conflict(tmp_path):
    """Two in-process updates with the same rev: one wins, one conflicts."""
    import threading

    from agent_bridge.snippets import SnippetConflict, SnippetStore

    store = SnippetStore(tmp_path / "snippets.json")
    entry = store.add("bits", "n", "v1")
    results: list[object] = []

    def worker():
        try:
            results.append(
                store.update("bits", entry["id"], "n", "v2", expected_rev=entry["rev"])
            )
        except SnippetConflict as exc:
            results.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    wins = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, SnippetConflict)]
    assert len(wins) == 1
    assert len(conflicts) == 1
    listed = store.list_all()["bits"]
    assert len(listed) == 1
    assert listed[0]["id"] == entry["id"]
    assert listed[0]["text"] == "v2"


def test_snippet_store_corrupt_json_does_not_wipe(tmp_path):
    from agent_bridge.snippets import SnippetStore

    path = tmp_path / "snippets.json"
    path.write_text("{not json", encoding="utf-8")
    store = SnippetStore(path)
    try:
        store.add("bits", "x", "y")
        raise AssertionError("corrupt file must not be overwritten")
    except ValueError as exc:
        assert "not valid JSON" in str(exc)
    assert path.read_text(encoding="utf-8") == "{not json"


def test_snippet_store_rejects_invalid_top_level(tmp_path):
    from agent_bridge.snippets import SnippetStore

    path = tmp_path / "snippets.json"
    original = "[1, 2, 3]"
    path.write_text(original, encoding="utf-8")
    store = SnippetStore(path)
    try:
        store.list_all()
        raise AssertionError("invalid top-level must not be accepted")
    except ValueError as exc:
        assert "JSON object" in str(exc)
    assert path.read_text(encoding="utf-8") == original
    try:
        store.add("bits", "x", "y")
        raise AssertionError("mutation must not overwrite invalid top-level")
    except ValueError:
        pass
    assert path.read_text(encoding="utf-8") == original


def test_snippet_store_rejects_invalid_kind_list(tmp_path):
    from agent_bridge.snippets import SnippetStore

    path = tmp_path / "snippets.json"
    original = '{"templates": "nope", "bits": []}'
    path.write_text(original, encoding="utf-8")
    store = SnippetStore(path)
    try:
        store.list_all()
        raise AssertionError("non-list kind must not be accepted")
    except ValueError as exc:
        assert "templates must be a list" in str(exc)
    assert path.read_text(encoding="utf-8") == original


def test_snippet_store_rejects_malformed_row(tmp_path):
    from agent_bridge.snippets import SnippetStore

    path = tmp_path / "snippets.json"
    original = '{"templates": [{"name": "no-id", "text": "keep"}], "bits": []}'
    path.write_text(original, encoding="utf-8")
    store = SnippetStore(path)
    try:
        store.list_all()
        raise AssertionError("row without id must not be dropped silently")
    except ValueError as exc:
        assert "malformed" in str(exc)
    assert path.read_text(encoding="utf-8") == original


def test_snippet_store_preserves_unknown_metadata(tmp_path):
    import json

    from agent_bridge.snippets import SnippetStore

    path = tmp_path / "snippets.json"
    path.write_text(
        json.dumps(
            {
                "templates": [],
                "bits": [
                    {
                        "id": "ab12cd34",
                        "name": "Old",
                        "text": "keep",
                        "note": "extra",
                    }
                ],
                "meta": {"origin": "legacy"},
            }
        ),
        encoding="utf-8",
    )
    store = SnippetStore(path)
    listed = store.list_all()
    assert listed["meta"] == {"origin": "legacy"}
    assert listed["bits"][0]["note"] == "extra"
    store.add("bits", "New", "fresh")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["meta"] == {"origin": "legacy"}
    notes = [row.get("note") for row in raw["bits"]]
    assert "extra" in notes


def test_snippet_store_rejects_wrong_field_types_without_rewriting(tmp_path):
    import json

    from agent_bridge.snippets import SnippetStore

    cases = [
        {"id": 123, "name": "n", "text": "t"},
        {"id": "id01", "name": ["n"], "text": "t"},
        {"id": "id02", "name": "n", "text": {"bad": True}},
        {"id": "id03", "name": "n", "text": "t", "rev": "2"},
    ]
    for row in cases:
        path = tmp_path / f"{len(list(tmp_path.iterdir()))}.json"
        original = json.dumps({"templates": [row], "bits": []})
        path.write_text(original, encoding="utf-8")
        try:
            SnippetStore(path).list_all()
            raise AssertionError("wrong field type must be rejected")
        except ValueError:
            pass
        assert path.read_text(encoding="utf-8") == original


def test_snippet_store_rejects_duplicate_ids_without_rewriting(tmp_path):
    import json

    from agent_bridge.snippets import SnippetStore

    path = tmp_path / "snippets.json"
    original = json.dumps(
        {
            "templates": [],
            "bits": [
                {"id": "same", "name": "one", "text": "1"},
                {"id": "same", "name": "two", "text": "2"},
            ],
        }
    )
    path.write_text(original, encoding="utf-8")
    try:
        SnippetStore(path).list_all()
        raise AssertionError("duplicate ids must be rejected")
    except ValueError as exc:
        assert "repeats id" in str(exc)
    assert path.read_text(encoding="utf-8") == original


def test_snippets_api_malformed_schema_does_not_wipe(config):
    from pathlib import Path

    data_dir = Path(config.data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    original = '{"templates": {"bad": true}, "bits": []}'
    path = data_dir / "snippets.json"
    path.write_text(original, encoding="utf-8")
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.get("/api/snippets")
        assert r.status_code == 400
        assert "list" in r.json()["error"]
        mutated = client.post(
            "/api/snippets",
            json={"kind": "bits", "name": "x", "text": "y"},
        )
        assert mutated.status_code == 400
    assert path.read_text(encoding="utf-8") == original


def test_chat_page_has_attach_menu(config):
    """BL-055: chat page carries the attach menu with all four options."""
    with _client(config) as client:
        client.post("/auth", data={"token": TOKEN})
        r = client.post("/new", data={"agent_id": "grok"})
        page = client.get(str(r.url))
        assert page.status_code == 200
        assert 'id="attach-menu"' in page.text
        assert "Gallery" in page.text
        assert "Files" in page.text
        assert "Templates" in page.text
        assert "Prompt bits" in page.text
        assert 'id="gallery-input"' in page.text
        assert 'id="files-input"' in page.text
        # snippet panel present
        assert 'id="snippet-panel"' in page.text
