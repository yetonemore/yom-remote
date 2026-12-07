"""Machine nickname shared by the hosted form and ``/api/v1/settings``.

``POST /settings/machine-name`` and ``PATCH /api/v1/settings`` both call
``apply_machine_nickname``. The live process label and the Jinja
``machine_name`` global update in that helper, so neither caller drifts.
"""

from __future__ import annotations

import asyncio

from fastapi import Request

from agent_bridge.settings_store import get_machine_name, set_machine_name


async def apply_machine_nickname(request: Request, name: str) -> str:
    """Validate, persist, and publish the nickname on this process.

    Empty string clears the override. Raises ``ValueError`` when
    ``set_machine_name`` rejects the label. Returns the stored nickname
    (``""`` when cleared).
    """
    config = request.app.state.config
    stored = await asyncio.to_thread(set_machine_name, config.data_dir, name)
    # Live process picks up the new label without recycle.
    config.machine_name = stored
    display = config.display_name
    templates = request.app.state.templates
    templates.env.globals["machine_name"] = display
    return stored


async def settings_view(request: Request) -> dict:
    """``GET /api/v1/settings`` body. ``machine_name`` is the stored nickname."""
    config = request.app.state.config
    stored = await asyncio.to_thread(get_machine_name, config.data_dir)
    return {
        "machine_name": stored,
        "display_name": config.display_name,
        "editable": ["machine_name"],
    }
