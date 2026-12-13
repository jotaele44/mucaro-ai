"""Connectors: MCP servers the operator added, saved on this device.

A connector is either a local command (stdio) or an http(s) URL. Saving one never runs it.
Adding or changing a command is an explicit operator action that must be confirmed
(`confirm_command`), because "Refresh tools" and every approved call will run that command
on this computer. A server that is not on this computer is used only after the operator
allows it (`allow_remote`) and live mode is on, like a remote model.

The server's tool list is fetched only when the operator asks ("Refresh tools") and is
kept in sanitised form: names restricted to a safe alphabet, descriptions stripped of
markup and length-limited, argument schemas size-limited with only local references.
Everything a server says is untrusted.

The bearer key is write-only: kept in a 0600 file and never returned by a read path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import threading
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from referencing.exceptions import Unresolvable

from .config import Settings, settings
from .governance_audit import record_governance_event
from .mcp_client import McpError, ServerTarget, list_tools
from .model_settings import is_loopback_url
from .utils import utc_now

SETTINGS_FILENAME = "mcp_servers.json"
MAX_SERVERS = 20
MAX_TOOLS_PER_SERVER = 64
MAX_NAME_CHARS = 60
MAX_URL_CHARS = 500
MAX_KEY_CHARS = 2000
MAX_COMMAND_ITEMS = 32
MAX_COMMAND_ITEM_CHARS = 500
MAX_DESCRIPTION_CHARS = 400
MAX_SCHEMA_BYTES = 8000
SERVER_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,19}$")
TOOL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
TRANSPORTS = ("stdio", "http")
_LOCK = threading.RLock()


class ConnectorError(ValueError):
    def __init__(self, status: str, detail: str, http_status: int = 400) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.http_status = http_status


def _path(cfg: Settings) -> Path:
    return cfg.processed_dir / SETTINGS_FILENAME


def _read(cfg: Settings) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    servers = payload.get("servers") if isinstance(payload, dict) else None
    if not isinstance(servers, dict):
        return {}
    return {key: value for key, value in servers.items() if SERVER_ID_RE.match(str(key)) and isinstance(value, dict)}


def _write(servers: dict[str, dict[str, Any]], cfg: Settings) -> None:
    cfg.ensure_dirs()
    path = _path(cfg)
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"servers": servers}, handle, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


# --- validation -----------------------------------------------------------------------------


def _clean_name(raw: Any) -> str:
    name = " ".join(str(raw or "").split())
    if not name or len(name) > MAX_NAME_CHARS or any(ord(ch) < 32 for ch in name):
        raise ConnectorError("ERROR_CONNECTOR_NAME_INVALID", f"Name is required (at most {MAX_NAME_CHARS} characters).")
    return name


def _new_id(name: str, existing: dict[str, Any]) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:16] or "connector"
    if not base[0].isalpha():
        base = f"c-{base}"[:16]
    candidate, n = base, 2
    while candidate in existing:
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def _clean_command(raw: Any) -> list[str]:
    if isinstance(raw, list):
        items = [str(item) for item in raw]
    else:
        try:
            items = shlex.split(str(raw or ""))
        except ValueError as exc:
            raise ConnectorError("ERROR_CONNECTOR_COMMAND_INVALID", f"The command could not be read: {exc}.") from exc
    if not items or not items[0].strip():
        raise ConnectorError("ERROR_CONNECTOR_COMMAND_INVALID", "A local connector needs a command, e.g. npx -y @scope/server.")
    if len(items) > MAX_COMMAND_ITEMS or any(len(item) > MAX_COMMAND_ITEM_CHARS or "\x00" in item for item in items):
        raise ConnectorError("ERROR_CONNECTOR_COMMAND_INVALID", "The command is too long.")
    return items


def _clean_url(raw: Any) -> str:
    url = str(raw or "").strip()
    parsed = urlparse(url)
    if (not url or len(url) > MAX_URL_CHARS or parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.username or parsed.password):
        raise ConnectorError("ERROR_CONNECTOR_URL_INVALID", "A network connector needs an http(s) URL without credentials in it.")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ConnectorError("ERROR_CONNECTOR_URL_INVALID", "The URL has an invalid port.") from exc
    return url


def _clean_key(raw: Any) -> str:
    key = str(raw).strip()
    if len(key) > MAX_KEY_CHARS or any(ord(ch) < 33 for ch in key):
        raise ConnectorError("ERROR_CONNECTOR_KEY_INVALID", "The key is too long or contains whitespace.")
    return key


def _command_sha(command: list[str]) -> str:
    return hashlib.sha256(json.dumps(command).encode("utf-8")).hexdigest()


# --- sanitising what a server says ------------------------------------------------------------


def _clean_text(raw: Any, limit: int) -> str:
    text = " ".join(str(raw or "").split())
    text = "".join(ch for ch in text if ord(ch) >= 32)
    # No markup: a description can never open or close a fence in the model's context.
    return text.replace("<", "‹").replace(">", "›")[:limit]


def _local_refs_only(node: Any) -> bool:
    if isinstance(node, dict):
        for key, value in node.items():
            if key in {"$ref", "$dynamicRef"} and not (isinstance(value, str) and value.startswith("#")):
                return False
            if key in {"$id", "$schema", "$anchor", "$dynamicAnchor"}:
                continue
            if not _local_refs_only(value):
                return False
        return True
    if isinstance(node, list):
        return all(_local_refs_only(item) for item in node)
    return True


def _refs_resolve(node: Any, root: dict[str, Any]) -> bool:
    """Every `$ref` is a JSON pointer into this schema that exists (no anchors, no `$dynamicRef`)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$dynamicRef":
                return False
            if key == "$ref":
                if not isinstance(value, str) or not (value == "#" or value.startswith("#/")):
                    return False
                target: Any = root
                for part in value[2:].split("/") if value != "#" else []:
                    part = unquote(part).replace("~1", "/").replace("~0", "~")
                    if isinstance(target, dict) and part in target:
                        target = target[part]
                    elif isinstance(target, list) and part.isdigit() and int(part) < len(target):
                        target = target[int(part)]
                    else:
                        return False
            elif not _refs_resolve(value, root):
                return False
        return True
    if isinstance(node, list):
        return all(_refs_resolve(item, root) for item in node)
    return True


def schema_errors(schema: dict[str, Any], arguments: Any) -> str | None:
    """The first way `arguments` breaks `schema`, or None. A schema that cannot be applied refuses the call."""
    try:
        errors = sorted(Draft202012Validator(schema).iter_errors(arguments), key=lambda error: list(error.absolute_path))
    except (Unresolvable, SchemaError, RecursionError) as exc:
        return f"the tool's input schema cannot be applied ({type(exc).__name__})."
    if not errors:
        return None
    first = errors[0]
    where = ".".join(str(part) for part in first.absolute_path) or "arguments"
    return f"{where}: {first.message[:200]}"


def _strip_ids(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: _strip_ids(value) for key, value in node.items() if key not in {"$id", "$schema"}}
    if isinstance(node, list):
        return [_strip_ids(item) for item in node]
    return node


def sanitize_tool(raw: dict[str, Any]) -> dict[str, Any] | None:
    """A server tool in the form Mucaro keeps and shows, or None when it cannot be offered safely."""
    name = raw.get("name")
    if not isinstance(name, str) or not TOOL_NAME_RE.match(name) or "__" in name:
        return None
    schema = raw.get("inputSchema")
    if schema is None:
        schema = {"type": "object"}
    if not isinstance(schema, dict) or schema.get("type", "object") != "object" or not _local_refs_only(schema):
        return None
    schema = _strip_ids(schema)
    if not _refs_resolve(schema, schema):
        return None
    if len(json.dumps(schema)) > MAX_SCHEMA_BYTES:
        return None
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        return None
    return {"name": name, "description": _clean_text(raw.get("description"), MAX_DESCRIPTION_CHARS), "input_schema": schema}


# --- readiness and public views -------------------------------------------------------------


def _locality(server: dict[str, Any]) -> str:
    if server.get("transport") == "stdio":
        return "local"
    return "local" if is_loopback_url(str(server.get("url") or "")) else "remote"


def readiness(server: dict[str, Any]) -> str | None:
    """None when the connector can be used now, otherwise why not."""
    if not server.get("enabled"):
        return "CONNECTOR_DISABLED"
    if _locality(server) == "remote":
        if not server.get("allow_remote"):
            return "CONNECTOR_REMOTE_NOT_ALLOWED"
        if os.getenv("MUCARO_AI_LIVE_MODE") != "1":
            return "LIVE_MODE_DISABLED"
    return None


def _public(server_id: str, server: dict[str, Any]) -> dict[str, Any]:
    reason = readiness(server)
    return {
        "server_id": server_id,
        "name": server.get("name"),
        "transport": server.get("transport"),
        "command": list(server.get("command") or []) if server.get("transport") == "stdio" else None,
        "url": server.get("url") if server.get("transport") == "http" else None,
        "locality": _locality(server),
        "allow_remote": bool(server.get("allow_remote")),
        "enabled": bool(server.get("enabled")),
        "api_key_configured": bool(server.get("api_key")),
        "ready": reason is None,
        "reason": reason,
        "tools": [{"name": tool["name"], "description": tool["description"]} for tool in server.get("tools") or []],
        "tools_dropped": int(server.get("tools_dropped") or 0),
        "tools_refreshed_at": server.get("tools_refreshed_at"),
        "created_at": server.get("created_at"),
    }


def list_connectors(cfg: Settings = settings) -> dict[str, Any]:
    servers = _read(cfg)
    return {
        "status": "CONNECTORS_OK",
        "connectors": [_public(key, value) for key, value in sorted(servers.items())],
        "live_mode": os.getenv("MUCARO_AI_LIVE_MODE") == "1",
    }


def _audit(action: str, server_id: str, server: dict[str, Any], cfg: Settings, **extra: Any) -> None:
    details: dict[str, Any] = {"server_id": server_id, "action": action, "transport": server.get("transport"),
                               "locality": _locality(server)}
    if server.get("transport") == "stdio" and server.get("command"):
        details["command_sha256"] = _command_sha(list(server["command"]))
    elif server.get("url"):
        details["host"] = urlparse(str(server["url"])).hostname
    details.update(extra)
    record_governance_event("CONNECTOR_CHANGED", "user", details, cfg)


# --- changes --------------------------------------------------------------------------------


def save_connector(server_id: str | None, update: dict[str, Any], cfg: Settings = settings) -> dict[str, Any]:
    """Create (server_id None) or change one connector. Omitted fields are kept; nothing is run."""
    with _LOCK:
        servers = _read(cfg)
        creating = server_id is None
        if creating:
            if len(servers) >= MAX_SERVERS:
                raise ConnectorError("ERROR_CONNECTOR_LIMIT", f"At most {MAX_SERVERS} connectors.", 409)
            transport = update.get("transport")
            if transport not in TRANSPORTS:
                raise ConnectorError("ERROR_CONNECTOR_TRANSPORT_INVALID", "Choose a local command (stdio) or a URL (http).")
            current: dict[str, Any] = {"transport": transport, "enabled": True, "created_at": utc_now()}
            server_id = _new_id(_clean_name(update.get("name")), servers)
        else:
            if server_id not in servers:
                raise ConnectorError("ERROR_CONNECTOR_NOT_FOUND", "No such connector.", 404)
            current = dict(servers[server_id])
        before = dict(current)
        if update.get("name") is not None:
            current["name"] = _clean_name(update["name"])
        if current["transport"] == "stdio":
            if update.get("command") is not None:
                command = _clean_command(update["command"])
                if command != current.get("command") and update.get("confirm_command") is not True:
                    raise ConnectorError(
                        "ERROR_CONNECTOR_COMMAND_NOT_CONFIRMED",
                        "Confirm that Mucaro may run this command on this computer.", 409)
                if command != current.get("command"):
                    current["command"] = command
                    current.pop("tools", None)  # a different program: its old tool list means nothing
            if not current.get("command"):
                raise ConnectorError("ERROR_CONNECTOR_COMMAND_INVALID", "A local connector needs a command.")
        else:
            if update.get("url") is not None:
                url = _clean_url(update["url"])
                if url != current.get("url"):
                    current["url"] = url
                    current.pop("tools", None)
                    current["allow_remote"] = False  # consent was for the previous address
            if not current.get("url"):
                raise ConnectorError("ERROR_CONNECTOR_URL_INVALID", "A network connector needs a URL.")
            if update.get("allow_remote") is not None:
                current["allow_remote"] = update["allow_remote"] is True
            if update.get("api_key") is not None:
                key = _clean_key(update["api_key"])
                if key:
                    current["api_key"] = key
                else:
                    current.pop("api_key", None)
        if update.get("enabled") is not None:
            current["enabled"] = update["enabled"] is True
        servers[server_id] = current
        _write(servers, cfg)
        extra: dict[str, Any] = {}
        if before.get("api_key") != current.get("api_key"):
            extra["credential"] = "SET" if not before.get("api_key") else "CLEARED" if not current.get("api_key") else "REPLACED"
        changed = sorted(key for key in ("name", "command", "url", "allow_remote", "enabled")
                         if before.get(key) != current.get(key))
        if creating or changed or extra:
            _audit("CREATED" if creating else "UPDATED", server_id, current, cfg, fields=changed, **extra)
        return _public(server_id, current)


def delete_connector(server_id: str, cfg: Settings = settings) -> dict[str, Any]:
    with _LOCK:
        servers = _read(cfg)
        server = servers.pop(server_id, None)
        if server is None:
            raise ConnectorError("ERROR_CONNECTOR_NOT_FOUND", "No such connector.", 404)
        _write(servers, cfg)
        _audit("DELETED", server_id, server, cfg)
    return {"status": "CONNECTOR_DELETED", "server_id": server_id}


def _target(server_id: str, server: dict[str, Any]) -> ServerTarget:
    if server.get("transport") == "stdio":
        return ServerTarget(server_id=server_id, transport="stdio", command=tuple(server.get("command") or ()))
    return ServerTarget(server_id=server_id, transport="http", url=str(server.get("url") or ""),
                        api_key=str(server.get("api_key") or ""), local=_locality(server) == "local")


def _usable(server_id: str, cfg: Settings) -> dict[str, Any]:
    server = _read(cfg).get(server_id)
    if server is None:
        raise ConnectorError("ERROR_CONNECTOR_NOT_FOUND", "No such connector.", 404)
    reason = readiness(server)
    if reason == "CONNECTOR_DISABLED":
        raise ConnectorError("ERROR_CONNECTOR_DISABLED", "This connector is switched off in Settings.", 409)
    if reason == "CONNECTOR_REMOTE_NOT_ALLOWED":
        raise ConnectorError("ERROR_CONNECTOR_REMOTE_NOT_ALLOWED",
                             "This connector is not on this computer; allow it in Settings first.", 403)
    if reason == "LIVE_MODE_DISABLED":
        raise ConnectorError("ERROR_LIVE_MODE_DISABLED", "Set MUCARO_AI_LIVE_MODE=1 to use a connector on the network.", 403)
    return server


def refresh_tools(server_id: str, cfg: Settings = settings) -> dict[str, Any]:
    """Ask the server for its tools (an operator action) and keep the sanitised list."""
    server = _usable(server_id, cfg)
    try:
        raw = list_tools(_target(server_id, server), cfg=cfg)
    except McpError as exc:
        raise ConnectorError(exc.status, exc.detail, 502) from exc
    kept: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        tool = sanitize_tool(item)
        if tool is None or tool["name"] in seen or len(kept) >= MAX_TOOLS_PER_SERVER:
            continue
        seen.add(tool["name"])
        kept.append(tool)
    with _LOCK:
        servers = _read(cfg)
        current = servers.get(server_id)
        if current is None:
            raise ConnectorError("ERROR_CONNECTOR_NOT_FOUND", "No such connector.", 404)
        if current.get("command") != server.get("command") or current.get("url") != server.get("url"):
            raise ConnectorError("ERROR_CONNECTOR_CHANGED", "The connector changed while its tools were read; refresh again.", 409)
        current["tools"] = kept
        current["tools_dropped"] = len(raw) - len(kept)
        current["tools_refreshed_at"] = utc_now()
        servers[server_id] = current
        _write(servers, cfg)
        _audit("TOOLS_REFRESHED", server_id, current, cfg, tool_count=len(kept), dropped_count=len(raw) - len(kept))
        return _public(server_id, current)


# --- what the agent sees and runs -----------------------------------------------------------


def agent_tool_name(server_id: str, tool: str) -> str:
    return f"mcp.{server_id}.{tool}"


def agent_tools(server_ids: list[str] | None, cfg: Settings = settings) -> list[dict[str, Any]]:
    """Tools of the connectors a chat switched on, as the model sees them.

    Each maps onto the one governed tool `mcp.call` with its server and tool fixed; the model chooses only
    `arguments`, checked against the server's (sanitised) schema.
    """
    if not server_ids:
        return []
    servers = _read(cfg)
    specs: list[dict[str, Any]] = []
    for server_id in dict.fromkeys(str(item) for item in server_ids):
        server = servers.get(server_id)
        if server is None or readiness(server) is not None:
            continue
        label = _clean_text(server.get("name"), MAX_NAME_CHARS)
        for tool in server.get("tools") or []:
            description = tool["description"] or "No description."
            specs.append({
                "name": agent_tool_name(server_id, tool["name"]),
                "description": f"[Connector: {label}] {description}",
                "parameters": tool["input_schema"],
                "server": server_id,
                "tool": tool["name"],
            })
    return specs


def _content_text(result: dict[str, Any], limit: int) -> tuple[str, list[str]]:
    texts: list[str] = []
    other: list[str] = []
    for part in result.get("content") or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        else:
            other.append(str(part.get("type") or "unknown")[:40])
    if not texts and isinstance(result.get("structuredContent"), dict):
        texts.append(json.dumps(result["structuredContent"], sort_keys=True))
    joined = "\n\n".join(texts)
    return joined[:limit], other


def call_connector_tool(server_id: str, tool: str, arguments: dict[str, Any], *, approved: bool,
                        cfg: Settings = settings, timeout: float = 60.0) -> dict[str, Any]:
    """Run one server tool that a person approved. The tool must be in the kept (sanitised) list."""
    server = _usable(server_id, cfg)
    known = {item["name"]: item for item in server.get("tools") or []}
    if tool not in known:
        raise ConnectorError("ERROR_CONNECTOR_TOOL_UNKNOWN", f"{server_id} has no tool named {tool!r}; refresh its tools in Settings.", 404)
    problem = schema_errors(known[tool]["input_schema"], arguments)
    if problem:
        raise ConnectorError("ERROR_CONNECTOR_ARGUMENTS_INVALID", problem)
    from .mcp_client import call_tool

    try:
        result = call_tool(_target(server_id, server), tool, arguments, approved=approved, timeout=timeout, cfg=cfg)
    except McpError as exc:
        raise ConnectorError(exc.status, exc.detail, 502) from exc
    text, other = _content_text(result, 12_000)
    return {
        "status": "MCP_CALL_ERROR" if result.get("isError") else "MCP_CALL_OK",
        "server_id": server_id,
        "tool": tool,
        "is_error": bool(result.get("isError")),
        "output": text,
        "other_content_types": other,
    }
