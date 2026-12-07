"""
memory_store.py

Local SQLite-backed memory for ButWhyGarmin:

  1. Long-term athlete memory (`athlete_memory`): explicit personal facts,
     training goals, injuries, equipment, or coaching preferences saved by
     the user (`/remember`, `/memory`, `/forget`, or via the web dashboard).
  2. Short-term conversation history (`chat_history`): bounded rolling log
     of recent turns per session (`chat_id` or `"web"`) so follow-up
     questions work naturally without repeating context.

Everything stays local in `garmin_data.db` and is fully inspectable and
deletable by the user.
"""

import datetime as dt

from butwhygarmin.db_setup import DB_PATH, get_connection

MAX_FACT_LEN = 500
DEFAULT_HISTORY_TURNS = 6
DEFAULT_HISTORY_MAX_AGE_HOURS = 24
DEFAULT_MAX_MESSAGES_PER_SESSION = 24


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Long-term athlete memory
# --------------------------------------------------------------------------


def add_memory(fact: str, db_path: str = DB_PATH) -> int:
    """Save a persistent athlete fact and return its row ID."""
    cleaned = " ".join(fact.split()).strip()
    if not cleaned:
        raise ValueError("Memory fact cannot be empty.")
    if len(cleaned) > MAX_FACT_LEN:
        cleaned = cleaned[:MAX_FACT_LEN].rstrip()

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "INSERT INTO athlete_memory (fact, created_at) VALUES (?, ?)",
            (cleaned, _now_iso()),
        )
        return int(cursor.lastrowid)


def list_memories(db_path: str = DB_PATH) -> list[dict]:
    """Return all stored long-term athlete facts, oldest first."""
    with get_connection(db_path) as conn:
        rows = conn.execute(
            "SELECT id, fact, created_at FROM athlete_memory ORDER BY id ASC"
        ).fetchall()
    return [dict(r) for r in rows]


def update_memory(memory_id: int, fact: str, db_path: str = DB_PATH) -> bool:
    """Update an existing long-term athlete memory fact by ID. Returns True if updated."""
    cleaned = " ".join(fact.split()).strip()
    if not cleaned:
        raise ValueError("Memory fact cannot be empty.")
    if len(cleaned) > MAX_FACT_LEN:
        cleaned = cleaned[:MAX_FACT_LEN].rstrip()

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            "UPDATE athlete_memory SET fact = ? WHERE id = ?",
            (cleaned, memory_id),
        )
        return cursor.rowcount > 0


def delete_memory(memory_id: int, db_path: str = DB_PATH) -> bool:
    """Delete a single athlete memory by ID. Returns True if a row was removed."""
    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM athlete_memory WHERE id = ?", (memory_id,))
        return cursor.rowcount > 0


def clear_memories(db_path: str = DB_PATH) -> int:
    """Delete all long-term athlete memories. Returns number of deleted rows."""
    with get_connection(db_path) as conn:
        cursor = conn.execute("DELETE FROM athlete_memory")
        return cursor.rowcount


def format_memories_for_prompt(db_path: str = DB_PATH) -> str:
    """Render saved athlete memories as a concise prompt block (empty if none)."""
    items = list_memories(db_path)
    if not items:
        return ""
    lines = ["Athlete profile & personal notes (saved by the athlete):"]
    for item in items:
        lines.append(f"  - {item['fact']}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Short-term conversation history
# --------------------------------------------------------------------------


def record_turn(
    session_id: str,
    user_text: str,
    assistant_text: str,
    db_path: str = DB_PATH,
    max_messages: int = DEFAULT_MAX_MESSAGES_PER_SESSION,
) -> None:
    """Append one user/assistant exchange and prune older entries for the session."""
    sid = str(session_id)
    now = _now_iso()
    with get_connection(db_path) as conn:
        conn.executemany(
            "INSERT INTO chat_history (session_id, role, content, created_at) VALUES (?, ?, ?, ?)",
            [
                (sid, "user", user_text.strip(), now),
                (sid, "assistant", assistant_text.strip(), now),
            ],
        )
        conn.execute(
            """
            DELETE FROM chat_history
            WHERE session_id = ?
              AND id NOT IN (
                  SELECT id FROM chat_history
                  WHERE session_id = ?
                  ORDER BY id DESC
                  LIMIT ?
              )
            """,
            (sid, sid, max_messages),
        )


def get_recent_history(
    session_id: str,
    limit_turns: int = DEFAULT_HISTORY_TURNS,
    max_age_hours: int = DEFAULT_HISTORY_MAX_AGE_HOURS,
    db_path: str = DB_PATH,
) -> list[dict]:
    """
    Return recent messages for `session_id` in chronological order (oldest -> newest),
    bounded by `limit_turns` (2 messages per turn) and `max_age_hours`.
    """
    sid = str(session_id)
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=max_age_hours)).isoformat(
        timespec="seconds"
    )
    max_rows = max(0, limit_turns * 2)
    if max_rows == 0:
        return []

    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, role, content, created_at
            FROM chat_history
            WHERE session_id = ? AND created_at >= ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (sid, cutoff, max_rows),
        ).fetchall()
    return [dict(r) for r in reversed(rows)]


def list_recent_history_all(
    limit: int = 20,
    max_age_hours: int = DEFAULT_HISTORY_MAX_AGE_HOURS,
    db_path: str = DB_PATH,
) -> list[dict]:
    """Return recent chat history entries across all sessions (newest first) for UI inspection."""
    cutoff = (dt.datetime.now(dt.UTC) - dt.timedelta(hours=max_age_hours)).isoformat(
        timespec="seconds"
    )
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, session_id, role, content, created_at
            FROM chat_history
            WHERE created_at >= ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (cutoff, max(1, limit)),
        ).fetchall()
    return [dict(r) for r in rows]


def clear_history(session_id: str | None = None, db_path: str = DB_PATH) -> int:
    """Clear conversation history for one session (or all sessions if None)."""
    with get_connection(db_path) as conn:
        if session_id is None:
            cursor = conn.execute("DELETE FROM chat_history")
        else:
            cursor = conn.execute(
                "DELETE FROM chat_history WHERE session_id = ?", (str(session_id),)
            )
        return cursor.rowcount


def format_history_for_prompt(
    session_id: str,
    limit_turns: int = DEFAULT_HISTORY_TURNS,
    max_age_hours: int = DEFAULT_HISTORY_MAX_AGE_HOURS,
    db_path: str = DB_PATH,
) -> str:
    """Render recent conversation turns as a plain-text transcript block (empty if none)."""
    messages = get_recent_history(
        session_id=session_id,
        limit_turns=limit_turns,
        max_age_hours=max_age_hours,
        db_path=db_path,
    )
    if not messages:
        return ""
    lines = ["Recent conversation (for follow-up context only):"]
    for msg in messages:
        speaker = "Athlete" if msg["role"] == "user" else "Coach"
        # Truncate very long past assistant replies to keep prompt token budget lean.
        text = msg["content"]
        if len(text) > 600:
            text = text[:600].rstrip() + "..."
        lines.append(f"  {speaker}: {text}")
    return "\n".join(lines)
