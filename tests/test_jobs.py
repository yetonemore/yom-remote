"""Detached long-run jobs — store + template runner."""

from __future__ import annotations

import asyncio
import sys

import pytest

from agent_bridge.config import BridgeConfig
from agent_bridge.jobs import JobRunner
from agent_bridge.models import JobDef
from agent_bridge.store import ConversationStore


@pytest.mark.asyncio
async def test_create_and_get_job(store):
    job = await store.create_job(
        agent_id="grok",
        title="Overnight audit",
        conversation_id="conv1",
    )
    assert job.id
    assert job.status == "queued"
    assert job.heartbeat_at
    got = await store.get_job(job.id)
    assert got is not None
    assert got.title == "Overnight audit"
    assert got.agent_id == "grok"
    assert got.conversation_id == "conv1"


@pytest.mark.asyncio
async def test_heartbeat_updates_progress(store):
    job = await store.create_job(agent_id="claude", title="Build")
    ok = await store.heartbeat_job(job.id, progress="step 2/5 compiling", status="running")
    assert ok
    got = await store.get_job(job.id)
    assert got is not None
    assert got.status == "running"
    assert "compiling" in got.progress
    assert got.heartbeat_at >= job.heartbeat_at


@pytest.mark.asyncio
async def test_finish_and_list(store):
    a = await store.create_job(agent_id="grok", title="A")
    b = await store.create_job(agent_id="grok", title="B")
    await store.finish_job(a.id, ok=True, progress="done")
    await store.finish_job(b.id, ok=False, error="tool failed")
    all_jobs = await store.list_jobs(limit=10)
    assert len(all_jobs) >= 2
    failed = await store.list_jobs(status="failed")
    assert any(j.id == b.id for j in failed)
    succeeded = await store.list_jobs(status="succeeded")
    assert any(j.id == a.id for j in succeeded)


@pytest.mark.asyncio
async def test_cancel_job(store):
    job = await store.create_job(agent_id="grok", title="Stop me")
    await store.heartbeat_job(job.id, status="running")
    assert await store.cancel_job(job.id)
    got = await store.get_job(job.id)
    assert got is not None
    assert got.status == "cancelled"


@pytest.mark.asyncio
async def test_unknown_job_ops(store):
    assert await store.get_job("nope") is None
    assert await store.heartbeat_job("nope", progress="x") is False
    assert await store.finish_job("nope", ok=True) is False
    assert await store.cancel_job("nope") is False


def _runner(tmp_path, command: list[str], **kw) -> tuple[JobRunner, ConversationStore]:
    store = ConversationStore(str(tmp_path / "j.db"))

    async def _setup():
        await store.init()

    # sync helper used only after await store.init in each test
    cfg = BridgeConfig(
        provider_mode="mock",
        auth_token="t",
        data_dir=str(tmp_path / "data"),
        jobs=[
            JobDef(
                id="t1",
                label="Test job",
                command=command,
                timeout=float(kw.get("timeout", 30)),
                idle_timeout=float(kw.get("idle_timeout", 10)),
            )
        ],
    )
    return JobRunner(cfg, store), store


@pytest.mark.asyncio
async def test_runner_starts_and_succeeds(tmp_path):
    runner, store = _runner(
        tmp_path,
        [sys.executable, "-c", "print('hello-job'); print('done')"],
    )
    await store.init()
    try:
        job = await runner.start("t1", title="Echo")
        assert job.status == "queued"
        # Wait for background task
        for _ in range(100):
            got = await store.get_job(job.id)
            if got and got.status in ("succeeded", "failed", "cancelled"):
                break
            await asyncio.sleep(0.05)
        got = await store.get_job(job.id)
        assert got is not None
        assert got.status == "succeeded"
        assert got.template_id == "t1"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_runner_unknown_template(tmp_path):
    runner, store = _runner(tmp_path, [sys.executable, "-c", "pass"])
    await store.init()
    try:
        with pytest.raises(ValueError, match="Unknown job template"):
            await runner.start("no-such")
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_runner_cancel_mid_run(tmp_path):
    runner, store = _runner(
        tmp_path,
        [sys.executable, "-c", "import time; time.sleep(30)"],
        timeout=60,
        idle_timeout=60,
    )
    await store.init()
    try:
        job = await runner.start("t1")
        # Let process actually start
        for _ in range(50):
            if runner.is_running(job.id):
                break
            await asyncio.sleep(0.05)
        assert await runner.cancel(job.id)
        for _ in range(50):
            got = await store.get_job(job.id)
            if got and got.status == "cancelled":
                break
            await asyncio.sleep(0.05)
        got = await store.get_job(job.id)
        assert got is not None
        assert got.status == "cancelled"
    finally:
        await store.close()


@pytest.mark.asyncio
async def test_api_jobs_flow(tmp_path):
    from fastapi.testclient import TestClient
    from agent_bridge.web.app import create_app
    from agent_bridge.models import AgentProfile

    cfg = BridgeConfig(
        provider_mode="mock",
        auth_token="test-token",
        data_dir=str(tmp_path / "data"),
        agents=[
            AgentProfile(id="grok", label="Grok", kind="mock"),
        ],
        jobs=[
            JobDef(
                id="echo",
                label="Echo",
                command=[sys.executable, "-c", "print('api-job-ok')"],
                timeout=30,
                idle_timeout=15,
            )
        ],
    )
    with TestClient(create_app(cfg)) as client:
        assert client.post("/auth", data={"token": "test-token"}).status_code in (200, 303)
        templates = client.get("/api/v1/jobs/templates").json()
        assert any(t["id"] == "echo" for t in templates)
        r = client.post("/api/v1/jobs", json={"template_id": "echo", "title": "API run"})
        assert r.status_code == 201
        job = r.json()
        job_id = job["id"]
        for _ in range(100):
            body = client.get(f"/api/v1/jobs/{job_id}").json()
            if body["status"] in ("succeeded", "failed", "cancelled"):
                break
            time_mod = __import__("time")
            time_mod.sleep(0.05)
        body = client.get(f"/api/v1/jobs/{job_id}").json()
        assert body["status"] == "succeeded"
        listed = client.get("/api/v1/jobs").json()
        assert any(j["id"] == job_id for j in listed)


def test_home_settings_shows_long_jobs_section(tmp_path):
    """Phone Settings includes Long jobs when templates are configured."""
    from fastapi.testclient import TestClient
    from agent_bridge.web.app import create_app
    from agent_bridge.models import AgentProfile

    cfg = BridgeConfig(
        provider_mode="mock",
        auth_token="test-token",
        data_dir=str(tmp_path / "data"),
        agents=[AgentProfile(id="grok", label="Grok", kind="mock")],
        jobs=[
            JobDef(
                id="echo",
                label="Echo job",
                command=[sys.executable, "-c", "print('ui')"],
            )
        ],
    )
    with TestClient(create_app(cfg)) as client:
        assert client.post("/auth", data={"token": "test-token"}).status_code in (200, 303)
        html = client.get("/").text
        assert "Long jobs" in html
        assert "Echo job" in html
        assert "startJob" in html
        assert "refreshJobs" in html
