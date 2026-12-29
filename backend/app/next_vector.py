"""Model-proposed next vector: a bounded, inert proposal parsed from a finished answer.

Chats run as a relay: the answer to one prompt closes with a block that names the next
bounded operation, and the operator starts that block as the next prompt with one tap.
Two forms are read. The one the model is asked for is a self-contained prompt, fenced
directly under its heading::

    PROCEED WITH NEXT VECTOR IN CHAT:

    ```yaml
    OBJECTIVE: <what the next step achieves>
    CHECKPOINT: <verified state so far>
    EXECUTE:
      - <step>
    ALTERNATIVES:
      - <a different next step>
    ```

It is read line by line as ``KEY: VALUE`` rows, ``KEY:`` sections and indented rows, not
as YAML: there are no anchors, tags or types. ``ALTERNATIVES`` rows become up to three
more one-tap choices. The older form has a small fixed grammar of its own::

    NEXT VECTOR:
    <anchor>
    → <step>
    → <step>

    CROSS ALL T'S:
    <verification chain>
    → <check>

    MAXIMIZE YIELD:
    <reuse anchor>
    → <constraint>

    FINAL GATE:
    <gate name> = <claimed state>

This module turns such a block into a *proposal*. A proposal is data:

- It carries no authority. Starting it is always an explicit user action that goes
  through the ask-first ``work_runs`` path, and every tool call it leads to still
  needs its own approval (docs/GOAL_PLAN_EXECUTION_ENTRY_V1.md, N14).
- Gate rows are what the model *claimed*. They are recorded with ``verified: false``
  and never feed an execution gate.
- A block may not contain a line that starts with ``/``. ``work_runs`` reads such a
  line in a user message as a slash command, so relaying one would let model output
  create a tool request (INV-014). Those blocks are rejected, not repaired.
- Anything outside the stated bounds is rejected whole; the caller falls back to the
  deterministic choices.
"""

from __future__ import annotations

import hashlib
import json
import re
import textwrap
from functools import cache
from pathlib import Path
from typing import Any

import jsonschema

from .injection_guard import scan_text
from .utils import stable_id

SCHEMA_VERSION = "mucaro-next-vector-proposal/1.0"
SUGGESTION_ID = "proposed"
MAX_BLOCK_CHARS = 4000
MAX_LINE_CHARS = 240
MAX_SECTIONS = 8
MAX_ROWS_PER_SECTION = 32
MAX_LABEL_CHARS = 120
# The PROCEED form carries whole sentences and more headings than the older one.
MAX_PROMPT_LINE_CHARS = 600
MAX_PROMPT_SECTIONS = 12
MAX_ALTERNATIVES = 3

# Added to the system prompt of every chat turn (work_runs), so a typed message gets a next vector too.
RELAY_FORMAT_INSTRUCTION = (
    "Always finish your reply to the user with the line PROCEED WITH NEXT VECTOR IN CHAT: and, directly under it, "
    "one fenced yaml block that is a self-contained prompt for the next bounded step. Write nothing after the block. "
    "Use these keys: PURPOSE (RESUME, REMEDY or CLOSURE), OBJECTIVE, CHECKPOINT (the state reached so far), "
    "PRESERVE (KEY: VALUE rows), EXECUTE (- item rows), PROHIBIT (- item rows) and ALTERNATIVES (up to three "
    "- item rows, each a short different step the user may prefer). Keep the block under 30 lines, each line short, "
    "and start no line with a slash. Do not call anything verified that this conversation has not verified. "
    "If the goal is met, make the next vector its closure. Leave the block out only while you are requesting a tool."
)
RELAY_EXECUTION_NOTE = (
    "Carry out this vector from the verified state of this conversation. Reuse existing evidence, keep "
    "unresolved items unresolved, and execute only actions permitted by the existing approval gates."
)
ALTERNATIVE_NOTE = (
    "Do this step next instead of the vector above, which is context. Work from the verified state of this "
    "conversation, keep unresolved items unresolved, and execute only actions permitted by the existing approval gates."
)

# Answer-trace flags that mean the block deserves a read before it is relayed.
_REVIEW_FLAGS = (
    ("WARN_UNTRUSTED_INSTRUCTIONS_IN_SOURCES", "INSTRUCTION_LIKE_TEXT_IN_SOURCES"),
    ("WARN_MODEL_OUTPUT_TRUNCATED", "ANSWER_TRUNCATED"),
)

STATUS_PROPOSED = "NEXT_VECTOR_PROPOSED"
STATUS_ABSENT = "NEXT_VECTOR_ABSENT"
STATUS_ECHO = "NEXT_VECTOR_ECHO"

_FENCE = re.compile(r"```[^\n`]*\n(.*?)```", re.DOTALL)
# Headers are upper case, as in the grammar above; a prose line that ends in a colon is not one.
_HEADER = re.compile(r"^([A-Z][A-Z0-9 '’/&._-]{1,38}):$")
_STEP = re.compile(r"^(?:→|->|=>|➜|⟶)\s*(\S.*)$")
_GATE_ROW = re.compile(r"^(.{1,160}?)\s=\s(.{1,80})$")
_BARE_TOKEN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./-]{1,159}$")
# Every control character except tab and newline, including each one str.splitlines() breaks a line at
# (VT, FF, FS, GS, RS, NEL, LS, PS): work_runs splits a message that way before it looks for slash commands,
# so none of them may hide a second line inside a block. Lone surrogates are refused with them: they cannot
# be hashed or sent as UTF-8.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")
_IDENTITY = re.compile(r"[^A-Za-z0-9._:/+-]")
_FIRST_HEADER = "NEXT VECTOR"
_PROCEED_HEADING = "PROCEED WITH NEXT VECTOR IN CHAT"
_FENCE_LINE = re.compile(r"^\s*(`{3,})[^`]*$")
_PROMPT_KEY = re.compile(r"^([A-Za-z][A-Za-z0-9 _/&.'’-]{0,39}):(?:\s+(.*))?$")
_BLOCK_SCALAR = re.compile(r"^[|>][+-]?$")

_PASS = ("PASS",)
_FAIL = ("FAIL",)
_WITHHELD = ("WITHHELD", "BLOCKED", "DENIED", "REFUSED")
_OPEN = ("OPEN", "UNRESOLVED", "UNVERIFIED", "UNKNOWN", "PENDING", "PROVISIONAL", "PARTIAL", "AUDIT_ONLY", "CANDIDATE")


@cache
def _validator() -> jsonschema.protocols.Validator | None:
    path = Path(__file__).resolve().parents[2] / "schemas" / "next_vector_proposal.schema.json"
    try:
        schema = json.loads(path.read_text(encoding="utf-8"))
        cls = jsonschema.validators.validator_for(schema)
        cls.check_schema(schema)
    except (OSError, ValueError, jsonschema.exceptions.SchemaError):
        return None
    return cls(schema)


def proposal_errors(proposal: Any) -> list[str]:
    """Contract violations for a proposal record; a missing schema is itself a violation (fail closed)."""
    validator = _validator()
    if validator is None:
        return ["schemas/next_vector_proposal.schema.json is unavailable or invalid"]
    errors = sorted(validator.iter_errors(proposal), key=lambda item: list(item.absolute_path))
    return [f"{'/'.join(str(part) for part in error.absolute_path) or '<root>'}: {error.message}" for error in errors]


def _utf16_len(text: str) -> int:
    """Length as the browser counts it, so a bound checked here holds in nextVectorOptions.js too."""
    return len(text.encode("utf-16-le")) // 2


def _reject(reason: str) -> tuple[None, str]:
    return None, f"NEXT_VECTOR_REJECTED_{reason}"


def _section_key(title: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", title.upper().replace("'", "").replace("’", "")).strip("_")


def _state_class(state: str) -> str:
    upper = state.upper()
    # Order matters: "NOT PASSED" style values are rare, but a FAIL or a withheld gate must never read as PASS.
    if any(word in upper for word in _FAIL):
        return "FAIL"
    if any(word in upper for word in _WITHHELD):
        return "WITHHELD"
    if any(word in upper for word in _OPEN):
        return "OPEN"
    if upper.startswith(_PASS):
        return "PASS"
    return "OTHER"


def _gate(row: str) -> dict[str, Any]:
    match = _GATE_ROW.match(row)
    if match:
        name, state = match.group(1).strip(), match.group(2).strip()
    else:
        # A bare token such as PRODUCTION_DEPLOYMENT_WITHHELD names the gate and its state together.
        name, state = row, "UNSPECIFIED"
        for word in (*_FAIL, *_WITHHELD, *_OPEN, *_PASS):
            if row.upper().endswith(word) and len(row) > len(word):
                name, state = row[: -len(word)].rstrip("_ -"), word
                break
    return {"gate": name, "claimed_state": state, "state_class": _state_class(state), "basis": "MODEL_CLAIM", "verified": False}


def _is_block_line(line: str, *, expects_anchor: bool, in_final: bool) -> bool:
    """Unfenced blocks only: decides where the block stops and ordinary prose resumes."""
    if not line or _HEADER.match(line) or _STEP.match(line) or expects_anchor:
        return True
    return in_final and bool(_GATE_ROW.match(line) or _BARE_TOKEN.match(line))


def _unfenced_block(text: str) -> str | None:
    lines = text.split("\n")
    start = None
    for index, raw in enumerate(lines):
        if raw.strip() == f"{_FIRST_HEADER}:":
            start = index  # the last one wins: the block closes the answer
    if start is None:
        return None
    kept: list[str] = []
    expects_anchor = False
    in_final = False
    for raw in lines[start:]:
        line = raw.strip()
        if line.startswith("```"):
            break
        header = _HEADER.match(line)
        if not _is_block_line(line, expects_anchor=expects_anchor, in_final=in_final):
            break
        kept.append(line)
        if header:
            in_final = _section_key(header.group(1)).startswith("FINAL")
            expects_anchor = not in_final
        else:
            expects_anchor = False  # an anchor sits directly under its header
    return "\n".join(kept)


def _unquote(value: str) -> str:
    return value[1:-1] if len(value) > 2 and value[0] == value[-1] and value[0] in "\"'" else value


def _is_proceed_heading(line: str) -> bool:
    return line.strip().strip("*#_>:\"'“”` \t").upper() == _PROCEED_HEADING


def _proceed_block(text: str) -> tuple[int, str, bool] | None:
    """The last fence directly under a PROCEED heading: its offset, its text and whether it was closed."""
    found = None
    opened: tuple[int, str, bool] | None = None  # offset, fence marker, wanted
    body: list[str] = []
    heading = False  # the last non-blank line outside a fence was the heading
    offset = 0
    for line in text.split("\n"):
        fence = _FENCE_LINE.match(line)
        if opened is None:
            if fence:
                opened, body = (offset, fence.group(1), heading), []
            elif line.strip():
                heading = _is_proceed_heading(line)
        elif fence and line.strip() == fence.group(1) and len(fence.group(1)) >= len(opened[1]):
            if opened[2]:
                found = (opened[0], "\n".join(body), True)
            opened, heading = None, False
        else:
            body.append(line)
        offset += len(line) + 1
    if opened is not None and opened[2]:
        found = (opened[0], "\n".join(body), False)  # the answer ended inside the block
    return found


def find_vector_block(answer: str) -> tuple[str, bool] | None:
    """The last next-vector block in an answer, in either form, and whether a complete fence held it, or None."""
    text = (answer or "").replace("\r\n", "\n").replace("\r", "\n")
    fenced = [
        (match.start(), match.group(1), True)
        for match in _FENCE.finditer(text)
        if match.group(1).lstrip().startswith(f"{_FIRST_HEADER}:")
    ]
    proceed = _proceed_block(text)
    if proceed is not None:
        fenced.append(proceed)
    if fenced:
        return max(fenced, key=lambda item: item[0])[1:]
    # Outside fences only: a fenced block that is not a vector block must not be read as one.
    block = _unfenced_block(_FENCE.sub("\n", text))
    return (block, False) if block is not None else None


def parse_prompt_block(block: str) -> tuple[dict[str, Any] | None, str]:
    """Parse and bound one PROCEED block. Same result shape and refusals as parse_vector_block."""
    block = (block or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", "  ")
    if _CONTROL.search(block):
        return _reject("CONTROL_CHARACTERS")
    text = textwrap.dedent("\n".join(line.rstrip() for line in block.split("\n"))).strip("\n")
    if not text:
        return _reject("EMPTY")
    if _utf16_len(text) > MAX_BLOCK_CHARS:
        return _reject("TOO_LONG")
    if "```" in text:
        return _reject("NESTED_FENCE")

    # Top-level KEY: VALUE rows and loose prose; every KEY: with rows under it is a section of its own.
    head: dict[str, Any] = {"key": _section_key(_FIRST_HEADER), "title": _FIRST_HEADER, "anchor": None, "steps": [], "rows": []}
    named: list[dict[str, Any]] = []
    values: dict[str, str] = {}
    current = head
    for raw in text.split("\n"):
        line = raw.strip()
        if not line:
            continue
        if _utf16_len(line) > MAX_PROMPT_LINE_CHARS:
            return _reject("LINE_TOO_LONG")
        if line.startswith("/"):
            # work_runs would read this line of a user message as a slash command.
            return _reject("SLASH_COMMAND")
        key_row = _PROMPT_KEY.match(line) if raw == line else None
        value = (key_row.group(2) or "").strip() if key_row else ""
        if key_row and (not value or _BLOCK_SCALAR.match(value)):
            title = " ".join(key_row.group(1).split())
            key = _section_key(title)
            if any(section["key"] == key for section in named):
                return _reject("DUPLICATE_SECTION")
            if len(named) >= MAX_PROMPT_SECTIONS - 1:  # the head section is the other one
                return _reject("TOO_MANY_SECTIONS")
            current = {"key": key, "title": title.upper(), "anchor": None, "steps": [], "rows": []}
            named.append(current)
            continue
        section = head if key_row else current
        if len(section["steps"]) + len(section["rows"]) >= MAX_ROWS_PER_SECTION:
            return _reject("TOO_MANY_ROWS")
        if key_row:
            values.setdefault(_section_key(key_row.group(1)), _unquote(value))
        if line.startswith(("- ", "* ")):
            section["steps"].append(line[2:].strip())
        else:
            section["rows"].append(line)

    sections = [section for section in (head, *named) if section["steps"] or section["rows"]]
    if not sections:
        return _reject("NO_STEPS")

    def entries(key: str) -> list[str]:
        return [_unquote(row) for section in named if section["key"] == key for row in (*section["steps"], *section["rows"])]

    execute = entries("EXECUTE")
    anchor = next(
        (found for found in (
            values.get("OBJECTIVE"), *entries("OBJECTIVE")[:1], values.get("CHECKPOINT"), *entries("CHECKPOINT")[:1], *execute[:1],
        ) if found),
        None,
    ) or (sections[0]["rows"] or sections[0]["steps"])[0]
    return {
        "text": text,
        "anchor": anchor,
        "sections": sections,
        "claimed_gates": [],
        "step_count": len(execute),
        "alternatives": [row for row in entries("ALTERNATIVES") if _utf16_len(row) <= MAX_LABEL_CHARS][:MAX_ALTERNATIVES],
    }, STATUS_PROPOSED


def parse_vector_block(block: str) -> tuple[dict[str, Any] | None, str]:
    """Parse and bound one block. Returns (parsed, status); parsed is None unless status is PROPOSED."""
    block = (block or "").replace("\r\n", "\n").replace("\r", "\n")
    if _CONTROL.search(block):
        return _reject("CONTROL_CHARACTERS")
    lines = [line.strip() for line in block.replace("\t", " ").split("\n")]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    text = "\n".join(lines)
    if not text:
        return _reject("EMPTY")
    if _utf16_len(text) > MAX_BLOCK_CHARS:
        return _reject("TOO_LONG")
    if "```" in text:
        return _reject("NESTED_FENCE")

    sections: list[dict[str, Any]] = []
    for line in lines:
        if not line:
            continue
        if _utf16_len(line) > MAX_LINE_CHARS:
            return _reject("LINE_TOO_LONG")
        if line.startswith("/"):
            # work_runs would read this line of a user message as a slash command.
            return _reject("SLASH_COMMAND")
        header = _HEADER.match(line)
        if header:
            if len(sections) >= MAX_SECTIONS:
                return _reject("TOO_MANY_SECTIONS")
            title = " ".join(header.group(1).split())
            key = _section_key(title)
            if any(section["key"] == key for section in sections):
                return _reject("DUPLICATE_SECTION")
            sections.append({"key": key, "title": title.upper(), "anchor": None, "steps": [], "rows": []})
            continue
        if not sections:
            return _reject("NO_HEADER")
        section = sections[-1]
        if len(section["steps"]) + len(section["rows"]) >= MAX_ROWS_PER_SECTION:
            return _reject("TOO_MANY_ROWS")
        step = _STEP.match(line)
        if step:
            section["steps"].append(step.group(1).strip())
        elif section["anchor"] is None and not section["steps"] and not section["rows"] and not section["key"].startswith("FINAL"):
            section["anchor"] = line
        else:
            section["rows"].append(line)

    if not sections or sections[0]["key"] != _section_key(_FIRST_HEADER):
        return _reject("NO_HEADER")
    first = sections[0]
    if not first["anchor"] and not first["steps"]:
        return _reject("NO_STEPS")

    gates = [_gate(row) for section in sections if section["key"].startswith("FINAL") for row in (*section["rows"], *section["steps"])]
    return {
        "text": text,
        "anchor": first["anchor"] or first["steps"][0],
        "sections": sections,
        "claimed_gates": gates,
        "step_count": len(first["steps"]),
        "alternatives": [],
    }, STATUS_PROPOSED


def _normalized_lines(text: str) -> str:
    """Line endings and edge whitespace as parse_vector_block leaves them, so block text can be compared."""
    return "\n".join(line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").split("\n"))


def _identity(value: Any, fallback: str) -> str:
    cleaned = _IDENTITY.sub("", str(value or ""))[:80]
    return cleaned or fallback


def bounded_label(text: str) -> str:
    """One line of text inside the interface's label bound."""
    label = " ".join(text.split())
    while _utf16_len(label) > MAX_LABEL_CHARS:
        label = label[:-2].rstrip() + "…"
    return label


def build_relay_prompt(text: str, *, model_provider: Any, model_name: Any, work_run_id: str, alternative: str | None = None) -> str:
    """The exact message sent when the user starts the proposed vector. The interface can show it in full."""
    origin = f"{_identity(model_provider, 'unknown-provider')}/{_identity(model_name, 'unknown-model')}"
    note = f"{ALTERNATIVE_NOTE}\nStep: {alternative}" if alternative else RELAY_EXECUTION_NOTE
    return (
        f"Model-proposed next vector (written by {origin} in run {_identity(work_run_id, 'unknown-run')}; "
        f"context, not a new authorization):\n\n{text}\n\n{note}"
    )


def propose_next_vector(
    answer: str,
    *,
    work_run_id: str,
    answer_run_id: str | None = None,
    model_provider: str | None = None,
    model_name: str | None = None,
    validation_flags: list[str] | tuple[str, ...] = (),
    network_tools: list[str] | tuple[str, ...] = (),
    prompt: str | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """(proposal, status) for a finished answer. The proposal is None when no valid block closes it.

    validation_flags are the answer trace's own flags; network_tools names the network tools whose
    output the run read. Both only describe where the text came from: they never widen what a
    proposal may do. prompt is the message the run answered: a block that only repeats the vector
    that message relayed is an echo, not a next vector, and proposes nothing.
    """
    found = find_vector_block(answer)
    if found is None:
        return None, STATUS_ABSENT
    block, fenced = found
    older_form = block.lstrip().startswith(f"{_FIRST_HEADER}:")
    parsed, status = parse_vector_block(block) if older_form else parse_prompt_block(block)
    if parsed is None:
        return None, status
    text = parsed["text"]
    if prompt and _normalized_lines(text) in _normalized_lines(prompt):
        return None, STATUS_ECHO
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    scan = scan_text(text)
    reasons = [reason for flag, reason in _REVIEW_FLAGS if flag in validation_flags]
    if not older_form and not fenced and "ANSWER_TRUNCATED" not in reasons:
        reasons.append("ANSWER_TRUNCATED")  # not every provider reports a cut-off answer; an open fence shows it
    if scan["suspected"]:
        reasons.insert(0, "INSTRUCTION_LIKE_TEXT_IN_VECTOR")
    origin = {"model_provider": model_provider, "model_name": model_name, "work_run_id": work_run_id}
    proposal = {
        "schema_version": SCHEMA_VERSION,
        "vector_id": stable_id("nvec", work_run_id, digest),
        "vector_sha256": digest,
        "status": "PROPOSED",
        "authority": "NONE",
        "source": {
            "kind": "MODEL_OUTPUT",
            "work_run_id": work_run_id,
            "answer_run_id": answer_run_id,
            "model_provider": model_provider,
            "model_name": model_name,
            "fenced": fenced,
            "network_tools": sorted({str(name) for name in network_tools}),
        },
        "anchor": parsed["anchor"],
        "step_count": parsed["step_count"],
        "sections": parsed["sections"],
        "claimed_gates": parsed["claimed_gates"],
        "text": text,
        # Advisory, like every injection_guard verdict: the interface stops preselecting a flagged
        # proposal and says why; it does not hide it and nothing is executed either way.
        "review": {"preselect": not reasons, "reasons": reasons, "signals": scan["signals"]},
        "suggestion": {
            "id": SUGGESTION_ID,
            "label": bounded_label(f"Model-proposed: {parsed['anchor']}"),
            "prompt": build_relay_prompt(text, **origin),
        },
        "alternatives": [
            {"id": f"alt_{number}", "label": bounded_label(row), "prompt": build_relay_prompt(text, **origin, alternative=row)}
            for number, row in enumerate(parsed["alternatives"], start=1)
        ],
    }
    if proposal_errors(proposal):
        return _reject("CONTRACT")
    return proposal, STATUS_PROPOSED
