import json
import threading
import urllib.error
import urllib.request

from butwhygarmin import db_setup, web_dashboard


def _start_test_server(db_path):
    server = web_dashboard.create_server(host="127.0.0.1", port=0, db_path=db_path)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_dashboard_api_returns_synced_data(db_path):
    with db_setup.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO daily_metrics (date, rhr, hrv_status, sleep_score, training_readiness, steps, steps_goal)
            VALUES ('2026-03-01', 48, 'BALANCED', 82, 71, 9200, 10000)
            """
        )
        conn.execute(
            """
            INSERT INTO activities (activity_id, date, type, duration_mins, aerobic_te, anaerobic_te)
            VALUES (1001, '2026-03-01', 'running', 45.0, 3.4, 0.5)
            """
        )
        conn.execute(
            """
            INSERT INTO race_predictions (date, time_5k_sec, time_10k_sec, time_half_marathon_sec, time_marathon_sec)
            VALUES ('2026-03-01', 1200, 2500, 5600, 12000)
            """
        )

    server, base_url = _start_test_server(db_path)
    try:
        with urllib.request.urlopen(f"{base_url}/api/dashboard") as resp:
            assert resp.status == 200
            data = json.loads(resp.read().decode("utf-8"))

        assert data["effective_date"] == "2026-03-01"
        assert data["latest_metrics"]["rhr"] == 48
        assert len(data["activities"]) == 1
        assert data["activities"][0]["type"] == "running"
        assert data["race_predictions"]["time_5k"] == "20:00"

        with urllib.request.urlopen(f"{base_url}/api/context?mode=full") as resp:
            ctx = json.loads(resp.read().decode("utf-8"))
        assert "Resting" in ctx["context"] or "RHR 48 bpm" in ctx["context"]

        with urllib.request.urlopen(f"{base_url}/") as resp:
            html = resp.read().decode("utf-8")
        assert "ButWhyGarmin" in html
    finally:
        server.shutdown()
        server.server_close()


def test_post_rejects_cross_origin(db_path):
    server, base_url = _start_test_server(db_path)
    try:
        req = urllib.request.Request(
            f"{base_url}/api/ask",
            data=json.dumps({"action": "dsw"}).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(req)
            raise AssertionError("Expected HTTP 403 for cross-origin POST")
        except urllib.error.HTTPError as exc:
            assert exc.code == 403
    finally:
        server.shutdown()
        server.server_close()


def test_post_ask_validates_missing_question(db_path):
    server, base_url = _start_test_server(db_path)
    try:
        req = urllib.request.Request(
            f"{base_url}/api/ask",
            data=json.dumps({"action": "ask", "question": ""}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req)
            raise AssertionError("Expected HTTP 400 for empty question")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
    finally:
        server.shutdown()
        server.server_close()


def test_memories_crud_and_clear_history(db_path):
    server, base_url = _start_test_server(db_path)
    try:
        req = urllib.request.Request(
            f"{base_url}/api/memories",
            data=json.dumps({"fact": "Prefer morning runs"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req) as resp:
            assert resp.status == 201
            created = json.loads(resp.read().decode("utf-8"))
        mem_id = created["id"]

        with urllib.request.urlopen(f"{base_url}/api/memories") as resp:
            listing = json.loads(resp.read().decode("utf-8"))
        assert len(listing["memories"]) == 1
        assert listing["memories"][0]["fact"] == "Prefer morning runs"
        assert "history" in listing

        put_req = urllib.request.Request(
            f"{base_url}/api/memories/{mem_id}",
            data=json.dumps({"fact": "Prefer evening runs"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="PUT",
        )
        with urllib.request.urlopen(put_req) as resp:
            assert resp.status == 200

        with urllib.request.urlopen(f"{base_url}/api/memories") as resp:
            updated = json.loads(resp.read().decode("utf-8"))
        assert updated["memories"][0]["fact"] == "Prefer evening runs"

        del_req = urllib.request.Request(f"{base_url}/api/memories/{mem_id}", method="DELETE")
        with urllib.request.urlopen(del_req) as resp:
            assert resp.status == 200

        with urllib.request.urlopen(f"{base_url}/api/memories") as resp:
            after = json.loads(resp.read().decode("utf-8"))
        assert after["memories"] == []

        with urllib.request.urlopen(f"{base_url}/api/traces") as resp:
            traces = json.loads(resp.read().decode("utf-8"))
        assert traces == {"traces": []}
    finally:
        server.shutdown()
        server.server_close()
