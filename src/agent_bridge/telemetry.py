"""Normalized CLI telemetry for the phone API.

Each surface already prints usage on a wire the bridge reads. This module
keeps those numbers and drops everything else (session ids, raw tool input,
thinking text). Unknown stays null. A context window of 0 is unknown, and
it is never turned into a percent.

Two guards live here on purpose:

- ``context_window`` treats 0 and negative values as unknown.
- ``cache_read_count`` reads Codex ``cached_input_tokens`` before the warm
  SDK name ``cached_tokens``. Reading only the warm name stores a false 0
  for ``codex exec --json``.
"""

from __future__ import annotations

import json
from typing import Any


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def context_window(value: Any) -> int | None:
    """Reported window size. 0 and anything missing are unknown, not a size."""
    number = _number(value)
    if number is None or number <= 0:
        return None
    return int(number)


def fill_pct(window: int | None, used: int | None) -> int | None:
    """Percent of the window the last call filled.

    No window, no used-tokens, or a ratio past 100% is unknown. This never
    divides by a 0 window and never turns a Qoder ratio into a percent.
    """
    if window is None or used is None or window <= 0 or used <= 0:
        return None
    raw = round(100 * used / window)
    if raw > 100:
        return None
    return int(raw)


def cache_read_count(raw: dict) -> int | None:
    """Cache-read tokens from a Codex usage object.

    ``codex exec --json`` sends ``cached_input_tokens``. The warm SDK dump
    uses ``cached_tokens``. The exec name wins when both are present.
    Absent is unknown (None), not 0.
    """
    if not isinstance(raw, dict):
        return None
    for key in ("cached_input_tokens", "cached_tokens"):
        if key not in raw:
            continue
        number = _number(raw.get(key))
        if number is None:
            continue
        return int(number)
    return None


def _positive_ratio(value: Any) -> float | None:
    number = _number(value)
    if number is None or number <= 0:
        return None
    return number


def _positive_amount(value: Any) -> float | None:
    number = _number(value)
    if number is None or number <= 0:
        return None
    return number


def _token_map(raw: dict, fields: dict[str, tuple[str, ...]]) -> dict[str, int | None]:
    """Map public token names to ints. All-zero bags stay unknown."""
    present: dict[str, int] = {}
    for public, keys in fields.items():
        for key in keys:
            if key not in raw:
                continue
            number = _number(raw.get(key))
            if number is None:
                continue
            present[public] = int(number)
            break
    if not present:
        return {name: None for name in fields}
    keep_zero = any(value > 0 for value in present.values())
    out: dict[str, int | None] = {}
    for name in fields:
        if name not in present:
            out[name] = None
        elif present[name] > 0 or keep_zero:
            out[name] = present[name]
        else:
            out[name] = None
    return out


_CLAUDE_TOKENS = {
    "input_tokens": ("input_tokens",),
    "output_tokens": ("output_tokens",),
    "cache_read_tokens": ("cache_read_input_tokens", "cache_read_tokens"),
    "cache_creation_tokens": ("cache_creation_input_tokens",),
    "cache_write_input_tokens": ("cache_write_input_tokens",),
    "reasoning_output_tokens": ("reasoning_output_tokens", "reasoning_tokens"),
    "thinking_tokens": ("thinking_tokens",),
    "total_tokens": ("total_tokens",),
}


def _blank() -> dict[str, Any]:
    return {
        "usage_source": "cli",
        "context_window": None,
        "context_used_tokens": None,
        "context_usage_ratio": None,
        "fill_pct": None,
        "input_tokens": None,
        "output_tokens": None,
        "cache_read_tokens": None,
        "cache_creation_tokens": None,
        "cache_write_input_tokens": None,
        "reasoning_output_tokens": None,
        "thinking_tokens": None,
        "total_tokens": None,
        "total_credits": None,
        "cost_list_usd": None,
        "cost_basis": None,
        "model_id": None,
        "rate_limit": None,
    }


def _finish(body: dict[str, Any]) -> dict[str, Any] | None:
    """Drop an object that recorded nothing. Recompute the percent last."""
    full = _blank()
    full.update(body)
    body = full
    body["context_window"] = context_window(body.get("context_window"))
    used = body.get("context_used_tokens")
    if not isinstance(used, int) or used <= 0:
        body["context_used_tokens"] = None
    body["fill_pct"] = fill_pct(body.get("context_window"), body.get("context_used_tokens"))
    interesting = (
        "context_window", "context_used_tokens", "context_usage_ratio",
        "input_tokens", "output_tokens", "cache_read_tokens",
        "cache_creation_tokens", "cache_write_input_tokens",
        "reasoning_output_tokens", "thinking_tokens", "total_tokens",
        "total_credits", "cost_list_usd", "cost_basis", "model_id",
        "rate_limit",
    )
    if all(body.get(key) is None for key in interesting):
        return None
    body["usage_source"] = "cli"
    return body


def _apply_tokens(body: dict[str, Any], raw: dict, *, codex_cache: bool = False) -> None:
    mapped = _token_map(raw, _CLAUDE_TOKENS)
    for key, value in mapped.items():
        if value is not None:
            body[key] = value
    if codex_cache:
        cache = cache_read_count(raw)
        if cache is None:
            body["cache_read_tokens"] = None
        else:
            # A lone 0 next to other measured tokens is a real zero.
            siblings = [
                body.get(name) for name in (
                    "input_tokens", "output_tokens", "cache_write_input_tokens",
                    "reasoning_output_tokens",
                )
            ]
            if cache > 0 or any(isinstance(item, int) and item > 0 for item in siblings):
                body["cache_read_tokens"] = cache
            else:
                body["cache_read_tokens"] = None


def from_stream_usage(
    usage: dict,
    *,
    context_window_raw: int = 0,
    context_used: int = 0,
    model_id: str = "",
    cost: Any = None,
    cost_basis: str = "",
    credits: Any = None,
    ratio: Any = None,
) -> dict[str, Any] | None:
    """Public telemetry for one Claude/Qoder result ``usage`` object."""
    if not isinstance(usage, dict):
        usage = {}
    body = _blank()
    body["context_window"] = context_window(context_window_raw)
    body["context_used_tokens"] = context_used if isinstance(context_used, int) and context_used > 0 else None
    _apply_tokens(body, usage)
    if ratio is None and "context_usage_ratio" in usage:
        ratio = usage.get("context_usage_ratio")
    body["context_usage_ratio"] = _positive_ratio(ratio)
    body["total_credits"] = _positive_amount(credits)
    body["cost_list_usd"] = _positive_amount(cost)
    if isinstance(cost_basis, str) and cost_basis.strip():
        body["cost_basis"] = cost_basis.strip()[:40]
    if isinstance(model_id, str) and model_id.strip():
        body["model_id"] = model_id.strip()[:120]
    return _finish(body)


def rate_limit_from_event(event: dict) -> dict[str, Any] | None:
    """Claude ``rate_limit_event`` → five-hour and seven-day windows.

    Missing windows are null. A missing event is null. Utilization is kept
    when the CLI sent it, including a reported 0.
    """
    if not isinstance(event, dict):
        return None
    info = event.get("rate_limit_info")
    if not isinstance(info, dict):
        info = event.get("rate_limit") if isinstance(event.get("rate_limit"), dict) else None
    if not isinstance(info, dict):
        return None
    windows = info.get("unifiedWindows")
    if not isinstance(windows, dict):
        windows = info.get("unified_windows") if isinstance(info.get("unified_windows"), dict) else {}
    five = _limit_window(windows.get("five_hour") if isinstance(windows, dict) else None)
    seven = _limit_window(windows.get("seven_day") if isinstance(windows, dict) else None)
    status = info.get("status")
    status_text = status.strip()[:40] if isinstance(status, str) and status.strip() else None
    if five is None and seven is None and status_text is None:
        return None
    return {"status": status_text, "five_hour": five, "seven_day": seven}


def _limit_window(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    util = raw.get("utilization")
    if util is None:
        util = raw.get("used_percent")
    number = _number(util)
    if number is None:
        return None
    resets = raw.get("resetsAt", raw.get("resets_at"))
    reset_number = _number(resets)
    return {
        "utilization": number,
        "resets_at": int(reset_number) if reset_number is not None else None,
    }


def ratio_from_event(event: dict) -> float | None:
    """Qoder ratio on the result ``usage`` or on ``assistant.message.usage``."""
    if not isinstance(event, dict):
        return None
    usage = event.get("usage")
    if isinstance(usage, dict) and "context_usage_ratio" in usage:
        found = _positive_ratio(usage.get("context_usage_ratio"))
        if found is not None:
            return found
    message = event.get("message")
    if isinstance(message, dict):
        nested = message.get("usage")
        if isinstance(nested, dict) and "context_usage_ratio" in nested:
            return _positive_ratio(nested.get("context_usage_ratio"))
    return None


def with_rate_limit(fields: dict, rate: dict | None) -> dict:
    if not isinstance(rate, dict):
        return fields
    fields = dict(fields or {})
    telem = dict(fields.get("telemetry") or _blank())
    telem["rate_limit"] = rate
    telem["usage_source"] = "cli"
    finished = _finish(telem)
    if finished is None:
        return fields
    fields["telemetry"] = finished
    if not fields.get("usage_source"):
        fields["usage_source"] = "cli"
    return fields


def with_ratio(fields: dict, ratio: float | None) -> dict:
    if ratio is None:
        return fields
    fields = dict(fields or {})
    telem = dict(fields.get("telemetry") or _blank())
    if telem.get("context_usage_ratio") is None:
        telem["context_usage_ratio"] = ratio
    finished = _finish(telem)
    if finished is None:
        return fields
    fields["telemetry"] = finished
    if not fields.get("usage_source"):
        fields["usage_source"] = "cli"
    return fields


def from_codex_usage(raw: dict) -> dict[str, Any] | None:
    """``turn.completed.usage``. No context window is invented."""
    if not isinstance(raw, dict) or not raw:
        return None
    body = _blank()
    _apply_tokens(body, raw, codex_cache=True)
    return _finish(body)


def codex_usage_from_stdout(stdout: str) -> dict[str, Any] | None:
    """Last ``turn.completed.usage`` object on a Codex JSONL transcript."""
    found: dict[str, Any] | None = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line or line[0] not in "{[":
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("type") or "") != "turn.completed":
            continue
        usage = data.get("usage")
        if isinstance(usage, dict):
            parsed = from_codex_usage(usage)
            if parsed is not None:
                found = parsed
    return found


def from_agy_envelope(data: dict) -> dict[str, Any] | None:
    """AGY ``result.usage``. Status and error stay on the chat path."""
    if not isinstance(data, dict):
        return None
    nest = data.get("result") if isinstance(data.get("result"), dict) else data
    usage = nest.get("usage") if isinstance(nest, dict) else None
    if not isinstance(usage, dict):
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else None
    if not isinstance(usage, dict):
        return None
    body = _blank()
    _apply_tokens(body, usage)
    return _finish(body)


def agy_usage_from_stdout(stdout: str) -> dict[str, Any] | None:
    found: dict[str, Any] | None = None
    for line in (stdout or "").splitlines():
        line = line.strip()
        if not line or line[0] not in "{[":
            continue
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            parsed = from_agy_envelope(data)
            if parsed is not None:
                found = parsed
    text = (stdout or "").strip()
    if found is None and text[:1] == "{":
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            data = None
        if isinstance(data, dict):
            found = from_agy_envelope(data)
    return found


def from_acp_update(update: dict) -> dict[str, Any] | None:
    """ACP ``usage_update`` counters. No counters → None (do not wipe)."""
    if not isinstance(update, dict):
        return None
    raw = update.get("usage") if isinstance(update.get("usage"), dict) else None
    if raw is None and any(
        key in update for key in ("input_tokens", "output_tokens", "total_tokens")
    ):
        raw = update
    if not isinstance(raw, dict):
        return None
    body = _blank()
    _apply_tokens(body, raw)
    return _finish(body)


def merge_telemetry(previous: dict | None, incoming: dict | None) -> dict | None:
    """Fold a new reading in. Null and missing values do not erase a known one."""
    if not isinstance(incoming, dict) or not incoming:
        return previous if isinstance(previous, dict) else None
    if not isinstance(previous, dict) or not previous:
        return _finish(dict(incoming))
    merged = dict(previous)
    for key, value in incoming.items():
        if value is None:
            continue
        if key == "rate_limit" and isinstance(value, dict):
            merged["rate_limit"] = _merge_rate(merged.get("rate_limit"), value)
            continue
        if key == "fill_pct":
            continue
        merged[key] = value
    return _finish(merged)


def _merge_rate(previous: Any, incoming: dict) -> dict:
    base = dict(previous) if isinstance(previous, dict) else {
        "status": None, "five_hour": None, "seven_day": None,
    }
    for key in ("status", "five_hour", "seven_day"):
        value = incoming.get(key)
        if value is not None:
            base[key] = value
    return base


def turn_fields(telem: dict | None) -> dict[str, Any]:
    """TurnResult kwargs for a normalized object. Empty when there is nothing."""
    if not isinstance(telem, dict) or not telem:
        return {}
    fields: dict[str, Any] = {"usage_source": "cli", "telemetry": telem}
    pairs = (
        ("input_tokens", "input_tokens"),
        ("output_tokens", "output_tokens"),
        ("cache_read_tokens", "cache_read_tokens"),
        ("cache_creation_tokens", "cache_creation_tokens"),
        ("context_window", "context_tokens"),
        ("context_used_tokens", "context_used_tokens"),
    )
    for src, dest in pairs:
        value = telem.get(src)
        if isinstance(value, int) and value > 0:
            fields[dest] = value
    model = telem.get("model_id")
    if isinstance(model, str) and model:
        fields["model_id"] = model
    cost = telem.get("cost_list_usd")
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost > 0:
        fields["cost_list_usd"] = float(cost)
    return fields


def from_stored_usage(usage_json: str) -> dict | None:
    if not usage_json:
        return None
    try:
        data = json.loads(usage_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    telem = data.get("telemetry")
    if not isinstance(telem, dict):
        return None
    if telem.get("usage_source") not in (None, "cli"):
        return None
    return telem


def surface_record(surface: str, telem: dict, updated_at: str) -> dict[str, Any]:
    """One row of GET /api/v1/telemetry. Unknown plan limits and windows are null."""
    rate = telem.get("rate_limit") if isinstance(telem.get("rate_limit"), dict) else None
    return {
        "surface": surface,
        "source": "cli" if telem.get("usage_source") in (None, "", "cli") else str(telem.get("usage_source")),
        "updated_at": updated_at,
        "plan_limits": rate,
        "context": {
            "context_window": context_window(telem.get("context_window")),
            "context_used_tokens": (
                telem.get("context_used_tokens")
                if isinstance(telem.get("context_used_tokens"), int)
                and telem.get("context_used_tokens") > 0
                else None
            ),
            "context_usage_ratio": _positive_ratio(telem.get("context_usage_ratio")),
            "fill_pct": fill_pct(
                context_window(telem.get("context_window")),
                telem.get("context_used_tokens")
                if isinstance(telem.get("context_used_tokens"), int)
                else None,
            ),
        },
    }
