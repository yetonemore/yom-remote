"""Real-process Windows fallback cancellation must report live orphans."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(os.name != "nt", reason="Windows process-tree regression")
def test_nojob_stop_never_reports_clean_with_live_orphan():
    probe = Path(__file__).with_name("nojob_probe.py")
    completed = subprocess.run(
        [sys.executable, str(probe), str(REPO)],
        cwd=str(probe.parent), capture_output=True, text=True,
        timeout=180, check=False,
    )
    assert completed.returncode == 0, completed.stderr[-2000:]
    lines = [line for line in completed.stdout.splitlines() if line.strip()]
    assert lines, completed.stdout
    summary = json.loads(lines[0])
    assert summary.get("violations") == 0, completed.stdout[-4000:]
    assert summary.get("cleanup_all_ok") is True
    assert summary.get("runs") == 22
