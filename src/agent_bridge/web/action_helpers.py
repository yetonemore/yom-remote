"""Shared confirm-token handling for action endpoints (GOOSE audit S-1).

The home-screen actions panel (routes.py), the HTMX-era JSON endpoints
(routes.py) and machine-api v1 (api.py) all enforce the same single-use
confirm-token pattern (P1-6, AB-D28a). The logic lives here once so the
three surfaces cannot drift apart.
"""

from __future__ import annotations

import hmac
import secrets


def issue_confirm_tokens(actions, token_map: dict[str, str]) -> dict[str, str]:
    """Mint a fresh single-use confirm token for every action.

    Stores each token in *token_map* (the in-memory dict held on
    ``app.state.action_confirm_tokens``) and returns ``{action_id: token}``
    for embedding in the response. Re-issuing replaces any previous token,
    which is the intended confirm-tap behaviour: only the most recent list
    fetch can run the action.
    """
    issued: dict[str, str] = {}
    for a in actions:
        token = secrets.token_urlsafe(32)
        token_map[a.id] = token
        issued[a.id] = token
    return issued


def consume_confirm_token(
    token_map: dict[str, str], action_id: str, token: str
) -> tuple[bool, str, int]:
    """Validate and consume a single-use confirm token.

    Returns ``(ok, error_message, status_code)``. The token is deleted only
    after a valid match, so a failed attempt can be retried with the same
    token but a consumed token can never be replayed.
    """
    expected = token_map.get(action_id, "")
    if not token or not expected:
        return False, "confirm_token required (fetch the actions list first)", 400
    # Constant-time compare to prevent timing attacks.
    if not hmac.compare_digest(token, expected):
        return False, "invalid or expired confirm_token", 403
    del token_map[action_id]
    return True, "", 200
