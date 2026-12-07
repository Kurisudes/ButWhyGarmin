"""
journal_store.py

Local SQLite storage for daily diary entries and custom habit tracking:

  - `daily_diary`: one row per YYYY-MM-DD capturing what you did today,
    whether you went to the office, who you drove with (carpool), subjective
    perceived stress (1-5), and intermittent fasting status.
  - `habits` & `habit_logs`: repeatable habits (e.g., Intermittent Fasting on
    Mondays, Stretching daily) with completion history and streaks.

Designed so partial updates throughout the day (e.g. logging office + carpool
in the morning and perceived stress + summary in the evening) merge cleanly
without overwriting previously recorded fields.
"""

import datetime as dt

from butwhygarmin.db_setup import DB_PATH, get_connection

MAX_SUMMARY_LEN = 2000


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _normalize_date(date_str: str | None) -> str:
    if not date_str:
        return dt.date.today().isoformat()
    cleaned = date_str.strip()[:10]
    dt.date.fromisoformat(cleaned)  # validate YYYY-MM-DD
    return cleaned


def _to_bool_int(val: bool | int | None) -> int | None:
    if val is None:
        return None
    return 1 if bool(val) else 0


# --------------------------------------------------------------------------
# Daily diary
# --------------------------------------------------------------------------


def get_diary(date_str: str | None = None, db_path: str = DB_PATH) -> dict | None:
    """Return the daily_diary row for date_str (default: today), or None."""
    day = _normalize_date(date_str)
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT * FROM daily_diary WHERE date = ?", (day,)).fetchone()
    return dict(row) if row is not None else None


def upsert_diary(
    date_str: str | None = None,
    *,
    summary: str | None = None,
    append_summary: bool = True,
    went_to_office: bool | int | None = None,
    commute_with: str | None = None,
    perceived_stress: int | None = None,
    intermittent_fasting: bool | int | None = None,
    db_path: str = DB_PATH,
) -> dict:
    """
    Create or merge a daily diary entry for `date_str`.

    Fields passed as None preserve existing values on that date.
    If `append_summary=True` and a summary already exists, the new text is
    appended (unless already contained) so multiple chat logs during the day
    combine naturally; web form saves pass `append_summary=False`.
    """
    day = _normalize_date(date_str)
    if perceived_stress is not None:
        ps = int(perceived_stress)
        if not (1 <= ps <= 5):
            raise ValueError("perceived_stress must be between 1 and 5.")
    else:
        ps = None

    existing = get_diary(day, db_path) or {}

    if summary is not None:
        clean_summary = summary.strip()
        if append_summary and existing.get("summary") and clean_summary:
            prev = existing["summary"].strip()
            if clean_summary.lower() in prev.lower():
                merged_summary = prev
            else:
                merged_summary = f"{prev}\n{clean_summary}"
        else:
            merged_summary = clean_summary or None
        if merged_summary and len(merged_summary) > MAX_SUMMARY_LEN:
            merged_summary = merged_summary[:MAX_SUMMARY_LEN].rstrip()
    else:
        merged_summary = existing.get("summary")

    office_val = (
        _to_bool_int(went_to_office)
        if went_to_office is not None
        else existing.get("went_to_office")
    )
    if commute_with is not None:
        clean_commute = commute_with.strip() or None
        if clean_commute and office_val is None:
            office_val = 1  # driving to office implies went_to_office
    else:
        clean_commute = existing.get("commute_with")

    # If explicitly marked as NOT going to office and commute_with wasn't set, clear commute_with.
    if went_to_office is False and commute_with is None:
        clean_commute = None

    stress_val = ps if ps is not None else existing.get("perceived_stress")
    fasting_val = (
        _to_bool_int(intermittent_fasting)
        if intermittent_fasting is not None
        else existing.get("intermittent_fasting")
    )

    now = _now_iso()
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO daily_diary (
                date, summary, went_to_office, commute_with,
                perceived_stress, intermittent_fasting, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                summary=excluded.summary,
                went_to_office=excluded.went_to_office,
                commute_with=excluded.commute_with,
                perceived_stress=excluded.perceived_stress,
                intermittent_fasting=excluded.intermittent_fasting,
                updated_at=excluded.updated_at
            """,
            (day, merged_summary, office_val, clean_commute, stress_val, fasting_val, now),
        )

    # Mirror intermittent_fasting into the Intermittent Fasting habit log if specified.
    if intermittent_fasting is not None:
        log_habit(
            "Intermittent Fasting",
            date_str=day,
            completed=bool(intermittent_fasting),
            schedule_if_created="mon",
            db_path=db_path,
        )

    return get_diary(day, db_path) or {}


def list_diary(
    days: int = 14,
    start_date: str | None = None,
    end_date: str | None = None,
    db_path: str = DB_PATH,
) -> list[dict]:
    """Return daily diary rows, newest first."""
    limit = max(1, min(180, int(days or 14)))
    with get_connection(db_path) as conn:
        if start_date or end_date:
            clauses = []
            params: list = []
            if start_date:
                clauses.append("date >= ?")
                params.append(_normalize_date(start_date))
            if end_date:
                clauses.append("date <= ?")
                params.append(_normalize_date(end_date))
            rows = conn.execute(
                f"SELECT * FROM daily_diary WHERE {' AND '.join(clauses)} ORDER BY date DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM daily_diary ORDER BY date DESC LIMIT ?",
                (limit,),
            ).fetchall()
    return [dict(r) for r in rows]


def carpool_summary(days: int = 30, db_path: str = DB_PATH) -> dict:
    """Summarize office days and carpool counts over the last `days` days."""
    since = (dt.date.today() - dt.timedelta(days=max(1, days))).isoformat()
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT date, went_to_office, commute_with
            FROM daily_diary
            WHERE date >= ?
            ORDER BY date DESC
            """,
            (since,),
        ).fetchall()

    office_days = 0
    home_days = 0
    partners: dict[str, int] = {}
    for r in rows:
        if r["went_to_office"] == 1:
            office_days += 1
            if r["commute_with"]:
                key = r["commute_with"].strip()
                partners[key] = partners.get(key, 0) + 1
        elif r["went_to_office"] == 0:
            home_days += 1

    return {
        "days": days,
        "office_days": office_days,
        "home_days": home_days,
        "commute_partners": partners,
    }


# --------------------------------------------------------------------------
# Habits & habit logs
# --------------------------------------------------------------------------


def create_habit(name: str, schedule: str = "daily", db_path: str = DB_PATH) -> dict:
    """Create (or reactivate) a habit by name and return its row dict."""
    cleaned = " ".join(name.split()).strip()
    if not cleaned:
        raise ValueError("Habit name cannot be empty.")
    sched = " ".join((schedule or "daily").split()).strip().lower() or "daily"

    with get_connection(db_path) as conn:
        existing = conn.execute(
            "SELECT * FROM habits WHERE LOWER(name) = LOWER(?) LIMIT 1", (cleaned,)
        ).fetchone()
        if existing is not None:
            conn.execute(
                "UPDATE habits SET active = 1, schedule = ? WHERE id = ?",
                (sched, existing["id"]),
            )
            row = conn.execute("SELECT * FROM habits WHERE id = ?", (existing["id"],)).fetchone()
            return dict(row)

        cursor = conn.execute(
            "INSERT INTO habits (name, schedule, active, created_at) VALUES (?, ?, 1, ?)",
            (cleaned, sched, _now_iso()),
        )
        row = conn.execute("SELECT * FROM habits WHERE id = ?", (cursor.lastrowid,)).fetchone()
        return dict(row)


def list_habits(active_only: bool = True, db_path: str = DB_PATH) -> list[dict]:
    with get_connection(db_path) as conn:
        if active_only:
            rows = conn.execute("SELECT * FROM habits WHERE active = 1 ORDER BY id ASC").fetchall()
        else:
            rows = conn.execute("SELECT * FROM habits ORDER BY active DESC, id ASC").fetchall()
    return [dict(r) for r in rows]


def archive_habit(habit_id: int, db_path: str = DB_PATH) -> bool:
    with get_connection(db_path) as conn:
        cursor = conn.execute("UPDATE habits SET active = 0 WHERE id = ?", (habit_id,))
        return cursor.rowcount > 0


def log_habit(
    habit_name_or_id: str | int,
    *,
    date_str: str | None = None,
    completed: bool = True,
    note: str | None = None,
    schedule_if_created: str = "daily",
    db_path: str = DB_PATH,
) -> dict:
    """Log completion (or skip) of a habit for `date_str`. Auto-creates the habit if passed by name."""
    day = _normalize_date(date_str)
    with get_connection(db_path) as conn:
        if isinstance(habit_name_or_id, int):
            habit = conn.execute(
                "SELECT * FROM habits WHERE id = ?", (habit_name_or_id,)
            ).fetchone()
            if habit is None:
                raise ValueError(f"Habit #{habit_name_or_id} not found.")
        else:
            cleaned = " ".join(str(habit_name_or_id).split()).strip()
            if not cleaned:
                raise ValueError("Habit name cannot be empty.")
            habit = conn.execute(
                "SELECT * FROM habits WHERE LOWER(name) = LOWER(?) LIMIT 1", (cleaned,)
            ).fetchone()
            if habit is None:
                created = create_habit(cleaned, schedule=schedule_if_created, db_path=db_path)
                habit = conn.execute("SELECT * FROM habits WHERE id = ?", (created["id"],)).fetchone()

        conn.execute(
            """
            INSERT INTO habit_logs (habit_id, date, completed, note, logged_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(habit_id, date) DO UPDATE SET
                completed=excluded.completed,
                note=COALESCE(excluded.note, habit_logs.note),
                logged_at=excluded.logged_at
            """,
            (habit["id"], day, 1 if completed else 0, note.strip() if note else None, _now_iso()),
        )
        return {
            "habit_id": habit["id"],
            "habit_name": habit["name"],
            "date": day,
            "completed": bool(completed),
            "note": note.strip() if note else None,
        }


def get_habits_with_logs(days: int = 14, db_path: str = DB_PATH) -> dict:
    """Return active habits plus their recent logs over the last `days` days."""
    window = max(1, min(90, int(days or 14)))
    today = dt.date.today()
    dates = [(today - dt.timedelta(days=offset)).isoformat() for offset in range(window - 1, -1, -1)]
    since = dates[0]

    habits = list_habits(active_only=True, db_path=db_path)
    with get_connection(db_path) as conn:
        log_rows = conn.execute(
            "SELECT habit_id, date, completed, note FROM habit_logs WHERE date >= ?",
            (since,),
        ).fetchall()

    logs_by_habit: dict[int, dict[str, dict]] = {}
    for r in log_rows:
        logs_by_habit.setdefault(r["habit_id"], {})[r["date"]] = {
            "completed": bool(r["completed"]),
            "note": r["note"],
        }

    enriched = []
    for h in habits:
        h_logs = logs_by_habit.get(h["id"], {})
        done_count = sum(1 for v in h_logs.values() if v["completed"])
        enriched.append(
            {
                **h,
                "logs": h_logs,
                "completed_in_window": done_count,
            }
        )

    return {"dates": dates, "habits": enriched}


def format_diary_and_habits_for_llm(
    days: int = 14,
    start_date: str | None = None,
    end_date: str | None = None,
    db_path: str = DB_PATH,
) -> str:
    """Format daily diary entries, carpool stats, and recent habit completions for the LLM."""
    entries = list_diary(days=days, start_date=start_date, end_date=end_date, db_path=db_path)
    habits_data = get_habits_with_logs(days=days, db_path=db_path)
    carpool = carpool_summary(days=max(days, 30), db_path=db_path)

    lines: list[str] = []
    if entries:
        lines.append(f"Daily diary ({len(entries)} day(s), newest first):")
        for e in entries:
            bits = []
            if e["went_to_office"] == 1:
                commute = f" (drove with {e['commute_with']})" if e["commute_with"] else ""
                bits.append(f"Office{commute}")
            elif e["went_to_office"] == 0:
                bits.append("Home/Remote")
            if e["perceived_stress"] is not None:
                bits.append(f"Perceived stress {e['perceived_stress']}/5")
            if e["intermittent_fasting"] == 1:
                bits.append("Intermittent fasting: yes")
            elif e["intermittent_fasting"] == 0:
                bits.append("Intermittent fasting: no")
            if e["summary"]:
                bits.append("Notes: " + e["summary"].replace("\n", " | "))
            lines.append(f"  {e['date']}: " + ("; ".join(bits) if bits else "empty"))
    else:
        lines.append("Daily diary: No entries logged yet.")

    if carpool["office_days"] or carpool["home_days"]:
        partners_str = ", ".join(
            f"{name}: {cnt}x"
            for name, cnt in sorted(carpool["commute_partners"].items(), key=lambda kv: -kv[1])
        )
        lines.append(
            f"\nOffice & carpool (last {carpool['days']}d): {carpool['office_days']} office day(s), "
            f"{carpool['home_days']} home day(s)"
            + (f" · drove with: {partners_str}" if partners_str else "")
        )

    habits = habits_data["habits"]
    if habits:
        lines.append(f"\nHabits (last {len(habits_data['dates'])} days):")
        for h in habits:
            done_dates = sorted(d for d, info in h["logs"].items() if info["completed"])
            lines.append(
                f"  - {h['name']} [{h['schedule']}]: {len(done_dates)} completed"
                + (f" ({', '.join(done_dates[-7:])})" if done_dates else "")
            )
    else:
        lines.append("\nHabits: None configured yet.")

    return "\n".join(lines)
