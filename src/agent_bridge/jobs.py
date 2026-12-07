"""Detached long-run jobs — fixed-template subprocesses (not chat turns).

Operator defines job templates in config.yaml (same Red Line family as
predefined actions): fixed argv, no shell, no user-supplied command strings.
The phone (or API) starts a template, gets a job id, and can poll progress
while the process runs in the background — hours-scale work without holding
an HTMX chat turn open.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from pathlib import Path

from agent_bridge import procs
from agent_bridge.config import BridgeConfig
from agent_bridge.execution_host import ExecutionHostError, ProcessHandle, ProcessHost
from agent_bridge.models import Job, JobDef
from agent_bridge.store import ConversationStore

log = logging.getLogger("agent_bridge.jobs")


class JobRunner:
    """Start / track / cancel detached jobs from config templates only."""

    def __init__(self, config: BridgeConfig, store: ConversationStore):
        self.config = config
        self.store = store
        self._tasks: dict[str, asyncio.Task] = {}
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._handles: dict[str, ProcessHandle] = {}
        self._cancel: set[str] = set()
        self._host = ProcessHost()

    def list_templates(self) -> list[JobDef]:
        return list(self.config.jobs)

    async def start(
        self,
        template_id: str,
        conversation_id: str = "",
        title: str = "",
    ) -> Job:
        """Queue a job and spawn its process in the background."""
        template = self.config.job(template_id)
        if template is None:
            raise ValueError(f"Unknown job template: {template_id!r}")
        if not template.command:
            raise ValueError(f"Job template {template_id!r} has empty command")

        job = await self.store.create_job(
            agent_id=f"job:{template.id}",
            title=title.strip() or template.label,
            conversation_id=conversation_id,
            template_id=template.id,
        )
        task = asyncio.create_task(
            self._run(job.id, template),
            name=f"job-{job.id}",
        )
        self._tasks[job.id] = task
        task.add_done_callback(
            lambda t, jid=job.id: self._on_task_done(jid, t)
        )
        return job

    async def cancel(self, job_id: str) -> bool:
        """Request cancel + tree-kill. Store status becomes cancelled."""
        self._cancel.add(job_id)
        handle = self._handles.get(job_id)
        if handle is not None:
            handle.terminate_tree()
        else:
            proc = self._procs.get(job_id)
            if proc is not None:
                procs.kill_process_tree(proc)
        task = self._tasks.get(job_id)
        if task is not None and not task.done():
            task.cancel()
        return await self.store.cancel_job(job_id)

    def is_running(self, job_id: str) -> bool:
        task = self._tasks.get(job_id)
        return task is not None and not task.done()

    def _on_task_done(self, job_id: str, task: asyncio.Task) -> None:
        self._tasks.pop(job_id, None)
        self._procs.pop(job_id, None)
        self._handles.pop(job_id, None)
        self._cancel.discard(job_id)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("job %s task crashed: %s", job_id, exc)

    async def _run(self, job_id: str, template: JobDef) -> None:
        await self.store.heartbeat_job(
            job_id, progress="starting", status="running"
        )
        cwd = template.cwd or None
        if cwd and not Path(cwd).is_dir():
            await self.store.finish_job(
                job_id, ok=False, error=f"cwd does not exist: {cwd}"
            )
            return

        started = time.monotonic()
        wall = float(template.timeout or 3600)
        _idle = float(template.idle_timeout or 0)
        del _idle  # diagnostic only; silence must not kill the job
        try:
            handle = await self._host.spawn(
                list(template.command),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                cwd=cwd,
                resolve=False,
            )
        except ExecutionHostError as exc:
            await self.store.finish_job(
                job_id, ok=False, error=str(exc)
            )
            return

        proc = handle.proc
        self._procs[job_id] = proc
        self._handles[job_id] = handle
        last_activity = time.monotonic()
        last_heartbeat = last_activity
        tail: list[str] = []

        try:
            assert proc.stdout is not None
            while True:
                if job_id in self._cancel:
                    handle.terminate_tree()
                    await self.store.cancel_job(job_id)
                    return

                now = time.monotonic()
                if now - started >= wall:
                    handle.terminate_tree()
                    await self.store.finish_job(
                        job_id,
                        ok=False,
                        error=f"job wall timeout after {int(wall)}s",
                        progress="timed out",
                    )
                    return
                # P0: silence is never a stall/kill. idle is diagnostic only.

                # Heartbeat at least every 30s even without new lines so
                # external watchers know we are still attached.
                if now - last_heartbeat >= 30:
                    quiet = now - last_activity
                    note = tail[-1] if tail else "running"
                    if quiet > 45:
                        note = f"{note} · quiet {int(quiet)}s"
                    await self.store.heartbeat_job(
                        job_id,
                        progress=note[:500],
                        status="running",
                    )
                    last_heartbeat = now

                remaining_wall = wall - (now - started)
                wait = min(remaining_wall, 5.0)
                try:
                    line = await asyncio.wait_for(
                        proc.stdout.readline(),
                        timeout=max(0.1, wait),
                    )
                except asyncio.TimeoutError:
                    if proc.returncode is not None:
                        break
                    continue

                if not line:
                    break

                last_activity = time.monotonic()
                last_heartbeat = last_activity
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    # C7: sanitize before persistence — ANSI/secrets never
                    # reach the jobs table or the fleet UI.
                    from agent_bridge.runtime.sanitize import sanitize_line

                    clean = sanitize_line(text, max_len=500)
                    tail.append(clean[:200])
                    if len(tail) > 20:
                        tail = tail[-20:]
                    await self.store.heartbeat_job(
                        job_id, progress=clean, status="running"
                    )

            code = proc.returncode
            if code is None:
                # B1 parity: stdout EOF is not process exit. The wall still
                # governs — wait the remaining ceiling, then kill + classify.
                remaining = wall - (time.monotonic() - started)
                if remaining > 0:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(
                            proc.wait(), timeout=remaining
                        )
                code = proc.returncode
                if code is None:
                    handle.terminate_tree()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(proc.wait(), timeout=10)
                    await self.store.finish_job(
                        job_id,
                        ok=False,
                        error=f"job wall timeout after {int(wall)}s",
                        progress="timed out",
                    )
                    return

            if job_id in self._cancel:
                await self.store.cancel_job(job_id)
                return

            with contextlib.suppress(Exception):
                handle.reap_on_completion()

            if code == 0:
                await self.store.finish_job(
                    job_id,
                    ok=True,
                    progress=tail[-1] if tail else "done",
                )
            else:
                err = tail[-1] if tail else f"exit {code}"
                await self.store.finish_job(
                    job_id,
                    ok=False,
                    error=err[:1000],
                    progress=f"exit {code}",
                )
        except asyncio.CancelledError:
            handle.terminate_tree()
            await self.store.cancel_job(job_id)
            raise
        except Exception as exc:  # noqa: BLE001 — never leave a job hanging
            log.exception("job %s failed", job_id)
            handle.terminate_tree()
            await self.store.finish_job(
                job_id, ok=False, error=str(exc)[:1000]
            )
        finally:
            self._procs.pop(job_id, None)
            self._handles.pop(job_id, None)
