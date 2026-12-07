"""Telegram chat bot — private, chat-only bridge to local CLI agents.

Design (mirrors the Conference TelegramNudge philosophy, extended to two-way):
  * Long polling (getUpdates) — outbound HTTPS only, no inbound ports, no
    webhook, no public URL required. Free and firewall-friendly.
  * Hard allowlist: updates from chat ids not in BRIDGE_TG_ALLOWED_CHAT_IDS
    are dropped silently (logged). Empty allowlist = bot refuses to start.
  * Chat-only: text in → one headless CLI turn → text out. No shell, no
    file transfer, no inline keyboards.
  * stdlib urllib in a worker thread — no extra dependency.

Transport is injectable so tests never touch the network.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional, Protocol

from agent_bridge.config import BridgeConfig
from agent_bridge.models import Channel
from agent_bridge.service import ChatService
from agent_bridge.session_index import ExternalSession, list_external_sessions
from agent_bridge.web.markup import relative_time

log = logging.getLogger("agent_bridge.telegram")

# A failed getUpdates (DNS, 502) returns immediately. Without a pause the
# poll loop logs one line per spin — Workstation's serve log grew ~217k
# getaddrinfo lines that way. A healthy long-poll still waits in getUpdates.
POLL_BACKOFF_START_S = 1.0
POLL_BACKOFF_MAX_S = 60.0
POLL_LOG_INTERVAL_S = 60.0

_API = "https://api.telegram.org/bot{token}/{method}"
_MSG_LIMIT = 4096
_OFFSET_KEY = "tg_update_offset"  # persisted so restarts never re-run turns
_TYPING_INTERVAL = 4.0  # Telegram typing action fades after ~5 s

HELP_TEXT = (
    "Agent-Bridge — chat with your local CLI agents.\n"
    "\n"
    "/agents — list available agents\n"
    "/use <id> — switch agent (starts a new chat)\n"
    "/new — new chat with the current agent\n"
    "/sessions — list this agent's machine sessions (desktop CLI)\n"
    "/attach <n or sid prefix> — continue a machine session here\n"
    "/stop — cancel the turn that is currently running\n"
    "/status — current agent + conversation\n"
    "/help — this message\n"
    "\n"
    "Any other text goes to the active agent."
)


class Transport(Protocol):
    """Minimal Telegram Bot API surface used by the bot."""

    def get_updates(self, offset: int, timeout: int) -> list[dict]: ...
    def send_message(self, chat_id: int, text: str) -> bool: ...
    def send_chat_action(self, chat_id: int, action: str) -> bool: ...


class PollFailureNotice:
    """One getUpdates warning per interval while the same failure repeats."""

    def __init__(
        self,
        interval_s: float = POLL_LOG_INTERVAL_S,
        now: Callable[[], float] = time.monotonic,
    ):
        self.interval_s = interval_s
        self._now = now
        self._last_at: float | None = None
        self._last_text: str | None = None
        self._suppressed = 0

    def reset(self) -> None:
        self._last_text = None
        self._suppressed = 0

    def note(self, text: str) -> str | None:
        """Return a log line, or None when this repeat is inside the interval."""
        now = self._now()
        if (
            self._last_text == text
            and self._last_at is not None
            and (now - self._last_at) < self.interval_s
        ):
            self._suppressed += 1
            return None
        same = self._last_text == text
        suffix = (
            f" ({self._suppressed} similar suppressed)"
            if same and self._suppressed
            else ""
        )
        self._suppressed = 0
        self._last_text = text
        self._last_at = now
        return f"telegram getUpdates failed: {text}{suffix}"


class UrllibTransport:
    """Real transport — stdlib only, called from a worker thread."""

    def __init__(self, bot_token: str, request_timeout: float = 65.0):
        self.bot_token = bot_token
        self.request_timeout = request_timeout
        self._poll_error: str | None = None

    def take_poll_error(self) -> str | None:
        """Last getUpdates failure, if the most recent poll did not succeed."""
        err = self._poll_error
        self._poll_error = None
        return err

    def _call(self, method: str, params: dict[str, Any]) -> Optional[dict]:
        url = _API.format(token=self.bot_token, method=method)
        data = json.dumps(params).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, headers={"Content-Type": "application/json"}
        )
        try:
            with urllib.request.urlopen(req, timeout=self.request_timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as exc:  # network errors are expected; caller retries
            # getUpdates is the tight loop. The bot rate-limits that line.
            # sendMessage / sendChatAction stay one warning per call.
            if method == "getUpdates":
                self._poll_error = str(exc)
            else:
                log.warning("telegram %s failed: %s", method, exc)
            return None

    def get_updates(self, offset: int, timeout: int) -> list[dict]:
        self._poll_error = None
        payload = self._call(
            "getUpdates",
            {"offset": offset, "timeout": timeout, "allowed_updates": ["message"]},
        )
        if not payload or not payload.get("ok"):
            return []
        return payload.get("result", [])

    def send_message(self, chat_id: int, text: str) -> bool:
        payload = self._call("sendMessage", {"chat_id": chat_id, "text": text})
        return bool(payload and payload.get("ok"))

    def send_chat_action(self, chat_id: int, action: str) -> bool:
        payload = self._call(
            "sendChatAction", {"chat_id": chat_id, "action": action}
        )
        return bool(payload and payload.get("ok"))


def chunk_text(text: str, limit: int = _MSG_LIMIT) -> list[str]:
    """Split a reply into Telegram-sized chunks, preferring newline breaks.

    AB-34: fence-aware — never splits inside a ``` code block. When a fence
    would be broken, the chunk boundary moves to before the fence opens.
    """
    text = text.strip() or "(empty reply)"
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        # AB-34: if the cut lands inside an open code fence, back up to
        # before the fence started so the block stays whole.
        prefix = text[:cut]
        # Count fence markers: ``` at line start (after \n or at pos 0).
        fence_count = 0
        for line in prefix.split("\n"):
            if line.strip().startswith("```"):
                fence_count += 1
        if fence_count % 2 == 1:  # odd = inside an open fence
            # Find the last fence opener and back up to before it.
            lines = prefix.split("\n")
            for i in range(len(lines) - 1, -1, -1):
                if lines[i].strip().startswith("```"):
                    # Cut before this line.
                    new_cut = sum(len(l) + 1 for l in lines[:i])
                    if new_cut > 0:
                        new_cut -= 1  # don't include the trailing \n
                    # Only back up if it leaves a reasonable chunk.
                    if new_cut > limit // 4:
                        cut = new_cut
                    break
        # Safety: ensure forward progress.
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


class TelegramBot:
    def __init__(
        self,
        config: BridgeConfig,
        service: ChatService,
        transport: Optional[Transport] = None,
        poll_timeout: int = 50,
        session_adapters: Optional[dict] = None,
    ):
        self.config = config
        self.service = service
        self.transport = transport or UrllibTransport(config.tg_bot_token)
        self.poll_timeout = poll_timeout
        # Injectable machine-session adapters (BL-027) — tests point these at
        # tmp stores; None = real home-dir stores via default_adapters().
        self.session_adapters = session_adapters
        self._offset = 0
        self._stop = asyncio.Event()
        self._turn_tasks: set[asyncio.Task] = set()
        self._poll_backoff = POLL_BACKOFF_START_S
        self._poll_notice = PollFailureNotice()

    @property
    def configured(self) -> bool:
        return bool(self.config.tg_bot_token and self.config.tg_allowed_chat_ids)

    def stop(self) -> None:
        self._stop.set()

    async def run(self) -> None:
        """Poll until stop() is called. Raises if the bot is not configured."""
        if not self.config.tg_bot_token:
            raise RuntimeError("BRIDGE_TG_BOT_TOKEN not set")
        if not self.config.tg_allowed_chat_ids:
            raise RuntimeError(
                "BRIDGE_TG_ALLOWED_CHAT_IDS is empty — refusing to run an open bot"
            )
        await self._load_offset()
        log.info(
            "telegram bot polling (allowlist: %s, offset: %s)",
            self.config.tg_allowed_chat_ids, self._offset,
        )
        while not self._stop.is_set():
            updates = await asyncio.to_thread(
                self.transport.get_updates, self._offset, self.poll_timeout
            )
            take_poll_error = getattr(self.transport, "take_poll_error", None)
            poll_error = take_poll_error() if callable(take_poll_error) else None
            if poll_error and not updates:
                line = self._poll_notice.note(poll_error)
                if line:
                    log.warning("%s", line)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=self._poll_backoff)
                except asyncio.TimeoutError:
                    pass
                self._poll_backoff = min(self._poll_backoff * 2, POLL_BACKOFF_MAX_S)
                continue
            self._poll_backoff = POLL_BACKOFF_START_S
            self._poll_notice.reset()
            for update in updates:
                self._offset = max(self._offset, update.get("update_id", 0) + 1)
                try:
                    await self.handle_update(update)
                except Exception:
                    log.exception("failed to handle update %s", update.get("update_id"))
                # Per-update checkpoint (AB-4): a crash mid-batch must never
                # redeliver an already-dispatched update — chat turns run in
                # the background, so a redelivery would double-run the CLI.
                await self._save_offset()
        await self.wait_idle()

    async def process_updates_once(self) -> int:
        """One poll cycle (used by tests). Returns number of updates handled."""
        await self._load_offset()
        updates = await asyncio.to_thread(
            self.transport.get_updates, self._offset, 0
        )
        for update in updates:
            self._offset = max(self._offset, update.get("update_id", 0) + 1)
            await self.handle_update(update)
            # Per-update checkpoint (AB-4) — same rule as the live loop.
            await self._save_offset()
        await self.wait_idle()
        return len(updates)

    async def wait_idle(self) -> None:
        """Wait for all in-flight chat turns (tests + graceful shutdown)."""
        while self._turn_tasks:
            await asyncio.gather(*list(self._turn_tasks), return_exceptions=True)

    # -- offset durability (C4) ----------------------------------------

    async def _load_offset(self) -> None:
        raw = await self.service.store.get_state(_OFFSET_KEY)
        if raw is not None:
            try:
                self._offset = max(self._offset, int(raw))
            except ValueError:
                log.warning("ignoring corrupt %s value: %r", _OFFSET_KEY, raw)

    async def _save_offset(self) -> None:
        await self.service.store.set_state(_OFFSET_KEY, str(self._offset))

    # -- update handling ----------------------------------------------

    async def handle_update(self, update: dict) -> None:
        message = update.get("message") or {}
        chat = message.get("chat") or {}
        chat_id = chat.get("id")
        text = (message.get("text") or "").strip()
        if chat_id is None or not text:
            return

        if chat_id not in self.config.tg_allowed_chat_ids:
            log.warning("dropped message from non-allowlisted chat %s", chat_id)
            return

        if text.startswith("/"):
            await self._handle_command(chat_id, text)
        else:
            # Chat turns can run for minutes; keep the poll loop free so
            # commands like /stop still work while the agent is busy. The
            # per-conversation lock in ChatService keeps turns serialized.
            task = asyncio.create_task(self._run_chat_turn(chat_id, text))
            self._turn_tasks.add(task)
            task.add_done_callback(self._turn_tasks.discard)

    async def _run_chat_turn(self, chat_id: int, text: str) -> None:
        try:
            await self._handle_chat(chat_id, text)
        except Exception:
            log.exception("chat turn failed for chat %s", chat_id)

    async def _handle_command(self, chat_id: int, text: str) -> None:
        parts = text.split(maxsplit=1)
        cmd = parts[0].lower().split("@")[0]
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/start", "/help"):
            await self._send(chat_id, HELP_TEXT)
        elif cmd == "/agents":
            lines = [
                f"{a.id} — {a.label}"
                + ("" if self.service.runner.available(a) else " (CLI not found)")
                for a in self.config.enabled_agents()
            ]
            await self._send(chat_id, "Agents:\n" + "\n".join(lines))
        elif cmd == "/use":
            if not arg or self.config.agent(arg) is None:
                ids = ", ".join(a.id for a in self.config.enabled_agents())
                await self._send(chat_id, f"Usage: /use <agent id>. Available: {ids}")
                return
            await self._drop_previous(chat_id)
            conv = await self.service.start_conversation(
                arg, Channel.TELEGRAM.value, title=f"tg:{chat_id}"
            )
            await self.service.store.set_tg_state(chat_id, arg, conv.id)
            await self._send(chat_id, f"Switched to {arg}. New chat {conv.id}.")
        elif cmd == "/new":
            state = await self.service.store.get_tg_state(chat_id)
            agent_id = state[0] if state else self._default_agent_id()
            if agent_id is None:
                await self._send(chat_id, "No agents configured.")
                return
            await self._drop_previous(chat_id)
            conv = await self.service.start_conversation(
                agent_id, Channel.TELEGRAM.value, title=f"tg:{chat_id}"
            )
            await self.service.store.set_tg_state(chat_id, agent_id, conv.id)
            await self._send(chat_id, f"New chat {conv.id} with {agent_id}.")
        elif cmd == "/sessions":
            await self._cmd_sessions(chat_id)
        elif cmd == "/attach":
            await self._cmd_attach(chat_id, arg)
        elif cmd == "/stop":
            state = await self.service.store.get_tg_state(chat_id)
            if state is None:
                await self._send(chat_id, "No active chat.")
                return
            cancelled = await self.service.cancel(state[1])
            await self._send(
                chat_id,
                "Cancelled the running turn." if cancelled
                else "Nothing is running right now.",
            )
        elif cmd == "/status":
            state = await self.service.store.get_tg_state(chat_id)
            if state:
                profile = self.config.agent(state[0])
                warm_cfg = bool(profile and profile.warm)
                warm_now = self.service.is_warm(state[1])
                await self._send(
                    chat_id,
                    f"Agent: {state[0]}\nConversation: {state[1]}\n"
                    f"Warm chat: {'on' if warm_cfg else 'off'}"
                    + (" (session hot)" if warm_now else ""),
                )
            else:
                await self._send(chat_id, "No active chat. Send a message or /use.")
        else:
            await self._send(chat_id, f"Unknown command {cmd}. Try /help.")

    async def _handle_chat(self, chat_id: int, text: str) -> None:
        state = await self.service.store.get_tg_state(chat_id)
        if state is None:
            agent_id = self._default_agent_id()
            if agent_id is None:
                await self._send(chat_id, "No agents configured.")
                return
            conv = await self.service.start_conversation(
                agent_id, Channel.TELEGRAM.value, title=f"tg:{chat_id}"
            )
            await self.service.store.set_tg_state(chat_id, agent_id, conv.id)
            conversation_id = conv.id
        else:
            conversation_id = state[1]

        # Keep the typing indicator alive while a long live turn runs (S6/C8).
        typing = asyncio.create_task(self._typing_loop(chat_id))
        try:
            result = await self.service.send(conversation_id, text)
        finally:
            typing.cancel()
            # AB-34: await the cancelled task so it doesn't linger as a
            # "task was destroyed but it is pending" warning on shutdown.
            with contextlib.suppress(asyncio.CancelledError):
                await typing
        # Intentional operator Stop is not an error — neutral wording,
        # no warning emoji.  Genuine failures keep the ⚠ prefix.
        if result.ok:
            reply = result.reply
        elif result.failure_class == "cancelled":
            reply = "Turn stopped."
        else:
            reply = f"⚠ {result.error}"
        await self._send(chat_id, reply)

    # -- machine sessions (BL-027) --------------------------------------

    async def _list_machine_sessions(
        self, chat_id: int
    ) -> tuple[Optional[str], list[ExternalSession]]:
        """(agent_id, sessions) for this chat's current/default agent."""
        state = await self.service.store.get_tg_state(chat_id)
        agent_id = state[0] if state else self._default_agent_id()
        profile = self.config.agent(agent_id) if agent_id else None
        if profile is None:
            return None, []
        # Directory walk — off the event loop, same as the web route.
        sessions = await asyncio.to_thread(
            list_external_sessions, profile, 10, self.session_adapters
        )
        return agent_id, sessions

    async def _cmd_sessions(self, chat_id: int) -> None:
        agent_id, sessions = await self._list_machine_sessions(chat_id)
        if agent_id is None:
            await self._send(chat_id, "No agents configured.")
            return
        if not sessions:
            await self._send(
                chat_id, f"No machine sessions found for {agent_id}."
            )
            return
        # AB-34: batch the attach lookups — one query per session is wasteful
        # when the list is long. Collect all sids first, then check in a loop
        # (store has no batch API yet, but this keeps the pattern ready for one).
        attached_sids: set[str] = set()
        for s in sessions:
            conv = await self.service.store.find_by_agent_session(
                agent_id, s.session_id
            )
            if conv is not None:
                attached_sids.add(s.session_id)
        lines = [f"Machine sessions for {agent_id}:"]
        for i, s in enumerate(sessions, 1):
            tags = []
            if s.session_id in attached_sids:
                tags.append("attached")
            if s.active_recently:
                tags.append("may be open in a TUI")
            suffix = f" [{', '.join(tags)}]" if tags else ""
            when = relative_time(s.updated_at) or s.updated_at
            lines.append(
                f"{i}. {s.session_id[:8]} — {s.preview}"
                f" ({when}, {s.turns} turns){suffix}"
            )
        lines.append("")
        lines.append("/attach <number or sid prefix> to continue one here.")
        await self._send(chat_id, "\n".join(lines))

    async def _cmd_attach(self, chat_id: int, arg: str) -> None:
        if not arg:
            await self._send(
                chat_id,
                "Usage: /attach <number or session id prefix> — see /sessions.",
            )
            return
        agent_id, sessions = await self._list_machine_sessions(chat_id)
        if agent_id is None:
            await self._send(chat_id, "No agents configured.")
            return
        target: Optional[ExternalSession] = None
        if arg.isdigit() and 1 <= int(arg) <= len(sessions):
            target = sessions[int(arg) - 1]
        else:
            matches = [
                s for s in sessions
                if s.session_id.lower().startswith(arg.lower())
            ]
            if len(matches) == 1:
                target = matches[0]
            elif len(matches) > 1:
                await self._send(
                    chat_id,
                    f"Prefix {arg!r} matches {len(matches)} sessions — "
                    "use more characters or the number from /sessions.",
                )
                return
        if target is None:
            await self._send(
                chat_id, f"No machine session matches {arg!r}. See /sessions."
            )
            return
        await self._drop_previous(chat_id)
        conv = await self.service.attach_session(
            agent_id, target.session_id, Channel.TELEGRAM.value,
            title=target.preview[:80],
        )
        await self.service.store.set_tg_state(chat_id, agent_id, conv.id)
        await self._send(
            chat_id,
            f"Attached to {target.session_id[:8]}… — your messages now "
            f"continue that session (chat {conv.id}).",
        )

    # -- helpers -------------------------------------------------------

    async def _drop_previous(self, chat_id: int) -> None:
        """Close the warm process of the chat being abandoned by /new or /use
        (AB-21) — history stays in the store, only the hot CLI is released."""
        state = await self.service.store.get_tg_state(chat_id)
        if state is not None:
            await self.service.drop_conversation(state[1])

    async def _typing_loop(self, chat_id: int) -> None:
        while True:
            await asyncio.to_thread(
                self.transport.send_chat_action, chat_id, "typing"
            )
            await asyncio.sleep(_TYPING_INTERVAL)

    def _default_agent_id(self) -> Optional[str]:
        agents = self.config.enabled_agents()
        return agents[0].id if agents else None

    async def _send(self, chat_id: int, text: str) -> None:
        for chunk in chunk_text(text):
            await asyncio.to_thread(self.transport.send_message, chat_id, chunk)
