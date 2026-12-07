"""Report a still-living child after restart. Do not adopt it and do not kill it.

Startup already marks open runs interrupted. This pass checks the stored pid
against the process creation token. A match stays ``orphan_possible`` with
that pid. A dead pid, or a live pid whose creation time differs (pid reuse),
is not reported as our orphan.
"""

from __future__ import annotations


async def confirm_live_orphans(store, run_ids: list[str]) -> list[str]:
    """Return run ids whose stored child is still the same process."""
    from agent_bridge.runtime.identity import pid_start_identity
    from agent_bridge.store import _pid_alive

    confirmed: list[str] = []
    for run_id in run_ids:
        snap = await store.get_runtime_run(run_id)
        if snap is None or not snap.pid:
            continue
        pid = int(snap.pid)
        if not _pid_alive(pid):
            await store.set_orphan_possible(run_id, False)
            continue
        stored = str(snap.pid_start or "").strip()
        if not stored:
            # No creation token: a live pid may already have been reused.
            await store.set_orphan_possible(run_id, False)
            continue
        token = pid_start_identity(pid) or ""
        if token != stored:
            await store.set_orphan_possible(run_id, False)
            continue
        await store.set_orphan_possible(run_id, True)
        confirmed.append(run_id)
    return confirmed
