"""Process-start product/build identity (Server RC).

User-facing product name is **Yet One More Remote**. Repo/package identity stays
Agent-Bridge. The SHA is captured once at process start so a later-mutated
worktree HEAD cannot be claimed as the still-running process.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

from agent_bridge import __version__

PRODUCT_NAME = "Yet One More Remote"
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_ENV_SHA = "AGENT_BRIDGE_BUILD_SHA"
_ENV_DIR = "AGENT_BRIDGE_BUILD_DIR"


@dataclass(frozen=True)
class BuildIdentity:
    product: str = PRODUCT_NAME
    version: str = __version__
    sha: str = "unknown"

    @property
    def short_sha(self) -> str:
        if not self.sha or self.sha == "unknown":
            return "unknown"
        return self.sha[:8]

    def display_line(self, machine: str = "") -> str:
        parts = [f"{self.product} {self.version}", self.short_sha]
        name = (machine or "").strip()
        if name:
            parts.append(name)
        return " · ".join(parts)

    def as_public_dict(self) -> dict[str, str]:
        return {
            "product": self.product,
            "version": self.version,
            "build": self.short_sha,
        }


def capture_build_identity(*, start: Path | None = None) -> BuildIdentity:
    """Freeze identity for this process. Safe to call from create_app only."""
    sha = _normalize_sha(os.environ.get(_ENV_SHA, ""))
    if not sha:
        sha = _read_git_sha(start) or "unknown"
    return BuildIdentity(product=PRODUCT_NAME, version=__version__, sha=sha)


def _normalize_sha(raw: str) -> str:
    text = (raw or "").strip()
    if text.lower() in ("", "unknown", "none", "null"):
        return ""
    if _SHA_RE.fullmatch(text):
        return text.lower()
    return ""


def _read_git_sha(start: Path | None) -> str:
    roots: list[Path] = []
    env_dir = (os.environ.get(_ENV_DIR) or "").strip()
    if env_dir:
        roots.append(Path(env_dir))
    if start is not None:
        roots.append(start)
    roots.append(Path.cwd())
    # Editable install: src/agent_bridge/build_identity.py → worktree root.
    roots.append(Path(__file__).resolve().parents[2])
    seen: set[Path] = set()
    for root in roots:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        sha = _sha_from_checkout(resolved)
        if sha:
            return sha
    return ""


def _sha_from_checkout(root: Path) -> str:
    git = root / ".git"
    try:
        if git.is_file():
            text = git.read_text(encoding="utf-8").strip()
            if not text.lower().startswith("gitdir:"):
                return ""
            target = text.split(":", 1)[1].strip()
            gitdir = Path(target) if Path(target).is_absolute() else root / target
        elif git.is_dir():
            gitdir = git
        else:
            return ""
        return _sha_from_gitdir(gitdir.resolve())
    except (OSError, IndexError, UnicodeDecodeError):
        return ""


def _sha_from_gitdir(gitdir: Path) -> str:
    head = (gitdir / "HEAD").read_text(encoding="utf-8").strip()
    if not head.startswith("ref:"):
        return _normalize_sha(head.split()[0] if head else "")
    ref = head.split(":", 1)[1].strip()
    search_dirs = [gitdir]
    common = gitdir / "commondir"
    if common.is_file():
        common_path = (gitdir / common.read_text(encoding="utf-8").strip()).resolve()
        search_dirs.append(common_path)
    for base in search_dirs:
        ref_file = base / ref
        if ref_file.is_file():
            return _normalize_sha(ref_file.read_text(encoding="utf-8").split()[0])
        packed = base / "packed-refs"
        sha = _sha_from_packed(packed, ref)
        if sha:
            return sha
    return ""


def _sha_from_packed(packed: Path, ref: str) -> str:
    if not packed.is_file():
        return ""
    try:
        lines = packed.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    for line in lines:
        if not line or line[0] in "#^":
            continue
        if " " not in line:
            continue
        sha, name = line.split(" ", 1)
        if name.strip() == ref:
            return _normalize_sha(sha)
    return ""
