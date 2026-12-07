import datetime as dt

import pytest

from butwhygarmin import journal_store


def test_diary_upsert_merges_partial_updates_and_mirrors_fasting(db_path):
    day = dt.date.today().isoformat()

    # Morning update: drove to office with Alex (should auto-set went_to_office=1)
    first = journal_store.upsert_diary(
        day,
        commute_with="Alex",
        summary="Morning standup and architecture review",
        db_path=db_path,
    )
    assert first["went_to_office"] == 1
    assert first["commute_with"] == "Alex"
    assert first["summary"] == "Morning standup and architecture review"

    # Evening update: add perceived stress, fasting, and extra summary without wiping morning fields
    second = journal_store.upsert_diary(
        day,
        summary="Easy 6K run after work",
        perceived_stress=3,
        intermittent_fasting=True,
        db_path=db_path,
    )
    assert second["went_to_office"] == 1
    assert second["commute_with"] == "Alex"
    assert second["perceived_stress"] == 3
    assert second["intermittent_fasting"] == 1
    assert "Morning standup" in second["summary"]
    assert "Easy 6K run" in second["summary"]

    # Intermittent fasting should be mirrored into the "Intermittent Fasting" habit
    habits_data = journal_store.get_habits_with_logs(days=7, db_path=db_path)
    if_habits = [h for h in habits_data["habits"] if h["name"] == "Intermittent Fasting"]
    assert len(if_habits) == 1
    assert if_habits[0]["schedule"] == "mon"
    assert if_habits[0]["logs"][day]["completed"] is True

    # Web form replace mode (append_summary=False) replaces summary cleanly and clears commute if home
    replaced = journal_store.upsert_diary(
        day,
        summary="Full day summary",
        append_summary=False,
        went_to_office=False,
        db_path=db_path,
    )
    assert replaced["summary"] == "Full day summary"
    assert replaced["went_to_office"] == 0
    assert replaced["commute_with"] is None


def test_diary_validates_perceived_stress_range(db_path):
    with pytest.raises(ValueError, match="between 1 and 5"):
        journal_store.upsert_diary("2026-12-01", perceived_stress=6, db_path=db_path)

    with pytest.raises(ValueError, match="between 1 and 5"):
        journal_store.upsert_diary("2026-12-01", perceived_stress=0, db_path=db_path)


def test_carpool_summary_counts_office_home_and_partners(db_path):
    today = dt.date.today()
    d1 = today.isoformat()
    d2 = (today - dt.timedelta(days=1)).isoformat()
    d3 = (today - dt.timedelta(days=2)).isoformat()
    d4 = (today - dt.timedelta(days=3)).isoformat()

    journal_store.upsert_diary(d1, went_to_office=True, commute_with="Alex", db_path=db_path)
    journal_store.upsert_diary(d2, went_to_office=True, commute_with="Alex", db_path=db_path)
    journal_store.upsert_diary(d3, went_to_office=True, commute_with="Sam", db_path=db_path)
    journal_store.upsert_diary(d4, went_to_office=False, db_path=db_path)

    summary = journal_store.carpool_summary(days=30, db_path=db_path)
    assert summary["office_days"] == 3
    assert summary["home_days"] == 1
    assert summary["commute_partners"] == {"Alex": 2, "Sam": 1}


def test_habits_crud_logging_archiving_and_llm_formatting(db_path):
    today = dt.date.today().isoformat()
    h = journal_store.create_habit("Stretching", schedule="daily", db_path=db_path)
    assert h["name"] == "Stretching"

    # Case-insensitive re-creation updates schedule without duplicating
    h2 = journal_store.create_habit("stretching", schedule="5/week", db_path=db_path)
    assert h2["id"] == h["id"]
    assert h2["schedule"] == "5/week"

    log = journal_store.log_habit("Stretching", date_str=today, completed=True, note="10 min", db_path=db_path)
    assert log["habit_id"] == h["id"]
    assert log["completed"] is True

    text = journal_store.format_diary_and_habits_for_llm(days=7, db_path=db_path)
    assert "Stretching" in text
    assert "1 completed" in text

    assert journal_store.archive_habit(h["id"], db_path=db_path) is True
    assert journal_store.list_habits(active_only=True, db_path=db_path) == []
    assert len(journal_store.list_habits(active_only=False, db_path=db_path)) == 1
