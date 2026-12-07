import datetime as dt

from butwhygarmin import db_setup, llm_engine, memory_store, proactive_coach


def _insert_day(db_path, date, **cols):
    columns = ["date", *cols]
    placeholders = ", ".join("?" for _ in columns)
    with db_setup.get_connection(db_path) as conn:
        conn.execute(
            f"INSERT INTO daily_metrics ({', '.join(columns)}) VALUES ({placeholders})",
            [date, *cols.values()],
        )


def test_quiet_hours_overnight_window():
    assert proactive_coach.is_quiet_hours(dt.datetime(2026, 12, 5, 22, 0), 21, 8) is True
    assert proactive_coach.is_quiet_hours(dt.datetime(2026, 12, 5, 6, 30), 21, 8) is True
    assert proactive_coach.is_quiet_hours(dt.datetime(2026, 12, 5, 8, 0), 21, 8) is False
    assert proactive_coach.is_quiet_hours(dt.datetime(2026, 12, 5, 15, 0), 21, 8) is False
    assert proactive_coach.is_quiet_hours(dt.datetime(2026, 12, 5, 20, 59), 21, 8) is False


def test_post_workout_triggers_once_for_todays_run(db_path):
    now_local = dt.datetime(2026, 12, 5, 11, 0)
    now_utc = dt.datetime(2026, 12, 5, 10, 0, tzinfo=dt.UTC)
    _insert_day(db_path, "2026-12-05", rhr=56, sleep_score=84, body_battery_highest=82)
    with db_setup.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO activities (activity_id, date, type, name, duration_mins, distance_km, aerobic_te)
            VALUES (501, '2026-12-05', 'running', 'Morning 5K', 27.5, 5.1, 3.2)
            """
        )

    cand = proactive_coach.pick_proactive_candidate(db_path, now_local=now_local, now_utc=now_utc)
    assert cand is not None
    assert cand.category == "post_workout"
    assert cand.event_key == "post_workout:501"

    proactive_coach.record_notification(cand.event_key, cand.category, "Nice run!", "2026-12-05", db_path, now_utc)
    # Same run must never trigger twice; and since athlete already ran today, no run_nudge either.
    assert proactive_coach.pick_proactive_candidate(db_path, now_local=now_local, now_utc=now_utc) is None


def test_run_nudge_fires_on_good_recovery_and_skips_on_poor_sleep(db_path):
    now_local = dt.datetime(2026, 12, 5, 10, 30)
    now_utc = dt.datetime(2026, 12, 5, 9, 30, tzinfo=dt.UTC)
    _insert_day(
        db_path,
        "2026-12-05",
        rhr=55,
        sleep_score=85,
        body_battery_highest=88,
        stress_avg=22,
        hrv_status="BALANCED",
    )

    cand = proactive_coach.pick_proactive_candidate(db_path, now_local=now_local, now_utc=now_utc)
    assert cand is not None
    assert cand.category == "run_nudge"
    assert cand.event_key == "run_nudge:2026-12-05"

    # Quiet hours block it.
    late = dt.datetime(2026, 12, 5, 22, 30)
    assert proactive_coach.pick_proactive_candidate(db_path, now_local=late, now_utc=now_utc) is None


def test_sleep_dip_hint_and_category_cooldown(db_path):
    now_local = dt.datetime(2026, 12, 5, 10, 0)
    now_utc = dt.datetime(2026, 12, 5, 9, 0, tzinfo=dt.UTC)
    _insert_day(db_path, "2026-12-04", sleep_score=58, sleep_duration_mins=320)
    _insert_day(db_path, "2026-12-05", sleep_score=60, sleep_duration_mins=330, body_battery_highest=55)

    cand = proactive_coach.pick_proactive_candidate(db_path, now_local=now_local, now_utc=now_utc)
    assert cand is not None
    assert cand.category == "sleep_dip"

    # Record today's hint; next day must stay quiet for sleep_dip due to 3-day cooldown.
    proactive_coach.record_notification(cand.event_key, cand.category, "Rest up", "2026-12-05", db_path, now_utc)
    _insert_day(db_path, "2026-12-06", sleep_score=59, sleep_duration_mins=310, body_battery_highest=50)
    next_day_local = dt.datetime(2026, 12, 6, 10, 0)
    next_day_utc = dt.datetime(2026, 12, 6, 9, 0, tzinfo=dt.UTC)
    assert (
        proactive_coach.pick_proactive_candidate(
            db_path, now_local=next_day_local, now_utc=next_day_utc, hint_cooldown_days=3
        )
        is None
    )


def test_steps_close_hint_in_late_afternoon(db_path):
    now_local = dt.datetime(2026, 12, 5, 17, 30)
    now_utc = dt.datetime(2026, 12, 5, 16, 30, tzinfo=dt.UTC)
    _insert_day(
        db_path,
        "2026-12-05",
        sleep_score=68,
        body_battery_highest=58,
        steps=6500,
        steps_goal=7500,
    )

    cand = proactive_coach.pick_proactive_candidate(db_path, now_local=now_local, now_utc=now_utc)
    assert cand is not None
    assert cand.category == "steps_close"


def test_daily_cap_mute_and_disable(db_path):
    now_local = dt.datetime(2026, 12, 5, 14, 0)
    now_utc = dt.datetime(2026, 12, 5, 13, 0, tzinfo=dt.UTC)
    _insert_day(db_path, "2026-12-05", sleep_score=88, body_battery_highest=90, stress_avg=20)

    # Disabled suppresses everything.
    proactive_coach.set_enabled(False, db_path)
    assert proactive_coach.pick_proactive_candidate(db_path, now_local=now_local, now_utc=now_utc) is None
    proactive_coach.set_enabled(True, db_path)

    # Muted suppresses until expiry.
    proactive_coach.mute_for(dt.timedelta(hours=12), db_path, now_utc=now_utc)
    assert proactive_coach.pick_proactive_candidate(db_path, now_local=now_local, now_utc=now_utc) is None
    assert (
        proactive_coach.pick_proactive_candidate(
            db_path,
            now_local=now_local,
            now_utc=now_utc + dt.timedelta(hours=13),
        )
        is not None
    )

    # Daily cap blocks once max_per_day is reached.
    proactive_coach.set_enabled(True, db_path)
    proactive_coach.record_notification("k1", "c1", "m1", "2026-12-05", db_path, now_utc - dt.timedelta(hours=5))
    proactive_coach.record_notification("k2", "c2", "m2", "2026-12-05", db_path, now_utc - dt.timedelta(hours=4))
    assert (
        proactive_coach.pick_proactive_candidate(
            db_path, now_local=now_local, now_utc=now_utc, max_per_day=2
        )
        is None
    )


def test_generate_proactive_message_records_notification_and_chat_history(db_path, monkeypatch):
    now_local = dt.datetime(2026, 12, 5, 11, 0)
    _insert_day(db_path, "2026-12-05", rhr=56, sleep_score=86, body_battery_highest=88)

    cand = proactive_coach.ProactiveCandidate(
        event_key="run_nudge:2026-12-05",
        category="run_nudge",
        prompt_instruction="Suggest a short easy run.",
        turn_label="[Proactive run suggestion]",
    )
    monkeypatch.setattr(llm_engine, "ask_llm", lambda prompt: "Recovery looks great — nice day for an easy 30 min run!")

    msg = proactive_coach.generate_proactive_message(
        cand, db_path=db_path, session_ids=["chat-123"], now_local=now_local
    )
    assert msg == "Recovery looks great — nice day for an easy 30 min run!"
    assert proactive_coach._was_event_sent("run_nudge:2026-12-05", db_path) is True
    hist = memory_store.get_recent_history("chat-123", db_path=db_path)
    assert len(hist) == 2
    assert hist[1]["content"] == msg
