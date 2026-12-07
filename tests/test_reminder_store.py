import datetime as dt

import pytest

from butwhygarmin import reminder_store


def test_parse_due_at_and_normalize_recurrence():
    due_date_only, explicit = reminder_store.parse_due_at("2026-09-30")
    assert due_date_only == "2026-09-30 09:00"
    assert explicit == 0

    due_with_time, explicit2 = reminder_store.parse_due_at("2026-09-30 14:30")
    assert due_with_time == "2026-09-30 14:30"
    assert explicit2 == 1

    assert reminder_store.normalize_recurrence("monthly") == "monthly"
    assert reminder_store.normalize_recurrence("every 1 week") == "weekly"
    assert reminder_store.normalize_recurrence("every 3 months") == "every 3 months"
    assert reminder_store.normalize_recurrence("once") is None

    with pytest.raises(ValueError):
        reminder_store.normalize_recurrence("biweekly-ish")


def test_advance_due_at_handles_month_end_clamping():
    # Jan 31 + 1 month -> Feb 28 (non-leap year 2026)
    assert reminder_store.advance_due_at("2026-01-31 09:00", "monthly") == "2026-02-28 09:00"
    # Leap year 2028 -> Feb 29
    assert reminder_store.advance_due_at("2028-01-31 09:00", "monthly") == "2028-02-29 09:00"
    # Every 2 weeks
    assert reminder_store.advance_due_at("2026-05-01 08:15", "every 2 weeks") == "2026-05-15 08:15"


def test_reminder_crud_complete_one_off_and_recurring(db_path):
    one_off = reminder_store.create_reminder(
        title="Cancel gym contract",
        due_at="2026-09-30",
        notes="3-month notice period",
        advance_days="30, 7, 1",
        db_path=db_path,
    )
    assert one_off["advance_days"] == "30,7,1"
    assert one_off["status"] == "active"

    completed = reminder_store.complete_reminder(one_off["id"], db_path=db_path)
    assert completed["status"] == "done"
    assert reminder_store.list_reminders(include_done=False, db_path=db_path) == []
    assert len(reminder_store.list_reminders(include_done=True, db_path=db_path)) == 1

    # Recurring reminder advances past `now_local` and resets notified_stages
    recurring = reminder_store.create_reminder(
        title="Pay internet bill",
        due_at="2026-05-01 09:00",
        recurrence="monthly",
        db_path=db_path,
    )
    reminder_store.mark_notified(recurring["id"], "due:2026-05-01 09:00", db_path=db_path)
    advanced = reminder_store.complete_reminder(
        recurring["id"],
        db_path=db_path,
        now_local=dt.datetime(2026, 5, 2, 10, 0),
    )
    assert advanced["status"] == "active"
    assert advanced["due_at"] == "2026-06-01 09:00"
    assert advanced["notified_stages"] == []
    assert advanced["advanced_recurring"] is True

    assert reminder_store.delete_reminder(recurring["id"], db_path=db_path) is True
    assert reminder_store.get_reminder(recurring["id"], db_path=db_path) is None


def test_due_notifications_advance_notice_quiet_hours_and_snooze(db_path, monkeypatch):
    monkeypatch.setenv("PROACTIVE_QUIET_START", "21")
    monkeypatch.setenv("PROACTIVE_QUIET_END", "8")

    rem = reminder_store.create_reminder(
        title="Cancel mobile plan",
        due_at="2026-10-31",
        advance_days="30,7,1",
        db_path=db_path,
    )

    # 30 days before during quiet hours (22:00) -> suppressed
    quiet_events = reminder_store.get_due_notifications(
        now_local=dt.datetime(2026, 10, 1, 22, 0), db_path=db_path
    )
    assert quiet_events == []

    # 30 days before during daytime (10:00) -> fires advance:30d
    adv30 = reminder_store.get_due_notifications(
        now_local=dt.datetime(2026, 10, 1, 10, 0), db_path=db_path
    )
    assert len(adv30) == 1
    assert adv30[0]["kind"] == "advance"
    assert adv30[0]["stage_key"] == "advance:30d:2026-10-31"
    assert adv30[0]["days_left"] == 30

    # Mark notified -> does not repeat at 11:00
    reminder_store.mark_notified(rem["id"], adv30[0]["stage_key"], db_path=db_path)
    assert (
        reminder_store.get_due_notifications(
            now_local=dt.datetime(2026, 10, 1, 11, 0), db_path=db_path
        )
        == []
    )

    # 7 days before -> fires advance:7d
    adv7 = reminder_store.get_due_notifications(
        now_local=dt.datetime(2026, 10, 24, 10, 0), db_path=db_path
    )
    assert len(adv7) == 1
    assert adv7[0]["stage_key"] == "advance:7d:2026-10-31"

    # Snooze for 2 days from Oct 24 10:00 -> silent on Oct 25, fires snooze on Oct 26 11:00
    reminder_store.snooze_reminder(
        rem["id"],
        delta=dt.timedelta(days=2),
        db_path=db_path,
        now_local=dt.datetime(2026, 10, 24, 10, 0),
    )
    assert (
        reminder_store.get_due_notifications(
            now_local=dt.datetime(2026, 10, 25, 10, 0), db_path=db_path
        )
        == []
    )
    snoozed_due = reminder_store.get_due_notifications(
        now_local=dt.datetime(2026, 10, 26, 11, 0), db_path=db_path
    )
    assert len(snoozed_due) == 1
    assert snoozed_due[0]["kind"] == "snooze"

    # Explicit-time reminder fires even during quiet hours (e.g. 22:30 medication/task)
    late = reminder_store.create_reminder(
        title="Take evening vitamins",
        due_at="2026-10-20 22:30",
        db_path=db_path,
    )
    late_events = reminder_store.get_due_notifications(
        now_local=dt.datetime(2026, 10, 20, 22, 31), db_path=db_path
    )
    assert any(e["reminder"]["id"] == late["id"] and e["kind"] == "due" for e in late_events)
