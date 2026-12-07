"""Read-only workspace file browser (BL-052, Red Lines v2, AB-D28b).

Allows browsing agent workspace directories from the phone UI. Strict
security constraints:
- Only allowlisted roots (from config.yaml agent cwd fields) can be browsed
- No path traversal (.., symlinks escaping roots)
- Dotfiles and secrets denylisted (.env, .git, config.yaml, etc.)
- Read-only — no writes, no uploads, no downloads of sensitive files
- Size-limited file reads (default 1 MB) to prevent memory exhaustion

This module is optional and liftable — the OSS core works fine without it.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

log = logging.getLogger("agent_bridge.files")

# Files/directories that must never be exposed.
DENYLIST = {
    ".env",
    ".env.example",
    ".git",
    ".gitignore",
    ".agent",
    ".venv",
    ".pytest_cache",
    ".remember",
    "__pycache__",
    "node_modules",
    ".DS_Store",
    "Thumbs.db",
    # Bridge-specific secrets
    "config.yaml",
    "config.example.yaml",
    ".cookie_secret",
    ".pairing",
    "paired-devices.json",
    "bridge.db",
    "bridge.db-shm",
    "bridge.db-wal",
    "snippets.json",
}

# GOOSE audit L-1: precomputed once — the check runs for every listed entry.
_DENYLIST_LOWER = frozenset(d.lower() for d in DENYLIST)

# Maximum file size for reads (1 MB). Prevents memory exhaustion on large files.
MAX_READ_SIZE = 1_048_576


@dataclass
class FileEntry:
    """One entry in a directory listing."""

    name: str
    path: str  # relative to the root
    is_dir: bool
    size: int = 0
    modified: float = 0.0

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.path,
            "is_dir": self.is_dir,
            "size": self.size,
            "modified": self.modified,
        }


class FileBrowser:
    """Read-only workspace file browser with security guards.

    The browser enforces the Red Lines v2 constraints:
    - only allowlisted roots (agent cwd fields from config.yaml)
    - no path traversal (resolved path must stay under the root)
    - no dotfiles or denylisted names
    - read-only — list_dir and read_file only, no write operations
    """

    def __init__(self, roots: list[str]):
        """Initialize with a list of allowed root directories.

        Each root is resolved to an absolute path. Empty or non-existent
        roots are skipped (logged as warnings).
        """
        self.roots: list[Path] = []
        for r in roots:
            if not r:
                continue
            p = Path(r).resolve()
            if not p.exists() or not p.is_dir():
                log.warning("file browser: root does not exist or is not a dir: %s", r)
                continue
            self.roots.append(p)
        if not self.roots:
            log.warning("file browser: no valid roots configured")

    def list_dir(self, root_idx: int, relative_path: str = "") -> list[FileEntry]:
        """List entries in a directory under the given root.

        Args:
            root_idx: index into self.roots (from the UI dropdown)
            relative_path: path relative to the root (empty = root itself)

        Returns:
            List of FileEntry objects (dirs first, then files, sorted by name).

        Raises:
            ValueError: if the path is invalid (traversal, denylisted, etc.)
            IndexError: if root_idx is out of range
        """
        root = self._validate_root(root_idx)
        target = self._resolve_safe_path(root, relative_path)
        if not target.is_dir():
            raise ValueError(f"not a directory: {relative_path}")

        entries: list[FileEntry] = []
        try:
            for child in target.iterdir():
                # Skip denylisted names (case-insensitive on Windows)
                if self._is_denied(child.name):
                    continue
                # Skip dotfiles (names starting with .)
                if child.name.startswith("."):
                    continue
                # Skip symlinks that escape the root
                if child.is_symlink():
                    resolved = child.resolve()
                    if not self._is_under(resolved, root):
                        continue
                try:
                    stat = child.stat()
                    is_dir = child.is_dir()
                    size = 0 if is_dir else stat.st_size
                    modified = stat.st_mtime
                except OSError:
                    # Permission denied or broken symlink — skip
                    continue
                rel = str(child.relative_to(root)).replace("\\", "/")
                entries.append(
                    FileEntry(
                        name=child.name,
                        path=rel,
                        is_dir=is_dir,
                        size=size,
                        modified=modified,
                    )
                )
        except PermissionError:
            raise ValueError(f"permission denied: {relative_path}")

        # Sort: dirs first, then files, both alphabetically
        entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
        return entries

    def read_file(self, root_idx: int, relative_path: str) -> str:
        """Read the contents of a file under the given root.

        Args:
            root_idx: index into self.roots
            relative_path: path relative to the root

        Returns:
            File contents as a string (UTF-8, errors replaced).

        Raises:
            ValueError: if the path is invalid, too large, or denylisted
            IndexError: if root_idx is out of range
        """
        root = self._validate_root(root_idx)
        target = self._resolve_safe_path(root, relative_path)
        if not target.is_file():
            raise ValueError(f"not a file: {relative_path}")
        # Check size before reading
        size = target.stat().st_size
        if size > MAX_READ_SIZE:
            raise ValueError(
                f"file too large ({size} bytes > {MAX_READ_SIZE}); "
                "download not supported"
            )
        try:
            return target.read_text(encoding="utf-8", errors="replace")
        except PermissionError:
            raise ValueError(f"permission denied: {relative_path}")

    def get_roots(self) -> list[dict]:
        """Return the list of allowed roots (for the UI dropdown).

        Each entry is {idx, path, name} where name is the last component.
        """
        out = []
        for i, r in enumerate(self.roots):
            out.append({"idx": i, "path": str(r), "name": r.name or str(r)})
        return out

    def _validate_root(self, idx: int) -> Path:
        if idx < 0 or idx >= len(self.roots):
            raise IndexError(f"root index out of range: {idx}")
        return self.roots[idx]

    def _resolve_safe_path(self, root: Path, relative: str) -> Path:
        """Resolve a relative path under the root, guarding against traversal.

        The resolved path must be under the root (no .., no symlink escapes).
        """
        if not relative or relative == "/":
            return root
        # Normalize: strip leading slashes, reject absolute paths
        relative = relative.lstrip("/").lstrip("\\")
        if os.path.isabs(relative):
            raise ValueError("absolute paths not allowed")
        # Reject any component that is a dotfile or denylisted
        for part in Path(relative).parts:
            if part.startswith(".") or self._is_denied(part):
                raise ValueError(f"path component denied: {part}")
        target = (root / relative).resolve()
        if not self._is_under(target, root):
            raise ValueError(f"path traversal detected: {relative}")
        return target

    def _is_under(self, child: Path, parent: Path) -> bool:
        """Check if child is strictly under parent (after resolution)."""
        try:
            child.relative_to(parent)
            return True
        except ValueError:
            return False

    def _is_denied(self, name: str) -> bool:
        """Check if a filename is in the denylist (case-insensitive)."""
        return name.lower() in _DENYLIST_LOWER
