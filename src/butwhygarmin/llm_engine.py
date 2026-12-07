"""
llm_engine.py

LLM orchestration layer for ButWhyGarmin.

Provides two invocation modes backed by the same fast per-model failover chain:
  1. `run_agent_turn()` / `answer_question()` — agentic ping-pong tool-calling
     loop over `butwhygarmin.tools.ToolSession`. Sends only lean baseline
     context (today's date, saved memories, recent chat history, user message)
     and lets Gemini fetch Garmin data on demand and save/update/delete
     personal memories automatically with subtle `🧠 Noted: ...` receipts.
  2. `ask_llm()` / `explain_dsw()` / `swap_workout()` — single-shot grounded
     prompts for structured commands and proactive coaching messages.
"""

import datetime as dt
import logging
import os
import time

from google import genai
from google.genai import errors, types

from butwhygarmin import memory_store, secrets_store, tools
from butwhygarmin.db_setup import DB_PATH, get_connection
from butwhygarmin.garmin_sync import PR_TYPE_LABELS

# Re-export shared read/formatting helpers from tools.py for backwards compatibility.
_METRIC_COLUMNS = tools.METRIC_COLUMNS
_fmt = tools.fmt
_format_seconds = tools.format_seconds
_format_minutes = tools.format_minutes
_format_body_battery = tools.format_body_battery
_format_sleep_summary = tools.format_sleep_summary
_format_hrv_summary = tools.format_hrv_summary
_format_hr_range = tools.format_hr_range
_format_stress_summary = tools.format_stress_summary
_format_activity_line = tools.format_activity_line
get_device_profile = tools.get_device_profile
device_supports = tools.device_supports
get_metrics_row = tools.get_metrics_row
resolve_metrics_date = tools.resolve_metrics_date
get_upcoming_races = tools.get_upcoming_races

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
DEFAULT_MAX_TOOL_ROUNDS = 5


def _is_transient_transport_error(exc: Exception) -> bool:
    """True for network/timeout exceptions (e.g. httpx2.ReadTimeout) that should trigger failover."""
    if isinstance(exc, TimeoutError):
        return True
    name = type(exc).__name__.lower()
    return any(tok in name for tok in ("timeout", "connecterror", "networkerror", "remoteprotocol"))


SYSTEM_PROMPT = (
    "You are a concise, grounded personal health, training, and life assistant. "
    "Answer ONLY what the user asked — directly, clearly, and without filler or repetition.\n\n"
    "Tools & Grounding:\n"
    "- Call your tools to inspect Garmin metrics, activities, race predictions/PRs, calendar events, "
    "device info, diary/habits, or reminders ONLY when needed to answer or act on the user's message.\n"
    "- Never invent, estimate, or hallucinate missing numbers. If required data is missing even "
    "after checking tools, state briefly and plainly what is missing.\n"
    "- Do NOT mention things which the user most likely already knows about.\n\n"
    "Automatic Memory:\n"
    "- Whenever the user shares a durable personal fact, training goal, injury, health issue, routine, "
    "schedule, or preference not already listed in 'Saved personal memory', proactively call "
    "`save_memory` (or `update_memory` / `delete_memory` using its existing [#id] if a saved fact "
    "changed or was resolved).\n"
    "- Set `expires_in_days` for temporary states (e.g., a cold, short-term soreness, a trip).\n"
    "- Do NOT save pure questions, greetings, transient small talk, or one-day diary events as memories.\n\n"
    "Daily Diary & Habits:\n"
    "- When the user mentions what they did today/yesterday, whether they went to the office, who they "
    "drove/carpooled with, how stressed they feel (1-5), or whether they did intermittent fasting, "
    "call `log_diary` for that date. You can also call `log_habit` for any repeatable habit.\n"
    "- Use `get_diary_and_habits` when asked about past days, office/carpool counts, stress trends, "
    "or fasting/habit streaks.\n\n"
    "Smart Reminders:\n"
    "- When the user asks to be reminded about a deadline, contract cancellation, bill, or recurring "
    "task, call `create_reminder`. Convert relative dates (e.g. 'next Friday', 'end of month') to "
    "explicit `YYYY-MM-DD` (or `YYYY-MM-DD HH:MM`) using today's date. For contract cancellations or "
    "important deadlines, add sensible `advance_days` (e.g. '30,7,1' or '14,3,1') unless the user "
    "specifies otherwise.\n"
    "- Use `list_reminders`, `complete_reminder`, `snooze_reminder`, and `delete_reminder` when the "
    "user asks about, finishes, delays, or cancels reminders."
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
        # Fail fast per model (attempts=1) so failover moves immediately to the
        # next model in _model_chain() instead of blocking ~45s on one tier.
        _client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(
                timeout=15_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
    return _client


# --------------------------------------------------------------------------
# Context builders (used by /dsw, /swap, proactive coach, and web inspector)
# --------------------------------------------------------------------------


def build_daily_context(date_str: str, db_path: str = DB_PATH) -> str:
    """
    Query the most recent daily_metrics row available on or before date_str,
    saved athlete notes, and recent activity history into plain text.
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
    Full snapshot of synced Garmin data + saved memory (used by the web
    dashboard's Gemini Context inspector and offline inspection).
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


# --------------------------------------------------------------------------
# Core failover & agentic ping-pong loop
# --------------------------------------------------------------------------


def _is_error_reply(text: str) -> bool:
    return text.startswith("Sorry, the coaching model") or text.startswith("The coaching model is")


def _generate_with_failover(
    contents, config: types.GenerateContentConfig
) -> tuple[object | None, str | None, str | None]:
    """
    Call `client.models.generate_content` across `_model_chain()`, failing over
    immediately on transient HTTP errors (404/429/5xx) or timeouts.
    Returns `(response, model_used, None)` on success or `(None, None, friendly_error_str)` on failure.
    """
    client = _get_client()
    models = _model_chain()

    last_exc: Exception | None = None
    for idx, model_name in enumerate(models):
        has_next = idx + 1 < len(models)
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=contents,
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

        if idx > 0:
            logger.info("Gemini request succeeded via fallback model %s", model_name)
        return response, model_name, None

    assert last_exc is not None
    if isinstance(last_exc, errors.ClientError):
        if last_exc.code == 429:
            logger.exception("Gemini rate limit hit", exc_info=last_exc)
            return None, None, "The coaching model is rate-limited right now -- try again shortly."
        logger.exception("Gemini client error", exc_info=last_exc)
        return None, None, f"Sorry, the coaching model rejected the request ({last_exc.code})."
    if isinstance(last_exc, errors.ServerError):
        logger.exception("Gemini server error", exc_info=last_exc)
        return None, None, f"Sorry, the coaching model is having issues right now ({last_exc.code})."
    if isinstance(last_exc, errors.APIError):
        logger.exception("Gemini API error", exc_info=last_exc)
        return None, None, f"Sorry, the coaching model returned an error ({last_exc.code})."
    logger.exception("Gemini request timed out or failed over network", exc_info=last_exc)
    return None, None, "Sorry, the coaching model timed out -- try again shortly."


def _build_gemini_tools(tool_session: tools.ToolSession) -> types.Tool:
    declarations = [
        types.FunctionDeclaration(
            name=spec.name,
            description=spec.description,
            parameters_json_schema=spec.parameters,
        )
        for spec in tool_session.specs()
    ]
    return types.Tool(function_declarations=declarations)


def _build_agent_initial_prompt(
    user_message: str,
    db_path: str,
    session_id: str | None = None,
) -> str:
    today = dt.date.today()
    parts = [f"Today's date: {today.isoformat()} ({today.strftime('%A')})"]

    memory_block = memory_store.format_memories_for_prompt(db_path, today=today.isoformat())
    if memory_block:
        parts.append(memory_block)

    if session_id:
        history_block = memory_store.format_history_for_prompt(session_id, db_path=db_path)
        if history_block:
            parts.append(history_block)

    parts.append(f"User message: {user_message}")
    return "\n\n".join(parts)


def run_agent_turn(
    user_message: str,
    db_path: str = DB_PATH,
    session_id: str | None = None,
    max_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    system_prompt: str = SYSTEM_PROMPT,
) -> str:
    """
    Execute a bounded agentic ping-pong loop:
      1. Send lean context (today's date, active memories, recent chat history,
         user message) + tool declarations from `ToolSession`.
      2. Whenever Gemini returns function calls, execute them locally against
         SQLite and feed structured responses back until Gemini produces its
         final text answer (or `max_rounds` is reached).
      3. Append subtle receipts (e.g. `🧠 Noted: ...`) for any write actions
         and persist the turn in `chat_history`.
    """
    tool_session = tools.ToolSession(db_path=db_path, memory_source="auto")
    gemini_tool = _build_gemini_tools(tool_session)
    config = types.GenerateContentConfig(
        system_instruction=system_prompt,
        temperature=0.3,
        tools=[gemini_tool],
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    initial_text = _build_agent_initial_prompt(user_message, db_path=db_path, session_id=session_id)
    logger.debug("Agent initial prompt:\n%s", initial_text)
    contents: list[types.Content] = [
        types.Content(role="user", parts=[types.Part.from_text(text=initial_text)])
    ]

    t_start = time.monotonic()
    trace_steps: list[dict] = []
    model_used: str | None = None
    rounds_run = 0
    final_text = ""

    def _save_trace(reply_text: str, error_text: str | None = None) -> None:
        try:
            memory_store.record_agent_trace(
                session_id=session_id,
                user_message=user_message,
                model_used=model_used,
                rounds=max(1, rounds_run),
                duration_ms=int((time.monotonic() - t_start) * 1000),
                steps=trace_steps,
                receipts=list(tool_session.receipts),
                final_reply=reply_text,
                error=error_text,
                db_path=db_path,
            )
        except Exception:
            logger.exception("Failed to record agent trace")

    for round_idx in range(max_rounds):
        rounds_run = round_idx + 1
        t_round = time.monotonic()
        response, used, err = _generate_with_failover(contents, config)
        round_ms = int((time.monotonic() - t_round) * 1000)
        if used:
            model_used = used
        if err is not None:
            _save_trace("", error_text=err)
            return err

        function_calls = getattr(response, "function_calls", None) or []
        if not function_calls:
            final_text = (getattr(response, "text", None) or "").strip()
            logger.info(
                "Agent finished in %d round(s) (%d ms, model=%s, tools=%d)",
                rounds_run,
                int((time.monotonic() - t_start) * 1000),
                model_used,
                len(trace_steps),
            )
            break

        # Append the model's function-call turn (preserving candidate content).
        candidates = getattr(response, "candidates", None) or []
        if candidates and getattr(candidates[0], "content", None) is not None:
            contents.append(candidates[0].content)
        else:
            contents.append(
                types.Content(
                    role="model",
                    parts=[
                        types.Part.from_function_call(name=fc.name, args=dict(fc.args or {}))
                        for fc in function_calls
                    ],
                )
            )

        response_parts = []
        for fc in function_calls:
            args = dict(fc.args or {})
            t_tool = time.monotonic()
            result = tool_session.execute(fc.name, args)
            tool_ms = int((time.monotonic() - t_tool) * 1000)
            preview = result.replace("\n", " | ")
            if len(preview) > 180:
                preview = preview[:180] + "..."
            logger.info(
                "Agent tool [round %d, llm=%dms, tool=%dms]: %s(%s) -> %s",
                rounds_run,
                round_ms,
                tool_ms,
                fc.name,
                args,
                preview,
            )
            logger.debug("Agent tool full result for %s:\n%s", fc.name, result)
            trace_steps.append(
                {
                    "round": rounds_run,
                    "tool": fc.name,
                    "args": args,
                    "result": result,
                    "llm_ms": round_ms,
                    "tool_ms": tool_ms,
                }
            )
            response_parts.append(
                types.Part.from_function_response(name=fc.name, response={"result": result})
            )
        contents.append(types.Content(role="user", parts=response_parts))
    else:
        # Exhausted tool rounds -- ask for a concise final answer without tools.
        final_config = types.GenerateContentConfig(
            system_instruction=system_prompt,
            temperature=0.3,
        )
        response, used, err = _generate_with_failover(contents, final_config)
        if used:
            model_used = used
        if err is not None:
            _save_trace("", error_text=err)
            return err
        final_text = (getattr(response, "text", None) or "").strip()

    if not final_text:
        final_text = (
            "Done." if tool_session.receipts else "The model didn't return a text response."
        )

    if session_id and not _is_error_reply(final_text):
        try:
            memory_store.record_turn(session_id, user_message, final_text, db_path=db_path)
        except Exception:
            logger.exception("Failed to persist chat history turn for session=%s", session_id)

    full_reply = (
        f"{final_text}\n\n" + "\n".join(tool_session.receipts)
        if tool_session.receipts
        else final_text
    )
    _save_trace(full_reply)
    return full_reply


def ask_llm(user_prompt: str, system_prompt: str = SYSTEM_PROMPT) -> str:
    """Send a single-shot prompt to Gemini (no tools) and return its plain-text reply."""
    config = types.GenerateContentConfig(
        system_instruction=system_prompt,
        temperature=0.3,
    )
    response, _used, err = _generate_with_failover(user_prompt, config)
    if err is not None:
        return err
    text = (getattr(response, "text", None) or "").strip()
    return text or "The model didn't return a text response."


def _with_session_history(prompt: str, session_id: str | None, db_path: str) -> str:
    if not session_id:
        return prompt
    history_block = memory_store.format_history_for_prompt(session_id, db_path=db_path)
    if not history_block:
        return prompt
    return f"{prompt}\n\n{history_block}"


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
    """Answer an open-ended user message via the agentic ping-pong tool loop."""
    return run_agent_turn(question, db_path=db_path, session_id=session_id)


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
