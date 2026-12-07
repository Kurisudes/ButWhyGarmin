import pytest

from butwhygarmin import memory_store


def test_athlete_memory_crud(db_path):
    assert memory_store.list_memories(db_path) == []
    assert memory_store.format_memories_for_prompt(db_path) == ""

    mid1 = memory_store.add_memory("Training for a half marathon in October", db_path)
    mid2 = memory_store.add_memory("Left knee gets sore on steep downhills", db_path)

    items = memory_store.list_memories(db_path)
    assert [i["id"] for i in items] == [mid1, mid2]
    prompt = memory_store.format_memories_for_prompt(db_path)
    assert "half marathon" in prompt
    assert "Left knee" in prompt

    assert memory_store.update_memory(mid1, "Training for a sub-1:50 half marathon", db_path) is True
    assert memory_store.update_memory(999999, "Nope", db_path) is False
    assert memory_store.list_memories(db_path)[0]["fact"] == "Training for a sub-1:50 half marathon"

    assert memory_store.delete_memory(mid1, db_path) is True
    assert memory_store.delete_memory(mid1, db_path) is False
    assert len(memory_store.list_memories(db_path)) == 1

    assert memory_store.clear_memories(db_path) == 1
    assert memory_store.list_memories(db_path) == []


def test_memory_dedup_categories_and_expiry(db_path):
    m1 = memory_store.add_memory(
        "Usually does intermittent fasting on Mondays",
        db_path,
        category="schedule",
        source="auto",
    )
    # Exact case-insensitive duplicate returns same ID instead of creating a second row.
    m1_dup = memory_store.add_memory(
        "usually does intermittent fasting on mondays",
        db_path,
        category="schedule",
        source="auto",
    )
    assert m1_dup == m1

    # Temporary memory with past expiry is excluded from active list and prompt.
    memory_store.add_memory(
        "Has a mild cold",
        db_path,
        category="health",
        source="auto",
        expires_at="2026-01-05",
    )
    active = memory_store.list_memories(db_path, today="2026-01-10")
    assert len(active) == 1
    assert active[0]["category"] == "schedule"
    assert active[0]["source"] == "auto"

    prompt = memory_store.format_memories_for_prompt(db_path, today="2026-01-10")
    assert f"[#{m1}]" in prompt
    assert "cold" not in prompt


def test_add_memory_rejects_empty(db_path):
    with pytest.raises(ValueError):
        memory_store.add_memory("   ", db_path)


def test_chat_history_records_prunes_and_isolates_sessions(db_path):
    for i in range(5):
        memory_store.record_turn("chat-a", f"Q{i}", f"A{i}", db_path=db_path, max_messages=6)
    memory_store.record_turn("chat-b", "Other", "Reply", db_path=db_path)

    hist_a = memory_store.get_recent_history("chat-a", limit_turns=10, db_path=db_path)
    # max_messages=6 keeps the last 3 turns (Q2/A2, Q3/A3, Q4/A4).
    assert [m["content"] for m in hist_a] == ["Q2", "A2", "Q3", "A3", "Q4", "A4"]

    hist_b = memory_store.get_recent_history("chat-b", db_path=db_path)
    assert [m["content"] for m in hist_b] == ["Other", "Reply"]

    prompt = memory_store.format_history_for_prompt("chat-a", limit_turns=2, db_path=db_path)
    assert "User: Q3" in prompt
    assert "Assistant: A4" in prompt
    assert "Q2" not in prompt

    assert memory_store.clear_history("chat-a", db_path=db_path) == 6
    assert memory_store.get_recent_history("chat-a", db_path=db_path) == []
    assert len(memory_store.get_recent_history("chat-b", db_path=db_path)) == 2
