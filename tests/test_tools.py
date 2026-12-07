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


def test_mcp_server_builds_and_registers_tools(db_path):
    from butwhygarmin import mcp_server

    server = mcp_server.create_mcp_server(db_path=db_path)
    assert server is not None
