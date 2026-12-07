"""Normalized runtime event."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from agent_bridge.runtime.types import EventKind


@dataclass
class RuntimeEvent:
    run_id: str
    generation: int
    seq: int
    ts: str
    kind: EventKind
    summary: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    ephemeral: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "generation": self.generation,
            "seq": self.seq,
            "ts": self.ts,
            "kind": self.kind.value,
            "summary": self.summary,
            "payload": self.payload,
        }
