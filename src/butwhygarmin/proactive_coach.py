"""
proactive_coach.py

Signal-driven, non-annoying proactive coaching engine for ButWhyGarmin.

Evaluates synced Garmin metrics and activities in SQLite to decide whether
there is something genuinely worth messaging the athlete about:
  1. Post-workout praise (`post_workout`): newly completed activity today.
  2. Run readiness nudge (`run_nudge`): good recovery today + no workout yet.
  3. Gentle hints (`sleep_dip`, `high_stress`, `hrv_dip`, `steps_close`,
     `weekly_intensity`, `upcoming_race`): high-signal patterns only.

Anti-annoyance guardrails (all persisted in SQLite `proactive_notifications`
and `sync_meta` so restarts never cause duplicate spam):
  - Quiet hours (default 21:00–08:00 local time): zero messages sent.
  - Hard daily cap (default 2 proactive messages/day).
  - Minimum gap between proactive messages (default 3 hours; post-workout
    praise still respects quiet hours and per-activity dedup).
  - Per-category cooldown (default 3 days for wellness hints) so the bot
    never nags about the same thing on back-to-back days.
  - Easy user controls: enable/disable or mute for N hours/days.
"""

import datetime as dt
import logging
import os
from dataclasses import dataclass

from butwhygarmin import llm_engine, memory_store
from butwhygarmin.db_setup import DB_PATH, get_connection

logger = logging.getLogger(__name__)

# Configurable defaults via environment variables.
DEFAULT_QUIET_START_HOUR = int(os.getenv("PROACTIVE_QUIET_START", "21"))
DEFAULT_QUIET_END_HOUR = int(os.getenv("PROACTIVE_QUIET_END", "8"))
DEFAULT_MAX_PER_DAY = int(os.getenv("PROACTIVE_MAX_PER_DAY", "2"))
DEFAULT_MIN_GAP_HOURS = float(os.getenv("PROACTIVE_MIN_GAP_HOURS", "3"))
DEFAULT_HINT_COOLDOWN_DAYS = int(os.getenv("PROACTIVE_HINT_COOLDOWN_DAYS", "3"))

_RUNNING_TYPES = {
    "running",
    "trail_running",
    "treadmill_running",
    "track_running",
    "street_running",
}


@dataclass(frozen=True)
class ProactiveCandidate:
    """A single proactive coaching trigger ready to be turned into a short message."""

    event_key: str
    category: str
    prompt_instruction: str
    turn_label: str
    is_post_workout: bool = False


# --------------------------------------------------------------------------
# User preferences (enable / disable / temporary mute) in sync_meta
# --------------------------------------------------------------------------


def _get_meta(key: str, db_path: str = DB_PATH) -> str | None:
    with get_connection(db_path) as conn:
        row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def _set_meta(key: str, value: str, db_path: str = DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO sync_meta (key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )


def _delete_meta(key: str, db_path: str = DB_PATH) -> None:
    with get_connection(db_path) as conn:
        conn.execute("DELETE FROM sync_meta WHERE key = ?", (key,))


def is_enabled(db_path: str = DB_PATH) -> bool:
    """True unless disabled via env PROACTIVE_ENABLED=false or `/proactive off`."""
    env_default = os.getenv("PROACTIVE_ENABLED", "true").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )
    stored = _get_meta("proactive_enabled", db_path)
    if stored is None:
        return env_default
    return stored.lower() == "true"


def set_enabled(enabled: bool, db_path: str = DB_PATH) -> None:
    _set_meta("proactive_enabled", "true" if enabled else "false", db_path)
    if enabled:
        _delete_meta("proactive_muted_until", db_path)


def mute_for(duration: dt.timedelta, db_path: str = DB_PATH, now_utc: dt.datetime | None = None) -> dt.datetime:
    now = now_utc or dt.datetime.now(dt.UTC)
    until = now + duration
    _set_meta("proactive_muted_until", until.isoformat(timespec="seconds"), db_path)
    return until


def get_muted_until(db_path: str = DB_PATH) -> dt.datetime | None:
    raw = _get_meta("proactive_muted_until", db_path)
    if not raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def is_muted(db_path: str = DB_PATH, now_utc: dt.datetime | None = None) -> bool:
    until = get_muted_until(db_path)
    if not until:
        return False
    now = now_utc or dt.datetime.now(dt.UTC)
    return now < until


# --------------------------------------------------------------------------
# Guardrails (quiet hours, dedup, daily cap, min gap, category cooldown)
# --------------------------------------------------------------------------


def is_quiet_hours(
    now_local: dt.datetime,
    quiet_start: int = DEFAULT_QUIET_START_HOUR,
    quiet_end: int = DEFAULT_QUIET_END_HOUR,
) -> bool:
    """True if `now_local.hour` falls within the quiet-hours window."""
    hour = now_local.hour
    if quiet_start == quiet_end:
        return False
    if quiet_start > quiet_end:
        # Wraps past midnight (e.g., 21:00 -> 08:00).
        return hour >= quiet_start or hour < quiet_end
    return quiet_start <= hour < quiet_end


def _was_event_sent(event_key: str, db_path: str) -> bool:
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT 1 FROM proactive_notifications WHERE event_key = ?", (event_key,)
        ).fetchone()
    return row is not None


def _sent_today_count(today_str: str, db_path: str) -> int:
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM proactive_notifications WHERE sent_date = ?",
            (today_str,),
        ).fetchone()
    return int(row["cnt"]) if row else 0


def _last_sent_at(db_path: str) -> dt.datetime | None:
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT sent_at FROM proactive_notifications ORDER BY id DESC LIMIT 1"
        ).fetchone()
    if not row:
        return None
    try:
        parsed = dt.datetime.fromisoformat(row["sent_at"])
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def _category_sent_recently(category: str, cooldown_days: int, today: dt.date, db_path: str) -> bool:
    cutoff = (today - dt.timedelta(days=max(0, cooldown_days - 1))).isoformat()
    with get_connection(db_path) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM proactive_notifications
            WHERE category = ? AND sent_date >= ?
            LIMIT 1
            """,
            (category, cutoff),
        ).fetchone()
    return row is not None


def record_notification(
    event_key: str,
    category: str,
    message: str,
    sent_date: str,
    db_path: str = DB_PATH,
    now_utc: dt.datetime | None = None,
) -> None:
    now = (now_utc or dt.datetime.now(dt.UTC)).isoformat(timespec="seconds")
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO proactive_notifications
                (event_key, category, sent_date, sent_at, message)
            VALUES (?, ?, ?, ?, ?)
            """,
            (event_key, category, sent_date, now, message),
        )


def get_status(db_path: str = DB_PATH, now_local: dt.datetime | None = None) -> dict:
    local = now_local or dt.datetime.now()
    today_str = local.date().isoformat()
    muted_until = get_muted_until(db_path)
    return {
        "enabled": is_enabled(db_path),
        "muted_until": muted_until.isoformat(timespec="minutes") if muted_until and is_muted(db_path) else None,
        "quiet_hours": f"{DEFAULT_QUIET_START_HOUR:02d}:00–{DEFAULT_QUIET_END_HOUR:02d}:00",
        "in_quiet_hours": is_quiet_hours(local),
        "sent_today": _sent_today_count(today_str, db_path),
        "max_per_day": DEFAULT_MAX_PER_DAY,
        "min_gap_hours": DEFAULT_MIN_GAP_HOURS,
        "hint_cooldown_days": DEFAULT_HINT_COOLDOWN_DAYS,
    }


# --------------------------------------------------------------------------
# Signal detection (pure SQLite queries -> at most ONE best candidate)
# --------------------------------------------------------------------------


def _check_post_workout(today_str: str, db_path: str) -> ProactiveCandidate | None:
    """Detect the newest workout logged today that hasn't been acknowledged yet."""
    with get_connection(db_path) as conn:
        acts = conn.execute(
            "SELECT * FROM activities WHERE date = ? ORDER BY activity_id DESC",
            (today_str,),
        ).fetchall()

    for act in acts:
        key = f"post_workout:{act['activity_id']}"
        if _was_event_sent(key, db_path):
            continue
        act_type = (act["type"] or "workout").lower()
        is_run = act_type in _RUNNING_TYPES
        summary = llm_engine._format_activity_line(act)
        if is_run:
            instruction = (
                f"The athlete just finished a run today: {summary}. "
                "Send a short, warm, genuine congratulatory message (2–4 sentences max) "
                "highlighting 1–2 concrete numbers from the run and one brief recovery tip "
                "based on its training effect and today's metrics. Keep it natural and not cheesy."
            )
        else:
            instruction = (
                f"The athlete just finished a workout today: {summary}. "
                "Send a short, genuine congratulatory note (2–3 sentences max) referencing "
                "concrete details from the session and a brief recovery or next-step hint."
            )
        return ProactiveCandidate(
            event_key=key,
            category="post_workout",
            prompt_instruction=instruction,
            turn_label=f"[Proactive check-in after {act['name'] or act['type']}]",
            is_post_workout=True,
        )
    return None


def _is_good_day_to_run(today_row, device: dict | None) -> bool:
    if today_row is None:
        return False

    # Require real morning data (not just static goals).
    if (
        today_row["sleep_score"] is None
        and today_row["training_readiness"] is None
        and today_row["body_battery_highest"] is None
    ):
        return False

    if llm_engine.device_supports(device, "training_readiness_capable") and today_row["training_readiness"] is not None:
        if today_row["training_readiness"] < 60:
            return False

    if today_row["sleep_score"] is not None and today_row["sleep_score"] < 70:
        return False
    if today_row["body_battery_highest"] is not None and today_row["body_battery_highest"] < 60:
        return False
    if today_row["stress_avg"] is not None and today_row["stress_avg"] > 45:
        return False
    if (today_row["hrv_status"] or "").upper() in ("LOW", "POOR"):
        return False

    return True


def _check_run_nudge(now_local: dt.datetime, db_path: str) -> ProactiveCandidate | None:
    """Suggest a run once per day during active daylight hours if recovery is solid and no workout yet."""
    if not (9 <= now_local.hour < 19):
        return None

    today_str = now_local.date().isoformat()
    key = f"run_nudge:{today_str}"
    if _was_event_sent(key, db_path):
        return None

    # Skip if the athlete already logged any activity today.
    with get_connection(db_path) as conn:
        today_act = conn.execute(
            "SELECT 1 FROM activities WHERE date = ? LIMIT 1", (today_str,)
        ).fetchone()
        yesterday_str = (now_local.date() - dt.timedelta(days=1)).isoformat()
        hard_yesterday = conn.execute(
            """
            SELECT 1 FROM activities
            WHERE date = ? AND COALESCE(aerobic_te, 0) >= 3.8
            LIMIT 1
            """,
            (yesterday_str,),
        ).fetchone()

    if today_act is not None:
        return None

    device = llm_engine.get_device_profile(db_path)
    today_row = llm_engine.get_metrics_row(today_str, db_path)
    if not _is_good_day_to_run(today_row, device):
        return None

    if hard_yesterday:
        instruction = (
            "The athlete's recovery looks solid today after a demanding session yesterday, "
            "and they haven't trained yet today. Send a brief, low-pressure proactive suggestion "
            "(2–3 sentences) for an easy recovery run or shakeout, referencing 1–2 recovery metrics "
            "and any relevant saved goals."
        )
    else:
        instruction = (
            "Today's recovery metrics look strong and the athlete hasn't worked out yet today. "
            "Send a brief, encouraging proactive nudge (2–3 sentences) suggesting a good run today "
            "(matching their recent training load and any saved goals) without being pushy."
        )

    return ProactiveCandidate(
        event_key=key,
        category="run_nudge",
        prompt_instruction=instruction,
        turn_label=f"[Proactive run suggestion for {today_str}]",
    )


def _check_gentle_hints(
    now_local: dt.datetime,
    db_path: str,
    cooldown_days: int = DEFAULT_HINT_COOLDOWN_DAYS,
) -> ProactiveCandidate | None:
    """
    Check for one high-signal, non-annoying wellness or goal hint.
    Each hint category enforces a multi-day cooldown so the bot never nags.
    """
    today = now_local.date()
    today_str = today.isoformat()

    with get_connection(db_path) as conn:
        recent_days = conn.execute(
            "SELECT * FROM daily_metrics ORDER BY date DESC LIMIT 4"
        ).fetchall()

    today_row = next((r for r in recent_days if r["date"] == today_str), None)

    # 1. Upcoming race milestone (14, 7, 3, or 1 day out).
    races = llm_engine.get_upcoming_races(db_path, as_of=today_str)
    for race in races:
        days_left = (dt.date.fromisoformat(race["date"]) - today).days
        if days_left in (14, 7, 3, 1):
            key = f"hint:upcoming_race:{race['id']}:{days_left}d"
            if not _was_event_sent(key, db_path):
                return ProactiveCandidate(
                    event_key=key,
                    category="upcoming_race",
                    prompt_instruction=(
                        f"The athlete has an upcoming race '{race['title']}' in {days_left} day(s) "
                        f"({race['date']}, {race['distance_km']} km). Send a brief, helpful "
                        "taper/preparation hint (2–3 sentences) grounded in their recent recovery."
                    ),
                    turn_label=f"[Proactive race countdown hint: {race['title']}]",
                )

    # 2. Two+ consecutive nights of poor sleep (score < 65 or duration < 6h).
    if len(recent_days) >= 2 and not _category_sent_recently("sleep_dip", cooldown_days, today, db_path):
        poor_nights = 0
        for row in recent_days[:2]:
            score_low = row["sleep_score"] is not None and row["sleep_score"] < 65
            dur_low = row["sleep_duration_mins"] is not None and row["sleep_duration_mins"] < 360
            if score_low or dur_low:
                poor_nights += 1
        if poor_nights >= 2:
            key = f"hint:sleep_dip:{today_str}"
            if not _was_event_sent(key, db_path):
                return ProactiveCandidate(
                    event_key=key,
                    category="sleep_dip",
                    prompt_instruction=(
                        "The athlete has had 2 consecutive shorter or lower-quality sleep nights. "
                        "Send a gentle, supportive 2–3 sentence hint suggesting prioritizing sleep "
                        "tonight and keeping training intensity manageable."
                    ),
                    turn_label="[Proactive sleep recovery hint]",
                )

    # 3. Noticeable HRV dip (status LOW/POOR or overnight avg >= 12% below 7d avg).
    if today_row and not _category_sent_recently("hrv_dip", cooldown_days, today, db_path):
        status_low = (today_row["hrv_status"] or "").upper() in ("LOW", "POOR")
        overnight = today_row["hrv_last_night_avg"]
        weekly = today_row["hrv_weekly_avg"]
        sharp_drop = bool(overnight and weekly and overnight <= weekly * 0.88)
        if status_low or sharp_drop:
            key = f"hint:hrv_dip:{today_str}"
            if not _was_event_sent(key, db_path):
                return ProactiveCandidate(
                    event_key=key,
                    category="hrv_dip",
                    prompt_instruction=(
                        "The athlete's overnight HRV dipped noticeably relative to baseline. "
                        "Send a calm, helpful 2–3 sentence recovery hint (hydration, easy effort "
                        "or rest) without being alarmist."
                    ),
                    turn_label="[Proactive HRV recovery hint]",
                )

    # 4. Elevated all-day stress today (>= 48 avg).
    if (
        today_row
        and today_row["stress_avg"] is not None
        and today_row["stress_avg"] >= 48
        and now_local.hour >= 13
        and not _category_sent_recently("high_stress", cooldown_days, today, db_path)
    ):
        key = f"hint:high_stress:{today_str}"
        if not _was_event_sent(key, db_path):
            return ProactiveCandidate(
                event_key=key,
                category="high_stress",
                prompt_instruction=(
                    f"Today's average stress is elevated ({today_row['stress_avg']}/100). "
                    "Send a brief, supportive 2-sentence hint (e.g. a short decompression walk "
                    "or keeping today's session easy)."
                ),
                turn_label="[Proactive stress hint]",
            )

    # 5. Late afternoon (16:00–20:00) and close to daily step goal (75%–98%).
    if (
        today_row
        and 16 <= now_local.hour < 20
        and today_row["steps"] is not None
        and today_row["steps_goal"]
        and not _category_sent_recently("steps_close", cooldown_days, today, db_path)
    ):
        ratio = today_row["steps"] / today_row["steps_goal"]
        if 0.75 <= ratio < 0.99:
            remaining = int(today_row["steps_goal"] - today_row["steps"])
            key = f"hint:steps_close:{today_str}"
            if not _was_event_sent(key, db_path):
                return ProactiveCandidate(
                    event_key=key,
                    category="steps_close",
                    prompt_instruction=(
                        f"The athlete is only {remaining:,} steps away from their daily step goal "
                        f"({today_row['steps']:,}/{today_row['steps_goal']:,}). Send a light, "
                        "friendly 1–2 sentence nudge for a quick evening walk."
                    ),
                    turn_label="[Proactive step-goal hint]",
                )

    # 6. Weekend (Fri–Sun) weekly intensity minutes close to target (50%–95%).
    if (
        today_row
        and now_local.weekday() >= 4
        and 10 <= now_local.hour < 19
        and today_row["intensity_minutes_weekly"] is not None
        and today_row["intensity_minutes_weekly_goal"]
        and not _category_sent_recently("weekly_intensity", cooldown_days, today, db_path)
    ):
        im = today_row["intensity_minutes_weekly"]
        goal = today_row["intensity_minutes_weekly_goal"]
        if goal > 0 and 0.5 <= (im / goal) < 0.98:
            key = f"hint:weekly_intensity:{today_str}"
            if not _was_event_sent(key, db_path):
                return ProactiveCandidate(
                    event_key=key,
                    category="weekly_intensity",
                    prompt_instruction=(
                        f"The athlete has {im}/{goal} weekly intensity minutes heading into the "
                        "weekend. Send a brief, upbeat 2-sentence hint noting how little is needed "
                        "to hit their weekly target."
                    ),
                    turn_label="[Proactive weekly intensity hint]",
                )

    return None


def pick_proactive_candidate(
    db_path: str = DB_PATH,
    now_local: dt.datetime | None = None,
    now_utc: dt.datetime | None = None,
    *,
    force_ignore_quiet: bool = False,
    max_per_day: int = DEFAULT_MAX_PER_DAY,
    min_gap_hours: float = DEFAULT_MIN_GAP_HOURS,
    hint_cooldown_days: int = DEFAULT_HINT_COOLDOWN_DAYS,
) -> ProactiveCandidate | None:
    """
    Evaluate all guardrails and triggers, returning at most ONE proactive
    candidate to send right now (or None if nothing warrants messaging).
    """
    local = now_local or dt.datetime.now()
    utc = now_utc or dt.datetime.now(dt.UTC)
    today_str = local.date().isoformat()

    if not force_ignore_quiet:
        if not is_enabled(db_path) or is_muted(db_path, utc):
            return None
        if is_quiet_hours(local):
            return None
        if _sent_today_count(today_str, db_path) >= max_per_day:
            return None

    # 1. Post-workout praise takes top priority and bypasses the inter-nudge
    #    gap (still strictly deduplicated per activity_id and capped daily).
    post_workout = _check_post_workout(today_str, db_path)
    if post_workout is not None:
        return post_workout

    # Enforce minimum gap before sending non-workout nudges/hints.
    if not force_ignore_quiet and min_gap_hours > 0:
        last = _last_sent_at(db_path)
        if last is not None and (utc - last) < dt.timedelta(hours=min_gap_hours):
            return None

    # 2. Good day for a run nudge.
    run_nudge = _check_run_nudge(local, db_path)
    if run_nudge is not None:
        return run_nudge

    # 3. Gentle high-signal wellness / goal hint.
    return _check_gentle_hints(local, db_path, cooldown_days=hint_cooldown_days)


def generate_proactive_message(
    candidate: ProactiveCandidate,
    db_path: str = DB_PATH,
    session_ids: list[str] | None = None,
    now_local: dt.datetime | None = None,
) -> str | None:
    """
    Generate the short coaching message via Gemini, record it in
    `proactive_notifications`, and store it in chat history so the athlete can
    reply naturally right back. Returns None if Gemini fails.
    """
    local = now_local or dt.datetime.now()
    today_str = local.date().isoformat()

    context = llm_engine.build_daily_context(today_str, db_path=db_path)
    prompt = (
        f"{context}\n\n"
        f"Proactive check-in task: {candidate.prompt_instruction}\n"
        "Be concise, natural, and grounded strictly in the metrics above. "
        "Never mention the watch model or unsupported watch features."
    )
    reply = llm_engine.ask_llm(prompt)
    if not reply or llm_engine._is_error_reply(reply):
        logger.warning("Skipping proactive notification %s due to LLM error: %s", candidate.event_key, reply)
        return None

    record_notification(
        event_key=candidate.event_key,
        category=candidate.category,
        message=reply,
        sent_date=today_str,
        db_path=db_path,
    )

    for sid in session_ids or []:
        try:
            memory_store.record_turn(sid, candidate.turn_label, reply, db_path=db_path)
        except Exception:
            logger.exception("Failed to record proactive message in chat history for session=%s", sid)

    return reply
