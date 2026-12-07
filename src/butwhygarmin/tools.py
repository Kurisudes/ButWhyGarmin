"""
tools.py

Shared, pure-Python domain tool layer for ButWhyGarmin.

Every data-retrieval and write action lives here ONCE with zero dependency on
any specific LLM SDK or transport protocol. Two thin adapters wrap this module:
  1. `llm_engine.py` — binds `ToolSession` directly into Gemini's tool-calling
     ping-pong loop for Telegram and the localhost web dashboard.
  2. `mcp_server.py` — exposes the exact same tools via Model Context Protocol
     (FastMCP) so external clients (Antigravity, Claude Desktop, Cursor, etc.)
     can query and update your local database over stdio or Streamable HTTP.
"""

import datetime as dt
from collections.abc import Callable
from dataclasses import dataclass

from butwhygarmin import journal_store, memory_store, reminder_store
from butwhygarmin.db_setup import DB_PATH, get_connection
from butwhygarmin.garmin_sync import PR_TYPE_LABELS

# Kept in sync with garmin_sync._METRIC_COLUMNS -- excludes static weekly goals.
METRIC_COLUMNS = (
    "rhr",
    "hrv_status",
    "hrv_last_night_avg",
    "sleep_score",
    "sleep_duration_mins",
    "training_readiness",
    "acute_load",
    "dsw_prompt",
    "body_battery_charged",
    "body_battery_drained",
    "body_battery_highest",
    "stress_avg",
    "stress_max",
    "steps",
    "intensity_minutes_weekly",
    "hr_max",
    "calories_active",
)


@dataclass(frozen=True)
class ToolSpec:
    """Transport-agnostic tool definition (used by both Gemini and MCP)."""

    name: str
    description: str
    parameters: dict
    handler: Callable[..., str]


# --------------------------------------------------------------------------
# Shared formatting & DB read helpers
# --------------------------------------------------------------------------


def fmt(value, unit: str = "") -> str:
    if value is None:
        return "Not available"
    return f"{value}{unit}"


def format_seconds(value) -> str:
    """Render a duration in seconds as H:MM:SS / M:SS."""
    if value is None:
        return "Not available"
    total_seconds = int(round(value))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def format_minutes(value) -> str:
    if value is None:
        return "Not available"
    total = int(round(value))
    hours, mins = divmod(total, 60)
    if hours:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


def format_body_battery(charged, drained, highest=None, lowest=None) -> str:
    parts = []
    if highest is not None or lowest is not None:
        parts.append(f"range {fmt(lowest)}–{fmt(highest)}")
    if charged is not None or drained is not None:
        parts.append(f"+{fmt(charged)} charged / -{fmt(drained)} drained")
    return ", ".join(parts) if parts else "Not available"


def format_sleep_summary(row) -> str:
    parts = []
    if row["sleep_score"] is not None:
        parts.append(f"score {row['sleep_score']}/100")
    if row["sleep_duration_mins"] is not None:
        parts.append(format_minutes(row["sleep_duration_mins"]))
    if row["sleep_start_local"] and row["sleep_end_local"]:
        parts.append(f"{row['sleep_start_local']}–{row['sleep_end_local']}")
    stages = []
    for key, label in (
        ("sleep_deep_mins", "deep"),
        ("sleep_light_mins", "light"),
        ("sleep_rem_mins", "REM"),
        ("sleep_awake_mins", "awake"),
    ):
        if row[key] is not None:
            stages.append(f"{label} {format_minutes(row[key])}")
    if stages:
        parts.append(f"({', '.join(stages)})")
    return " ".join(parts) if parts else "Not available"


def format_hrv_summary(row) -> str:
    parts = []
    if row["hrv_last_night_avg"] is not None:
        parts.append(f"overnight avg {row['hrv_last_night_avg']} ms")
    if row["hrv_weekly_avg"] is not None:
        parts.append(f"7d avg {row['hrv_weekly_avg']} ms")
    if row["hrv_status"] and row["hrv_status"] != "NONE":
        parts.append(f"status {row['hrv_status']}")
    elif row["hrv_feedback"] and "ONBOARDING" in row["hrv_feedback"].upper():
        parts.append("baseline still building")
    return ", ".join(parts) if parts else "Not available"


def format_hr_range(row) -> str:
    parts = [f"RHR {fmt(row['rhr'], ' bpm')}"]
    if row["hr_min"] is not None:
        parts.append(f"min {row['hr_min']} bpm")
    if row["hr_max"] is not None:
        peak_time = f" at {row['hr_max_time']}" if row["hr_max_time"] else ""
        parts.append(f"max {row['hr_max']} bpm{peak_time}")
    return ", ".join(parts)


def format_stress_summary(row) -> str:
    if row["stress_avg"] is None and row["stress_max"] is None:
        return "Not available"
    peak_time = f" at {row['stress_max_time']}" if row["stress_max_time"] else ""
    base = f"avg {fmt(row['stress_avg'])}, max {fmt(row['stress_max'])}{peak_time}"
    zones = []
    for key, label in (
        ("stress_rest_mins", "rest"),
        ("stress_low_mins", "low"),
        ("stress_medium_mins", "med"),
        ("stress_high_mins", "high"),
    ):
        if row[key] is not None:
            zones.append(f"{label} {format_minutes(row[key])}")
    return f"{base} ({', '.join(zones)})" if zones else base


def format_activity_line(act) -> str:
    when = f"{act['date']} {act['start_time']}" if act["start_time"] else act["date"]
    label = (
        f"{act['name']} ({act['type']})"
        if act["name"] and act["type"] and act["name"].lower() != act["type"].replace("_", " ").lower()
        else (act["name"] or fmt(act["type"]))
    )
    parts = [when, label, fmt(act["duration_mins"], " min")]
    if act["distance_km"]:
        parts.append(f"{act['distance_km']} km")
    if act["avg_hr"] is not None:
        hr_str = f"HR {act['avg_hr']}" + (f"/{act['max_hr']}" if act["max_hr"] is not None else "") + " bpm"
        parts.append(hr_str)
    if act["calories"] is not None:
        parts.append(f"{act['calories']} kcal")
    if act["elevation_gain_m"]:
        parts.append(f"+{act['elevation_gain_m']}m elev")
    parts.append(f"Aerobic TE: {fmt(act['aerobic_te'])}")
    parts.append(f"Anaerobic TE: {fmt(act['anaerobic_te'])}")
    if act["training_load"] is not None:
        parts.append(f"Load: {act['training_load']}")
    return " | ".join(parts)


def get_device_profile(db_path: str = DB_PATH) -> dict | None:
    """Return the primary synced Garmin device & capability flags, or None."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM device_profile ORDER BY is_primary DESC, updated_at DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row is not None else None


def device_supports(device: dict | None, capability: str) -> bool:
    """True if `device` supports `capability` (fails open when device is unknown)."""
    if not device:
        return True
    flag = device.get(capability)
    if flag is None:
        return True
    return bool(flag)


def get_metrics_row(date_str: str, db_path: str = DB_PATH):
    """Return the raw daily_metrics sqlite3.Row for date_str, or None."""
    with get_connection(db_path) as conn:
        return conn.execute(
            "SELECT * FROM daily_metrics WHERE date = ?", (date_str,)
        ).fetchone()


def resolve_metrics_date(requested_date: str, db_path: str = DB_PATH):
    """Return requested_date if it has real metrics, else most recent earlier day, else None."""
    row = get_metrics_row(requested_date, db_path)
    if row is not None and any(row[col] is not None for col in METRIC_COLUMNS):
        return requested_date

    with get_connection(db_path) as conn:
        fallback = conn.execute(
            f"""
            SELECT * FROM daily_metrics
            WHERE date <= ?
              AND ({" OR ".join(f"{col} IS NOT NULL" for col in METRIC_COLUMNS)})
            ORDER BY date DESC
            LIMIT 1
            """,
            (requested_date,),
        ).fetchone()
    return fallback["date"] if fallback else None


def get_upcoming_races(db_path: str = DB_PATH, as_of: str = None):
    """Return future is_race=1 events on or after as_of (default: today), soonest first."""
    as_of = as_of or dt.date.today().isoformat()
    with get_connection(db_path) as conn:
        return conn.execute(
            "SELECT * FROM events WHERE is_race = 1 AND date >= ? ORDER BY date ASC",
            (as_of,),
        ).fetchall()


# --------------------------------------------------------------------------
# Stateful ToolSession (collects side-effect receipts per user turn)
# --------------------------------------------------------------------------


class ToolSession:
    """
    Executes domain tools against `db_path` and collects concise user-facing
    receipts (e.g. `🧠 Noted: ...`) for any write action performed during a turn.
    """

    def __init__(self, db_path: str = DB_PATH, *, memory_source: str = "auto") -> None:
        self.db_path = db_path
        self.memory_source = memory_source
        self.receipts: list[str] = []

    # ---- Read tools ----

    def get_garmin_metrics(
        self,
        days: int = 7,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> str:
        """Fetch daily Garmin wellness metrics (sleep, HR, HRV, Body Battery, stress, steps, calories, VO2 Max)."""
        limit = max(1, min(90, int(days or 7)))
        device = get_device_profile(self.db_path)

        with get_connection(self.db_path) as conn:
            if start_date or end_date:
                clauses = []
                params: list = []
                if start_date:
                    clauses.append("date >= ?")
                    params.append(start_date[:10])
                if end_date:
                    clauses.append("date <= ?")
                    params.append(end_date[:10])
                where = " AND ".join(clauses)
                rows = conn.execute(
                    f"SELECT * FROM daily_metrics WHERE {where} ORDER BY date DESC LIMIT ?",
                    [*params, limit],
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM daily_metrics ORDER BY date DESC LIMIT ?",
                    (limit,),
                ).fetchall()

        if not rows:
            return "No daily Garmin metrics found for the requested period."

        show_readiness = device_supports(device, "training_readiness_capable") or any(
            m["training_readiness"] is not None for m in rows
        )
        show_acute = device_supports(device, "acute_load_capable") or any(
            m["acute_load"] is not None for m in rows
        )

        lines = [f"Daily Garmin wellness metrics ({len(rows)} day(s), newest first):"]
        for m in rows:
            parts = [
                f"HR: {format_hr_range(m)}",
                f"HRV: {format_hrv_summary(m)}",
                f"Sleep: {format_sleep_summary(m)}",
            ]
            if show_readiness:
                parts.append(f"Readiness {fmt(m['training_readiness'])}")
                if m["dsw_prompt"]:
                    parts.append(f"Feedback: {m['dsw_prompt']}")
            if show_acute:
                parts.append(f"Acute Load {fmt(m['acute_load'])}")
            parts.append(
                f"Body Battery {format_body_battery(m['body_battery_charged'], m['body_battery_drained'], m['body_battery_highest'], m['body_battery_lowest'])}"
            )
            parts.append(f"Stress {format_stress_summary(m)}")
            parts.append(f"Steps {fmt(m['steps'])}/{fmt(m['steps_goal'])}")
            if m["intensity_minutes_weekly"] is not None:
                parts.append(
                    f"Weekly Int.Mins {m['intensity_minutes_weekly']}/{fmt(m['intensity_minutes_weekly_goal'])}"
                )
            if m["calories_total"] is not None or m["calories_active"] is not None:
                parts.append(
                    f"Calories {fmt(m['calories_total'])} total ({fmt(m['calories_active'])} active)"
                )
            if m["vo2max_running"] is not None:
                parts.append(f"VO2Max {m['vo2max_running']}")
            if m["respiration_avg"] is not None:
                parts.append(f"Resp {m['respiration_avg']} brpm")
            if m["spo2_avg"] is not None:
                parts.append(f"SpO2 {m['spo2_avg']}%")
            lines.append(f"  {m['date']}: " + "; ".join(parts))
        return "\n".join(lines)

    def get_activities(
        self,
        limit: int = 10,
        sport: str | None = None,
        days: int | None = None,
    ) -> str:
        """Fetch logged Garmin workouts/activities with optional sport and lookback-day filter."""
        cap = max(1, min(100, int(limit or 10)))
        clauses = []
        params: list = []
        if sport:
            clauses.append("(LOWER(type) LIKE ? OR LOWER(COALESCE(name, '')) LIKE ?)")
            needle = f"%{sport.strip().lower()}%"
            params.extend([needle, needle])
        if days is not None and int(days) > 0:
            since = (dt.date.today() - dt.timedelta(days=int(days))).isoformat()
            clauses.append("date >= ?")
            params.append(since)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with get_connection(self.db_path) as conn:
            rows = conn.execute(
                f"SELECT * FROM activities {where} ORDER BY date DESC, activity_id DESC LIMIT ?",
                [*params, cap],
            ).fetchall()

        if not rows:
            return "No matching Garmin activities found."

        lines = [f"Logged activities ({len(rows)}, newest first):"]
        for act in rows:
            lines.append(f"  - {format_activity_line(act)}")
        return "\n".join(lines)

    def get_race_predictions_and_prs(self) -> str:
        """Fetch Garmin's rolling race-time predictions and personal records."""
        with get_connection(self.db_path) as conn:
            race_row = conn.execute(
                "SELECT * FROM race_predictions ORDER BY date DESC LIMIT 1"
            ).fetchone()
            pr_rows = conn.execute(
                "SELECT * FROM personal_records ORDER BY type_id"
            ).fetchall()

        lines = []
        if race_row:
            lines.append(f"Garmin race time predictions (as of {race_row['date']}):")
            lines.append(f"  5K: {format_seconds(race_row['time_5k_sec'])}")
            lines.append(f"  10K: {format_seconds(race_row['time_10k_sec'])}")
            lines.append(f"  Half Marathon: {format_seconds(race_row['time_half_marathon_sec'])}")
            lines.append(f"  Marathon: {format_seconds(race_row['time_marathon_sec'])}")
        else:
            lines.append("Garmin race time predictions: Not available")

        lines.append("")
        if pr_rows:
            lines.append(
                "Personal records (unit for 'Unlabeled Garmin record type' is unknown -- do not guess):"
            )
            for pr in pr_rows:
                known = pr["type_id"] in PR_TYPE_LABELS
                label = PR_TYPE_LABELS.get(pr["type_id"], f"Unlabeled Garmin record type {pr['type_id']}")
                raw = pr["value"]
                val = (
                    format_seconds(raw)
                    if known
                    else fmt(round(raw, 2) if raw is not None else None)
                )
                lines.append(f"  {label}: {val} -- {fmt(pr['activity_type'])} on {fmt(pr['pr_date'])}")
        else:
            lines.append("Personal records: Not available")

        return "\n".join(lines)

    def get_upcoming_events(self, include_past: bool = False) -> str:
        """Fetch scheduled Garmin calendar events and races."""
        today = dt.date.today().isoformat()
        with get_connection(self.db_path) as conn:
            if include_past:
                rows = conn.execute("SELECT * FROM events ORDER BY date ASC").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM events WHERE date >= ? ORDER BY date ASC", (today,)
                ).fetchall()

        if not rows:
            return "No scheduled calendar events or races found."

        lines = ["Calendar events:"]
        for e in rows:
            tag = "RACE" if e["is_race"] else "event"
            when = "past" if e["date"] < today else "upcoming"
            lines.append(
                f"  {e['date']} [{tag}, {when}] {fmt(e['title'])} -- "
                f"{fmt(e['distance_km'], ' km')}, {fmt(e['location'])}, "
                f"start {fmt(e['start_time'])} {fmt(e['timezone'])}"
            )
        return "\n".join(lines)

    def get_device_info(self) -> str:
        """Fetch the user's synced Garmin watch model and supported capabilities."""
        dev = get_device_profile(self.db_path)
        if not dev:
            return "No Garmin device profile synced yet."
        supported = [
            k.replace("_capable", "")
            for k, v in dev.items()
            if k.endswith("_capable") and v == 1
        ]
        unsupported = [
            k.replace("_capable", "")
            for k, v in dev.items()
            if k.endswith("_capable") and v == 0
        ]
        return (
            f"Watch: {dev.get('display_name')}\n"
            f"Supported: {', '.join(supported) or 'unknown'}\n"
            f"Not supported on watch: {', '.join(unsupported) or 'none'}"
        )

    def list_memories(self) -> str:
        """Return all active saved personal memories with their IDs."""
        return memory_store.format_memories_for_prompt(self.db_path) or "No saved personal memories."

    # ---- Write tools (auto-memory) ----

    def save_memory(
        self,
        fact: str,
        category: str = "general",
        expires_in_days: int | None = None,
    ) -> str:
        """Save a durable personal fact, goal, injury, preference, or schedule note."""
        expires_at = None
        if expires_in_days is not None and int(expires_in_days) > 0:
            expires_at = (dt.date.today() + dt.timedelta(days=int(expires_in_days))).isoformat()
        try:
            mem_id = memory_store.add_memory(
                fact,
                db_path=self.db_path,
                category=category,
                source=self.memory_source,
                expires_at=expires_at,
            )
        except ValueError as exc:
            return f"Could not save memory: {exc}"

        cleaned = " ".join(fact.split()).strip()
        exp_note = f" (until {expires_at})" if expires_at else ""
        self.receipts.append(f"🧠 Noted: {cleaned}{exp_note}")
        return f"Saved memory #{mem_id} ({category}): {cleaned}{exp_note}"

    def update_memory(
        self,
        memory_id: int,
        fact: str,
        category: str | None = None,
        expires_in_days: int | None = None,
    ) -> str:
        """Update an existing personal memory by ID when a goal, injury, or preference changes."""
        expires_at = None
        clear_expiry = False
        if expires_in_days is not None:
            if int(expires_in_days) <= 0:
                clear_expiry = True
            else:
                expires_at = (dt.date.today() + dt.timedelta(days=int(expires_in_days))).isoformat()
        try:
            ok = memory_store.update_memory(
                int(memory_id),
                fact,
                db_path=self.db_path,
                category=category,
                expires_at=expires_at,
                clear_expiry=clear_expiry,
            )
        except ValueError as exc:
            return f"Could not update memory: {exc}"
        if not ok:
            return f"Memory #{memory_id} not found."

        cleaned = " ".join(fact.split()).strip()
        self.receipts.append(f"🧠 Updated #{memory_id}: {cleaned}")
        return f"Updated memory #{memory_id}: {cleaned}"

    def delete_memory(self, memory_id: int) -> str:
        """Delete an outdated or resolved personal memory by ID."""
        ok = memory_store.delete_memory(int(memory_id), db_path=self.db_path)
        if not ok:
            return f"Memory #{memory_id} not found."
        self.receipts.append(f"🧠 Removed memory #{memory_id}")
        return f"Deleted memory #{memory_id}."

    # ---- Daily Diary & Habit Tracking tools (Phase 2) ----

    def log_diary(
        self,
        date: str | None = None,
        summary: str | None = None,
        went_to_office: bool | None = None,
        commute_with: str | None = None,
        perceived_stress: int | None = None,
        intermittent_fasting: bool | None = None,
    ) -> str:
        """Log or update a daily diary entry (partial updates merge cleanly)."""
        try:
            entry = journal_store.upsert_diary(
                date_str=date,
                summary=summary,
                went_to_office=went_to_office,
                commute_with=commute_with,
                perceived_stress=perceived_stress,
                intermittent_fasting=intermittent_fasting,
                db_path=self.db_path,
            )
        except ValueError as exc:
            return f"Could not log diary: {exc}"

        bits = []
        if went_to_office is not None or commute_with:
            if entry["went_to_office"]:
                bits.append(
                    f"office w/ {entry['commute_with']}" if entry["commute_with"] else "office"
                )
            else:
                bits.append("home")
        if perceived_stress is not None:
            bits.append(f"stress {entry['perceived_stress']}/5")
        if intermittent_fasting is not None:
            bits.append("IF ✓" if entry["intermittent_fasting"] else "IF ✗")
        if summary:
            preview = summary.strip()
            if len(preview) > 60:
                preview = preview[:57] + "..."
            bits.append(preview)
        detail = ", ".join(bits) if bits else "updated"
        self.receipts.append(f"📔 Diary {entry['date']}: {detail}")
        return f"Saved diary entry for {entry['date']}: {detail}"

    def get_diary_and_habits(
        self,
        days: int = 14,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> str:
        """Fetch recent daily diary entries, carpool summary, and habit logs."""
        return journal_store.format_diary_and_habits_for_llm(
            days=days,
            start_date=start_date,
            end_date=end_date,
            db_path=self.db_path,
        )

    def log_habit(
        self,
        habit_name: str,
        completed: bool = True,
        date: str | None = None,
        note: str | None = None,
        schedule: str = "daily",
    ) -> str:
        """Log completion or skip for a repeatable habit (creates it if new)."""
        try:
            result = journal_store.log_habit(
                habit_name,
                completed=bool(completed),
                date_str=date,
                note=note,
                schedule_if_created=schedule,
                db_path=self.db_path,
            )
        except ValueError as exc:
            return f"Could not log habit: {exc}"

        icon = "✅" if result["completed"] else "⏭️"
        self.receipts.append(f"{icon} Habit {result['habit_name']} ({result['date']})")
        return (
            f"Logged habit '{result['habit_name']}' for {result['date']}: "
            f"{'completed' if result['completed'] else 'skipped'}."
        )

    # ---- Smart Reminders tools (Phase 3) ----

    def create_reminder(
        self,
        title: str,
        due_at: str,
        notes: str | None = None,
        recurrence: str | None = None,
        advance_days: str | None = None,
    ) -> str:
        """Create a one-off or recurring reminder with optional multi-day advance notice."""
        try:
            rem = reminder_store.create_reminder(
                title=title,
                due_at=due_at,
                notes=notes,
                recurrence=recurrence,
                advance_days=advance_days,
                db_path=self.db_path,
            )
        except ValueError as exc:
            return f"Could not create reminder: {exc}"

        meta = [rem["due_at"]]
        if rem["recurrence"]:
            meta.append(rem["recurrence"])
        if rem["advance_days"]:
            meta.append(f"warn -{rem['advance_days']}d")
        self.receipts.append(f"⏰ Reminder #{rem['id']}: {rem['title']} ({', '.join(meta)})")
        return f"Created reminder #{rem['id']}: {rem['title']} (due {rem['due_at']})."

    def list_reminders(self, include_done: bool = False) -> str:
        """List active (or all) scheduled reminders."""
        return reminder_store.format_reminders_for_llm(
            include_done=bool(include_done),
            db_path=self.db_path,
        )

    def complete_reminder(self, reminder_id: int) -> str:
        """Mark a reminder done (recurring reminders advance automatically)."""
        rem = reminder_store.complete_reminder(int(reminder_id), db_path=self.db_path)
        if rem is None:
            return f"Reminder #{reminder_id} not found."
        if rem["status"] == "active" and rem["recurrence"]:
            self.receipts.append(
                f"🔁 Reminder #{rem['id']} done → next due {rem['due_at']}"
            )
            return (
                f"Completed recurring reminder #{rem['id']} ({rem['title']}); "
                f"next occurrence scheduled for {rem['due_at']}."
            )
        self.receipts.append(f"✅ Reminder #{rem['id']} done: {rem['title']}")
        return f"Marked reminder #{rem['id']} ({rem['title']}) as done."

    def snooze_reminder(
        self,
        reminder_id: int,
        days: int = 1,
        hours: int = 0,
    ) -> str:
        """Snooze an active reminder by days and/or hours."""
        delta = dt.timedelta(days=max(0, int(days or 0)), hours=max(0, int(hours or 0)))
        if delta.total_seconds() <= 0:
            delta = dt.timedelta(days=1)
        rem = reminder_store.snooze_reminder(int(reminder_id), delta=delta, db_path=self.db_path)
        if rem is None:
            return f"Reminder #{reminder_id} not found."
        self.receipts.append(
            f"💤 Snoozed reminder #{rem['id']} until {rem['snoozed_until']}"
        )
        return f"Snoozed reminder #{rem['id']} ({rem['title']}) until {rem['snoozed_until']}."

    def delete_reminder(self, reminder_id: int) -> str:
        """Permanently delete a reminder by ID."""
        ok = reminder_store.delete_reminder(int(reminder_id), db_path=self.db_path)
        if not ok:
            return f"Reminder #{reminder_id} not found."
        self.receipts.append(f"🗑️ Deleted reminder #{reminder_id}")
        return f"Deleted reminder #{reminder_id}."

    # ---- Registry ----

    def specs(self) -> list[ToolSpec]:
        """Return all available tools with JSON-schema parameter definitions."""
        return [
            ToolSpec(
                name="get_garmin_metrics",
                description=(
                    "Query daily Garmin wellness metrics from local SQLite (resting & peak HR with clock times, "
                    "overnight HRV, sleep score/duration/stages/bedtime, Body Battery, stress avg/peak with clock times, "
                    "steps, weekly intensity minutes, calories, VO2 Max, and readiness/acute load when supported)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "days": {
                            "type": "integer",
                            "description": "Number of most recent days to fetch (1-90, default 7).",
                        },
                        "start_date": {
                            "type": "string",
                            "description": "Optional inclusive start date YYYY-MM-DD.",
                        },
                        "end_date": {
                            "type": "string",
                            "description": "Optional inclusive end date YYYY-MM-DD.",
                        },
                    },
                },
                handler=self.get_garmin_metrics,
            ),
            ToolSpec(
                name="get_activities",
                description=(
                    "Query logged Garmin workouts/activities (date, start time, sport, name, duration, distance, "
                    "avg/max HR, calories, elevation gain, Aerobic/Anaerobic TE, training load)."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "limit": {
                            "type": "integer",
                            "description": "Maximum activities to return (1-100, default 10).",
                        },
                        "sport": {
                            "type": "string",
                            "description": "Optional sport/name substring filter (e.g. 'running', 'yoga', 'strength').",
                        },
                        "days": {
                            "type": "integer",
                            "description": "Optional lookback window in days.",
                        },
                    },
                },
                handler=self.get_activities,
            ),
            ToolSpec(
                name="get_race_predictions_and_prs",
                description="Query Garmin's rolling 5K/10K/Half/Marathon race predictions and personal records.",
                parameters={"type": "object", "properties": {}},
                handler=self.get_race_predictions_and_prs,
            ),
            ToolSpec(
                name="get_upcoming_events",
                description="Query scheduled races and calendar events synced from Garmin Connect.",
                parameters={
                    "type": "object",
                    "properties": {
                        "include_past": {
                            "type": "boolean",
                            "description": "Include past events too (default false).",
                        },
                    },
                },
                handler=self.get_upcoming_events,
            ),
            ToolSpec(
                name="get_device_info",
                description="Query the user's Garmin watch model and supported capabilities. Only call when asked about the watch.",
                parameters={"type": "object", "properties": {}},
                handler=self.get_device_info,
            ),
            ToolSpec(
                name="save_memory",
                description=(
                    "Automatically save a durable personal fact, training goal, injury, health condition, schedule, "
                    "or preference the user mentioned so you remember it in future sessions. "
                    "Do NOT save questions, greetings, or facts already listed in Saved personal memory."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "fact": {
                            "type": "string",
                            "description": "Concise, standalone fact to remember (e.g. 'Usually does intermittent fasting on Mondays').",
                        },
                        "category": {
                            "type": "string",
                            "enum": list(memory_store.VALID_CATEGORIES),
                            "description": "Fact category.",
                        },
                        "expires_in_days": {
                            "type": "integer",
                            "description": "Optional days until expiry for temporary states (e.g. 7 for a cold or sore knee). Omit for permanent facts.",
                        },
                    },
                    "required": ["fact"],
                },
                handler=self.save_memory,
            ),
            ToolSpec(
                name="update_memory",
                description=(
                    "Update an existing saved personal memory by its numeric ID when the user's goal, injury, "
                    "schedule, or preference changes."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "integer", "description": "Existing memory ID from Saved personal memory."},
                        "fact": {"type": "string", "description": "Updated standalone fact."},
                        "category": {
                            "type": "string",
                            "enum": list(memory_store.VALID_CATEGORIES),
                            "description": "Optional updated category.",
                        },
                        "expires_in_days": {
                            "type": "integer",
                            "description": "Optional updated expiry in days (0 clears expiry).",
                        },
                    },
                    "required": ["memory_id", "fact"],
                },
                handler=self.update_memory,
            ),
            ToolSpec(
                name="delete_memory",
                description="Delete an existing saved personal memory by ID when the user says it is resolved or no longer true.",
                parameters={
                    "type": "object",
                    "properties": {
                        "memory_id": {"type": "integer", "description": "Existing memory ID to remove."},
                    },
                    "required": ["memory_id"],
                },
                handler=self.delete_memory,
            ),
            ToolSpec(
                name="log_diary",
                description=(
                    "Log or update a daily personal diary entry: what the user did that day, whether they went "
                    "to the office, who they drove/carpooled with, subjective perceived stress (1-5), and whether "
                    "they did intermittent fasting. Partial updates merge cleanly with existing fields for that date."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "date": {"type": "string", "description": "YYYY-MM-DD (defaults to today)."},
                        "summary": {"type": "string", "description": "Concise note of what the user did/experienced."},
                        "went_to_office": {"type": "boolean", "description": "True if went to office, False if home/remote."},
                        "commute_with": {"type": "string", "description": "Name(s) of person(s) the user drove with to the office."},
                        "perceived_stress": {"type": "integer", "description": "Subjective stress feeling from 1 (very calm) to 5 (very stressed)."},
                        "intermittent_fasting": {"type": "boolean", "description": "True if user did intermittent fasting that day, False if not."},
                    },
                },
                handler=self.log_diary,
            ),
            ToolSpec(
                name="get_diary_and_habits",
                description=(
                    "Query daily diary entries (activities, office days, carpool partners, perceived stress 1-5, "
                    "intermittent fasting), 30-day carpool counts, and custom habit logs."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "days": {"type": "integer", "description": "Number of recent days (1-180, default 14)."},
                        "start_date": {"type": "string", "description": "Optional start date YYYY-MM-DD."},
                        "end_date": {"type": "string", "description": "Optional end date YYYY-MM-DD."},
                    },
                },
                handler=self.get_diary_and_habits,
            ),
            ToolSpec(
                name="log_habit",
                description="Log completion (or skip) of any repeatable habit (e.g. 'Intermittent Fasting', 'Stretching', 'Creatine').",
                parameters={
                    "type": "object",
                    "properties": {
                        "habit_name": {"type": "string", "description": "Name of the habit."},
                        "completed": {"type": "boolean", "description": "True if completed (default true)."},
                        "date": {"type": "string", "description": "YYYY-MM-DD (defaults to today)."},
                        "note": {"type": "string", "description": "Optional short note."},
                        "schedule": {"type": "string", "description": "Schedule if creating a new habit (e.g. 'daily', 'mon', '3/week')."},
                    },
                    "required": ["habit_name"],
                },
                handler=self.log_habit,
            ),
            ToolSpec(
                name="create_reminder",
                description=(
                    "Create a one-off or recurring reminder (e.g., cancel a contract by a deadline, pay bills monthly, "
                    "recurring chores). Supports multi-day advance warnings via `advance_days` (e.g. '30,7,1')."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "title": {"type": "string", "description": "Clear reminder title (e.g. 'Cancel gym contract')."},
                        "due_at": {"type": "string", "description": "Due date/time: 'YYYY-MM-DD' (defaults to 09:00) or 'YYYY-MM-DD HH:MM'."},
                        "notes": {"type": "string", "description": "Optional details (contract number, cancellation link, etc.)."},
                        "recurrence": {"type": "string", "description": "Optional: 'daily', 'weekly', 'monthly', 'yearly', or 'every N days/weeks/months/years'."},
                        "advance_days": {"type": "string", "description": "Optional comma-separated lead-time days before due_at (e.g. '30,7,1')."},
                    },
                    "required": ["title", "due_at"],
                },
                handler=self.create_reminder,
            ),
            ToolSpec(
                name="list_reminders",
                description="List active (or all) scheduled reminders with their IDs, due dates, recurrence, and advance warnings.",
                parameters={
                    "type": "object",
                    "properties": {
                        "include_done": {"type": "boolean", "description": "Include completed reminders (default false)."},
                    },
                },
                handler=self.list_reminders,
            ),
            ToolSpec(
                name="complete_reminder",
                description="Mark a reminder done by ID (recurring reminders automatically advance to the next occurrence).",
                parameters={
                    "type": "object",
                    "properties": {
                        "reminder_id": {"type": "integer", "description": "Reminder ID."},
                    },
                    "required": ["reminder_id"],
                },
                handler=self.complete_reminder,
            ),
            ToolSpec(
                name="snooze_reminder",
                description="Snooze an active reminder by a number of days and/or hours.",
                parameters={
                    "type": "object",
                    "properties": {
                        "reminder_id": {"type": "integer", "description": "Reminder ID."},
                        "days": {"type": "integer", "description": "Days to snooze (default 1)."},
                        "hours": {"type": "integer", "description": "Additional hours to snooze (default 0)."},
                    },
                    "required": ["reminder_id"],
                },
                handler=self.snooze_reminder,
            ),
            ToolSpec(
                name="delete_reminder",
                description="Permanently delete a reminder by ID.",
                parameters={
                    "type": "object",
                    "properties": {
                        "reminder_id": {"type": "integer", "description": "Reminder ID."},
                    },
                    "required": ["reminder_id"],
                },
                handler=self.delete_reminder,
            ),
        ]

    def execute(self, name: str, args: dict | None = None) -> str:
        """Dispatch a tool call safely by name, returning a string result."""
        spec_map = {s.name: s for s in self.specs()}
        spec = spec_map.get(name)
        if spec is None:
            return f"Unknown tool: {name}"
        try:
            return spec.handler(**(args or {}))
        except TypeError as exc:
            return f"Invalid arguments for {name}: {exc}"
        except Exception as exc:
            return f"Tool {name} failed: {exc}"
