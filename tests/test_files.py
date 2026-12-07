"""BL-052: read-only workspace file browser — hermetic, tmp dirs only."""

from __future__ import annotations

import sys

import pytest

from agent_bridge.files import FileBrowser, DENYLIST


@pytest.fixture
def workspace(tmp_path):
    """Create a small workspace with files and dirs for browsing."""
    # Regular files
    (tmp_path / "readme.md").write_text("# Hello")
    (tmp_path / "main.py").write_text("print('hi')")
    (tmp_path / "data.json").write_text('{"a": 1}')
    # Subdirectory
    sub = tmp_path / "src"
    sub.mkdir()
    (sub / "app.py").write_text("# app")
    (sub / "utils.py").write_text("# utils")
    # Denylisted files (must be hidden)
    (tmp_path / ".env").write_text("SECRET=xyz")
    (tmp_path / ".gitignore").write_text("*.pyc")
    (tmp_path / "config.yaml").write_text("agents: []")
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main")
    return tmp_path


@pytest.fixture
def browser(workspace):
    return FileBrowser([str(workspace)])


# -- Path validation ----------------------------------------------------------


def test_list_root(browser):
    entries = browser.list_dir(0, "")
    names = [e.name for e in entries]
    # Regular files visible
    assert "readme.md" in names
    assert "main.py" in names
    assert "data.json" in names
    assert "src" in names
    # Denylisted files hidden
    assert ".env" not in names
    assert ".gitignore" not in names
    assert "config.yaml" not in names
    assert ".git" not in names


def test_list_subdir(browser):
    entries = browser.list_dir(0, "src")
    names = [e.name for e in entries]
    assert "app.py" in names
    assert "utils.py" in names
    assert len(names) == 2


def test_dirs_first(browser):
    entries = browser.list_dir(0, "")
    # First entry should be the 'src' directory
    assert entries[0].is_dir is True
    assert entries[0].name == "src"


def test_path_traversal_rejected(browser):
    with pytest.raises(ValueError, match="denied|traversal"):
        browser.list_dir(0, "../../etc")


def test_absolute_path_rejected(browser):
    with pytest.raises(ValueError):
        browser.list_dir(0, "/etc/passwd")


def test_dotfile_component_rejected(browser):
    with pytest.raises(ValueError, match="denied"):
        browser.list_dir(0, ".git/HEAD")


def test_denied_name_rejected(browser):
    with pytest.raises(ValueError, match="denied"):
        browser.list_dir(0, "config.yaml")


def test_root_index_out_of_range(browser):
    with pytest.raises(IndexError):
        browser.list_dir(99, "")


# -- File reads ---------------------------------------------------------------


def test_read_file(browser):
    content = browser.read_file(0, "readme.md")
    assert content == "# Hello"


def test_read_file_subdir(browser):
    content = browser.read_file(0, "src/app.py")
    assert content == "# app"


def test_read_denied_file(browser):
    with pytest.raises(ValueError, match="denied"):
        browser.read_file(0, ".env")


def test_read_nonexistent(browser):
    with pytest.raises(ValueError):
        browser.read_file(0, "ghost.txt")


def test_read_directory_rejected(browser):
    with pytest.raises(ValueError, match="not a file"):
        browser.read_file(0, "src")


# -- Roots listing ------------------------------------------------------------


def test_get_roots(browser, workspace):
    roots = browser.get_roots()
    assert len(roots) == 1
    assert roots[0]["idx"] == 0
    assert roots[0]["name"] == workspace.name


def test_empty_roots():
    b = FileBrowser([])
    assert b.get_roots() == []
    with pytest.raises(IndexError):
        b.list_dir(0, "")


# -- Symlink escape guard -----------------------------------------------------


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need admin on Windows")
def test_symlink_escape_hidden(tmp_path):
    """A symlink pointing outside the root must be skipped."""
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("top secret")
    link = root / "escape_link"
    link.symlink_to(outside)
    b = FileBrowser([str(root)])
    entries = b.list_dir(0, "")
    names = [e.name for e in entries]
    assert "escape_link" not in names


# -- Entry serialization ------------------------------------------------------


def test_entry_to_dict(browser):
    entries = browser.list_dir(0, "")
    d = entries[0].to_dict()
    assert "name" in d
    assert "path" in d
    assert "is_dir" in d
    assert "size" in d
    assert "modified" in d
