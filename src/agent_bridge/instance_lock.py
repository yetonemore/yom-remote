"""One bridge process per data directory.

An exclusive lock on ``data/.bridge.lock`` is held for the life of the
process and dropped by the OS when the process dies. Startup sweep relies
on this: a second process must fail before it can seal a live peer's turns.

``fcntl.flock`` on POSIX. Windows uses ``msvcrt.locking`` when
``_windows_lock_required()`` is true (``os.name == "nt"``, the same
branch the rest of the bridge uses). If ``msvcrt`` cannot be imported,
startup raises ``BridgeAlreadyRunning`` and does not continue without a lock.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

_GUARD = threading.Lock()
# Open file objects, keyed by resolved data dir. Closing them would drop
# the lock, so they stay referenced until the process exits.
_HELD: dict[str, object] = {}


class BridgeAlreadyRunning(RuntimeError):
    """This process must not start against this data directory.

    Another live process already holds the lock, or Windows could not
    import ``msvcrt`` and so cannot take the lock. Callers stop before
    the startup sweep.
    """


def acquire_data_dir_lock(data_dir: str) -> None:
    """Hold ``data/.bridge.lock`` for this process.

    A second call for the same directory in this process is a no-op.
    A second process fails fast with ``BridgeAlreadyRunning``.
    """
    if not data_dir or not str(data_dir).strip():
        raise ValueError("data_dir is required")
    key = str(Path(data_dir).expanduser().resolve())
    with _GUARD:
        if key in _HELD:
            return
        path = Path(key) / ".bridge.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "a+b")
        try:
            _lock_handle(fh)
        except BlockingIOError as exc:
            fh.close()
            raise BridgeAlreadyRunning(
                "Another Agent-Bridge process already owns this data dir "
                f"({key}). Lock: {path}. Refusing to start."
            ) from exc
        except Exception:
            fh.close()
            raise
        _HELD[key] = fh


def _windows_lock_required() -> bool:
    """True on Windows. Tests replace this instead of changing ``os.name``.

    Setting ``os.name`` to ``nt`` on Linux makes ``pathlib`` build a
    ``WindowsPath``, which raises ``NotImplementedError`` and crashes pytest.
    """
    return os.name == "nt"


def _lock_handle(fh) -> None:
    if _windows_lock_required():
        try:
            import msvcrt
        except ImportError as exc:
            # Fail closed. Continuing without a lock lets a second bridge
            # run the startup sweep and seal a live peer's open receipts.
            raise BridgeAlreadyRunning(
                "Windows data-dir lock requires msvcrt, which could not be "
                "imported. Refusing to start. Without this lock a second "
                "bridge could seal a live peer's open receipts. Use standard "
                "CPython, where msvcrt is a built-in module."
            ) from exc
        fh.seek(0, os.SEEK_END)
        if fh.tell() < 1:
            fh.write(b"\0")
            fh.flush()
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            # Lock conflict: EACCES / EDEADLK, or WinError 33 (lock violation).
            winerror = getattr(exc, "winerror", None)
            if exc.errno in (13, 16, 36) or winerror in (33, 36):
                raise BlockingIOError(
                    exc.errno or 11, "data dir lock held"
                ) from exc
            raise
        return
    import fcntl

    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
