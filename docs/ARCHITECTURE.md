# Architecture & Maintainer Guide

This document explains how **ButWhyGarmin** is structured, why key design decisions were made, and how to extend it safely. For engineering standards and PR requirements, see [MAINTAINABILITY.md](MAINTAINABILITY.md).

---

## System Overview

```text
Garmin Connect API (unofficial python-garminconnect)
        │
        ▼
  garmin_sync.py  ──►  db_setup.py (SQLite: garmin_data.db)
        ▲                 ▲         ▲            ▲
        │                 │         │            │
  secrets_store.py  memory_store  journal_store  reminder_store
  (OS Keychain/env) (facts, chat, (daily_diary,  (reminders +
                     agent_traces) habits/logs)   due scheduler)
                          │         │            │
                          └────► tools.py ◄──────┘
                                 (16 shared tools)
                                  /           \
                                 ▼             ▼
                        llm_engine.py     mcp_server.py
                        (ping-pong loop   (optional MCP
                         + Gemini failover) stdio/HTTP)
                          │         │
                          ▼         ▼
                proactive_coach   main.py ──► telegram_format.py
                                  (Telegram bot + 60s reminder loop)
                                    │
                                    ▼
                        web_dashboard.py + web/ (localhost 127.0.0.1 UI)
```

### Package Layout (`src/butwhygarmin/`)

| Path | Responsibility | Notes |
| --- | --- | --- |
| `src/butwhygarmin/db_setup.py` | SQLite schema, idempotent column migrations, `get_connection()` | Single source of truth for schema & connection config (`Row` factory, commit/rollback). |
| `src/butwhygarmin/secrets_store.py` | Secret resolution (`env` → OS Keychain via `keyring`) & setup CLI | Never prints secret values; supports passwordless Garmin login via `garmin-login`. |
| `src/butwhygarmin/garmin_sync.py` | Garmin Connect auth, device capability sync, delta activity sync, daily wellness/intraday extraction | Defensive parsing (`_safe_fetch` + `NULL` on parse failure). |
| `src/butwhygarmin/memory_store.py` | Long-term `athlete_memory` (categories, auto/manual, expiry), rolling `chat_history` & bounded `agent_traces` | Keeps follow-up context, athlete goals/injuries/preferences, and tool-call logs local in SQLite. |
| `src/butwhygarmin/journal_store.py` | Daily diary (`daily_diary`) & custom habit tracking (`habits`, `habit_logs`) | Tracks daily notes, office/carpool partners, perceived stress (1–5), intermittent fasting, and repeatable habits with partial-update merging. |
| `src/butwhygarmin/reminder_store.py` | Smart reminders (`reminders`) & due/advance-notice scheduler | Supports one-off and recurring deadlines (`daily`/`weekly`/`monthly`/`yearly`/`every N ...`), multi-day advance warnings (`30,7,1`), quiet hours, and snoozing. |
| `src/butwhygarmin/tools.py` | Shared pure-Python domain tool layer (`ToolSession`) | Single source of truth for all read/write tools (Garmin, Memory, Diary/Habits, Reminders) used by both Gemini and MCP. |
| `src/butwhygarmin/mcp_server.py` | Optional MCP server (`butwhygarmin-mcp`) | Exposes all 16 `tools.py` tools over stdio or Streamable HTTP (`MCPServer` in `mcp 2.x`, with `FastMCP` 1.x fallback). |
| `src/butwhygarmin/proactive_coach.py` | Signal detection, quiet hours, cooldowns & proactive message generation | Deduplicated in `proactive_notifications`; powers background check-ins and `/proactive`. |
| `src/butwhygarmin/llm_engine.py` | Agentic ping-pong tool loop (`run_agent_turn`), concise prompts & Gemini failover | `ask_llm()` / `_generate_with_failover()` are the single LLM gateway. |
| `src/butwhygarmin/telegram_format.py` | Markdown → Telegram HTML (`ParseMode.HTML`) converter & safe chunker | Renders bold headings, `•` bullets, inline code, and `<pre>` blocks with balanced tags. |
| `src/butwhygarmin/main.py` | Telegram command + plain-text DM handlers, allowlist, live sync progress | Offloads blocking sync/LLM I/O via `asyncio.to_thread`. |
| `src/butwhygarmin/web_dashboard.py` & `web/` | Localhost-only (`127.0.0.1`) HTTP server + static zero-dependency UI | JSON API for dashboard metrics, Coach Memory CRUD, prompt-context inspector, sync, and Gemini queries. |
| `src/butwhygarmin/export_garmin.py` | Standalone resumable bulk JSON dump into `garmin_export/` | Independent of SQLite; handy for inspecting raw Garmin API payloads. |
| `src/butwhygarmin/push_workouts.py` | Standalone structured-workout builder and uploader | Template script; dry-run by default. |

---

## Generic Watch Capability Detection

Garmin watches expose very different feature sets (for example, a **Forerunner 965** computes `Training Readiness`, `Acute Load`, and `Training Status`, while a **Forerunner 165** does not, even though both record sleep stages, overnight HRV, Body Battery, stress, and running VO2 Max).

Instead of hardcoding watch model names:

1. **Discovery (`garmin_sync.sync_device_profile`):** Parses Garmin's own official `*Capable` boolean flags (`RegisteredDevices`) via `_DEVICE_CAPABILITY_MAP` into `device_profile`.
2. **Multi-device merging:** If an account has multiple active devices (e.g., watch + Edge bike computer), `display_name` comes from the primary training/wearable device while capability booleans are **OR-merged** across active devices.
3. **Fail-open default (`_supports` / `llm_engine.device_supports`):** If `device_profile` is empty or a flag is `NULL`, checks return `True` so nothing silently disappears.
4. **End-to-end adaptation:**
   - **`garmin_sync.py`** skips unsupported Garmin endpoints automatically.
   - **`main.py`** hides unsupported `⚠️ not available` lines from the Telegram checklist.
   - **`llm_engine.py`** adapts `explain_dsw()` to reason from Garmin Readiness Feedback on readiness-capable watches, or synthesize readiness from sleep, HRV, RHR, Body Battery, stress, and recent activities on watches without native Training Readiness — without repeating watch-model boilerplate on chat questions.
   - **`web/app.js`** adapts the hero gauge, KPI cards, trend chart tabs, and daily table columns automatically based on `data.device`.

---

## Memory & Observability Architecture (`memory_store.py`)

Three transparent SQLite tables give the assistant continuity and full visibility without external cloud memory:

1. **`athlete_memory` (long-term):** Durable personal facts (`category`, `source` = `manual` or `auto`, optional `expires_at`). Saved automatically by Gemini via `save_memory` / `update_memory` / `delete_memory` (with subtle `🧠 Noted:` receipts) or explicitly via `/remember` and the web **Coach Memory** panel. Expired entries are excluded from prompts automatically.
2. **`chat_history` (short-term):** Rolling transcript per session (`chat_id` in Telegram, `"web"` in the browser). The last 6 turns within 24 hours are included so follow-up questions work naturally. Pruned automatically to 24 messages per session and resettable via `/clear` or **New Chat**. Error replies are never recorded.
3. **`agent_traces` (bounded observability):** Captures each ping-pong agent turn (model used, rounds, per-tool arguments/results/timings, receipts, and final reply), pruned to the latest 100 entries and inspectable in the web dashboard's **Agent Traces** tab (`GET /api/traces`).

---

## Database Schema & Migrations

All schema definitions live in `src/butwhygarmin/db_setup.py`:

- `device_profile` — primary watch metadata and boolean capability flags.
- `daily_metrics` — daily wellness + intraday peak HR/stress clock times, sleep duration & stages, numeric HRV, Body Battery range, stress zone durations, calories, floors, respiration, SpO2, running VO2 Max.
- `activities` — keyed by `activity_id` (name, type, start time, duration, distance, avg/max HR, calories, elevation, TE, training load).
- `race_predictions`, `personal_records`, `events` — rolling predictions, PRs, and scheduled calendar events.
- `athlete_memory`, `chat_history`, `agent_traces` — long-term personal facts, bounded session history, and ping-pong tool-call traces.
- `daily_diary`, `habits`, `habit_logs` — daily journal (office/carpool, perceived stress 1–5, intermittent fasting, notes) and repeatable habit completions.
- `reminders` — one-off and recurring reminders with advance-notice milestones, snooze windows, and deduplicated notification stages.

When adding columns to `daily_metrics` or `activities`, update both `SCHEMA` and `_NEW_DAILY_METRICS_COLUMNS` / `_NEW_ACTIVITIES_COLUMNS` so existing user databases migrate idempotently on startup.

---

## Garmin API Quirks

- **Negative sentinels:** Garmin uses `-1` / `-2` for "not measured" on stress/HR endpoints — always sanitize via `garmin_sync._none_if_negative()`.
- **Timestamp / timezone semantics:**
  - `heartRateValues` and `stressValuesArray` contain `[epoch_ms_utc, value]` pairs. Convert them to local `HH:MM` using `startTimestampLocal - startTimestampGMT` (`_tz_offset_from_payload()`), not host local time.
  - `dailySleepDTO.sleepStartTimestampLocal` / `sleepEndTimestampLocal` are **already shifted** to local wall-clock epoch ms by Garmin, so render them in UTC without adding the offset twice.
- **Same-day empty rows:** Both `garmin_sync._METRIC_COLUMNS` and `llm_engine._METRIC_COLUMNS` exclude static goals (`steps_goal`, `intensity_minutes_weekly_goal`) so early-morning syncs fall back to the most recent day with real measurements.
- **Unlabeled PR `type_id`s:** Only confirmed running distance PRs (`1`–`4`) are labeled in `garmin_sync.PR_TYPE_LABELS`; unknown IDs stay raw so Gemini never guesses units.

---

## Checklist: Adding a New Garmin Metric

1. **Inspect a real payload** (`export_garmin.py` or a one-liner against `garmin_sync.get_client()`).
2. **Schema (`src/butwhygarmin/db_setup.py`):** Add the column to `SCHEMA` and `_NEW_*_COLUMNS`.
3. **Ingestion (`src/butwhygarmin/garmin_sync.py`):** Parse defensively, gate on `_supports(device, ...)` if watch-dependent, and add to `INSERT ... ON CONFLICT DO UPDATE`.
4. **Consumers:** Surface in `llm_engine.py`, `main.py`, and `web/app.js`.
5. **Tests & lint:** Add offline unit tests in `tests/`, then run `ruff check .` and `pytest`.
