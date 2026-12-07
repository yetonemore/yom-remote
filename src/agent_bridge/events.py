"""Turn event bus — per-conversation pub/sub for SSE streaming (BL-032).

Warm sessions (stream-json / ACP) produce reply text incrementally. The bus
fans those chunks out to any connected SSE listeners so the phone UI can
render a live typing bubble. Headless turns produce no chunks — the poll
remains their only delivery path.

Design constraints:
* Zero external deps (asyncio.Queue only).
* Non-blocking publish: a slow/dead subscriber never stalls the turn.
* Subscriber cap per conversation (phone + one spare tab at most).
* The final message ALWAYS lands in SQLite regardless of SSE state — the
  poll picks it up on the next tick if the stream was missed.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger("agent_bridge.events")

# Max concurrent SSE listeners per conversation. A phone + a desktop tab
# is the realistic ceiling; anything more is a leaked EventSource.
_MAX_SUBSCRIBERS = 4


class TurnEventBus:
    """Lightweight per-conversation event fan-out.

    Events are dicts: {"type": "chunk"|"done"|"error", "data": str}.
    Subscribers get an asyncio.Queue; publish puts non-blocking (drops
    events for full queues rather than stalling the turn).
    """

    def __init__(self) -> None:
        self._subs: dict[str, list[asyncio.Queue]] = {}

    def subscribe(self, conv_id: str) -> asyncio.Queue | None:
        """Register a listener. Returns None when the cap is reached."""
        queues = self._subs.setdefault(conv_id, [])
        if len(queues) >= _MAX_SUBSCRIBERS:
            return None
        q: asyncio.Queue = asyncio.Queue(maxsize=256)
        queues.append(q)
        return q

    def unsubscribe(self, conv_id: str, q: asyncio.Queue) -> None:
        queues = self._subs.get(conv_id)
        if queues is None:
            return
        try:
            queues.remove(q)
        except ValueError:
            pass
        if not queues:
            self._subs.pop(conv_id, None)

    def publish(self, conv_id: str, event_type: str, data: Any = "") -> None:
        """Fan out an event to all subscribers. Never raises."""
        queues = self._subs.get(conv_id)
        if not queues:
            return
        event = {"type": event_type, "data": data}
        for q in list(queues):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                # Subscriber is too slow — drop the event. The final
                # message still lands in SQLite; the poll is the safety net.
                pass

    def has_subscribers(self, conv_id: str) -> bool:
        return bool(self._subs.get(conv_id))
