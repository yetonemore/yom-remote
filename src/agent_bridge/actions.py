"""Predefined actions runner (BL-050, Red Lines v2, AB-D28a).

Actions are defined in config.yaml by the operator. Each action has a fixed
argv — zero user-supplied arguments, no shell interpolation. Every invocation
runs as a subprocess, is audit-logged to the store, and the result is
returned to the caller (web UI or machine-api).

This module is the first consumer of the machine-api seam. It is optional
and liftable — the OSS core works fine with zero actions configured.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

from agent_bridge.models import ActionDef
from agent_bridge.store import ConversationStore
from agent_bridge.execution_host import ExecutionHostError, ProcessHost

log = logging.getLogger("agent_bridge.actions")


class ActionResult:
    """Outcome of one predefined-action invocation."""

    def __init__(
        self,
        action_id: str,
        ok: bool,
        exit_code: int | None,
        output: str,
        duration_s: float,
    ):
        self.action_id = action_id
        self.ok = ok
        self.exit_code = exit_code
        self.output = output
        self.duration_s = duration_s

    def to_dict(self) -> dict:
        return {
            "action_id": self.action_id,
            "ok": self.ok,
            "exit_code": self.exit_code,
            "output": self.output,
            "duration_s": round(self.duration_s, 2),
        }


class ActionRunner:
    """Execute predefined actions and audit-log every invocation.

    The runner enforces the Red Lines v2 constraints:
    - command comes from config.yaml only (never from user input)
    - no shell=True — subprocess.exec with explicit argv
    - stdin is DEVNULL — no interactive input channel
    - every invocation is logged regardless of outcome
    - P1-5: per-action locks prevent concurrent runs of the same action
    """

    def __init__(self, store: ConversationStore):
        self.store = store
        # P1-5: per-action locks to serialize runs (like per-conv locks in service)
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, action_id: str) -> asyncio.Lock:
        """Get or create a lock for the given action_id."""
        if action_id not in self._locks:
            self._locks[action_id] = asyncio.Lock()
        return self._locks[action_id]

    async def run(self, action: ActionDef) -> ActionResult:
        """Execute one predefined action, audit-log, return the result."""
        # P1-5: serialize runs of the same action (prevent concurrent "Update now" taps)
        lock = self._get_lock(action.id)
        async with lock:
            return await self._run_locked(action)

    async def _run_locked(self, action: ActionDef) -> ActionResult:
        """Internal: execute one action under the per-action lock."""
        started = time.monotonic()
        try:
            try:
                handle = await ProcessHost().spawn(
                    list(action.command),
                    stdin=asyncio.subprocess.DEVNULL,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    resolve=False,
                )
            except ExecutionHostError as exc:
                result = ActionResult(
                    action_id=action.id,
                    ok=False,
                    exit_code=None,
                    output=str(exc),
                    duration_s=0.0,
                )
                await self._log(result)
                return result
            proc = handle.proc
            try:
                stdout, _ = await asyncio.wait_for(
                    proc.communicate(), timeout=action.timeout
                )
            except asyncio.TimeoutError:
                # P1-4: use tree-kill to prevent orphaned children (BL-026/AB-D23)
                handle.terminate_tree()
                with _suppress_kill:
                    await asyncio.wait_for(proc.wait(), timeout=5)
                result = ActionResult(
                    action_id=action.id,
                    ok=False,
                    exit_code=None,
                    output=f"action timed out after {action.timeout:.0f}s",
                    duration_s=time.monotonic() - started,
                )
                await self._log(result)
                return result

            with contextlib.suppress(Exception):
                handle.reap_on_completion()
            output = stdout.decode("utf-8", errors="replace").strip()
            ok = proc.returncode == 0
            result = ActionResult(
                action_id=action.id,
                ok=ok,
                exit_code=proc.returncode,
                output=output[:4000],
                duration_s=time.monotonic() - started,
            )
        except OSError as exc:
            result = ActionResult(
                action_id=action.id,
                ok=False,
                exit_code=None,
                output=f"failed to start: {exc}",
                duration_s=time.monotonic() - started,
            )

        await self._log(result)
        log.info(
            "action %s: ok=%s exit=%s dur=%.1fs",
            action.id, result.ok, result.exit_code, result.duration_s,
        )
        return result

    async def _log(self, result: ActionResult) -> None:
        try:
            await self.store.log_action(
                result.action_id, result.ok, result.exit_code,
                result.output, result.duration_s,
            )
        except Exception:  # noqa: BLE001 — audit log must never break the flow
            log.exception("audit log write failed for action %s", result.action_id)


_suppress_kill = contextlib.suppress(asyncio.TimeoutError, OSError)
