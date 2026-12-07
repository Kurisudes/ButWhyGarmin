"""
llm_engine.py

LLM orchestration layer. Reads structured Garmin data, device capabilities,
long-term athlete memory, and short-term conversation history out of SQLite,
formats a lean plain-text prompt, and sends it to Google Gemini.

Uses the `google-genai` SDK with fast per-model failover across
`GEMINI_FALLBACK_MODELS` on transient capacity/rate-limit spikes or timeouts.
"""

import datetime as dt
import logging
import os

from google import genai
from google.genai import errors, types

from butwhygarmin import memory_store, secrets_store
from butwhygarmin.db_setup import DB_PATH, get_connection
from butwhygarmin.garmin_sync import PR_TYPE_LABELS

logger = logging.getLogger(__name__)

MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
DEFAULT_FALLBACK_MODELS = ("gemini-3.1-flash-lite", "gemini-3.5-flash", "gemini-3.8-flash")
FALLBACK_MODELS = tuple(
    m.strip()
    for m in os.getenv("GEMINI_FALLBACK_MODELS", ",".join(DEFAULT_FALLBACK_MODELS)).split(",")
    if m.strip()
)
# HTTP status codes that warrant trying the next model in the fallback chain
# (transient capacity/rate-limit spikes or retired model IDs).
_FAILOVER_STATUS_CODES = {404, 429, 500, 502, 503, 504}


def _is_transient_transport_error(exc: Exception) -> bool:
    """True for network/timeout exceptions (e.g. httpx2.ReadTimeout) that should trigger failover."""
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__.lower()
    return any(tok in name for tok in ("timeout", "connecterror", "networkerror", "remoteprotocol"))


SYSTEM_PROMPT = (
    "You are a direct, knowledgeable exercise physiologist and personal training coach. "
    "Answer ONLY what the athlete asked — clearly and concisely, without filler or repetition. "
    "Do NOT mention their watch model, list unsupported watch features, or repeat unrelated metrics "
    "unless directly relevant to the question. "
    "Stay strictly grounded in the provided Garmin data and athlete notes: never invent, estimate, "
    "or hallucinate missing values. If data required to answer the question is missing, state "
    "briefly and plainly what is missing."
)

_client = None


def _model_chain() -> list[str]:
    """Return the deduplicated ordered list of models to try (primary first)."""
    seen: set[str] = set()
    chain: list[str] = []
    for name in (MODEL, *FALLBACK_MODELS):
        if name and name not in seen:
            seen.add(name)
            chain.append(name)
    return chain


def _get_client() -> genai.Client:
    """Lazily construct a single shared client (reads GEMINI_API_KEY from env or Keychain)."""
    global _client
    if _client is None:
        api_key = secrets_store.get_secret("GEMINI_API_KEY")
        if not api_key:
            raise RuntimeError(
                "GEMINI_API_KEY not found in OS Keychain or environment. "
                "Run `python -m butwhygarmin.secrets_store setup` to configure it securely."
            )
        # Fail fast per model (attempts=1) so ask_llm() can immediately fail
        # over to the next model in _model_chain() instead of blocking ~45s
        # retrying a single overloaded model with exponential backoff.
        _client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=15_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
    return _client


def _fmt(value, unit: str = "") -> str:
    if value is None:
        return "Not available"
    return f"{value}{unit}"


def _format_seconds(value) -> str:
    """Render a duration in seconds as H:MM:SS / M:SS -- precomputed here so
    the LLM isn't left doing unit-conversion arithmetic on raw seconds."""
    if value is None:
        return "Not available"
    total_seconds = int(round(value))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def _format_minutes(value) -> str:
    if value is None:
        return "Not available"
    total = int(round(value))
    hours, mins = divmod(total, 60)
    if hours:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


def _format_body_battery(charged, drained, highest=None, lowest=None) -> str:
    parts = []
    if highest is not None or lowest is not None:
        parts.append(f"range {_fmt(lowest)}–{_fmt(highest)}")
    if charged is not None or drained is not None:
        parts.append(f"+{_fmt(charged)} charged / -{_fmt(drained)} drained")
    return ", ".join(parts) if parts else "Not available"


def _format_sleep_summary(row) -> str:
    parts = []
    if row["sleep_score"] is not None:
        parts.append(f"score {row['sleep_score']}/100")
    if row["sleep_duration_mins"] is not None:
        parts.append(_format_minutes(row["sleep_duration_mins"]))
    if row["sleep_start_local"] and row["sleep_end_local"]:
        parts.append(f"{row['sleep_start_local']}–{row['sleep_end_local']}")
    stages = []
    for key, label in (
        ("sleep_deep_mins", "deep"),
        ("sleep_light_mins", "light"),
        ("sleep_rem_mins", "REM"),
        ("sleep_awake_mins", "awake"),
    ):
        if row[key] is not None:
            stages.append(f"{label} {_format_minutes(row[key])}")
    if stages:
        parts.append(f"({', '.join(stages)})")
    return " ".join(parts) if parts else "Not available"


def _format_hrv_summary(row) -> str:
    parts = []
    if row["hrv_last_night_avg"] is not None:
        parts.append(f"overnight avg {row['hrv_last_night_avg']} ms")
    if row["hrv_weekly_avg"] is not None:
        parts.append(f"7d avg {row['hrv_weekly_avg']} ms")
    if row["hrv_status"] and row["hrv_status"] != "NONE":
        parts.append(f"status {row['hrv_status']}")
    elif row["hrv_feedback"] and "ONBOARDING" in row["hrv_feedback"].upper():
        parts.append("baseline still building")
    return ", ".join(parts) if parts else "Not available"


def _format_hr_range(row) -> str:
    parts = [f"RHR {_fmt(row['rhr'], ' bpm')}"]
    if row["hr_min"] is not None:
        parts.append(f"min {row['hr_min']} bpm")
    if row["hr_max"] is not None:
        peak_time = f" at {row['hr_max_time']}" if row["hr_max_time"] else ""
        parts.append(f"max {row['hr_max']} bpm{peak_time}")
    return ", ".join(parts)


def _format_stress_summary(row) -> str:
    if row["stress_avg"] is None and row["stress_max"] is None:
        return "Not available"
    peak_time = f" at {row['stress_max_time']}" if row["stress_max_time"] else ""
    base = f"avg {_fmt(row['stress_avg'])}, max {_fmt(row['stress_max'])}{peak_time}"
    zones = []
    for key, label in (
        ("stress_rest_mins", "rest"),
        ("stress_low_mins", "low"),
        ("stress_medium_mins", "med"),
        ("stress_high_mins", "high"),
    ):
        if row[key] is not None:
            zones.append(f"{label} {_format_minutes(row[key])}")
    return f"{base} ({', '.join(zones)})" if zones else base


def _format_activity_line(act) -> str:
    when = f"{act['date']} {act['start_time']}" if act["start_time"] else act["date"]
    label = (
        f"{act['name']} ({act['type']})"
        if act["name"] and act["type"] and act["name"].lower() != act["type"].replace("_", " ").lower()
        else (act["name"] or _fmt(act["type"]))
    )
    parts = [when, label, _fmt(act["duration_mins"], " min")]
    if act["distance_km"]:
        parts.append(f"{act['distance_km']} km")
    if act["avg_hr"] is not None:
        hr_str = f"HR {act['avg_hr']}" + (f"/{act['max_hr']}" if act["max_hr"] is not None else "") + " bpm"
        parts.append(hr_str)
    if act["calories"] is not None:
        parts.append(f"{act['calories']} kcal")
    if act["elevation_gain_m"]:
        parts.append(f"+{act['elevation_gain_m']}m elev")
    parts.append(f"Aerobic TE: {_fmt(act['aerobic_te'])}")
    parts.append(f"Anaerobic TE: {_fmt(act['anaerobic_te'])}")
    if act["training_load"] is not None:
        parts.append(f"Load: {act['training_load']}")
    return " | ".join(parts)


# Kept in sync with garmin_sync._METRIC_COLUMNS -- excludes steps_goal and
# intensity_minutes_weekly_goal (static weekly targets, populated even on
# an otherwise-empty day).
_METRIC_COLUMNS = (
    "rhr",
    "hrv_status",
    "hrv_last_night_avg",
    "sleep_score",
    "sleep_duration_mins",
    "training_readiness",
    "acute_load",
    "dsw_prompt",
    "body_battery_charged",
    "body_battery_drained",
    "body_battery_highest",
    "stress_avg",
    "stress_max",
    "steps",
    "intensity_minutes_weekly",
    "hr_max",
    "calories_active",
)


def get_device_profile(db_path: str = DB_PATH) -> dict | None:
    """Return the primary synced Garmin device & capability flags, or None."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM device_profile ORDER BY is_primary DESC, updated_at DESC LIMIT 1"
        ).fetchone()
    return dict(row) if row is not None else None


def device_supports(device: dict | None, capability: str) -> bool:
    """True if `device` supports `capability` (fails open when device is unknown)."""
    if not device:
        return True
    flag = device.get(capability)
    if flag is None:
        return True
    return bool(flag)


def get_metrics_row(date_str: str, db_path: str = DB_PATH):
    """Return the raw daily_metrics sqlite3.Row for date_str, or None."""
    with get_connection(db_path) as conn:
        return conn.execute(
            "SELECT * FROM daily_metrics WHERE date = ?", (date_str,)
        ).fetchone()


def resolve_metrics_date(requested_date: str, db_path: str = DB_PATH):
    """
    Return the date whose data should actually be used: requested_date
    itself if it has at least one populated metric, otherwise the most
    recent earlier date that does, otherwise None if nothing has ever
    synced.
    """
    row = get_metrics_row(requested_date, db_path)
    if row is not None and any(row[col] is not None for col in _METRIC_COLUMNS):
        return requested_date

    with get_connection(db_path) as conn:
        fallback = conn.execute(
            f"""
            SELECT * FROM daily_metrics
            WHERE date <= ?
              AND ({" OR ".join(f"{col} IS NOT NULL" for col in _METRIC_COLUMNS)})
            ORDER BY date DESC
            LIMIT 1
            """,
            (requested_date,),
        ).fetchone()
    return fallback["date"] if fallback else None


def get_upcoming_races(db_path: str = DB_PATH, as_of: str = None):
    """Return future is_race=1 events on or after as_of (default: today), soonest first."""
    as_of = as_of or dt.date.today().isoformat()
    with get_connection(db_path) as conn:
        return conn.execute(
            "SELECT * FROM events WHERE is_race = 1 AND date >= ? ORDER BY date ASC",
            (as_of,),
        ).fetchall()


def build_daily_context(date_str: str, db_path: str = DB_PATH) -> str:
    """
    Query the most recent daily_metrics row available on or before
    date_str (see resolve_metrics_date), saved athlete notes, and recent
    activity history, formatting them into a structured text block for Gemini.
    """
    effective_date = resolve_metrics_date(date_str, db_path)
    if effective_date is None:
        return "No daily metrics have been synced yet. Data is missing."

    device = get_device_profile(db_path)
    metrics = get_metrics_row(effective_date, db_path)
    with get_connection(db_path) as conn:
        recent_activities = conn.execute(
            """
            SELECT *
            FROM activities
            ORDER BY date DESC, activity_id DESC
            LIMIT 7
            """
        ).fetchall()

    date_note = (
        ""
        if effective_date == date_str
        else f" (most recent available -- {date_str} hasn't synced yet)"
    )

    lines: list[str] = []
    memory_block = memory_store.format_memories_for_prompt(db_path)
    if memory_block:
        lines.append(memory_block)
        lines.append("")

    lines.extend(
        [
            f"Date: {metrics['date']}{date_note}",
            f"Heart Rate: {_format_hr_range(metrics)}",
            f"Resting Heart Rate: {_fmt(metrics['rhr'], ' bpm')}",
            f"HRV: {_format_hrv_summary(metrics)}",
            f"Sleep Score: {_fmt(metrics['sleep_score'])}",
        ]
    )
    if metrics["sleep_duration_mins"] is not None:
        lines.append(f"Sleep Details: {_format_sleep_summary(metrics)}")

    if device_supports(device, "training_readiness_capable") or metrics["training_readiness"] is not None:
        lines.append(f"Training Readiness: {_fmt(metrics['training_readiness'])}")
    if device_supports(device, "acute_load_capable") or metrics["acute_load"] is not None:
        lines.append(f"Acute Training Load: {_fmt(metrics['acute_load'])}")
    if device_supports(device, "training_readiness_capable") or metrics["dsw_prompt"] is not None:
        lines.append(f"Garmin Readiness Feedback: {_fmt(metrics['dsw_prompt'])}")

    lines.extend(
        [
            f"Body Battery: {_format_body_battery(metrics['body_battery_charged'], metrics['body_battery_drained'], metrics['body_battery_highest'], metrics['body_battery_lowest'])}",
            f"Stress (0-100 scale): {_format_stress_summary(metrics)}",
            f"Steps: {_fmt(metrics['steps'])} / {_fmt(metrics['steps_goal'], ' goal')}",
            f"Intensity Minutes (week-to-date): {_fmt(metrics['intensity_minutes_weekly'])} / "
            f"{_fmt(metrics['intensity_minutes_weekly_goal'], ' goal')}",
        ]
    )

    if metrics["calories_total"] is not None or metrics["calories_active"] is not None:
        lines.append(
            f"Calories: {_fmt(metrics['calories_total'], ' total')} "
            f"({_fmt(metrics['calories_active'], ' active')})"
        )
    if metrics["vo2max_running"] is not None:
        lines.append(f"VO2 Max (Running): {metrics['vo2max_running']} mL/kg/min")
    if metrics["respiration_avg"] is not None:
        lines.append(f"Respiration (avg): {metrics['respiration_avg']} brpm")
    if metrics["spo2_avg"] is not None:
        lines.append(f"SpO2 (avg): {metrics['spo2_avg']}%")
    if metrics["floors_ascended"] is not None:
        lines.append(f"Floors Ascended: {metrics['floors_ascended']}")

    lines.append("")
    lines.append("Last 7 logged activities (most recent first):")

    if recent_activities:
        for act in recent_activities:
            lines.append(f"  - {_format_activity_line(act)}")
    else:
        lines.append("  Not available")

    return "\n".join(lines)


def build_full_context(db_path: str = DB_PATH, days: int = 30, activity_limit: int = 30) -> str:
    """
    Broader history for open-ended questions ("how has my sleep trended",
    "what time was my highest heart rate", "what's my running PR").
    """
    device = get_device_profile(db_path)
    with get_connection(db_path) as conn:
        metrics_rows = conn.execute(
            "SELECT * FROM daily_metrics ORDER BY date DESC LIMIT ?", (days,)
        ).fetchall()
        activity_rows = conn.execute(
            "SELECT * FROM activities ORDER BY date DESC, activity_id DESC LIMIT ?", (activity_limit,)
        ).fetchall()
        race_row = conn.execute(
            "SELECT * FROM race_predictions ORDER BY date DESC LIMIT 1"
        ).fetchone()
        pr_rows = conn.execute("SELECT * FROM personal_records ORDER BY type_id").fetchall()
        event_rows = conn.execute("SELECT * FROM events ORDER BY date ASC").fetchall()

    if not metrics_rows and not activity_rows:
        return "No data has been synced yet. Data is missing."

    show_readiness = device_supports(device, "training_readiness_capable") or any(
        m["training_readiness"] is not None for m in metrics_rows
    )
    show_acute = device_supports(device, "acute_load_capable") or any(
        m["acute_load"] is not None for m in metrics_rows
    )

    lines: list[str] = [f"Today's date: {dt.date.today().isoformat()}"]
    memory_block = memory_store.format_memories_for_prompt(db_path)
    if memory_block:
        lines.append("")
        lines.append(memory_block)

    lines.append("")
    lines.append(f"Daily wellness metrics, last {len(metrics_rows)} days (most recent first):")
    for m in metrics_rows:
        parts = [f"HR: {_format_hr_range(m)}"]
        parts.append(f"HRV: {_format_hrv_summary(m)}")
        parts.append(f"Sleep: {_format_sleep_summary(m)}")
        if show_readiness:
            parts.append(f"Readiness {_fmt(m['training_readiness'])}")
            if m["dsw_prompt"]:
                parts.append(f"Feedback: {m['dsw_prompt']}")
        if show_acute:
            parts.append(f"Acute Load {_fmt(m['acute_load'])}")
        parts.append(
            f"Body Battery {_format_body_battery(m['body_battery_charged'], m['body_battery_drained'], m['body_battery_highest'], m['body_battery_lowest'])}"
        )
        parts.append(f"Stress {_format_stress_summary(m)}")
        parts.append(f"Steps {_fmt(m['steps'])}")
        if m["calories_active"] is not None:
            parts.append(f"Active kcal {m['calories_active']}")
        if m["vo2max_running"] is not None:
            parts.append(f"VO2Max {m['vo2max_running']}")
        lines.append(f"  {m['date']}: " + "; ".join(parts))

    lines.append("")
    lines.append(f"Logged activities, last {len(activity_rows)} (most recent first):")
    for a in activity_rows:
        lines.append(f"  {_format_activity_line(a)}")

    lines.append("")
    if race_row:
        lines.append(f"Garmin race time predictions (as of {race_row['date']}):")
        lines.append(f"  5K: {_format_seconds(race_row['time_5k_sec'])}")
        lines.append(f"  10K: {_format_seconds(race_row['time_10k_sec'])}")
        lines.append(f"  Half Marathon: {_format_seconds(race_row['time_half_marathon_sec'])}")
        lines.append(f"  Marathon: {_format_seconds(race_row['time_marathon_sec'])}")
    else:
        lines.append("Garmin race time predictions: Not available")

    lines.append("")
    if pr_rows:
        lines.append(
            "Personal records (note: the unit for 'Unlabeled Garmin record "
            "type' entries is unknown -- don't assume seconds/meters/steps):"
        )
        for pr in pr_rows:
            is_known_time_pr = pr["type_id"] in PR_TYPE_LABELS
            label = PR_TYPE_LABELS.get(
                pr["type_id"], f"Unlabeled Garmin record type {pr['type_id']}"
            )
            raw_value = pr["value"]
            value_str = (
                _format_seconds(raw_value)
                if is_known_time_pr
                else _fmt(round(raw_value, 2) if raw_value is not None else None)
            )
            lines.append(
                f"  {label}: {value_str} -- {_fmt(pr['activity_type'])} on {_fmt(pr['pr_date'])}"
            )
    else:
        lines.append("Personal records: Not available")

    lines.append("")
    if event_rows:
        today = dt.date.today().isoformat()
        lines.append("Calendar events (from Garmin Connect):")
        for e in event_rows:
            tag = "RACE" if e["is_race"] else "event"
            when = "past" if e["date"] < today else "upcoming"
            lines.append(
                f"  {e['date']} [{tag}, {when}] {_fmt(e['title'])} -- "
                f"{_fmt(e['distance_km'], ' km')}, {_fmt(e['location'])}, "
                f"start {_fmt(e['start_time'])} {_fmt(e['timezone'])}"
            )
    else:
        lines.append("Calendar events: Not available")

    return "\n".join(lines)


def _with_session_history(prompt: str, session_id: str | None, db_path: str) -> str:
    if not session_id:
        return prompt
    history_block = memory_store.format_history_for_prompt(session_id, db_path=db_path)
    if not history_block:
        return prompt
    return f"{prompt}\n\n{history_block}"


def _is_error_reply(text: str) -> bool:
    return text.startswith("Sorry, the coaching model") or text.startswith("The coaching model is")


def _ask_and_remember(
    prompt: str,
    user_turn_label: str,
    session_id: str | None = None,
    db_path: str = DB_PATH,
) -> str:
    reply = ask_llm(prompt)
    if session_id and reply and not _is_error_reply(reply):
        try:
            memory_store.record_turn(session_id, user_turn_label, reply, db_path=db_path)
        except Exception:
            logger.exception("Failed to persist chat history turn for session=%s", session_id)
    return reply


def answer_question(
    question: str,
    db_path: str = DB_PATH,
    session_id: str | None = None,
) -> str:
    """Answer an open-ended question grounded in synced data, athlete memory, and recent chat."""
    context = build_full_context(db_path)
    prompt = _with_session_history(context, session_id, db_path)
    prompt = (
        f"{prompt}\n\n"
        f"The athlete asks: {question}\n\n"
        "Answer only what was asked, concisely, using the data above. "
        "Do not repeat boilerplate or mention their watch model unless relevant. "
        "If data needed to answer is missing, say so briefly instead of guessing."
    )
    return _ask_and_remember(prompt, question, session_id=session_id, db_path=db_path)


def ask_llm(user_prompt: str, system_prompt: str = SYSTEM_PROMPT) -> str:
    """
    Send a structured prompt to Gemini and return its plain-text reply.

    Automatically fails over across `_model_chain()` on transient server/quota
    errors (503/504/500/429), retired model IDs (404), or read/network timeouts.
    """
    client = _get_client()
    models = _model_chain()
    config = types.GenerateContentConfig(
        system_instruction=system_prompt,
        temperature=0.3,
    )

    last_exc: Exception | None = None
    for idx, model_name in enumerate(models):
        has_next = idx + 1 < len(models)
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config=config,
            )
        except errors.APIError as exc:
            last_exc = exc
            if exc.code in _FAILOVER_STATUS_CODES and has_next:
                logger.warning(
                    "Model %s returned %s; falling back to %s",
                    model_name,
                    exc.code,
                    models[idx + 1],
                )
                continue
            break
        except Exception as exc:
            if not _is_transient_transport_error(exc):
                raise
            last_exc = exc
            if has_next:
                logger.warning(
                    "Model %s timed out / network error (%s); falling back to %s",
                    model_name,
                    type(exc).__name__,
                    models[idx + 1],
                )
                continue
            break

        text = (response.text or "").strip()
        if idx > 0:
            logger.info("Gemini request succeeded via fallback model %s", model_name)
        return text or "The model didn't return a text response."

    assert last_exc is not None
    if isinstance(last_exc, errors.ClientError):
        if last_exc.code == 429:
            logger.exception("Gemini rate limit hit", exc_info=last_exc)
            return "The coaching model is rate-limited right now -- try again shortly."
        logger.exception("Gemini client error", exc_info=last_exc)
        return f"Sorry, the coaching model rejected the request ({last_exc.code})."
    if isinstance(last_exc, errors.ServerError):
        logger.exception("Gemini server error", exc_info=last_exc)
        return f"Sorry, the coaching model is having issues right now ({last_exc.code})."
    if isinstance(last_exc, errors.APIError):
        logger.exception("Gemini API error", exc_info=last_exc)
        return f"Sorry, the coaching model returned an error ({last_exc.code})."
    logger.exception("Gemini request timed out or failed over network", exc_info=last_exc)
    return "Sorry, the coaching model timed out -- try again shortly."


def explain_dsw(
    date_str: str,
    db_path: str = DB_PATH,
    session_id: str | None = None,
) -> str:
    """
    Ask Gemini to explain today's physiological readiness and workout guidance.
    Adapts automatically depending on whether the athlete's watch provides
    Garmin Training Readiness or not.
    """
    device = get_device_profile(db_path)
    context = _with_session_history(build_daily_context(date_str, db_path), session_id, db_path)
    if device_supports(device, "training_readiness_capable"):
        guidance = (
            "Briefly explain the physiological reasoning behind today's readiness and "
            "what training intensity fits best, reasoning from the 'Garmin Readiness Feedback' "
            "and metrics above."
        )
    else:
        guidance = (
            "Briefly evaluate today's physiological readiness and recommend the best training "
            "intensity (recovery, easy aerobic, moderate, or quality/threshold) from sleep, "
            "overnight HRV, RHR, Body Battery, stress, and recent activities above. "
            "Do not lecture about missing watch features."
        )
    return _ask_and_remember(
        f"{context}\n\n{guidance}",
        f"/dsw ({date_str})",
        session_id=session_id,
        db_path=db_path,
    )


def swap_workout(
    requested_activity: str,
    date_str: str,
    db_path: str = DB_PATH,
    session_id: str | None = None,
) -> str:
    """Ask Gemini for an equivalent workout in a different activity/discipline."""
    context = _with_session_history(build_daily_context(date_str, db_path), session_id, db_path)
    prompt = (
        f"{context}\n\n"
        f"The athlete wants to substitute today's session with: {requested_activity}. "
        "Using the recovery and training data above, propose a concise equivalent workout for "
        f"'{requested_activity}' (duration, intensity, heart-rate guidance, and target training effect)."
    )
    return _ask_and_remember(
        prompt,
        f"/swap {requested_activity}",
        session_id=session_id,
        db_path=db_path,
    )
