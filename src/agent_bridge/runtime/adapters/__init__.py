"""Surface adapters: structured wire → normalized RuntimeEvent kinds."""

from agent_bridge.runtime.adapters.acp import ingest_acp_message
from agent_bridge.runtime.adapters.agy import ingest_agy_event
from agent_bridge.runtime.adapters.codex import ingest_codex_event
from agent_bridge.runtime.adapters.stream_json import ingest_stream_json_event

__all__ = [
    "ingest_acp_message",
    "ingest_agy_event",
    "ingest_codex_event",
    "ingest_stream_json_event",
]
