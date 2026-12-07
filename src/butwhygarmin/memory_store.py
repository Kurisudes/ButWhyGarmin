"""
memory_store.py

Local SQLite-backed memory for ButWhyGarmin:

  1. Long-term athlete memory (`athlete_memory`): personal facts, training
     goals, injuries, habits, or coaching preferences — saved either manually
     (`/remember` / web UI) or automatically via LLM tool calls (`source='auto'`).
     Supports categories and optional `expires_at` dates for temporary states
     (e.g., "have a cold this week").
  2. Short-term conversation history (`chat_history`): bounded rolling log
     of recent turns per session (`chat_id` or `"web"`) so follow-up
     questions work naturally without repeating context.

Everything stays local in `garmin_data.db` and is fully inspectable,
editable, and deletable by the user.
"""

import datetime as dt
import json

from butwhygarmin.db_setup import DB_PATH, get_connection

MAX_FACT_LEN = 500
DEFAULT_HISTORY_TURNS = 6
DEFAULT_HISTORY_MAX_AGE_HOURS = 24
DEFAULT_MAX_MESSAGES_PER_SESSION = 24
DEFAULT_MAX_AGENT_TRACES = 100

VALID_CATEGORIES = ("goal", "injury", "preference", "health", "schedule", "personal", "general")


def _now_iso() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _normalize_category(category: str | None) -> str:
    val = (category or "general").strip().lower()
    return val if val in VALID_CATEGORIES else "general"


def _normalize_expires_at(expires_at: str | None) -> str | None:
    if not expires_at:
        return None
    cleaned = expires_at.strip()[:10]
    try:
        dt.date.fromisoformat(cleaned)
        return cleaned
    except ValueError:
        return None


# --------------------------------------------------------------------------
# Long-term athlete memory
# --------------------------------------------------------------------------


def add_memory(
    fact: str,
    db_path: str = DB_PATH,
    *,
    category: str = "general",
    source: str = "manual",
    expires_at: str | None = None,
) -> int:
    """
    Save a persistent athlete fact and return its row ID.
    If an identical (case-insensitive) active fact already exists, updates its
    metadata and returns the existing ID rather than inserting a duplicate.
    """
    cleaned = " ".join(fact.split()).strip()
    if not cleaned:
        raise ValueError("Memory fact cannot be empty.")
    if len(cleaned) > MAX_FACT_LEN:
        cleaned = cleaned[:MAX_FACT_LEN].rstrip()

    cat = _normalize_category(category)
    src = "auto" if source == "auto" else "manual"
    exp = _normalize_expires_at(expires_at)

    with get_connection(db_path) as conn:
        existing = conn.execute(
            "SELECT id FROM athlete_memory WHERE LOWER(fact) = LOWER(?) LIMIT 1",
            (cleaned,),
        ).fetchone()
        if existing is not None:
            conn.execute(
                "UPDATE athlete_memory SET category = ?, expires_at = ? WHERE id = ?",
                (cat, exp, existing["id"]),
            )
            return int(existing["id"])

        cursor = conn.execute(
            """
            INSERT INTO athlete_memory (fact, category, source, expires_at, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (cleaned, cat, src, exp, _now_iso()),
        )
        return int(cursor.lastrowid)


def list_memories(
    db_path: str = DB_PATH,
    *,
    include_expired: bool = False,
    today: str | None = None,
) -> list[dict]:
    """Return stored long-term athlete facts, oldest first (excluding expired by default)."""
    today_str = today or dt.date.today().isoformat()
    with get_connection(db_path) as conn:
        if include_expired:
            rows = conn.execute(
                """
                SELECT id, fact, category, source, expires_at, created_at
                FROM athlete_memory
                ORDER BY id ASC
                """
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT id, fact, category, source, expires_at, created_at
                FROM athlete_memory
                WHERE expires_at IS NULL OR expires_at >= ?
                ORDER BY id ASC
                """,
                (today_str,),
            ).fetchall()
    return [dict(r) for r in rows]


def update_memory(
    memory_id: int,
    fact: str,
    db_path: str = DB_PATH,
    *,
    category: str | None = None,
    expires_at: str | None = None,
    clear_expiry: bool = False,
) -> bool:
    """Update an existing long-term athlete memory fact by ID. Returns True if updated."""
    cleaned = " ".join(fact.split()).strip()
    if not cleaned:
        raise ValueError("Memory fact cannot be empty.")
    if len(cleaned) > MAX_FACT_LEN:
        cleaned = cleaned[:MAX_FACT_LEN].rstrip()

    updates = ["fact = ?"]
    params: list = [cleaned]
    if category is not None:
        updates.append("category = ?")
        params.append(_normalize_category(category))
    if clear_expiry:
        updates.append("expires_at = NULL")
    elif expires_at is not None:
        updates.append("expires_at = ?")
        params.append(_normalize_expires_at(expires_at))
    params.append(memory_id)

    with get_connection(db_path) as conn:
        cursor = conn.execute(
            f"UPDATE athlete_memory SET {', '.join(updates)} WHERE id = ?",
            params,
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


def format_memories_for_prompt(db_path: str = DB_PATH, *, today: str | None = None) -> str:
    """
    Render active athlete memories with their IDs and categories so the LLM
    knows what is already stored and can update or delete an entry by ID
    instead of creating duplicates.
    """
    items = list_memories(db_path, include_expired=False, today=today)
    if not items:
        return ""
    lines = ["Saved personal memory (reference IDs if updating/deleting):"]
    for item in items:
        cat = item.get("category") or "general"
        exp = f" (expires {item['expires_at']})" if item.get("expires_at") else ""
        lines.append(f"  - [#{item['id']}] ({cat}) {item['fact']}{exp}")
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
        speaker = "User" if msg["role"] == "user" else "Assistant"
        text = msg["content"]
        if len(text) > 600:
            text = text[:600].rstrip() + "..."
        lines.append(f"  {speaker}: {text}")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Agent execution traces (for debugging & web dashboard inspection)
# --------------------------------------------------------------------------


def record_agent_trace(
    *,
    session_id: str | None,
    user_message: str,
    model_used: str | None,
    rounds: int,
    duration_ms: int,
    steps: list[dict],
    receipts: list[str],
    final_reply: str,
    error: str | None = None,
    db_path: str = DB_PATH,
    max_traces: int = DEFAULT_MAX_AGENT_TRACES,
) -> int:
    """Persist one agent ping-pong trace and prune rows beyond `max_traces`."""
    with get_connection(db_path) as conn:
        cursor = conn.execute(
            """
            INSERT INTO agent_traces (
                created_at, session_id, user_message, model_used, rounds,
                duration_ms, steps_json, receipts_json, final_reply, error
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                _now_iso(),
                str(session_id) if session_id is not None else None,
                user_message,
                model_used,
                rounds,
                duration_ms,
                json.dumps(steps, ensure_ascii=False),
                json.dumps(receipts, ensure_ascii=False),
                final_reply,
                error,
            ),
        )
        trace_id = int(cursor.lastrowid)
        conn.execute(
            """
            DELETE FROM agent_traces
            WHERE id NOT IN (
                SELECT id FROM agent_traces ORDER BY id DESC LIMIT ?
            )
            """,
            (max_traces,),
        )
    return trace_id


def list_agent_traces(limit: int = 25, db_path: str = DB_PATH) -> list[dict]:
    """Return the most recent agent ping-pong traces (newest first)."""
    cap = max(1, min(100, int(limit or 25)))
    with get_connection(db_path) as conn:
        rows = conn.execute(
            """
            SELECT id, created_at, session_id, user_message, model_used, rounds,
                   duration_ms, steps_json, receipts_json, final_reply, error
            FROM agent_traces
            ORDER BY id DESC
            LIMIT ?
            """,
            (cap,),
        ).fetchall()

    results = []
    for r in rows:
        item = dict(r)
        try:
            item["steps"] = json.loads(item.pop("steps_json") or "[]")
        except json.JSONDecodeError:
            item["steps"] = []
        try:
            item["receipts"] = json.loads(item.pop("receipts_json") or "[]")
        except json.JSONDecodeError:
            item["receipts"] = []
        results.append(item)
    return results
