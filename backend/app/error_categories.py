"""Actionable error categories (TGT-034).

Status codes stay the precise machine-readable identity; the category tells
the user what kind of action could help. Unknown statuses fall back to
INTERNAL_FAILURE rather than being reported as success.
"""

from __future__ import annotations

ERROR_CATEGORIES = (
    "INPUT_INVALID",
    "PERMISSION_DENIED",
    "TOOL_FAILURE",
    "SOURCE_UNAVAILABLE",
    "REMOTE_SERVICE_UNAVAILABLE",
    "UNSUPPORTED_FORMAT",
    "MODEL_UNAVAILABLE",
    "OFFLINE",
    "BLOCKED_ACTION",
    "UNTRUSTED_CONTENT",
    "INTERNAL_FAILURE",
)

# Ordered (substring, category) rules; the first match wins.
_RULES: tuple[tuple[str, str], ...] = (
    ("NARRATION_CONTRADICTS", "TOOL_FAILURE"),  # the answer claims an action the call records do not show
    ("UNTRUSTED", "UNTRUSTED_CONTENT"),
    ("CONTAINS_INSTRUCTIONS", "UNTRUSTED_CONTENT"),
    ("OFFLINE", "OFFLINE"),
    ("DNS_FAILED", "OFFLINE"),
    ("PERMISSION", "PERMISSION_DENIED"),
    ("AUTH_REQUIRED", "PERMISSION_DENIED"),
    ("REMOTE_ACCESS", "PERMISSION_DENIED"),
    ("CUSTOM_INSTRUCTIONS_LOCAL_ONLY", "PERMISSION_DENIED"),  # custom instructions are edited on this computer only
    ("CUSTOM_INSTRUCTIONS_REVISION_CONFLICT", "INPUT_INVALID"),  # saved from a stale copy: reload, then save again
    ("CUSTOM_INSTRUCTIONS_SAVE", "INPUT_INVALID"),
    ("PRIVATE_HOST_BLOCKED", "BLOCKED_ACTION"),
    ("ROBOTS_DISALLOWED", "BLOCKED_ACTION"),
    ("DENIED", "BLOCKED_ACTION"),
    ("NOT_ALLOWED", "BLOCKED_ACTION"),
    ("APPROVAL_REQUIRED", "BLOCKED_ACTION"),
    ("DECISION_STALE", "BLOCKED_ACTION"),
    ("UNSUPPORTED_FILE_TYPE", "UNSUPPORTED_FORMAT"),
    ("SIGNATURE", "UNSUPPORTED_FORMAT"),
    ("EXECUTABLE_PAYLOAD", "UNSUPPORTED_FORMAT"),
    ("ARCHIVE", "UNSUPPORTED_FORMAT"),
    ("PARSE_FAILED", "UNSUPPORTED_FORMAT"),
    ("MODEL_REFUSAL", "BLOCKED_ACTION"),  # the model declined to answer
    ("MODEL_OUTPUT_TRUNCATED", "MODEL_UNAVAILABLE"),  # the answer hit the output limit
    ("MODEL_PROVIDER", "MODEL_UNAVAILABLE"),
    ("MODEL_ROUTING", "MODEL_UNAVAILABLE"),
    ("PROVIDER_UNAVAILABLE", "MODEL_UNAVAILABLE"),
    ("ANTHROPIC", "MODEL_UNAVAILABLE"),
    ("LOCAL_MODEL", "MODEL_UNAVAILABLE"),
    ("REMOTE_MODEL", "MODEL_UNAVAILABLE"),
    ("MODEL_ROUTE", "MODEL_UNAVAILABLE"),  # no eligible model for this turn
    ("MODEL_SETTINGS", "INPUT_INVALID"),
    ("SCHEDULE", "INPUT_INVALID"),  # scheduled tasks: a bad cadence, an unknown schedule or the schedule limit
    ("SUBAGENT", "INPUT_INVALID"),  # agent.delegate: a missing or oversized task
    # connectors (MCP servers): an unconfirmed command or a switched-off connector is a refusal,
    # anything else about the saved settings is bad input
    ("CONNECTOR_COMMAND_NOT_CONFIRMED", "BLOCKED_ACTION"),
    ("CONNECTOR_DISABLED", "BLOCKED_ACTION"),
    ("CONNECTOR", "INPUT_INVALID"),
    ("MCP_UNAUTHORIZED", "PERMISSION_DENIED"),
    ("MCP_SERVER_INVALID", "INPUT_INVALID"),
    ("MCP_CALL_ARGUMENTS", "INPUT_INVALID"),
    ("MCP_CALL_ERROR", "TOOL_FAILURE"),  # the server ran the tool and the tool reported an error
    ("MCP_REPLY_TOO_LARGE", "TOOL_FAILURE"),
    ("MCP_", "REMOTE_SERVICE_UNAVAILABLE"),  # the server did not start, answer or keep to the protocol
    ("SPEECH_SERVER_NOT_SET", "INPUT_INVALID"),  # voice input needs a speech server set in Settings
    ("SPEECH_SERVER", "REMOTE_SERVICE_UNAVAILABLE"),
    ("SPEECH_RESPONSE", "REMOTE_SERVICE_UNAVAILABLE"),
    ("AUDIO_TYPE", "UNSUPPORTED_FORMAT"),
    ("NO_RETRIEVAL_CONTEXT", "SOURCE_UNAVAILABLE"),  # sources exist but none matches the question
    ("SEARCH_KEY", "REMOTE_SERVICE_UNAVAILABLE"),
    ("FETCH_FAILED", "REMOTE_SERVICE_UNAVAILABLE"),
    ("HTTP_STATUS", "REMOTE_SERVICE_UNAVAILABLE"),
    ("TOOL_TIMEOUT", "TOOL_FAILURE"),  # a local handler ran out of time; not a remote outage
    ("TOOL_RESULT_INVALID", "TOOL_FAILURE"),  # a handler returned a malformed result; not bad user input
    ("TIMEOUT", "REMOTE_SERVICE_UNAVAILABLE"),
    ("NOT_FOUND", "SOURCE_UNAVAILABLE"),
    ("NO_SOURCES", "SOURCE_UNAVAILABLE"),
    ("INDEX", "SOURCE_UNAVAILABLE"),
    ("EMPTY", "INPUT_INVALID"),
    ("INVALID", "INPUT_INVALID"),
    ("REQUIRED", "INPUT_INVALID"),
    ("TOO_LARGE", "INPUT_INVALID"),
    ("TOO_LONG", "INPUT_INVALID"),
    ("UNKNOWN_COMMAND", "INPUT_INVALID"),
    ("TOOL", "TOOL_FAILURE"),
    ("WEB", "TOOL_FAILURE"),
    ("CODING", "TOOL_FAILURE"),
    ("GIS", "TOOL_FAILURE"),
    ("OCR", "TOOL_FAILURE"),
)


def classify_error(status: str | None) -> str:
    code = (status or "").upper()
    if not code:
        return "INTERNAL_FAILURE"
    for needle, category in _RULES:
        if needle in code:
            return category
    return "INTERNAL_FAILURE"
