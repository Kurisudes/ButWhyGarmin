"""
main.py

Entry point for the Garmin Connect coaching Telegram bot. Wires the four
command handlers to the ingestion (garmin_sync) and LLM (llm_engine)
modules, and gates access behind an optional chat-id allowlist since this
bot exposes personal health data and calls a billed LLM API.
"""

import asyncio
import datetime as dt
import logging
import os
from logging.handlers import RotatingFileHandler

from dotenv import load_dotenv

load_dotenv()

from telegram import Update
from telegram.constants import ChatAction, ParseMode
from telegram.error import BadRequest
from telegram.ext import Application, CommandHandler, ContextTypes

import db_setup
import garmin_sync
import llm_engine
import secrets_store


def _configure_logging() -> None:
    """
    Console + rotating file, so history survives a restart when this runs
    as an unattended/background process. Also quiets down third-party
    libraries (httpx logs an INFO line for every Telegram poll request,
    which would otherwise drown out the bot's own logs).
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


TELEGRAM_MAX_MESSAGE_LEN = 4096


async def _send_llm_reply(message, text: str) -> None:
    """
    Send LLM-generated text as a reply. Gemini's output is typically
    markdown-formatted (**bold**, bullet lists), but plain reply_text()
    sends it as literal text -- Telegram never renders it, so **text**
    shows up as literal asterisks. Render with ParseMode.MARKDOWN, and
    fall back to plain text on a parse error: an LLM can easily emit
    unbalanced/unescaped markup that Telegram's parser rejects outright.
    Also splits replies over Telegram's 4096-character message limit.
    """
    chunks = [
        text[i : i + TELEGRAM_MAX_MESSAGE_LEN]
        for i in range(0, len(text), TELEGRAM_MAX_MESSAGE_LEN)
    ] or [text]

    for chunk in chunks:
        try:
            await message.reply_text(chunk, parse_mode=ParseMode.MARKDOWN)
        except BadRequest:
            logger.warning("Markdown parse failed for LLM reply -- falling back to plain text")
            await message.reply_text(chunk)


def _format_metrics_checklist(row, device: dict | None = None) -> str:
    """
    Render a daily_metrics sqlite3.Row as a quick ✅/⚠️ checklist adapted to
    the athlete's Garmin watch capabilities (e.g., showing Training Readiness
    and Acute Load on a Forerunner 965 while hiding unsupported watch metrics
    on a Forerunner 165 and surfacing Sleep duration, Overnight HRV ms, peak
    HR/stress clock times, Body Battery range, and VO2 Max).
    """
    if row is None:
        return "⚠️ No metrics synced for today yet -- run /dataupdate first."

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
            if hrv_status:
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
    recent earlier day that actually has data, via
    llm_engine.resolve_metrics_date() -- and render its capability-aware
    checklist. Returns (header_text, checklist_text, effective_date_or_None).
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
    """
    Bridge garmin_sync's synchronous progress_callback (invoked from a
    worker thread via asyncio.to_thread) to an async Telegram message
    edit on the bot's event loop. Editing one message in place avoids
    spamming the chat with a new line per sync step.
    """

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
        "Garmin Coach Bot\n\n"
        "Commands:\n"
        "/dataupdate - Sync latest Garmin Connect data\n"
        "/dsw - Explain today's Daily Suggested Workout\n"
        "/swap <activity> - Get an equivalent workout for a different activity "
        "(e.g. /swap HIIT)\n"
        "/ask <question> - Ask anything about your stored data "
        "(e.g. /ask how has my sleep trended this month?)\n"
    )


async def dataupdate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return

    chat_id = update.effective_chat.id
    logger.info("/dataupdate requested by chat_id=%s", chat_id)
    await _typing(context, chat_id)
    status_message = await update.message.reply_text("Starting sync...")
    notify = _make_progress_notifier(asyncio.get_running_loop(), status_message)

    try:
        # garmin_sync does blocking network + sqlite I/O -- keep it off the
        # bot's event loop. notify() streams live progress into status_message.
        summary = await asyncio.to_thread(garmin_sync.run_full_sync, progress_callback=notify)
    except garmin_sync.GarminSyncError as exc:
        logger.exception("Garmin sync failed (chat_id=%s)", chat_id)
        await status_message.edit_text(f"❌ Sync failed: {exc}")
        return
    except Exception:
        logger.exception("Unexpected error during Garmin sync (chat_id=%s)", chat_id)
        await status_message.edit_text("❌ Sync failed due to an unexpected error. Check the logs.")
        return

    new_activities = summary["new_activities"]
    backfilled_days = summary.get("backfilled_days", [])
    date_str = summary["daily_metrics"][0]
    header, checklist, _ = _resolve_and_format(date_str)
    logger.info(
        "/dataupdate complete for chat_id=%s: %d new activities, backfilled=%s",
        chat_id,
        new_activities,
        backfilled_days,
    )

    backfill_note = f"\nBackfilled: {', '.join(backfilled_days)}" if backfilled_days else ""

    races = llm_engine.get_upcoming_races()
    if races:
        next_race = races[0]
        days_until = (dt.date.fromisoformat(next_race["date"]) - dt.date.today()).days
        race_note = (
            f"\n\n🏁 Next race: {next_race['title']} in {days_until} days "
            f"({next_race['date']}, {next_race['distance_km']} km)"
        )
    else:
        race_note = ""

    await status_message.edit_text(
        f"✅ Sync complete -- {new_activities} new activit{'y' if new_activities == 1 else 'ies'} stored."
        f"{backfill_note}{race_note}\n\n"
        f"{header}\n{checklist}"
    )


async def dsw(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return

    chat_id = update.effective_chat.id
    logger.info("/dsw requested by chat_id=%s", chat_id)
    today = dt.date.today().isoformat()

    header, checklist, effective_date = _resolve_and_format(today)
    if effective_date is None:
        await update.message.reply_text(f"⚠️ {header} Run /dataupdate first.")
        return

    await update.message.reply_text(
        f"📊 {header}\n{checklist}\n\n"
        "🤖 Asking Gemini for the physiological explanation..."
    )
    await _typing(context, chat_id)

    try:
        explanation = await asyncio.to_thread(llm_engine.explain_dsw, today)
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
    today = dt.date.today().isoformat()

    header, checklist, effective_date = _resolve_and_format(today)
    if effective_date is None:
        await update.message.reply_text(f"⚠️ {header} Run /dataupdate first.")
        return

    await update.message.reply_text(
        f"📊 {header}\n{checklist}\n\n"
        f"🔄 Calculating an equivalent {requested_activity} workout..."
    )
    await _typing(context, chat_id)

    try:
        result = await asyncio.to_thread(llm_engine.swap_workout, requested_activity, today)
    except Exception:
        logger.exception("Failed to build workout swap (chat_id=%s)", chat_id)
        await update.message.reply_text("Something went wrong generating that swap.")
        return

    logger.info("/swap reply sent to chat_id=%s (%d chars)", chat_id, len(result))
    await _send_llm_reply(update.message, result)


async def ask(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _authorized(update):
        await _reject_unauthorized(update)
        return

    if not context.args:
        await update.message.reply_text(
            "Usage: /ask <question>  (e.g. /ask how has my sleep trended this month?)"
        )
        return

    question = " ".join(context.args)
    chat_id = update.effective_chat.id
    logger.info("/ask %r requested by chat_id=%s", question, chat_id)
    await _typing(context, chat_id)

    try:
        answer = await asyncio.to_thread(llm_engine.answer_question, question)
    except Exception:
        logger.exception("Failed to answer question (chat_id=%s)", chat_id)
        await update.message.reply_text("Something went wrong answering that.")
        return

    logger.info("/ask reply sent to chat_id=%s (%d chars)", chat_id, len(answer))
    await _send_llm_reply(update.message, answer)


def main() -> None:
    token = secrets_store.get_secret("TELEGRAM_BOT_TOKEN")
    if not token:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN not found in OS Keychain or environment. "
            "Run `python secrets_store.py setup` to configure it securely."
        )

    db_setup.init_db()

    if not ALLOWED_CHAT_IDS:
        logger.warning(
            "TELEGRAM_ALLOWED_CHAT_IDS is not set -- this bot will respond to "
            "ANY Telegram user who finds it and expose your Garmin data / spend "
            "your Gemini quota. Set it to your personal chat id for private use."
        )

    application = Application.builder().token(token).build()
    application.add_handler(CommandHandler("start", start))
    application.add_handler(CommandHandler("dataupdate", dataupdate))
    application.add_handler(CommandHandler("dsw", dsw))
    application.add_handler(CommandHandler("swap", swap))
    application.add_handler(CommandHandler("ask", ask))

    logger.info("Bot starting...")
    application.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
