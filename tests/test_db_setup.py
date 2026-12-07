import sqlite3

from butwhygarmin import db_setup


def test_init_db_creates_all_tables(db_path):
    with db_setup.get_connection(db_path) as conn:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {
        "device_profile",
        "daily_metrics",
        "activities",
        "race_predictions",
        "personal_records",
        "events",
        "athlete_memory",
        "chat_history",
        "sync_meta",
        "proactive_notifications",
        "agent_traces",
        "daily_diary",
        "habits",
        "habit_logs",
        "reminders",
    } <= tables


def test_init_db_is_idempotent(db_path):
    db_setup.init_db(db_path)
    db_setup.init_db(db_path)


def test_migrates_old_daily_metrics_schema(tmp_path):
    path = str(tmp_path / "old.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE daily_metrics (date TEXT PRIMARY KEY, rhr INTEGER)")
    conn.commit()
    conn.close()

    db_setup.init_db(path)

    with db_setup.get_connection(path) as conn:
        columns = {r[1] for r in conn.execute("PRAGMA table_info(daily_metrics)")}
    assert {"body_battery_charged", "stress_avg", "steps", "intensity_minutes_weekly_goal"} <= columns


def test_get_connection_rolls_back_on_error(db_path):
    try:
        with db_setup.get_connection(db_path) as conn:
            conn.execute("INSERT INTO daily_metrics (date, rhr) VALUES ('2026-01-01', 50)")
            raise ValueError("boom")
    except ValueError:
        pass
    with db_setup.get_connection(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM daily_metrics").fetchone()[0] == 0
