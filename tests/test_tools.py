from butwhygarmin import db_setup, memory_store, tools


def test_tool_session_reads_garmin_data_and_manages_memories(db_path):
    with db_setup.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO daily_metrics (date, rhr, sleep_score, sleep_duration_mins, hr_max, hr_max_time)
            VALUES ('2026-12-05', 56, 88, 520, 128, '10:30')
            """
        )
        conn.execute(
            """
            INSERT INTO activities (activity_id, date, type, name, duration_mins, distance_km, avg_hr)
            VALUES (77, '2026-12-05', 'running', 'Easy 5K', 28.0, 5.0, 142)
            """
        )

    session = tools.ToolSession(db_path=db_path, memory_source="auto")

    metrics_out = session.execute("get_garmin_metrics", {"days": 7})
    assert "2026-12-05" in metrics_out
    assert "max 128 bpm at 10:30" in metrics_out

    acts_out = session.execute("get_activities", {"sport": "running"})
    assert "Easy 5K" in acts_out
    assert "5.0 km" in acts_out

    save_out = session.execute(
        "save_memory",
        {"fact": "Left knee feels tight", "category": "injury", "expires_in_days": 7},
    )
    assert "Saved memory #" in save_out
    assert len(session.receipts) == 1
    assert "🧠 Noted: Left knee feels tight" in session.receipts[0]

    mem_id = memory_store.list_memories(db_path)[0]["id"]
    upd_out = session.execute(
        "update_memory",
        {"memory_id": mem_id, "fact": "Left knee feels much better", "expires_in_days": 3},
    )
    assert f"Updated memory #{mem_id}" in upd_out

    del_out = session.execute("delete_memory", {"memory_id": mem_id})
    assert f"Deleted memory #{mem_id}" in del_out
    assert memory_store.list_memories(db_path) == []

    assert "Unknown tool" in session.execute("nonexistent_tool", {})


def test_tool_session_diary_habits_and_reminders(db_path):
    session = tools.ToolSession(db_path=db_path, memory_source="auto")

    # Diary logging + query
    d_out = session.execute(
        "log_diary",
        {
            "date": "2026-12-07",
            "went_to_office": True,
            "commute_with": "Alex",
            "perceived_stress": 2,
            "intermittent_fasting": True,
            "summary": "Shipped Phase 2 & 3",
        },
    )
    assert "2026-12-07" in d_out
    assert any("📔 Diary 2026-12-07" in r for r in session.receipts)

    h_out = session.execute(
        "log_habit",
        {"habit_name": "Stretching", "completed": True, "date": "2026-12-07"},
    )
    assert "Stretching" in h_out

    query_out = session.execute("get_diary_and_habits", {"days": 14})
    assert "Alex" in query_out
    assert "Perceived stress 2/5" in query_out
    assert "Stretching" in query_out

    # Reminders lifecycle via tools
    c_out = session.execute(
        "create_reminder",
        {
            "title": "Cancel streaming subscription",
            "due_at": "2026-12-31",
            "advance_days": "14,3,1",
        },
    )
    assert "Created reminder #" in c_out
    assert any("⏰ Reminder #" in r for r in session.receipts)

    list_out = session.execute("list_reminders", {})
    assert "Cancel streaming subscription" in list_out
    assert "warn 14,3,1d before" in list_out

    snz_out = session.execute("snooze_reminder", {"reminder_id": 1, "days": 2})
    assert "Snoozed reminder #1" in snz_out

    done_out = session.execute("complete_reminder", {"reminder_id": 1})
    assert "Marked reminder #1" in done_out

    del_out = session.execute("delete_reminder", {"reminder_id": 1})
    assert "Deleted reminder #1" in del_out


def test_mcp_server_builds_and_registers_tools(db_path):
    from butwhygarmin import mcp_server

    server = mcp_server.create_mcp_server(db_path=db_path)
    assert server is not None
    assert len(tools.ToolSession(db_path).specs()) == 16
