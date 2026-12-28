"""What create_app shares with the route modules: its settings and the helpers it defines per app."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from ..config import Settings


@dataclass(frozen=True)
class RouteContext:
    cfg: Settings
    execution_entry_actor: Callable[..., Any]
    execution_entry_error: Callable[..., Any]
    require_auth: Callable[..., Any]
    require_auth_unless_public: Callable[..., Any]
    resume_for_interaction: Callable[..., Any]
    resume_for_tool_call: Callable[..., Any]
    run_error: Callable[..., Any]
