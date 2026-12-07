"""
reminder_store.py

Local SQLite storage and scheduling logic for one-off and recurring reminders
(e.g. contract cancellation deadlines with multi-day advance notice, monthly
bills, periodic chores).

Supports:
  - One-off deadlines: `YYYY-MM-DD` (defaults to 09:00 local) or `YYYY-MM-DD HH:MM`
  - Recurring rules: `daily`, `weekly`, `monthly`, `yearly`, or
    `every <N> days|weeks|months|years`
  - Advance-notice warnings: e.g. `advance_days="30,7,1"` for contract notice windows
  - Snoozing & completion: completing a recurring reminder automatically advances
    `due_at` to the next scheduled occurrence and clears `notified_stages`.
"""

import calendar
import datetime as dt
import json
import os
import re

from butwhygarmin.db_setup import DB_PATH, get_connection

DEFAULT_REMINDER_TIME = "09:00"
_EVERY_RE = re.compile(r"^every\s+(\d+)\s+(day|days|week|weeks|month|months|year|years)$")


def is_quiet_hours(now_local: dt.datetime | None = None) -> bool:
    """True during configured quiet hours (mirrors PROACTIVE_QUIET_START/END without circular imports)."""
    start = int(os.getenv("PROACTIVE_QUIET_START", "21")) % 24
    end = int(os.getenv("PROACTIVE_QUIET_END", "8")) % 24
    if start == end:
        return False
    hour = (now_local or dt.datetime.now()).hour
    if start > end:
        return hour >= start or hour < end
    return start <= hour < end


def _now_utc_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def parse_due_at(raw: str) -> tuple[str, int]:
    """
    Parse `YYYY-MM-DD` or `YYYY-MM-DD HH:MM` / `YYYY-MM-DDTHH:MM`.
    Returns `(normalized_YYYY_MM_DD_HH_MM, has_explicit_time_0_or_1)`.
    """
    cleaned = (raw or "").strip().replace("T", " ")
    if not cleaned:
        raise ValueError("due_at cannot be empty (use YYYY-MM-DD or YYYY-MM-DD HH:MM).")

    if len(cleaned) == 10:
        d = dt.date.fromisoformat(cleaned)
        return f"{d.isoformat()} {DEFAULT_REMINDER_TIME}", 0

    try:
        parsed = dt.datetime.fromisoformat(cleaned[:16])
    except ValueError as exc:
        raise ValueError(
            f"Invalid due_at '{raw}'. Use YYYY-MM-DD or YYYY-MM-DD HH:MM."
        ) from exc
    return parsed.strftime("%Y-%m-%d %H:%M"), 1


def normalize_recurrence(raw: str | None) -> str | None:
    """Validate and normalize recurrence strings."""
    if not raw:
        return None
    cleaned = " ".join(raw.strip().lower().split())
    if cleaned in ("none", "once", "one-off"):
        return None
    if cleaned in ("daily", "weekly", "monthly", "yearly"):
        return cleaned
    match = _EVERY_RE.match(cleaned)
    if match:
        n = int(match.group(1))
        unit = match.group(2).rstrip("s")
        if n <= 0:
            raise ValueError("Recurrence interval must be positive.")
        if n == 1:
            return {"day": "daily", "week": "weekly", "month": "monthly", "year": "yearly"}[unit]
        return f"every {n} {unit}s"
    raise ValueError(
        f"Unsupported recurrence '{raw}'. Use daily, weekly, monthly, yearly, or 'every N days/weeks/months/years'."
    )


def normalize_advance_days(raw: str | list[int] | None) -> str | None:
    """Normalize advance notice days (e.g. '30, 7, 1' or [30, 7, 1]) -> '30,7,1'."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, int):
        nums = [raw]
    elif isinstance(raw, list):
        nums = [int(x) for x in raw]
    else:
        nums = [int(part.strip()) for part in str(raw).split(",") if part.strip()]
    positive = sorted({n for n in nums if n > 0}, reverse=True)
    return ",".join(str(n) for n in positive) if positive else None


def _parse_advance_list(raw: str | None) -> list[int]:
    if not raw:
        return []
    return [int(x) for x in raw.split(",") if x.strip().isdigit() and int(x) > 0]


def _add_months(ts: dt.datetime, months: int) -> dt.datetime:
    total_months = (ts.year * 12 + (ts.month - 1)) + months
    year, zero_month = divmod(total_months, 12)
    month = zero_month + 1
    day = min(ts.day, calendar.monthrange(year, month)[1])
    return ts.replace(year=year, month=month, day=day)


def advance_due_at(due_at: str, recurrence: str) -> str:
    """Advance a `YYYY-MM-DD HH:MM` timestamp by one recurrence interval."""
    ts = dt.datetime.strptime(due_at, "%Y-%m-%d %H:%M")
    rec = normalize_recurrence(recurrence)
    if rec == "daily":
        nxt = ts + dt.timedelta(days=1)
    elif rec == "weekly":
        nxt = ts + dt.timedelta(weeks=1)
    elif rec == "monthly":
        nxt = _add_months(ts, 1)
    elif rec == "yearly":
        nxt = _add_months(ts, 12)
    else:
        match = _EVERY_RE.match(rec or "")
        if not match:
            raise ValueError(f"Cannot advance recurrence '{recurrence}'.")
        n = int(match.group(1))
        unit = match.group(2).rstrip("s")
        if unit == "day":
            nxt = ts + dt.timedelta(days=n)
        elif unit == "week":
            nxt = ts + dt.timedelta(weeks=n)
        elif unit == "month":
            nxt = _add_months(ts, n)
        else:
            nxt = _add_months(ts, 12 * n)
    return nxt.strftime("%Y-%m-%d %H:%M")


def _row_to_dict(row) -> dict:
    item = dict(row)
    try:
        item["notified_stages"] = json.loads(item.get("notified_stages") or "[]")
    except json.JSONDecodeError:
        item["notified_stages"] = []
    return item


# --------------------------------------------------------------------------
# CRUD operations
# --------------------------------------------------------------------------


def create_reminder(
    title: str,
    due_at: str,
    *,
    notes: str | None = None,
    recurrence: str | None = None,
    advance_days: str | list[int] | None = None,
    db_path: str = DB_PATH,
) -> dict:
    cleaned_title = " ".join((title or "").split()).strip()
    if not cleaned_title:
        raise ValueError("Reminder title cannot be empty.")

    norm_due, explicit_time = parse_due_at(due_at)
    norm_rec = normalize_recurrence(recurrence)
    norm_adv = normalize_advance_days(advance_days)
    clean_notes = notes.strip() if notes and notes.strip() else None

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO reminders (
                title, notes, due_at, has_explicit_time, recurrence,
                advance_days, status, notified_stages, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, 'active', '[]', ?)
            """,
            (
                cleaned_title,
                clean_notes,
                norm_due,
                explicit_time,
                norm_rec,
                norm_adv,
                _now_utc_iso(),
            ),
        )
        row = conn.execute("SELECT * FROM reminders WHERE id = ?", (cursor.lastrowid,)).fetchone()
    return _row_to_dict(row)


def get_reminder(reminder_id: int, db_path: str = DB_PATH) -> dict | None:
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
    return _row_to_dict(row) if row is not None else None


def list_reminders(include_done: bool = False, db_path: str = DB_PATH) -> list[dict]:
    with get_connection(db_path) as conn:
        if include_done:
            rows = conn.execute(
                "SELECT * FROM reminders ORDER BY status ASC, due_at ASC, id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM reminders WHERE status = 'active' ORDER BY due_at ASC, id ASC"
            ).fetchall()
    return [_row_to_dict(r) for r in rows]


def complete_reminder(
    reminder_id: int,
    db_path: str = DB_PATH,
    now_local: dt.datetime | None = None,
) -> dict | None:
    """
    Mark a reminder done. If recurring, advances `due_at` to the next future
    occurrence and keeps it active; otherwise sets `status='done'`.
    """
    item = get_reminder(reminder_id, db_path)
    if item is None:
        return None

    now = now_local or dt.datetime.now()
    if item["recurrence"]:
        next_due = advance_due_at(item["due_at"], item["recurrence"])
        # If overdue by several intervals, catch up to the next future occurrence.
        while dt.datetime.strptime(next_due, "%Y-%m-%d %H:%M") <= now:
            next_due = advance_due_at(next_due, item["recurrence"])
        with get_connection(db_path) as conn:
            conn.execute(
                """
                UPDATE reminders
                SET due_at = ?, snoozed_until = NULL, notified_stages = '[]', status = 'active'
                WHERE id = ?
                """,
                (next_due, reminder_id),
            )
        updated = get_reminder(reminder_id, db_path)
        updated["advanced_recurring"] = True
        return updated

    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE reminders SET status = 'done', snoozed_until = NULL WHERE id = ?",
            (reminder_id,),
        )
    updated = get_reminder(reminder_id, db_path)
    updated["advanced_recurring"] = False
    return updated


def snooze_reminder(
    reminder_id: int,
    delta: dt.timedelta,
    db_path: str = DB_PATH,
    now_local: dt.datetime | None = None,
) -> dict | None:
    item = get_reminder(reminder_id, db_path)
    if item is None:
        return None
    until = (now_local or dt.datetime.now()) + delta
    until_str = until.strftime("%Y-%m-%d %H:%M")
    with get_connection(db_path) as conn:
        conn.execute(
            "UPDATE reminders SET snoozed_until = ?, status = 'active' WHERE id = ?",
            (until_str, reminder_id),
        )
    return get_reminder(reminder_id, db_path)


def delete_reminder(reminder_id: int, db_path: str = DB_PATH) -> bool:
    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM reminders WHERE id = ?", (reminder_id,))
        return cursor.rowcount > 0


# --------------------------------------------------------------------------
# Due-check scheduler logic
# --------------------------------------------------------------------------


def get_due_notifications(
    now_local: dt.datetime | None = None,
    db_path: str = DB_PATH,
) -> list[dict]:
    """
    Evaluate all active reminders and return notification events ready to send
    now: `{"reminder": dict, "stage_key": str, "kind": "due"|"advance"|"snooze", "days_left": int}`.

    Respects quiet hours unless the user explicitly set a clock time on a due
    reminder (`has_explicit_time == 1`).
    """
    now = now_local or dt.datetime.now()
    in_quiet = is_quiet_hours(now)
    active = list_reminders(include_done=False, db_path=db_path)
    ready: list[dict] = []

    for rem in active:
        notified = set(rem["notified_stages"])
        due_dt = dt.datetime.strptime(rem["due_at"], "%Y-%m-%d %H:%M")

        # 1. Snooze check takes precedence.
        if rem["snoozed_until"]:
            snooze_dt = dt.datetime.strptime(rem["snoozed_until"], "%Y-%m-%d %H:%M")
            if now < snooze_dt:
                continue
            if in_quiet and not rem["has_explicit_time"]:
                continue
            stage_key = f"snooze:{rem['snoozed_until']}"
            if stage_key not in notified:
                days_left = (due_dt.date() - now.date()).days
                ready.append(
                    {
                        "reminder": rem,
                        "stage_key": stage_key,
                        "kind": "snooze",
                        "days_left": days_left,
                    }
                )
            continue

        # 2. Exact due time reached.
        if now >= due_dt:
            if in_quiet and not rem["has_explicit_time"]:
                continue
            stage_key = f"due:{rem['due_at']}"
            if stage_key not in notified:
                ready.append(
                    {
                        "reminder": rem,
                        "stage_key": stage_key,
                        "kind": "due",
                        "days_left": 0,
                    }
                )
            continue

        # 3. Advance-notice milestones (e.g., 30d, 7d, 1d before contract deadline).
        if in_quiet:
            continue
        adv_list = _parse_advance_list(rem["advance_days"])
        if adv_list:
            days_until = (due_dt.date() - now.date()).days
            # Pick the tightest applicable advance window that hasn't fired yet.
            matching = [d for d in sorted(adv_list) if 0 < days_until <= d]
            if matching:
                target_d = matching[0]
                stage_key = f"advance:{target_d}d:{due_dt.date().isoformat()}"
                if stage_key not in notified:
                    ready.append(
                        {
                            "reminder": rem,
                            "stage_key": stage_key,
                            "kind": "advance",
                            "days_left": days_until,
                        }
                    )

    return ready


def mark_notified(reminder_id: int, stage_key: str, db_path: str = DB_PATH) -> None:
    item = get_reminder(reminder_id, db_path)
    if item is None:
        return
    stages = list(item["notified_stages"])
    if stage_key not in stages:
        stages.append(stage_key)
    with get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE reminders
            SET notified_stages = ?, last_notified_at = ?
            WHERE id = ?
            """,
            (json.dumps(stages), _now_utc_iso(), reminder_id),
        )


def format_reminders_for_llm(include_done: bool = False, db_path: str = DB_PATH) -> str:
    items = list_reminders(include_done=include_done, db_path=db_path)
    if not items:
        return "No active reminders."
    lines = ["Reminders (soonest first):"]
    for r in items:
        rec = f" · repeats {r['recurrence']}" if r["recurrence"] else ""
        adv = f" · warn {r['advance_days']}d before" if r["advance_days"] else ""
        snz = f" · snoozed until {r['snoozed_until']}" if r["snoozed_until"] else ""
        notes = f" — {r['notes']}" if r["notes"] else ""
        status_tag = f" [{r['status']}]" if r["status"] != "active" else ""
        lines.append(f"  - [#{r['id']}] {r['due_at']}{status_tag} {r['title']}{rec}{adv}{snz}{notes}")
    return "\n".join(lines)
