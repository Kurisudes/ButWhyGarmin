"""
main.py

Entry point for the Garmin Connect coaching Telegram bot. Wires command and
plain-text chat handlers to ingestion (garmin_sync), memory (memory_store),
LLM orchestration (llm_engine), and Telegram HTML formatting
(telegram_format), gated behind an optional chat-id allowlist.
"""

import asyncio
import contextlib
import datetime as dt
import html
import logging
import os
import re
import threading
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv

load_dotenv()

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from butwhygarmin import (
    db_setup,
    garmin_sync,
    llm_engine,
    memory_store,
    proactive_coach,
    reminder_store,
    secrets_store,
    telegram_format,
    web_dashboard,
)


def _configure_logging() -> None:
    """
    Console + rotating file, so history survives a restart when this runs
    as an unattended/background process. Also quiets down third-party
    libraries (httpx logs an INFO line for every Telegram poll request).
    """
    log_file = os.getenv("LOG_FILE", "bot.log")
    handlers = [logging.StreamHandler()]
    if log_file:
        handlers.append(
            RotatingFileHandler(log_file, maxBytes=5_000_000, backupCount=3)
        )

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )

    for noisy_logger in ("httpx", "httpcore", "telegram"):
        logging.getLogger(noisy_logger).setLevel(logging.WARNING)


_configure_logging()
logger = logging.getLogger(__name__)

ALLOWED_CHAT_IDS = {
    int(cid) for cid in os.getenv("TELEGRAM_ALLOWED_CHAT_IDS", "").split(",") if cid.strip()
}

# Automatically sync from Garmin Connect before answering commands or messages
# if the last sync is older than this many minutes (0 disables auto-sync).
AUTO_SYNC_INTERVAL_MINS = int(os.getenv("AUTO_SYNC_INTERVAL_MINS", "60"))
PROACTIVE_CHECK_INTERVAL_MINS = int(os.getenv("PROACTIVE_CHECK_INTERVAL_MINS", "30"))
_sync_lock = asyncio.Lock()
_DURATION_RE = re.compile(r"^(\d+)\s*([hdHD])$")


async def _ensure_fresh_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    If local data is stale (last sync older than AUTO_SYNC_INTERVAL_MINS),
    automatically run a Garmin delta sync once before answering so the bot
    doesn't silently answer from multi-day-old metrics. Falls back gracefully
    to cached data if Garmin Connect is unreachable.
    """
    if not garmin_sync.is_sync_stale(max_age_mins=AUTO_SYNC_INTERVAL_MINS):
        return

    async with _sync_lock:
        if not garmin_sync.is_sync_stale(max_age_mins=AUTO_SYNC_INTERVAL_MINS):
            return
        chat_id = update.effective_chat.id
        await _typing(context, chat_id)
        notice = await update.message.reply_text("🔄 Syncing latest Garmin data...")
        notify = _make_progress_notifier(asyncio.get_running_loop(), notice)
        try:
            summary = await asyncio.to_thread(
                garmin_sync.run_full_sync, progress_callback=notify
            )
            new_acts = summary.get("new_activities", 0)
            await notice.edit_text(
                f"✅ Synced latest Garmin data ({new_acts} new activit{'y' if new_acts == 1 else 'ies'})."
            )
        except Exception as exc:
            logger.warning("Auto-sync failed; continuing with cached data: %s", exc)
            await notice.edit_text(
                "⚠️ Could not refresh Garmin data right now — using cached data."
            )


def _authorized(update: Update) -> bool:
    if not ALLOWED_CHAT_IDS:
        # No allowlist configured -- see the startup warning in main().
        return True
    return update.effective_chat.id in ALLOWED_CHAT_IDS


async def _reject_unauthorized(update: Update) -> None:
    logger.warning("Rejected message from unauthorized chat_id=%s", update.effective_chat.id)
    await update.message.reply_text("You're not authorized to use this bot.")


async def _typing(context: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)


async def _send_llm_reply(message, text: str) -> None:
    """
    Convert Gemini Markdown into clean Telegram HTML (bold headings, `•`
    bullets, inline code) and send in balanced chunks <= 4096 chars.
    Falls back to plain text only if Telegram still rejects a chunk.
    """
    html_chunks = telegram_format.render_telegram_chunks(text)

    for chunk in html_chunks:
        try:
            await message.reply_text(chunk, parse_mode=ParseMode.HTML)
        except BadRequest as exc:
            logger.warning("Telegram HTML send failed (%s) -- falling back to plain text", exc)
            await message.reply_text(text[: telegram_format.TELEGRAM_MAX_MESSAGE_LEN])
            break


def _format_metrics_checklist(row, device: dict | None = None) -> str:
    """
    Render a daily_metrics sqlite3.Row as a quick ✅/⚠️ checklist adapted to
    the athlete's Garmin watch capabilities (e.g., showing Training Readiness
    and Acute Load on a Forerunner 965 while hiding unsupported watch metrics
    on a Forerunner 165 and surfacing Sleep duration, Overnight HRV ms, peak
    HR/stress clock times, Body Battery range, and VO2 Max).
    """
    if row is None:
        return "⚠️ No metrics synced yet -- Garmin sync did not return data."

    def _get(col):
        try:
            return row[col]
        except (KeyError, IndexError):
            return None

    lines = []

    rhr = _get("rhr")
    hr_max = _get("hr_max")
    hr_max_time = _get("hr_max_time")
    if rhr is None and hr_max is None:
        lines.append("⚠️ Heart Rate: not available")
    else:
        hr_parts = []
        if rhr is not None:
            hr_parts.append(f"RHR {rhr} bpm")
        if hr_max is not None:
            peak = f"max {hr_max} bpm" + (f" at {hr_max_time}" if hr_max_time else "")
            hr_parts.append(peak)
        lines.append(f"✅ Heart Rate: {', '.join(hr_parts)}")

    if llm_engine.device_supports(device, "hrv_status_capable") or _get("hrv_last_night_avg") is not None:
        hrv_avg = _get("hrv_last_night_avg")
        hrv_status = _get("hrv_status")
        if hrv_avg is None and not hrv_status:
            lines.append("⚠️ HRV: not available")
        else:
            hrv_parts = []
            if hrv_avg is not None:
                hrv_parts.append(f"{hrv_avg} ms overnight")
            if hrv_status and hrv_status != "NONE":
                hrv_parts.append(hrv_status)
            lines.append(f"✅ HRV: {' · '.join(hrv_parts)}")

    sleep_score = _get("sleep_score")
    sleep_mins = _get("sleep_duration_mins")
    if sleep_score is None and sleep_mins is None:
        lines.append("⚠️ Sleep: not available")
    else:
        sleep_parts = []
        if sleep_score is not None:
            sleep_parts.append(f"Score {sleep_score}")
        if sleep_mins is not None:
            sleep_parts.append(llm_engine._format_minutes(sleep_mins))
        if _get("sleep_start_local") and _get("sleep_end_local"):
            sleep_parts.append(f"({_get('sleep_start_local')}–{_get('sleep_end_local')})")
        lines.append(f"✅ Sleep: {' · '.join(sleep_parts)}")

    if llm_engine.device_supports(device, "training_readiness_capable") or _get("training_readiness") is not None:
        val = _get("training_readiness")
        lines.append(
            f"✅ Training Readiness: {val}" if val is not None else "⚠️ Training Readiness: not available"
        )
    if llm_engine.device_supports(device, "acute_load_capable") or _get("acute_load") is not None:
        val = _get("acute_load")
        lines.append(f"✅ Acute Load: {val}" if val is not None else "⚠️ Acute Load: not available")
    if llm_engine.device_supports(device, "training_readiness_capable") or _get("dsw_prompt") is not None:
        val = _get("dsw_prompt")
        lines.append(
            f"✅ Readiness Feedback: {val}" if val is not None else "⚠️ Readiness Feedback: not available"
        )

    bb_charged = _get("body_battery_charged")
    bb_drained = _get("body_battery_drained")
    bb_high = _get("body_battery_highest")
    bb_low = _get("body_battery_lowest")
    if bb_charged is None and bb_drained is None and bb_high is None:
        lines.append("⚠️ Body Battery: not available")
    else:
        bb_parts = []
        if bb_low is not None and bb_high is not None:
            bb_parts.append(f"{bb_low}–{bb_high}")
        if bb_charged is not None or bb_drained is not None:
            bb_parts.append(f"+{bb_charged} / -{bb_drained}")
        lines.append(f"✅ Body Battery: {' · '.join(bb_parts)}")

    stress_avg = _get("stress_avg")
    stress_max = _get("stress_max")
    stress_max_time = _get("stress_max_time")
    if stress_avg is None and stress_max is None:
        lines.append("⚠️ Stress: not available")
    else:
        peak = f"max {stress_max}" + (f" at {stress_max_time}" if stress_max_time else "")
        lines.append(f"✅ Stress: avg {stress_avg}, {peak}")

    steps = _get("steps")
    steps_goal = _get("steps_goal")
    if steps is None:
        lines.append("⚠️ Steps: not available")
    else:
        lines.append(f"✅ Steps: {steps} / {steps_goal} goal")

    im_weekly = _get("intensity_minutes_weekly")
    im_weekly_goal = _get("intensity_minutes_weekly_goal")
    if im_weekly is None:
        lines.append("⚠️ Intensity Minutes (week): not available")
    else:
        lines.append(f"✅ Intensity Minutes (week): {im_weekly} / {im_weekly_goal} goal")

    if _get("calories_active") is not None:
        lines.append(f"✅ Active Calories: {_get('calories_active')} kcal")
    if _get("vo2max_running") is not None:
        lines.append(f"✅ VO2 Max (Run): {_get('vo2max_running')}")

    return "\n".join(lines)


def _resolve_and_format(date_str: str) -> tuple:
    """
    Resolve the effective date for date_str -- falling back to the most
    recent earlier day that actually has data -- and render its checklist.
    """
    device = llm_engine.get_device_profile()
    effective_date = llm_engine.resolve_metrics_date(date_str)
    row = llm_engine.get_metrics_row(effective_date) if effective_date else None
    checklist = _format_metrics_checklist(row, device=device)
    watch_tag = f" ({device['display_name']})" if device and device.get("display_name") else ""

    if effective_date is None:
        header = "No metrics have ever been synced."
    elif effective_date == date_str:
        header = f"Metrics for {date_str}{watch_tag}:"
    else:
        header = (
            f"{date_str} hasn't synced yet -- showing most recent available "
            f"({effective_date}){watch_tag}:"
        )

    return header, checklist, effective_date


def _make_progress_notifier(loop: asyncio.AbstractEventLoop, status_message):
    """Bridge garmin_sync's synchronous progress_callback to an async Telegram edit."""

    def notify(text: str) -> None:
        async def _edit():
            try:
                await status_message.edit_text(text)
            except BadRequest as exc:
                if "not modified" not in str(exc).lower():
                    logger.warning("Failed to edit progress message: %s", exc)
            except Exception:
                logger.exception("Failed to edit progress message")

        asyncio.run_coroutine_threadsafe(_edit(), loop)

    return notify


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return
    await update.message.reply_text(
        "<b>ButWhyGarmin Coach</b>\n\n"
        "<i>Garmin data syncs automatically whenever cached data is stale.</i>\n\n"
        "<b>Training &amp; Coaching</b>\n"
        "• Just send any message to ask about your data or follow up\n"
        "• /dsw — Explain today's readiness &amp; workout guidance\n"
        "• /swap &lt;activity&gt; — Equivalent session in another sport (e.g. <code>/swap HIIT</code>)\n\n"
        "<b>Coach Memory, Reminders &amp; Proactive</b>\n"
        "• /reminders — List active upcoming &amp; recurring reminders\n"
        "• /remember &lt;fact&gt; — Save a goal, injury, or preference (auto-saved from chat too!)\n"
        "• /memory — List what the assistant remembers about you\n"
        "• /forget &lt;id|all&gt; — Delete a saved memory\n"
        "• /clear — Start a fresh conversation (keeps saved /memory facts)\n"
        "• /proactive — Status &amp; controls for proactive nudges (<code>on</code>, <code>off</code>, <code>mute 24h</code>, <code>check</code>)",
        parse_mode=ParseMode.HTML,
    )


async def dsw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return

    chat_id = update.effective_chat.id
    logger.info("/dsw requested by chat_id=%s", chat_id)
    await _ensure_fresh_data(update, context)
    today = dt.date.today().isoformat()

    header, checklist, effective_date = _resolve_and_format(today)
    if effective_date is None:
        await update.message.reply_text(f"⚠️ {header} Check your Garmin connection and try again.")
        return

    await update.message.reply_text(
        f"📊 <b>{html.escape(header)}</b>\n{html.escape(checklist)}",
        parse_mode=ParseMode.HTML,
    )
    await _typing(context, chat_id)

    try:
        explanation = await asyncio.to_thread(
            llm_engine.explain_dsw, today, session_id=str(chat_id)
        )
    except Exception:
        logger.exception("Failed to build DSW explanation (chat_id=%s)", chat_id)
        await update.message.reply_text("Something went wrong generating that explanation.")
        return

    logger.info("/dsw reply sent to chat_id=%s (%d chars)", chat_id, len(explanation))
    await _send_llm_reply(update.message, explanation)


async def swap(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return

    if not context.args:
        await update.message.reply_text("Usage: /swap <activity>  (e.g. /swap HIIT)")
        return

    requested_activity = " ".join(context.args)
    chat_id = update.effective_chat.id
    logger.info("/swap %r requested by chat_id=%s", requested_activity, chat_id)
    await _ensure_fresh_data(update, context)
    today = dt.date.today().isoformat()

    header, checklist, effective_date = _resolve_and_format(today)
    if effective_date is None:
        await update.message.reply_text(f"⚠️ {header} Check your Garmin connection and try again.")
        return

    await update.message.reply_text(
        f"🔄 Calculating an equivalent <b>{html.escape(requested_activity)}</b> workout...",
        parse_mode=ParseMode.HTML,
    )
    await _typing(context, chat_id)

    try:
        result = await asyncio.to_thread(
            llm_engine.swap_workout, requested_activity, today, session_id=str(chat_id)
        )
    except Exception:
        logger.exception("Failed to build workout swap (chat_id=%s)", chat_id)
        await update.message.reply_text("Something went wrong generating that swap.")
        return

    logger.info("/swap reply sent to chat_id=%s (%d chars)", chat_id, len(result))
    await _send_llm_reply(update.message, result)


async def chat_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Answer any plain-text DM question using Garmin data, memory, and recent history."""
    if not update.message or not update.message.text:
        return
    if not _authorized(update):
        await _reject_unauthorized(update)
        return
    question = update.message.text.strip()
    if not question:
        return

    chat_id = update.effective_chat.id
    logger.info("Question %r requested by chat_id=%s", question, chat_id)
    await _ensure_fresh_data(update, context)
    await _typing(context, chat_id)

    try:
        answer = await asyncio.to_thread(
            llm_engine.answer_question, question, session_id=str(chat_id)
        )
    except Exception:
        logger.exception("Failed to answer question (chat_id=%s)", chat_id)
        await update.message.reply_text("Something went wrong answering that.")
        return

    logger.info("Reply sent to chat_id=%s (%d chars)", chat_id, len(answer))
    await _send_llm_reply(update.message, answer)


async def remember(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return
    if not context.args:
        await update.message.reply_text(
            "Usage: /remember <fact>  (e.g. /remember Training for a half marathon in October)"
        )
        return
    fact = " ".join(context.args)
    mem_id = memory_store.add_memory(fact)
    await update.message.reply_text(
        f"🧠 Saved memory <b>#{mem_id}</b>:\n{html.escape(fact)}",
        parse_mode=ParseMode.HTML,
    )


async def memory_list(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return
    items = memory_store.list_memories()
    if not items:
        await update.message.reply_text(
            "No saved personal notes yet.\n"
            "Use <code>/remember &lt;fact&gt;</code> to tell the coach about your goals, injuries, or preferences.",
            parse_mode=ParseMode.HTML,
        )
        return
    lines = ["<b>Saved Coach Memory</b>"]
    for item in items:
        cat = item.get("category") or "general"
        src = " · auto" if item.get("source") == "auto" else ""
        exp = f" · until {item['expires_at']}" if item.get("expires_at") else ""
        lines.append(
            f"• <b>#{item['id']}</b> <i>[{html.escape(cat)}{src}{exp}]</i> {html.escape(item['fact'])}"
        )
    lines.append("\nDelete one with <code>/forget &lt;id&gt;</code> or clear all with <code>/forget all</code>.")
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def forget(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return
    if not context.args:
        await update.message.reply_text("Usage: /forget <id> or /forget all")
        return

    arg = context.args[0].strip().lower()
    if arg == "all":
        count = memory_store.clear_memories()
        await update.message.reply_text(f"Cleared {count} saved memory item(s).")
        return

    try:
        mem_id = int(arg.lstrip("#"))
    except ValueError:
        await update.message.reply_text("Please pass a numeric ID (see /memory) or `all`.")
        return

    if memory_store.delete_memory(mem_id):
        await update.message.reply_text(f"Removed memory #{mem_id}.")
    else:
        await update.message.reply_text(f"Memory #{mem_id} not found.")


async def clear_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return
    chat_id = update.effective_chat.id
    removed = memory_store.clear_history(str(chat_id))
    await update.message.reply_text(
        f"Cleared recent conversation history ({removed // 2} turn(s)). "
        "Your saved /memory facts are untouched."
    )


def _parse_mute_duration(raw: str) -> dt.timedelta | None:
    match = _DURATION_RE.match(raw.strip())
    if not match:
        return None
    amount = int(match.group(1))
    unit = match.group(2).lower()
    if amount <= 0:
        return None
    return dt.timedelta(days=amount) if unit == "d" else dt.timedelta(hours=amount)


async def _send_html_to_chat(bot, chat_id: int, text: str) -> None:
    for chunk in telegram_format.render_telegram_chunks(text):
        try:
            await bot.send_message(chat_id=chat_id, text=chunk, parse_mode=ParseMode.HTML)
        except BadRequest as exc:
            logger.warning("Proactive HTML send failed (%s) -- falling back to plain text", exc)
            await bot.send_message(
                chat_id=chat_id, text=text[: telegram_format.TELEGRAM_MAX_MESSAGE_LEN]
            )
            break


async def _run_proactive_cycle(app: Application) -> None:
    """Sync if needed and send at most one proactive coaching message to allowed chats."""
    if not ALLOWED_CHAT_IDS:
        return
    now_local = dt.datetime.now()
    if (
        not proactive_coach.is_enabled()
        or proactive_coach.is_muted()
        or proactive_coach.is_quiet_hours(now_local)
    ):
        return

    async with _sync_lock:
        if garmin_sync.is_sync_stale(max_age_mins=max(15, PROACTIVE_CHECK_INTERVAL_MINS - 1)):
            try:
                await asyncio.to_thread(garmin_sync.run_full_sync)
            except Exception as exc:
                logger.warning("Background proactive sync failed: %s", exc)
                return

    candidate = await asyncio.to_thread(proactive_coach.pick_proactive_candidate)
    if candidate is None:
        return

    session_ids = [str(cid) for cid in ALLOWED_CHAT_IDS]
    message = await asyncio.to_thread(
        proactive_coach.generate_proactive_message,
        candidate,
        session_ids=session_ids,
    )
    if not message:
        return

    logger.info("Sending proactive message (%s) to %d chat(s)", candidate.event_key, len(ALLOWED_CHAT_IDS))
    for chat_id in ALLOWED_CHAT_IDS:
        try:
            await _send_html_to_chat(app.bot, chat_id, message)
        except Exception:
            logger.exception("Failed to deliver proactive message to chat_id=%s", chat_id)


async def _proactive_loop(app: Application) -> None:
    """Periodic background loop checking for proactive coaching signals."""
    interval_secs = max(300, PROACTIVE_CHECK_INTERVAL_MINS * 60)
    await asyncio.sleep(60)
    while True:
        try:
            await _run_proactive_cycle(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error in proactive coaching loop")
        await asyncio.sleep(interval_secs)


def _reminder_keyboard(reminder_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Done", callback_data=f"rem:done:{reminder_id}"),
                InlineKeyboardButton("⏰ +1d", callback_data=f"rem:snooze:{reminder_id}:1d"),
                InlineKeyboardButton("⏰ +1w", callback_data=f"rem:snooze:{reminder_id}:7d"),
            ]
        ]
    )


def _format_reminder_alert_html(event: dict) -> str:
    rem = event["reminder"]
    kind = event["kind"]
    days_left = event["days_left"]
    if kind == "advance":
        prefix = f"⏳ <b>Upcoming Reminder ({days_left} day{'s' if days_left != 1 else ''} left)</b>"
    elif kind == "snooze":
        prefix = "⏰ <b>Snoozed Reminder</b>"
    else:
        prefix = "⏰ <b>Reminder Due</b>"

    lines = [prefix, f"• <b>{html.escape(rem['title'])}</b>", f"• Due: <code>{html.escape(rem['due_at'])}</code>"]
    if rem.get("recurrence"):
        lines.append(f"• Repeats: {html.escape(rem['recurrence'])}")
    if rem.get("notes"):
        lines.append(f"• Notes: {html.escape(rem['notes'])}")
    return "\n".join(lines)


async def _run_reminder_cycle(app: Application) -> None:
    """Deliver any due or advance-notice reminders with inline Done/Snooze buttons."""
    if not ALLOWED_CHAT_IDS:
        return
    events = await asyncio.to_thread(reminder_store.get_due_notifications)
    for event in events:
        rem = event["reminder"]
        text = _format_reminder_alert_html(event)
        keyboard = _reminder_keyboard(rem["id"])
        delivered = False
        for chat_id in ALLOWED_CHAT_IDS:
            try:
                await app.bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode=ParseMode.HTML,
                    reply_markup=keyboard,
                )
                delivered = True
            except Exception:
                logger.exception(
                    "Failed to send reminder #%s to chat_id=%s", rem["id"], chat_id
                )
        if delivered:
            await asyncio.to_thread(reminder_store.mark_notified, rem["id"], event["stage_key"])


async def _reminder_loop(app: Application) -> None:
    """Lightweight 60-second local SQLite loop for due & advance-notice reminders."""
    await asyncio.sleep(15)
    while True:
        try:
            await _run_reminder_cycle(app)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Unexpected error in reminder loop")
        await asyncio.sleep(60)


async def reminders_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return
    items = reminder_store.list_reminders(include_done=False)
    if not items:
        await update.message.reply_text(
            "No active reminders.\nJust tell me in chat, e.g. <i>\"Remind me to cancel my gym contract before March 15, warn 14 days early\"</i>.",
            parse_mode=ParseMode.HTML,
        )
        return
    lines = ["<b>Active Reminders</b>"]
    for r in items:
        extra = []
        if r.get("recurrence"):
            extra.append(f"repeats {r['recurrence']}")
        if r.get("advance_days"):
            extra.append(f"warn {r['advance_days']}d early")
        if r.get("snoozed_until"):
            extra.append(f"snoozed until {r['snoozed_until']}")
        meta = f" <i>({', '.join(extra)})</i>" if extra else ""
        lines.append(
            f"• <b>#{r['id']}</b> <code>{html.escape(r['due_at'])}</code> — {html.escape(r['title'])}{meta}"
        )
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def reminder_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline Done / Snooze buttons on reminder alerts."""
    query = update.callback_query
    if not query or not query.data:
        return
    if ALLOWED_CHAT_IDS and query.message and query.message.chat_id not in ALLOWED_CHAT_IDS:
        await query.answer("Not authorized.", show_alert=True)
        return

    parts = query.data.split(":")
    if len(parts) < 3 or parts[0] != "rem":
        await query.answer()
        return

    action = parts[1]
    try:
        rem_id = int(parts[2])
    except ValueError:
        await query.answer("Invalid reminder.", show_alert=True)
        return

    if action == "done":
        res = reminder_store.complete_reminder(rem_id)
        if res is None:
            await query.answer("Reminder not found.", show_alert=True)
            return
        if res.get("advanced_recurring"):
            status_line = f"\n\n✅ Completed — next due <code>{html.escape(res['due_at'])}</code>"
            await query.answer(f"Done! Next due {res['due_at']}")
        else:
            status_line = "\n\n✅ Marked done."
            await query.answer("Marked done!")
        await query.edit_message_text(
            (query.message.text_html or html.escape(query.message.text or "")) + status_line,
            parse_mode=ParseMode.HTML,
        )
        return

    if action == "snooze" and len(parts) >= 4:
        delta = _parse_mute_duration(parts[3])
        if delta is None:
            await query.answer("Invalid snooze.", show_alert=True)
            return
        res = reminder_store.snooze_reminder(rem_id, delta)
        if res is None:
            await query.answer("Reminder not found.", show_alert=True)
            return
        await query.answer(f"Snoozed until {res['snoozed_until']}")
        await query.edit_message_text(
            (query.message.text_html or html.escape(query.message.text or ""))
            + f"\n\n⏰ Snoozed until <code>{html.escape(res['snoozed_until'])}</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    await query.answer()


async def proactive_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return

    args = [a.strip().lower() for a in (context.args or []) if a.strip()]
    if not args:
        st = proactive_coach.get_status()
        state_str = "Enabled" if st["enabled"] else "Disabled"
        if st["muted_until"]:
            state_str = f"Muted until {st['muted_until']} UTC"
        warn = (
            "\n⚠️ Set <code>TELEGRAM_ALLOWED_CHAT_IDS</code> in <code>.env</code> so the bot knows which chat to message."
            if not ALLOWED_CHAT_IDS
            else ""
        )
        await update.message.reply_text(
            f"<b>Proactive Coach</b>\n"
            f"• Status: <b>{html.escape(state_str)}</b>\n"
            f"• Quiet hours: {st['quiet_hours']}\n"
            f"• Sent today: {st['sent_today']} / {st['max_per_day']}\n"
            f"• Check interval: every {PROACTIVE_CHECK_INTERVAL_MINS} min\n"
            f"• Hint cooldown: {st['hint_cooldown_days']} days per topic{warn}\n\n"
            "Controls: <code>/proactive on</code> · <code>/proactive off</code> · "
            "<code>/proactive mute 24h</code> · <code>/proactive check</code>",
            parse_mode=ParseMode.HTML,
        )
        return

    sub = args[0]
    if sub == "on":
        proactive_coach.set_enabled(True)
        await update.message.reply_text("✅ Proactive coaching enabled.")
        return

    if sub == "off":
        proactive_coach.set_enabled(False)
        await update.message.reply_text("🔕 Proactive coaching disabled. Re-enable anytime with /proactive on.")
        return

    if sub == "mute":
        raw_dur = args[1] if len(args) > 1 else "24h"
        delta = _parse_mute_duration(raw_dur)
        if delta is None:
            await update.message.reply_text("Usage: /proactive mute <Nh|Nd>  (e.g. /proactive mute 24h or /proactive mute 2d)")
            return
        until = proactive_coach.mute_for(delta)
        await update.message.reply_text(
            f"🔕 Proactive coaching muted until {until.strftime('%Y-%m-%d %H:%M UTC')}."
        )
        return

    if sub == "check":
        chat_id = update.effective_chat.id
        await _ensure_fresh_data(update, context)
        await _typing(context, chat_id)
        candidate = await asyncio.to_thread(
            proactive_coach.pick_proactive_candidate,
            force_ignore_quiet=True,
        )
        if candidate is None:
            await update.message.reply_text(
                "Nothing new to nudge you about right now (all today's workouts/hints are already covered or recovery signals are neutral)."
            )
            return
        msg = await asyncio.to_thread(
            proactive_coach.generate_proactive_message,
            candidate,
            session_ids=[str(chat_id)],
        )
        if not msg:
            await update.message.reply_text("Couldn't generate a proactive message right now.")
            return
        await _send_llm_reply(update.message, msg)
        return

    await update.message.reply_text(
        "Usage: /proactive [on | off | mute 24h | check]"
    )


def _start_embedded_dashboard() -> tuple[object | None, str]:
    """
    Start the localhost web dashboard in a background daemon thread unless
    DASHBOARD_ENABLED is explicitly false. If the port is already in use (e.g.
    dashboard already running separately), log cleanly and keep going.
    """
    host = web_dashboard.DEFAULT_HOST
    port = int(os.getenv("DASHBOARD_PORT", str(web_dashboard.DEFAULT_PORT)))
    url = f"http://{host}:{port}"

    enabled = os.getenv("DASHBOARD_ENABLED", "true").strip().lower() not in ("0", "false", "no", "off")
    if not enabled:
        return None, url

    try:
        server = web_dashboard.create_server(host=host, port=port)
    except OSError as exc:
        logger.info("Web dashboard port %d already in use (%s) -- assuming it is already running at %s", port, exc, url)
        return None, url

    thread = threading.Thread(target=server.serve_forever, name="web-dashboard", daemon=True)
    thread.start()
    return server, url


def main() -> None:
    token = secrets_store.get_secret("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN not found in OS Keychain or environment. "
            "Run `python -m butwhygarmin.secrets_store setup` to configure it securely."
        )

    db_setup.init_db()

    if not ALLOWED_CHAT_IDS:
        logger.warning(
            "TELEGRAM_ALLOWED_CHAT_IDS is not set -- this bot will respond to "
            "ANY Telegram user who finds it and expose your Garmin data / spend "
            "your Gemini quota. Set it to your personal chat id for private use."
        )

    dashboard_server, dashboard_url = _start_embedded_dashboard()
    proactive_task: asyncio.Task | None = None
    reminder_task: asyncio.Task | None = None

    async def _post_init(app: Application) -> None:
        nonlocal proactive_task, reminder_task
        started_at = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        me = await app.bot.get_me()
        username = f"@{me.username}" if me and me.username else "Telegram bot"
        try:
            await app.bot.set_my_commands(
                [
                    BotCommand("dsw", "Today's readiness & workout guidance"),
                    BotCommand("swap", "Equivalent workout in another sport"),
                    BotCommand("reminders", "List active & recurring reminders"),
                    BotCommand("remember", "Save a personal goal, injury, or preference"),
                    BotCommand("memory", "List saved Coach Memory"),
                    BotCommand("forget", "Delete a saved memory"),
                    BotCommand("clear", "Start a fresh conversation"),
                    BotCommand("proactive", "Proactive coaching status & controls"),
                    BotCommand("start", "Show help & commands"),
                ]
            )
        except Exception as exc:
            logger.warning("Failed to update Telegram command menu: %s", exc)
        logger.info(
            "Bot %s started at %s and is listening for messages.",
            username,
            started_at,
        )
        logger.info("Local web dashboard: %s", dashboard_url)
        if ALLOWED_CHAT_IDS:
            reminder_task = asyncio.create_task(_reminder_loop(app), name="reminder-scheduler")
            if PROACTIVE_CHECK_INTERVAL_MINS > 0:
                proactive_task = asyncio.create_task(_proactive_loop(app), name="proactive-coach")
                logger.info(
                    "Proactive coach active (checking every %d min, quiet hours %02d:00–%02d:00).",
                    PROACTIVE_CHECK_INTERVAL_MINS,
                    proactive_coach.DEFAULT_QUIET_START_HOUR,
                    proactive_coach.DEFAULT_QUIET_END_HOUR,
                )
        else:
            logger.info(
                "Proactive coach & reminders idle: set TELEGRAM_ALLOWED_CHAT_IDS in .env so the bot knows who to message."
            )

    async def _post_shutdown(app: Application) -> None:
        for task in (proactive_task, reminder_task):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    application = (
        Application.builder()
        .token(token)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("dsw", dsw))
    application.add_handler(CommandHandler("swap", swap))
    application.add_handler(CommandHandler("reminders", reminders_cmd))
    application.add_handler(CommandHandler("remember", remember))
    application.add_handler(CommandHandler("memory", memory_list))
    application.add_handler(CommandHandler("forget", forget))
    application.add_handler(CommandHandler("clear", clear_chat))
    application.add_handler(CommandHandler("proactive", proactive_cmd))
    application.add_handler(CallbackQueryHandler(reminder_callback, pattern=r"^rem:"))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, chat_message))

    logger.info("Bot starting...")
    try:
        application.run_polling(allowed_updates=Update.ALL_TYPES)
    finally:
        if dashboard_server is not None:
            dashboard_server.shutdown()
            dashboard_server.server_close()


if __name__ == "__main__":
    main()
