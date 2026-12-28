"""Projects: a named, persistent workspace for ongoing work (Mucarito Agent).

A project holds instructions, an optional repository, and links to chats, schedules and sources. It owns no
runs and no memory of its own:

- Its task history is the run history of its linked chats, read from ``work_runs``.
- Its instructions reach a model through the existing memory selection (``project_context_items`` feeds
  ``services``), scoped to the linked chat. There is no second memory store.
- It grants nothing. Tools, approvals and directory permissions are decided exactly as without a project.

A chat or a schedule belongs to at most one project. Deleting a project removes only the project record; its
chats, schedules, runs and sources stay. Changes are audited as ``PROJECT_CHANGED`` without the instructions' words.
"""
from __future__ import annotations

import threading
from typing import Any

from .config import Settings, settings
from .conversations import get_conversation
from .db import delete_payload, ensure_db, get_payload, list_payloads, upsert_payload
from .governance_audit import record_governance_event
from .utils import stable_id, utc_now

MAX_PROJECTS = 100
MAX_NAME_CHARS = 80
MAX_INSTRUCTION_CHARS = 1800
MAX_LINKS = 200
# A model is shown at most this much of one memory item (model_router._format_memory_context), so longer
# instructions are handed over as several items instead of being cut off.
INSTRUCTION_ITEM_CHARS = 300
LINK_FIELDS = {"conversation": "conversation_ids", "schedule": "schedule_ids", "source": "source_ids"}

_LOCK = threading.RLock()


class ProjectError(ValueError):
    def __init__(self, status: str, detail: str, http_status: int = 400) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.http_status = http_status


def _all(cfg: Settings) -> list[dict[str, Any]]:
    ensure_db(cfg.sqlite_path)
    return list_payloads("projects", cfg.sqlite_path)


def _get(project_id: str, cfg: Settings) -> dict[str, Any]:
    ensure_db(cfg.sqlite_path)
    project = get_payload("projects", "project_id", project_id, cfg.sqlite_path)
    if project is None:
        raise ProjectError("ERROR_PROJECT_NOT_FOUND", project_id, 404)
    return project


def _store(project: dict[str, Any], cfg: Settings) -> None:
    upsert_payload("projects", "project_id", project, cfg.sqlite_path)


def _audit(action: str, project: dict[str, Any], cfg: Settings, extra: dict[str, Any] | None = None) -> None:
    details = {
        "action": action,
        "project_id": project["project_id"],
        "has_instructions": bool(project.get("instructions")),
        "has_repo": bool(project.get("repo")),
        "links": {field: len(project.get(field) or []) for field in LINK_FIELDS.values()},
    }
    details.update(extra or {})
    record_governance_event("PROJECT_CHANGED", "user", details, cfg)


def _clean_name(value: Any) -> str:
    text = " ".join(str(value or "").split())
    if not text:
        raise ProjectError("ERROR_PROJECT_NAME_REQUIRED", "A project needs a name.")
    if len(text) > MAX_NAME_CHARS:
        raise ProjectError("ERROR_PROJECT_NAME_TOO_LONG", f"A project name is at most {MAX_NAME_CHARS} characters.")
    return text


def _clean_instructions(value: Any) -> str:
    text = str(value or "").strip()
    if len(text) > MAX_INSTRUCTION_CHARS:
        raise ProjectError("ERROR_PROJECT_INSTRUCTIONS_TOO_LONG", f"Project instructions are at most {MAX_INSTRUCTION_CHARS} characters.")
    return text


def _clean_repo(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict):
        return None
    root = str(value.get("repo_root") or "").strip()
    remote = str(value.get("remote_repo") or "").strip()
    if not root and not remote:
        return None
    return {"repo_root": root or None, "remote_repo": remote or None}


def public_view(project: dict[str, Any]) -> dict[str, Any]:
    view = {key: project.get(key) for key in ("project_id", "name", "instructions", "repo", "created_at", "updated_at")}
    for field in LINK_FIELDS.values():
        view[field] = list(project.get(field) or [])
    return view


def list_projects(cfg: Settings = settings) -> list[dict[str, Any]]:
    return [public_view(row) for row in _all(cfg)]


def get_project(project_id: str, cfg: Settings = settings) -> dict[str, Any]:
    return public_view(_get(project_id, cfg))


def create_project(*, name: str, instructions: str = "", repo: dict[str, Any] | None = None, cfg: Settings = settings) -> dict[str, Any]:
    with _LOCK:
        if len(_all(cfg)) >= MAX_PROJECTS:
            raise ProjectError("ERROR_PROJECT_LIMIT", f"Up to {MAX_PROJECTS} projects.", 409)
        clean_name = _clean_name(name)
        now = utc_now()
        project = {
            "project_id": stable_id("proj", clean_name, now, length=12),
            "name": clean_name,
            "instructions": _clean_instructions(instructions),
            "repo": _clean_repo(repo),
            "conversation_ids": [],
            "schedule_ids": [],
            "source_ids": [],
            "created_at": now,
            "updated_at": now,
        }
        _store(project, cfg)
        _audit("CREATED", project, cfg)
        return public_view(project)


def update_project(project_id: str, changes: dict[str, Any], cfg: Settings = settings) -> dict[str, Any]:
    with _LOCK:
        project = _get(project_id, cfg)
        if changes.get("name") is not None:
            project["name"] = _clean_name(changes["name"])
        if changes.get("instructions") is not None:
            project["instructions"] = _clean_instructions(changes["instructions"])
        if "repo" in changes:
            project["repo"] = _clean_repo(changes["repo"])
        project["updated_at"] = utc_now()
        _store(project, cfg)
        _audit("UPDATED", project, cfg)
        return public_view(project)


def delete_project(project_id: str, cfg: Settings = settings) -> dict[str, Any]:
    """Remove the project record only. Its chats, schedules, runs and sources stay."""
    with _LOCK:
        project = _get(project_id, cfg)
        delete_payload("projects", "project_id", project_id, cfg.sqlite_path)
        _audit("DELETED", project, cfg)
        return {"project_id": project_id}


def _exists(kind: str, item_id: str, cfg: Settings) -> bool:
    if kind == "conversation":
        return get_conversation(item_id, cfg) is not None
    table, key = ("schedules", "schedule_id") if kind == "schedule" else ("sources", "source_id")
    return get_payload(table, key, item_id, cfg.sqlite_path) is not None


def set_link(project_id: str, kind: str, item_id: str, linked: bool, cfg: Settings = settings) -> dict[str, Any]:
    """Link a chat, schedule or source to the project, or unlink it. Linking twice changes nothing."""
    field = LINK_FIELDS.get(kind)
    if field is None:
        raise ProjectError("ERROR_PROJECT_LINK_KIND", f"A link is one of {sorted(LINK_FIELDS)}.")
    item = str(item_id or "").strip()
    if not item:
        raise ProjectError("ERROR_PROJECT_LINK_ID_REQUIRED", "The item to link is required.")
    with _LOCK:
        project = _get(project_id, cfg)
        ids = list(project.get(field) or [])
        if linked:
            if item in ids:
                return public_view(project)
            if not _exists(kind, item, cfg):
                raise ProjectError("ERROR_PROJECT_LINK_NOT_FOUND", f"No such {kind}: {item}", 404)
            if kind != "source":
                owner = next((row for row in _all(cfg) if row["project_id"] != project_id and item in (row.get(field) or [])), None)
                if owner is not None:
                    raise ProjectError("ERROR_PROJECT_LINK_TAKEN", f"That {kind} already belongs to the project “{owner['name']}”.", 409)
            if len(ids) >= MAX_LINKS:
                raise ProjectError("ERROR_PROJECT_LINK_LIMIT", f"Up to {MAX_LINKS} {kind}s per project.", 409)
            ids.append(item)
        elif item in ids:
            ids.remove(item)
        else:
            return public_view(project)
        project[field] = ids
        project["updated_at"] = utc_now()
        _store(project, cfg)
        _audit("LINKED" if linked else "UNLINKED", project, cfg, {"link_kind": kind})
        return public_view(project)


def project_for_conversation(conversation_id: str | None, cfg: Settings = settings) -> dict[str, Any] | None:
    if not conversation_id:
        return None
    return next((row for row in _all(cfg) if conversation_id in (row.get("conversation_ids") or [])), None)


def _instruction_parts(text: str) -> list[str]:
    parts: list[str] = []
    current = ""
    for word in text.split():
        if current and len(current) + 1 + len(word) > INSTRUCTION_ITEM_CHARS:
            parts.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    if current:
        parts.append(current)
    return parts


def project_context_items(conversation_id: str | None, cfg: Settings = settings) -> list[dict[str, Any]]:
    """The linked project's instructions as memory rows scoped to that chat, for the usual memory selection.

    Empty when the chat is in no project or the project has no instructions. The rows are built on each call
    and never written to the memory store."""
    project = project_for_conversation(conversation_id, cfg)
    if project is None or not (project.get("instructions") or "").strip():
        return []
    parts = _instruction_parts(f"Project “{project['name']}”: {project['instructions']}")
    return [
        {
            "memory_id": f"project:{project['project_id']}:{index}",
            "kind": "instruction",
            "content": part,
            "source": "project",
            "scope": "conversation",
            "scope_id": conversation_id,
            "enabled": True,
            "created_at": project.get("created_at"),
            "updated_at": project.get("updated_at"),
        }
        for index, part in enumerate(parts)
    ]
