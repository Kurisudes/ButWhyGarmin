"""
db_setup.py

Owns the local SQLite schema for the Garmin coaching bot: table
definitions, a shared connection helper, and the one-time init routine.
Every other module reads/writes through `get_connection()` so connection
settings (row factory, commit/rollback behavior) live in exactly one place.

Run directly to (re)create the database:

    python db_setup.py
"""

import os
import sqlite3
from contextlib import contextmanager

DB_PATH = os.getenv("DATABASE_PATH", "garmin_data.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS device_profile (
    device_id                    INTEGER PRIMARY KEY,
    display_name                 TEXT,          -- e.g. "Forerunner 165", "Forerunner 965"
    application_key              TEXT,          -- e.g. "forerunner165"
    is_primary                   INTEGER,       -- 1 for primary wearable/training device
    training_readiness_capable   INTEGER,       -- 0/1
    training_status_capable      INTEGER,       -- 0/1
    acute_load_capable           INTEGER,       -- 0/1
    hrv_status_capable           INTEGER,       -- 0/1
    sleep_score_capable          INTEGER,       -- 0/1
    body_battery_capable         INTEGER,       -- 0/1
    stress_capable               INTEGER,       -- 0/1
    vo2max_run_capable           INTEGER,       -- 0/1
    vo2max_bike_capable          INTEGER,       -- 0/1
    race_predictions_capable     INTEGER,       -- 0/1
    respiration_capable          INTEGER,       -- 0/1
    pulse_ox_capable             INTEGER,       -- 0/1
    updated_at                   TEXT           -- ISO timestamp of last sync
);

CREATE TABLE IF NOT EXISTS daily_metrics (
    date                          TEXT PRIMARY KEY,  -- YYYY-MM-DD
    rhr                           INTEGER,            -- resting heart rate (bpm)
    hrv_status                    TEXT,               -- e.g. BALANCED / UNBALANCED / LOW / NONE
    sleep_score                   INTEGER,
    training_readiness            INTEGER,
    acute_load                    REAL,
    dsw_prompt                    TEXT,               -- Garmin readiness-feedback summary (see garmin_sync.py)
    body_battery_charged          INTEGER,            -- energy gained (0-100 scale points)
    body_battery_drained          INTEGER,            -- energy spent
    stress_avg                    INTEGER,            -- avg all-day stress level (0-100)
    stress_max                    INTEGER,            -- max all-day stress level (0-100)
    steps                         INTEGER,
    steps_goal                    INTEGER,
    intensity_minutes_weekly      INTEGER,            -- weighted moderate+2x vigorous, week-to-date
    intensity_minutes_weekly_goal INTEGER,
    hr_min                        INTEGER,            -- daily lowest HR (bpm)
    hr_max                        INTEGER,            -- daily highest HR (bpm)
    hr_max_time                   TEXT,               -- local HH:MM of peak HR
    stress_max_time               TEXT,               -- local HH:MM of peak stress
    stress_rest_mins              INTEGER,            -- minutes in rest stress state
    stress_low_mins               INTEGER,            -- minutes in low stress state
    stress_medium_mins            INTEGER,            -- minutes in medium stress state
    stress_high_mins              INTEGER,            -- minutes in high stress state
    sleep_duration_mins           INTEGER,            -- total sleep duration (minutes)
    sleep_deep_mins               INTEGER,
    sleep_light_mins              INTEGER,
    sleep_rem_mins                INTEGER,
    sleep_awake_mins              INTEGER,
    sleep_start_local             TEXT,               -- local HH:MM bedtime
    sleep_end_local               TEXT,               -- local HH:MM wake time
    hrv_last_night_avg            INTEGER,            -- overnight average HRV (ms)
    hrv_weekly_avg                INTEGER,            -- 7-day average HRV (ms)
    hrv_feedback                  TEXT,               -- e.g. BALANCED / ONBOARDING_1
    body_battery_highest          INTEGER,            -- daily peak Body Battery (0-100)
    body_battery_lowest           INTEGER,            -- daily lowest Body Battery (0-100)
    calories_total                INTEGER,
    calories_active               INTEGER,
    floors_ascended               REAL,
    respiration_avg               REAL,               -- breaths per minute
    spo2_avg                      REAL,               -- average SpO2 (%)
    vo2max_running                REAL                -- running VO2 Max (mL/kg/min)
);

CREATE TABLE IF NOT EXISTS activities (
    activity_id      INTEGER PRIMARY KEY,
    date             TEXT NOT NULL,              -- YYYY-MM-DD, derived from startTimeLocal
    type             TEXT,
    duration_mins    REAL,
    aerobic_te       REAL,
    anaerobic_te     REAL,
    name             TEXT,                       -- activityName from Garmin Connect
    start_time       TEXT,                       -- local HH:MM
    distance_km      REAL,
    avg_hr           INTEGER,
    max_hr           INTEGER,
    calories         INTEGER,
    elevation_gain_m REAL,
    training_load    REAL
);

CREATE INDEX IF NOT EXISTS idx_activities_date ON activities (date);

-- Garmin's rolling race time predictions (5K/10K/half/full marathon),
-- refreshed on every sync. One row per date they were computed on.
CREATE TABLE IF NOT EXISTS race_predictions (
    date                    TEXT PRIMARY KEY,
    time_5k_sec             REAL,
    time_10k_sec            REAL,
    time_half_marathon_sec  REAL,
    time_marathon_sec       REAL
);

-- Garmin Connect's own personal records. type_id is Garmin's internal,
-- undocumented category code (see garmin_sync.py PR_TYPE_LABELS for the
-- subset we can confidently label -- running race-time PRs -- everything
-- else is kept with its raw type_id rather than a guessed label).
CREATE TABLE IF NOT EXISTS personal_records (
    id             INTEGER PRIMARY KEY,   -- Garmin's own PR id
    type_id        INTEGER NOT NULL,
    activity_id    INTEGER,
    activity_name  TEXT,
    activity_type  TEXT,
    value          REAL,                  -- unit depends on type_id (seconds, meters, steps, ...)
    pr_date        TEXT                   -- YYYY-MM-DD the record was set
);

-- Garmin Connect calendar events (races entered manually, or via a
-- training plan) pulled from the scheduled-workouts calendar.
-- activity_type is resolved via Garmin's own get_activity_types()
-- reference list -- safe to trust, unlike personal_records.type_id.
CREATE TABLE IF NOT EXISTS events (
    id             INTEGER PRIMARY KEY,  -- Garmin's own calendar item id
    title          TEXT,
    date           TEXT,                 -- YYYY-MM-DD
    start_time     TEXT,                 -- e.g. "10:00", local to timezone below
    timezone       TEXT,
    location       TEXT,
    activity_type  TEXT,
    distance_km    REAL,
    is_race        INTEGER               -- 0/1
);

-- Long-term athlete profile / personal notes remembered across sessions
-- (goals, injuries, schedule, preferred coaching style).
CREATE TABLE IF NOT EXISTS athlete_memory (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    fact       TEXT NOT NULL,
    category   TEXT NOT NULL DEFAULT 'general',
    source     TEXT NOT NULL DEFAULT 'manual',  -- 'manual' or 'auto'
    expires_at TEXT,                            -- optional YYYY-MM-DD expiry for temporary facts
    created_at TEXT NOT NULL
);

-- Rolling short-term conversation history per session (Telegram chat_id or "web")
-- so follow-up questions work naturally.
CREATE TABLE IF NOT EXISTS chat_history (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role       TEXT NOT NULL,            -- 'user' or 'assistant'
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_chat_history_session ON chat_history (session_id, id);

-- Lightweight key/value metadata (e.g. last_sync_at UTC ISO timestamp,
-- proactive mute/enabled settings).
CREATE TABLE IF NOT EXISTS sync_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Deduplication & anti-spam log for proactive coaching messages.
CREATE TABLE IF NOT EXISTS proactive_notifications (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key  TEXT NOT NULL UNIQUE,   -- e.g. 'post_run:12345', 'run_nudge:2026-12-05', 'hint:sleep_dip:2026-12-05'
    category   TEXT NOT NULL,          -- e.g. 'post_workout', 'run_nudge', 'sleep_dip', 'steps_close'
    sent_date  TEXT NOT NULL,          -- local YYYY-MM-DD
    sent_at    TEXT NOT NULL,          -- UTC ISO timestamp
    message    TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_proactive_date ON proactive_notifications (sent_date, category);

-- Bounded execution traces of agentic ping-pong turns (tool calls, tool
-- results, latency, model used, receipts, and final reply) for inspection
-- in the local web dashboard.
CREATE TABLE IF NOT EXISTS agent_traces (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    session_id    TEXT,
    user_message  TEXT NOT NULL,
    model_used    TEXT,
    rounds        INTEGER NOT NULL DEFAULT 1,
    duration_ms   INTEGER NOT NULL DEFAULT 0,
    steps_json    TEXT NOT NULL DEFAULT '[]',
    receipts_json TEXT NOT NULL DEFAULT '[]',
    final_reply   TEXT NOT NULL DEFAULT '',
    error         TEXT
);

-- Daily personal diary: what you did, office vs home, carpool partner,
-- subjective stress (1-5), and intermittent fasting flag.
CREATE TABLE IF NOT EXISTS daily_diary (
    date                 TEXT PRIMARY KEY,  -- YYYY-MM-DD
    summary              TEXT,              -- what you did today (free-text)
    went_to_office       INTEGER,           -- 0/1/NULL
    commute_with         TEXT,              -- who you drove with to the office
    perceived_stress     INTEGER,           -- subjective 1-5 rating
    intermittent_fasting INTEGER,           -- 0/1/NULL (usually Mondays)
    updated_at           TEXT NOT NULL
);

-- Custom repeatable habits (e.g. Intermittent Fasting on Mondays, Stretching daily).
CREATE TABLE IF NOT EXISTS habits (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    schedule   TEXT NOT NULL DEFAULT 'daily',
    active     INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS habit_logs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    habit_id  INTEGER NOT NULL REFERENCES habits(id) ON DELETE CASCADE,
    date      TEXT NOT NULL,
    completed INTEGER NOT NULL DEFAULT 1,
    note      TEXT,
    logged_at TEXT NOT NULL,
    UNIQUE (habit_id, date)
);

CREATE INDEX IF NOT EXISTS idx_habit_logs_date ON habit_logs (date, habit_id);

-- One-off and recurring life-admin reminders (contracts, notice windows, chores).
CREATE TABLE IF NOT EXISTS reminders (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    title             TEXT NOT NULL,
    notes             TEXT,
    due_at            TEXT NOT NULL,            -- YYYY-MM-DD HH:MM (local wall clock)
    has_explicit_time INTEGER NOT NULL DEFAULT 0,
    recurrence        TEXT,                     -- daily | weekly | monthly | yearly | every N days/weeks/months
    advance_days      TEXT,                     -- comma-separated lead days, e.g. '30,7,1'
    status            TEXT NOT NULL DEFAULT 'active',
    snoozed_until     TEXT,                     -- YYYY-MM-DD HH:MM local
    last_notified_at  TEXT,                     -- UTC ISO timestamp
    notified_stages   TEXT NOT NULL DEFAULT '[]',
    created_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reminders_status_due ON reminders (status, due_at);
"""

# Columns added after the initial release. SQLite's ALTER TABLE has no
# "ADD COLUMN IF NOT EXISTS" (only newer Postgres/MySQL do) -- so existing
# databases are migrated by checking PRAGMA table_info() in Python and
# only adding what's actually missing. No-ops on a fresh DB (CREATE TABLE
# above already includes these columns).
_NEW_DAILY_METRICS_COLUMNS = {
    "body_battery_charged": "INTEGER",
    "body_battery_drained": "INTEGER",
    "stress_avg": "INTEGER",
    "stress_max": "INTEGER",
    "steps": "INTEGER",
    "steps_goal": "INTEGER",
    "intensity_minutes_weekly": "INTEGER",
    "intensity_minutes_weekly_goal": "INTEGER",
    "hr_min": "INTEGER",
    "hr_max": "INTEGER",
    "hr_max_time": "TEXT",
    "stress_max_time": "TEXT",
    "stress_rest_mins": "INTEGER",
    "stress_low_mins": "INTEGER",
    "stress_medium_mins": "INTEGER",
    "stress_high_mins": "INTEGER",
    "sleep_duration_mins": "INTEGER",
    "sleep_deep_mins": "INTEGER",
    "sleep_light_mins": "INTEGER",
    "sleep_rem_mins": "INTEGER",
    "sleep_awake_mins": "INTEGER",
    "sleep_start_local": "TEXT",
    "sleep_end_local": "TEXT",
    "hrv_last_night_avg": "INTEGER",
    "hrv_weekly_avg": "INTEGER",
    "hrv_feedback": "TEXT",
    "body_battery_highest": "INTEGER",
    "body_battery_lowest": "INTEGER",
    "calories_total": "INTEGER",
    "calories_active": "INTEGER",
    "floors_ascended": "REAL",
    "respiration_avg": "REAL",
    "spo2_avg": "REAL",
    "vo2max_running": "REAL",
}

_NEW_ACTIVITIES_COLUMNS = {
    "name": "TEXT",
    "start_time": "TEXT",
    "distance_km": "REAL",
    "avg_hr": "INTEGER",
    "max_hr": "INTEGER",
    "calories": "INTEGER",
    "elevation_gain_m": "REAL",
    "training_load": "REAL",
}

_NEW_ATHLETE_MEMORY_COLUMNS = {
    "category": "TEXT NOT NULL DEFAULT 'general'",
    "source": "TEXT NOT NULL DEFAULT 'manual'",
    "expires_at": "TEXT",
}


def _migrate_table_columns(conn: sqlite3.Connection, table: str, columns: dict[str, str]) -> None:
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    for column, col_type in columns.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")


@contextmanager
def get_connection(db_path: str = DB_PATH):
    """
    Yield a SQLite connection configured with a Row factory (dict-like
    column access). Commits on clean exit, rolls back and re-raises on
    error, always closes. Every module should go through this instead of
    calling sqlite3.connect() directly.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str = DB_PATH) -> None:
    """Create all tables if they don't exist yet, and migrate older databases."""
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA)
        _migrate_table_columns(conn, "daily_metrics", _NEW_DAILY_METRICS_COLUMNS)
        _migrate_table_columns(conn, "activities", _NEW_ACTIVITIES_COLUMNS)
        _migrate_table_columns(conn, "athlete_memory", _NEW_ATHLETE_MEMORY_COLUMNS)


if __name__ == "__main__":
    init_db()
    print(f"Database initialized at {DB_PATH}")
