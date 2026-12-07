"""Explicit orphan stop by pid + creation time. Win32 is a fake k32.

Default is the current behavior: do not kill children when the host dies.
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE stays unset.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes

from agent_bridge.config import BridgeConfig
from agent_bridge.execution_host import KILL_ON_JOB_CLOSE
from agent_bridge.orphan_stop import stop_orphan_child
from agent_bridge.reaper import REAP_MIN_AGE_S


class _FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]


class FakeK32:
    def __init__(self, creation: int, *, alive: bool = True):
        self.creation = int(creation)
        self.alive = alive
        self.terminated: list[int] = []
        self.opens = 0

    def OpenProcess(self, access, inherit, pid):
        self.opens += 1
        if not self.alive:
            return 0
        return int(pid)

    def GetProcessTimes(self, handle, created, exited, kernel, user):
        obj = getattr(created, "_obj", created)
        obj.dwLowDateTime = self.creation & 0xFFFFFFFF
        obj.dwHighDateTime = (self.creation >> 32) & 0xFFFFFFFF
        return 1

    def TerminateProcess(self, handle, code):
        self.terminated.append(int(handle))
        return 1

    def CloseHandle(self, handle):
        return 1


def test_config_flag_defaults_off():
    assert BridgeConfig().orphan_child_stop is False
    assert KILL_ON_JOB_CLOSE is False


def test_stop_disabled_does_not_call_win32():
    k32 = FakeK32(100)
    result = stop_orphan_child(
        4242, "100", enabled=False, age_s=REAP_MIN_AGE_S + 5, k32=k32,
    )
    assert result == "disabled"
    assert k32.terminated == []
    assert k32.opens == 0


def test_stop_inside_min_age_does_not_terminate():
    k32 = FakeK32(100)
    result = stop_orphan_child(
        4242, "100", enabled=True, age_s=REAP_MIN_AGE_S - 1,
        min_age_s=REAP_MIN_AGE_S, k32=k32,
    )
    assert result == "too_young"
    assert k32.terminated == []
    assert k32.opens == 0


def test_stop_creation_mismatch_does_not_terminate():
    k32 = FakeK32(999)
    result = stop_orphan_child(
        4242, "100", enabled=True, age_s=REAP_MIN_AGE_S + 5, k32=k32,
    )
    assert result == "creation_mismatch"
    assert k32.terminated == []


def test_stop_matching_creation_terminates_once():
    k32 = FakeK32(100)
    result = stop_orphan_child(
        4242, "100", enabled=True, age_s=REAP_MIN_AGE_S, k32=k32,
    )
    assert result == "stopped"
    assert k32.terminated == [4242]


class _HoldK32(FakeK32):
    """One handle must stay open from the creation query through terminate."""

    def __init__(self, creation: int):
        super().__init__(creation)
        self.live: set[int] = set()
        self.queried: list[int] = []
        self.access = None

    def OpenProcess(self, access, inherit, pid):
        self.access = access
        self.opens += 1
        if not self.alive:
            return 0
        handle = int(pid)
        self.live.add(handle)
        return handle

    def GetProcessTimes(self, handle, created, exited, kernel, user):
        if handle not in self.live:
            raise AssertionError("queried a closed handle")
        self.queried.append(handle)
        return super().GetProcessTimes(handle, created, exited, kernel, user)

    def TerminateProcess(self, handle, code):
        if handle not in self.live:
            raise AssertionError("terminated a closed handle")
        if not self.queried or self.queried[-1] != handle:
            raise AssertionError("terminate handle is not the query handle")
        self.terminated.append(int(handle))
        return 1

    def CloseHandle(self, handle):
        self.live.discard(handle)
        return 1


def test_stop_holds_one_handle_for_query_and_terminate():
    k32 = _HoldK32(100)
    result = stop_orphan_child(
        4242, "100", enabled=True, age_s=REAP_MIN_AGE_S, k32=k32,
    )
    assert result == "stopped"
    assert k32.opens == 1
    assert k32.queried == [4242]
    assert k32.terminated == [4242]
    assert k32.live == set()
    assert k32.access & 0x1001 == 0x1001


def test_stop_refuses_own_pid_and_parent():
    import os

    k32 = _HoldK32(100)
    own = stop_orphan_child(
        os.getpid(), "100", enabled=True, age_s=REAP_MIN_AGE_S + 5, k32=k32,
    )
    assert own == "own_process"
    parent_pid = os.getppid()
    if parent_pid > 0 and parent_pid != os.getpid():
        parent = stop_orphan_child(
            parent_pid, "100", enabled=True, age_s=REAP_MIN_AGE_S + 5, k32=k32,
        )
        assert parent == "own_process"
    assert k32.opens == 0
    assert k32.terminated == []


def test_proc_start_compare_does_not_report_too_young():
    """A /proc starttime is not a FILETIME. Compare it, and do not kill."""
    from agent_bridge.runtime.identity import parse_proc_stat_start

    stat = "42 (we)ird) name) R 1 1 1 0 -1 4194304 1 2 3 4 5 6 7 8 20 0 1 0 999888 100 200"
    token = parse_proc_stat_start(stat)
    assert token == "999888"
    k32 = _HoldK32(100)

    mismatch = stop_orphan_child(
        50, "1", enabled=True, age_s=None, k32=k32,
        read_proc=lambda pid: parse_proc_stat_start(stat),
    )
    assert mismatch == "creation_mismatch"
    assert mismatch != "too_young"

    matched = stop_orphan_child(
        50, token, enabled=True, age_s=1, k32=k32,
        read_proc=lambda pid: token,
    )
    assert matched == "not_filetime"
    assert matched != "too_young"

    def _missing(_pid):
        raise OSError("no proc")

    missing = stop_orphan_child(
        50, token, enabled=True, age_s=None, k32=k32, read_proc=_missing,
    )
    assert missing == "proc_unavailable"
    assert k32.opens == 0
    assert k32.terminated == []


async def test_empty_pid_start_is_not_our_orphan(monkeypatch):
    monkeypatch.setattr("agent_bridge.store._pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "agent_bridge.runtime.identity.pid_start_identity",
        lambda pid, k32=None: "live-token",
    )
    from agent_bridge.orphan_watch import confirm_live_orphans

    class _Snap:
        pid = 4242
        pid_start = ""

    class _Store:
        def __init__(self):
            self.flags = []

        async def get_runtime_run(self, run_id):
            return _Snap()

        async def set_orphan_possible(self, run_id, value):
            self.flags.append((run_id, value))

    store = _Store()
    found = await confirm_live_orphans(store, ["run-1"])
    assert found == []
    assert store.flags == [("run-1", False)]


async def test_matching_pid_start_is_still_confirmed(monkeypatch):
    monkeypatch.setattr("agent_bridge.store._pid_alive", lambda pid: True)
    monkeypatch.setattr(
        "agent_bridge.runtime.identity.pid_start_identity",
        lambda pid, k32=None: "live-token",
    )
    from agent_bridge.orphan_watch import confirm_live_orphans

    class _Snap:
        pid = 4242
        pid_start = "live-token"

    class _Store:
        def __init__(self):
            self.flags = []

        async def get_runtime_run(self, run_id):
            return _Snap()

        async def set_orphan_possible(self, run_id, value):
            self.flags.append((run_id, value))

    store = _Store()
    found = await confirm_live_orphans(store, ["run-1"])
    assert found == ["run-1"]
    assert store.flags == [("run-1", True)]
