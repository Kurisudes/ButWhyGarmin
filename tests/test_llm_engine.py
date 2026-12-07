from types import SimpleNamespace

from google.genai import errors

from butwhygarmin import db_setup, llm_engine, memory_store


def _insert_metrics(db_path, date, **values):
    columns = ["date", *values]
    placeholders = ", ".join("?" for _ in columns)
    with db_setup.get_connection(db_path) as conn:
        conn.execute(
            f"INSERT INTO daily_metrics ({', '.join(columns)}) VALUES ({placeholders})",
            [date, *values.values()],
        )


def test_format_seconds():
    assert llm_engine._format_seconds(None) == "Not available"
    assert llm_engine._format_seconds(59.6) == "1:00"
    assert llm_engine._format_seconds(1500) == "25:00"
    assert llm_engine._format_seconds(3725) == "1:02:05"


def test_resolve_date_uses_requested_day_when_it_has_data(db_path):
    _insert_metrics(db_path, "2026-03-02", rhr=48)
    assert llm_engine.resolve_metrics_date("2026-03-02", db_path) == "2026-03-02"


def test_resolve_date_falls_back_to_last_day_with_data(db_path):
    _insert_metrics(db_path, "2026-03-01", rhr=48)
    # Today exists but only has static goals -> counts as "not synced yet".
    _insert_metrics(db_path, "2026-03-02", steps_goal=10000)
    assert llm_engine.resolve_metrics_date("2026-03-02", db_path) == "2026-03-01"


def test_resolve_date_returns_none_for_empty_db(db_path):
    assert llm_engine.resolve_metrics_date("2026-03-02", db_path) is None


def test_daily_context_marks_missing_data(db_path):
    _insert_metrics(db_path, "2026-03-01", rhr=48)
    context = llm_engine.build_daily_context("2026-03-02", db_path)
    assert "Resting Heart Rate: 48 bpm" in context
    assert "hasn't synced yet" in context
    assert "Sleep Score: Not available" in context


def test_daily_context_on_empty_db(db_path):
    assert "Data is missing" in llm_engine.build_daily_context("2026-03-02", db_path)


def test_upcoming_races_only_returns_future_races(db_path):
    with db_setup.get_connection(db_path) as conn:
        conn.executemany(
            "INSERT INTO events (id, title, date, is_race) VALUES (?, ?, ?, ?)",
            [
                (1, "Past race", "2026-01-01", 1),
                (2, "Future workout", "2026-06-01", 0),
                (3, "Later race", "2026-09-01", 1),
                (4, "Next race", "2026-05-01", 1),
            ],
        )
    races = llm_engine.get_upcoming_races(db_path, as_of="2026-03-01")
    assert [r["title"] for r in races] == ["Next race", "Later race"]


def test_model_chain_deduplicates_preserving_order(monkeypatch):
    monkeypatch.setattr(llm_engine, "MODEL", "gemini-3.5-flash")
    monkeypatch.setattr(
        llm_engine,
        "FALLBACK_MODELS",
        ("gemini-3.5-flash", "gemini-3.5-flash-lite", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"),
    )
    assert llm_engine._model_chain() == [
        "gemini-3.5-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]


def test_ask_llm_falls_back_on_503(monkeypatch):
    monkeypatch.setattr(llm_engine, "MODEL", "primary-model")
    monkeypatch.setattr(llm_engine, "FALLBACK_MODELS", ("backup-model",))

    tried = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            tried.append(model)
            if model == "primary-model":
                raise errors.ServerError(503, {"error": {"message": "high demand"}}, None)
            return SimpleNamespace(text="Fallback reply")

    monkeypatch.setattr(llm_engine, "_get_client", lambda: SimpleNamespace(models=_FakeModels()))

    assert llm_engine.ask_llm("hello") == "Fallback reply"
    assert tried == ["primary-model", "backup-model"]


def test_ask_llm_does_not_failover_on_400(monkeypatch):
    monkeypatch.setattr(llm_engine, "MODEL", "primary-model")
    monkeypatch.setattr(llm_engine, "FALLBACK_MODELS", ("backup-model",))

    tried = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            tried.append(model)
            raise errors.ClientError(400, {"error": {"message": "bad request"}}, None)

    monkeypatch.setattr(llm_engine, "_get_client", lambda: SimpleNamespace(models=_FakeModels()))

    assert "rejected the request (400)" in llm_engine.ask_llm("hello")
    assert tried == ["primary-model"]


def test_ask_llm_returns_error_when_all_models_503(monkeypatch):
    monkeypatch.setattr(llm_engine, "MODEL", "m1")
    monkeypatch.setattr(llm_engine, "FALLBACK_MODELS", ("m2",))

    tried = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            tried.append(model)
            raise errors.ServerError(503, {"error": {"message": "high demand"}}, None)

    monkeypatch.setattr(llm_engine, "_get_client", lambda: SimpleNamespace(models=_FakeModels()))

    assert "having issues right now (503)" in llm_engine.ask_llm("hello")
    assert tried == ["m1", "m2"]


def test_ask_llm_falls_back_on_read_timeout(monkeypatch):
    monkeypatch.setattr(llm_engine, "MODEL", "slow-model")
    monkeypatch.setattr(llm_engine, "FALLBACK_MODELS", ("fast-model",))

    class ReadTimeout(Exception):
        pass

    tried = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            tried.append(model)
            if model == "slow-model":
                raise ReadTimeout("The read operation timed out")
            return SimpleNamespace(text="Fast reply")

    monkeypatch.setattr(llm_engine, "_get_client", lambda: SimpleNamespace(models=_FakeModels()))

    assert llm_engine.ask_llm("hello") == "Fast reply"
    assert tried == ["slow-model", "fast-model"]


def test_daily_context_adapts_to_watch_capabilities(db_path):
    _insert_metrics(
        db_path,
        "2026-03-01",
        rhr=56,
        hr_max=145,
        hr_max_time="14:15",
        stress_avg=28,
        stress_max=88,
        stress_max_time="16:40",
        sleep_score=82,
        sleep_duration_mins=387,
        hrv_last_night_avg=50,
    )
    with db_setup.get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO device_profile (
                device_id, display_name, is_primary,
                training_readiness_capable, acute_load_capable, training_status_capable
            )
            VALUES (165, 'Forerunner 165', 1, 0, 0, 0)
            """
        )

    context_165 = llm_engine.build_daily_context("2026-03-01", db_path)
    assert "Training Readiness:" not in context_165
    assert "Acute Training Load:" not in context_165
    assert "max 145 bpm at 14:15" in context_165
    assert "max 88 at 16:40" in context_165
    assert "6h 27m" in context_165
    assert "overnight avg 50 ms" in context_165
    assert "Forerunner 165" not in context_165

    with db_setup.get_connection(db_path) as conn:
        conn.execute(
            """
            UPDATE device_profile
            SET display_name='Forerunner 965', training_readiness_capable=1, acute_load_capable=1
            WHERE device_id=165
            """
        )

    context_965 = llm_engine.build_daily_context("2026-03-01", db_path)
    assert "Training Readiness:" in context_965
    assert "Acute Training Load:" in context_965


def test_answer_question_uses_memory_and_records_history(db_path, monkeypatch):
    _insert_metrics(db_path, "2026-03-01", rhr=50, sleep_score=85)
    memory_store.add_memory("Training for a sub-50 10K in May", db_path=db_path, category="goal")

    captured_contents = []

    class _FakeModels:
        def generate_content(self, model, contents, config):
            captured_contents.append(contents)
            return SimpleNamespace(text=f"Reply #{len(captured_contents)}", function_calls=[])

    monkeypatch.setattr(llm_engine, "_get_client", lambda: SimpleNamespace(models=_FakeModels()))

    first = llm_engine.answer_question("How was my sleep?", db_path=db_path, session_id="chat-1")
    second = llm_engine.answer_question("What about my goal?", db_path=db_path, session_id="chat-1")

    assert first == "Reply #1"
    assert second == "Reply #2"
    first_prompt = captured_contents[0][0].parts[0].text
    second_prompt = captured_contents[1][0].parts[0].text
    assert "Today's date:" in first_prompt
    assert "Training for a sub-50 10K in May" in first_prompt
    assert "User: How was my sleep?" in second_prompt
    assert "Assistant: Reply #1" in second_prompt


def test_run_agent_turn_executes_tools_and_appends_memory_receipt(db_path, monkeypatch):
    _insert_metrics(db_path, "2026-03-01", rhr=54, sleep_score=87, sleep_duration_mins=480)

    call_count = 0

    class _FakeModels:
        def generate_content(self, model, contents, config):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Round 1: model asks for Garmin metrics AND saves a personal fact automatically.
                return SimpleNamespace(
                    text=None,
                    function_calls=[
                        SimpleNamespace(name="get_garmin_metrics", args={"days": 3}),
                        SimpleNamespace(
                            name="save_memory",
                            args={
                                "fact": "Usually does intermittent fasting on Mondays",
                                "category": "schedule",
                            },
                        ),
                    ],
                    candidates=[],
                )
            # Round 2: inspect that tool results were fed back and emit final answer.
            tool_parts = contents[-1].parts
            assert len(tool_parts) == 2
            assert "87/100" in tool_parts[0].function_response.response["result"]
            assert "Saved memory #" in tool_parts[1].function_response.response["result"]
            return SimpleNamespace(
                text="You slept 8h 00m (score 87/100) on 2026-03-01.",
                function_calls=[],
                candidates=[],
            )

    monkeypatch.setattr(llm_engine, "_get_client", lambda: SimpleNamespace(models=_FakeModels()))

    reply = llm_engine.run_agent_turn(
        "How was my sleep? By the way I usually do intermittent fasting on Mondays.",
        db_path=db_path,
        session_id="chat-agent",
    )

    assert call_count == 2
    assert "You slept 8h 00m (score 87/100)" in reply
    assert "🧠 Noted: Usually does intermittent fasting on Mondays" in reply
    saved = memory_store.list_memories(db_path)
    assert len(saved) == 1
    assert saved[0]["source"] == "auto"
    assert saved[0]["category"] == "schedule"

    traces = memory_store.list_agent_traces(limit=5, db_path=db_path)
    assert len(traces) == 1
    assert traces[0]["rounds"] == 2
    assert [s["tool"] for s in traces[0]["steps"]] == ["get_garmin_metrics", "save_memory"]
    assert traces[0]["receipts"] == ["🧠 Noted: Usually does intermittent fasting on Mondays"]
