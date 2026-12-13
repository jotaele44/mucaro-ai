"""Scheduled tasks (Phase 4a): a prompt that Mucaro sends to its own chat on a simple cadence.

A schedule owns one conversation. When it is due, the scheduler thread submits the prompt there through
``work_runs.submit_message``, the same path a person's message takes, with the schedule's mode and model options.
Nothing is approved on the person's behalf: a run that needs a decision stops at the approval card and waits.

Rules:
- Cadences are plain: every N minutes (at least ``MIN_INTERVAL_MINUTES``), daily at a time, or weekly on a day at
  a time, in this computer's local time. There is no cron syntax.
- Schedules fire only while Mucaro is running. A time missed by more than ``MISSED_GRACE`` (the app was closed or
  asleep) is recorded as missed and not replayed; the next time is computed from now.
- A schedule whose chat is still busy (a run queued, running or waiting on the person) skips that time instead of
  piling up runs.
- Changes are audited as ``SCHEDULE_CHANGED`` without the prompt's words.
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any

from .config import Settings, settings
from .conversations import create_conversation, get_conversation
from .db import delete_payload, ensure_db, list_payloads, upsert_payload
from .governance_audit import record_governance_event
from .utils import stable_id, utc_now
from .work_runs import MODES, RunError, get_run, submit_message

LOG = logging.getLogger(__name__)

MIN_INTERVAL_MINUTES = 15
MAX_INTERVAL_MINUTES = 7 * 24 * 60
MAX_SCHEDULES = 50
MAX_TITLE_CHARS = 80
MAX_PROMPT_CHARS = 20000
MISSED_GRACE = timedelta(minutes=10)
POLL_SECONDS = 30
HISTORY_LIMIT = 20
WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_TIME = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_LOCK = threading.RLock()


class ScheduleError(ValueError):
    def __init__(self, status: str, detail: str, http_status: int = 400) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail
        self.http_status = http_status


# --- cadence ----------------------------------------------------------------------


def normalize_cadence(raw: Any) -> dict[str, Any]:
    """Validate a cadence and return it in canonical form."""
    if not isinstance(raw, dict):
        raise ScheduleError("ERROR_SCHEDULE_CADENCE_INVALID", "A schedule needs a cadence.")
    kind = raw.get("kind")
    if kind == "interval":
        try:
            minutes = int(raw.get("minutes"))
        except (TypeError, ValueError) as exc:
            raise ScheduleError("ERROR_SCHEDULE_CADENCE_INVALID", "Say how many minutes apart.") from exc
        if not MIN_INTERVAL_MINUTES <= minutes <= MAX_INTERVAL_MINUTES:
            raise ScheduleError(
                "ERROR_SCHEDULE_CADENCE_INVALID",
                f"Repeat every {MIN_INTERVAL_MINUTES} minutes to 7 days.",
            )
        return {"kind": "interval", "minutes": minutes}
    if kind in ("daily", "weekly"):
        at = str(raw.get("time") or "")
        if not _TIME.match(at):
            raise ScheduleError("ERROR_SCHEDULE_CADENCE_INVALID", "Give the time as HH:MM, 24-hour.")
        if kind == "daily":
            return {"kind": "daily", "time": at}
        weekday = str(raw.get("weekday") or "").lower()
        if weekday not in WEEKDAYS:
            raise ScheduleError("ERROR_SCHEDULE_CADENCE_INVALID", "Choose a day of the week.")
        return {"kind": "weekly", "weekday": weekday, "time": at}
    raise ScheduleError("ERROR_SCHEDULE_CADENCE_INVALID", "Cadence must be interval, daily or weekly.")


def next_run_after(cadence: dict[str, Any], after: datetime) -> datetime:
    """The first time strictly after ``after`` (aware), in UTC. Daily and weekly times are this computer's local time."""
    if cadence["kind"] == "interval":
        return (after + timedelta(minutes=int(cadence["minutes"]))).astimezone(timezone.utc)
    hour, minute = (int(part) for part in cadence["time"].split(":"))
    local = after.astimezone()
    day = local.date()
    for offset in range(0, 9):
        candidate_day = day + timedelta(days=offset)
        if cadence["kind"] == "weekly" and WEEKDAYS[candidate_day.weekday()] != cadence["weekday"]:
            continue
        # A naive local time made aware with astimezone() uses the offset in force on that day (DST-safe).
        candidate = datetime.combine(candidate_day, dtime(hour, minute)).astimezone()
        if candidate > after:
            return candidate.astimezone(timezone.utc)
    raise ScheduleError("ERROR_SCHEDULE_CADENCE_INVALID", "No next time could be found.")  # unreachable for valid input


def describe(cadence: dict[str, Any]) -> str:
    if cadence["kind"] == "interval":
        minutes = int(cadence["minutes"])
        if minutes % 1440 == 0:
            return f"Every {minutes // 1440} day{'s' if minutes != 1440 else ''}"
        if minutes % 60 == 0:
            return f"Every {minutes // 60} hour{'s' if minutes != 60 else ''}"
        return f"Every {minutes} minutes"
    if cadence["kind"] == "daily":
        return f"Daily at {cadence['time']}"
    return f"{cadence['weekday'].capitalize()}s at {cadence['time']}"


def _parse(stamp: str | None) -> datetime | None:
    if not stamp:
        return None
    parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _now() -> datetime:
    return datetime.now(timezone.utc)


# --- storage -------------------------------------------------------------------------


def _all(cfg: Settings) -> list[dict[str, Any]]:
    ensure_db(cfg.sqlite_path)
    return list_payloads("schedules", cfg.sqlite_path)


def _get(schedule_id: str, cfg: Settings) -> dict[str, Any]:
    for row in _all(cfg):
        if row.get("schedule_id") == schedule_id:
            return row
    raise ScheduleError("ERROR_SCHEDULE_NOT_FOUND", schedule_id, 404)


def _store(schedule: dict[str, Any], cfg: Settings) -> None:
    upsert_payload("schedules", "schedule_id", schedule, cfg.sqlite_path)


def _audit(action: str, schedule: dict[str, Any], cfg: Settings, extra: dict[str, Any] | None = None) -> None:
    # The prompt's words stay out of the audit; the schedule id, cadence and mode say what changed.
    details = {"action": action, "schedule_id": schedule["schedule_id"], "cadence": schedule["cadence"], "mode": schedule["mode"]}
    details.update(extra or {})
    record_governance_event("SCHEDULE_CHANGED", "user", details, cfg)


def public_view(schedule: dict[str, Any], cfg: Settings = settings) -> dict[str, Any]:
    view = {key: schedule.get(key) for key in (
        "schedule_id", "title", "prompt", "mode", "cadence", "enabled", "conversation_id", "created_at",
        "updated_at", "next_run_at", "last_fired_at", "last_outcome", "last_run_id", "missed_count", "history",
    )}
    view["options"] = dict(schedule.get("options") or {})
    view["cadence_label"] = describe(schedule["cadence"])
    view["last_run_state"] = None
    if schedule.get("last_run_id"):
        try:
            view["last_run_state"] = get_run(schedule["last_run_id"], cfg)["state"]
        except Exception:  # noqa: BLE001 - a pruned run only loses its state badge
            view["last_run_state"] = None
    return view


def _clean_text(value: Any, field: str, limit: int) -> str:
    text = str(value or "").strip()
    if not text:
        raise ScheduleError(f"ERROR_SCHEDULE_{field.upper()}_EMPTY", f"A schedule needs a {field}.")
    if len(text) > limit:
        raise ScheduleError(f"ERROR_SCHEDULE_{field.upper()}_TOO_LONG", f"The {field} is longer than {limit} characters.")
    return text


def _clean_mode(mode: Any) -> str:
    if mode not in MODES:
        raise ScheduleError("ERROR_SCHEDULE_MODE_INVALID", f"Mode must be one of {sorted(MODES)}.")
    return str(mode)


# --- operations ------------------------------------------------------------------------


def list_schedules(cfg: Settings = settings) -> list[dict[str, Any]]:
    return [public_view(row, cfg) for row in _all(cfg)]


def create_schedule(
    *, title: str, prompt: str, mode: str, cadence: dict[str, Any], options: dict[str, Any] | None = None, cfg: Settings = settings
) -> dict[str, Any]:
    with _LOCK:
        if len(_all(cfg)) >= MAX_SCHEDULES:
            raise ScheduleError("ERROR_SCHEDULE_LIMIT", f"Up to {MAX_SCHEDULES} schedules.", 409)
        clean_title = _clean_text(title, "title", MAX_TITLE_CHARS)
        clean_prompt = _clean_text(prompt, "prompt", MAX_PROMPT_CHARS)
        clean_mode = _clean_mode(mode)
        clean_cadence = normalize_cadence(cadence)
        opts = dict(options or {})
        conversation = create_conversation(f"Scheduled: {clean_title}", cfg, model=opts if opts.get("model_provider") else None)
        now = utc_now()
        schedule = {
            "schedule_id": stable_id("sched", clean_title, now, conversation["conversation_id"], length=12),
            "title": clean_title,
            "prompt": clean_prompt,
            "mode": clean_mode,
            "options": opts,
            "cadence": clean_cadence,
            "enabled": True,
            "conversation_id": conversation["conversation_id"],
            "created_at": now,
            "updated_at": now,
            "next_run_at": _iso(next_run_after(clean_cadence, _now())),
            "last_fired_at": None,
            "last_outcome": None,
            "last_run_id": None,
            "missed_count": 0,
            "history": [],
        }
        _store(schedule, cfg)
        _audit("CREATED", schedule, cfg)
        return public_view(schedule, cfg)


def update_schedule(schedule_id: str, changes: dict[str, Any], cfg: Settings = settings) -> dict[str, Any]:
    with _LOCK:
        schedule = _get(schedule_id, cfg)
        before_enabled = bool(schedule.get("enabled"))
        if changes.get("title") is not None:
            schedule["title"] = _clean_text(changes["title"], "title", MAX_TITLE_CHARS)
        if changes.get("prompt") is not None:
            schedule["prompt"] = _clean_text(changes["prompt"], "prompt", MAX_PROMPT_CHARS)
        if changes.get("mode") is not None:
            schedule["mode"] = _clean_mode(changes["mode"])
        if changes.get("options") is not None:
            schedule["options"] = dict(changes["options"])
        reschedule = False
        if changes.get("cadence") is not None:
            schedule["cadence"] = normalize_cadence(changes["cadence"])
            reschedule = True
        if changes.get("enabled") is not None:
            schedule["enabled"] = changes["enabled"] is True
            # Resuming starts from now; times that passed while paused are not made up.
            reschedule = reschedule or (schedule["enabled"] and not before_enabled)
        if reschedule:
            schedule["next_run_at"] = _iso(next_run_after(schedule["cadence"], _now()))
        schedule["updated_at"] = utc_now()
        _store(schedule, cfg)
        action = "UPDATED"
        if before_enabled != schedule["enabled"]:
            action = "RESUMED" if schedule["enabled"] else "PAUSED"
        _audit(action, schedule, cfg)
        return public_view(schedule, cfg)


def delete_schedule(schedule_id: str, cfg: Settings = settings) -> dict[str, Any]:
    """Remove the schedule. Its chat and the runs it started stay, as the record of what it did."""
    with _LOCK:
        schedule = _get(schedule_id, cfg)
        delete_payload("schedules", "schedule_id", schedule_id, cfg.sqlite_path)
        _audit("DELETED", schedule, cfg)
        return {"schedule_id": schedule_id, "conversation_id": schedule["conversation_id"]}


def _record(schedule: dict[str, Any], at: str, outcome: str, run_id: str | None = None, detail: str | None = None) -> None:
    entry = {"at": at, "outcome": outcome}
    if run_id:
        entry["run_id"] = run_id
    if detail:
        entry["detail"] = detail[:200]
    schedule["history"] = ([entry] + list(schedule.get("history") or []))[:HISTORY_LIMIT]
    schedule["last_outcome"] = outcome
    if run_id:
        schedule["last_run_id"] = run_id


def _fire(schedule: dict[str, Any], key: str, cfg: Settings) -> str:
    """Submit the prompt to the schedule's chat. Returns the outcome; never raises for an expected refusal."""
    now = utc_now()
    schedule["last_fired_at"] = now
    if get_conversation(schedule["conversation_id"], cfg) is None:
        schedule["enabled"] = False
        _record(schedule, now, "CHAT_DELETED", detail="The schedule's chat was deleted, so the schedule was paused.")
        return "CHAT_DELETED"
    try:
        result = submit_message(
            schedule["conversation_id"],
            schedule["prompt"],
            mode=schedule["mode"],
            options=dict(schedule.get("options") or {}),
            idempotency_key=f"schedule:{schedule['schedule_id']}:{key}",
            require_idle=True,
            cfg=cfg,
        )
    except RunError as exc:
        if exc.status == "ERROR_RUN_CONFLICTING_ACTIVE":
            _record(schedule, now, "SKIPPED_BUSY", detail="The chat was still busy with an earlier run.")
            return "SKIPPED_BUSY"
        _record(schedule, now, "FAILED_TO_START", detail=f"{exc.status}: {exc.detail}")
        return "FAILED_TO_START"
    run = result["run"]
    outcome = "STARTED" if result["status"] == "RUN_SUBMITTED" else "ALREADY_STARTED"
    _record(schedule, now, outcome, run_id=run["run_id"])
    return outcome


def run_now(schedule_id: str, cfg: Settings = settings) -> dict[str, Any]:
    """Send the prompt now. The regular next time is kept."""
    with _LOCK:
        schedule = _get(schedule_id, cfg)
        outcome = _fire(schedule, f"manual:{utc_now()}", cfg)
        schedule["updated_at"] = utc_now()
        _store(schedule, cfg)
        return {"outcome": outcome, "schedule": public_view(schedule, cfg)}


def tick(cfg: Settings = settings, now: datetime | None = None) -> list[dict[str, Any]]:
    """Fire every enabled schedule that is due. Returns what happened, for tests and logs."""
    moment = now or _now()
    happened: list[dict[str, Any]] = []
    with _LOCK:
        for schedule in _all(cfg):
            if not schedule.get("enabled"):
                continue
            due = _parse(schedule.get("next_run_at"))
            if due is None or due > moment:
                continue
            if moment - due > MISSED_GRACE:
                schedule["missed_count"] = int(schedule.get("missed_count") or 0) + 1
                _record(schedule, _iso(due), "MISSED", detail="Mucaro was not running at this time.")
                outcome = "MISSED"
            else:
                outcome = _fire(schedule, _iso(due), cfg)
            if schedule.get("enabled"):
                schedule["next_run_at"] = _iso(next_run_after(schedule["cadence"], moment))
            schedule["updated_at"] = utc_now()
            _store(schedule, cfg)
            happened.append({"schedule_id": schedule["schedule_id"], "outcome": outcome})
    return happened


# --- the scheduler thread ------------------------------------------------------------------

_RUNNING: dict[str, threading.Event] = {}
_RUNNING_LOCK = threading.Lock()


def start_scheduler(cfg: Settings = settings, *, poll_seconds: float = POLL_SECONDS) -> threading.Event | None:
    """Start one scheduler thread per database. Returns its stop event, or None when one is already running."""
    key = str(cfg.sqlite_path)
    with _RUNNING_LOCK:
        if key in _RUNNING and not _RUNNING[key].is_set():
            return None
        stop = threading.Event()
        _RUNNING[key] = stop

    def loop() -> None:
        while not stop.is_set():
            try:
                tick(cfg)
            except Exception:  # noqa: BLE001 - one bad tick must not end scheduling; it is logged and retried
                LOG.exception("scheduler tick failed")
            stop.wait(poll_seconds)

    threading.Thread(target=loop, name="mucaro-scheduler", daemon=True).start()
    return stop


def stop_scheduler(cfg: Settings = settings) -> None:
    with _RUNNING_LOCK:
        stop = _RUNNING.pop(str(cfg.sqlite_path), None)
    if stop is not None:
        stop.set()
