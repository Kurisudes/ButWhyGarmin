# Architecture & Maintainer Guide

This document explains how **ButWhyGarmin** is structured, why key design decisions were made, and how to extend it safely without breaking existing watches, databases, or tests.

---

## System Overview

```text
Garmin Connect API (unofficial python-garminconnect)
        │
        ▼
  garmin_sync.py  ──►  db_setup.py (SQLite: garmin_data.db)
        ▲                       │
        │                       ├──► llm_engine.py ──► Google Gemini API (with model failover)
        │                       │         ▲
  secrets_store.py              │         │
  (OS Keychain / env)           ├──► main.py (Telegram bot, long polling)
                                │
                                └──► web_dashboard.py + web/ (localhost 127.0.0.1 UI)
```

### Module Ownership

| File | Responsibility | Notes |
| --- | --- | --- |
| `db_setup.py` | SQLite schema, idempotent column migrations, `get_connection()` context manager | Single source of truth for schema & connection config (`Row` factory, commit/rollback). |
| `secrets_store.py` | Secret resolution (`env` → OS Keychain via `keyring`) & interactive setup CLI | Never prints secret values; supports passwordless Garmin login via `garmin-login`. |
| `garmin_sync.py` | Garmin Connect auth, device capability sync, delta activity sync, daily wellness/intraday extraction | Every field extractor is defensive (`_safe_fetch` + NULL on parse failure). |
| `llm_engine.py` | SQLite → labeled plain-text prompts, device-aware context & DSW guidance, Gemini failover | `ask_llm()` is the single LLM gateway; swap backends here if desired. |
| `main.py` | Telegram bot command handlers (`/start`, `/dataupdate`, `/dsw`, `/swap`, `/ask`), allowlist, live progress edits | Offloads blocking sync/LLM I/O via `asyncio.to_thread`. |
| `web_dashboard.py` & `web/` | Localhost-only (`127.0.0.1`) HTTP server + static zero-dependency frontend (`index.html`, `styles.css`, `app.js`) | JSON API for dashboard data, prompt-context inspection, sync, and Gemini queries; enforces same-origin `POST` checks. |
| `export_garmin.py` | Standalone resumable bulk JSON dump into `garmin_export/` | Independent of SQLite; handy for discovering new Garmin API payload fields. |
| `push_workouts.py` | Standalone structured-workout builder and uploader | Template script; dry-run by default. |

---

## Generic Watch Capability Detection

Garmin watches expose very different feature sets (for example, a **Forerunner 965** computes `Training Readiness`, `Acute Load`, and `Training Status`, while a **Forerunner 165** does not, even though both record sleep stages, overnight HRV, Body Battery, stress, and running VO2 Max).

Instead of hardcoding watch model names:

1. **Discovery (`garmin_sync.sync_device_profile`):** On each sync, `client.get_primary_training_device()` is parsed for Garmin's own official `*Capable` boolean flags (`RegisteredDevices`), mapped via `_DEVICE_CAPABILITY_MAP` into the `device_profile` table.
2. **Multi-device merging:** If an account has multiple active devices (e.g., a Forerunner watch plus an Edge cycling computer), `display_name` comes from the primary training/wearable device while capability booleans are **OR-merged** across active devices.
3. **Fail-open default (`_supports` / `llm_engine.device_supports`):** If `device_profile` is empty (e.g., before first sync or in minimal unit tests) or a flag is `NULL`, capability checks return `True` so nothing silently disappears.
4. **End-to-end adaptation:**
   - **`garmin_sync.py`** skips unsupported Garmin endpoints (avoiding wasted API calls and log noise).
   - **`main.py`** hides unsupported `⚠️ not available` lines from the Telegram checklist and shows the watch model in the header.
   - **`llm_engine.py`** tells Gemini the watch model and adapts `explain_dsw()` to reason from readiness feedback on readiness-capable watches, or synthesize readiness from sleep, overnight HRV, RHR, Body Battery, stress, and recent activities on watches without native Training Readiness.
   - **`web/app.js`** switches the hero gauge, KPI cards, trend chart tabs, and daily table columns automatically based on `data.device`.

---

## Database Schema & Migrations

All schema definitions live in `db_setup.py`:

- **`device_profile`** — primary watch metadata and boolean capability flags (`0`/`1`).
- **`daily_metrics`** — one row per `YYYY-MM-DD` date: RHR, intraday HR min/max & peak clock time, HRV (status, overnight ms, 7-day avg, feedback), sleep (score, duration, deep/light/REM/awake mins, bedtime/wake time), readiness/acute load (when supported), Body Battery (charged/drained/high/low), stress (avg/max, peak clock time, zone durations), steps & goal, weekly intensity minutes & goal, calories, floors, respiration, SpO2, running VO2 Max.
- **`activities`** — keyed by Garmin `activity_id`: date, start time, type, name, duration, distance, avg/max HR, calories, elevation gain, Aerobic/Anaerobic TE, training load.
- **`race_predictions`**, **`personal_records`**, **`events`** — rolling predictions, PRs, and scheduled calendar events/races.

### Adding Columns Safely
SQLite has no `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`. New columns must be added in **two** places in `db_setup.py`:
1. The `CREATE TABLE IF NOT EXISTS` definition inside `SCHEMA`.
2. `_NEW_DAILY_METRICS_COLUMNS` or `_NEW_ACTIVITIES_COLUMNS` so existing user databases migrate automatically on startup via `_migrate_table_columns()`.

---

## Garmin API Quirks to Remember

- **Negative sentinels:** Garmin uses `-1` / `-2` for "not measured" on several endpoints (notably stress and heart rate). Always pass numeric readings through `garmin_sync._none_if_negative()`.
- **Timestamp / timezone semantics:**
  - `heartRateValues` and `stressValuesArray` contain `[epoch_ms_utc, value]` pairs. Convert them to the athlete's local `HH:MM` using the payload's own `startTimestampLocal - startTimestampGMT` offset (`_tz_offset_from_payload()`), **not** the server's local timezone.
  - `dailySleepDTO.sleepStartTimestampLocal` and `sleepEndTimestampLocal` are **already shifted** to local wall-clock epoch ms by Garmin, so render them directly in UTC without adding the offset a second time.
- **Same-day empty rows:** Garmin computes sleep/HRV/readiness after wake-up, so early-day syncs return mostly `NULL` rows. Both `garmin_sync._METRIC_COLUMNS` and `llm_engine._METRIC_COLUMNS` deliberately exclude static goals (`steps_goal`, `intensity_minutes_weekly_goal`) so an otherwise empty day falls back cleanly to the most recent day with real measurements.
- **Unlabeled PR `type_id`s:** Only confirmed running distance PR IDs (`1`–`4`) are labeled in `garmin_sync.PR_TYPE_LABELS`; unknown IDs are preserved raw and flagged to Gemini so it won't guess units.

---

## Secrets & Security Model

1. **Resolution order (`secrets_store.get_secret`):** Non-empty environment variables take precedence (for systemd, Docker, CI, or secret managers like `op run`), falling back to the OS Keychain via `keyring` (`macOS Keychain`, `Windows Credential Locker`, Linux `SecretService`).
2. **Passwordless Garmin sessions:** `garmin_sync.get_client()` lets `garminconnect` resume cached OAuth tokens from `GARMIN_TOKEN_STORE` (written atomically with `0700`/`0600` permissions) without requiring `GARMIN_EMAIL` or `GARMIN_PASSWORD`. Running `python secrets_store.py garmin-login` refreshes tokens interactively without saving your password anywhere.
3. **Web dashboard hardening:** `web_dashboard.py` binds to `127.0.0.1` by default, serves only an explicit allowlist of files from `web/`, rejects cross-origin `POST` requests (`_is_allowed_local_origin`), and renders all dynamic/LLM content in `web/app.js` using DOM nodes (`textContent`) rather than raw `innerHTML`.

---

## Gemini Reliability & Failover

In `llm_engine.py`:
- The `google-genai` client is configured with `timeout=15_000` (15s) and `HttpRetryOptions(attempts=1)` per model so an overloaded tier fails fast instead of blocking ~45 seconds retrying the same endpoint.
- `ask_llm()` walks `_model_chain()` (`GEMINI_MODEL` followed by `GEMINI_FALLBACK_MODELS`, deduplicated) and automatically fails over on HTTP `404`/`429`/`500`/`502`/`503`/`504` as well as transient transport/read timeouts (`_is_transient_transport_error()`).
- Non-retryable client errors (e.g., `400` Bad Request) abort immediately without masking the root error.

---

## Checklist: Adding a New Garmin Metric

1. **Inspect a real payload** (using `export_garmin.py` or a one-liner against `garmin_sync.get_client()`) — never guess Garmin JSON keys.
2. **Schema (`db_setup.py`):** Add the column to `SCHEMA` and `_NEW_DAILY_METRICS_COLUMNS` (or `_NEW_ACTIVITIES_COLUMNS`).
3. **Ingestion (`garmin_sync.py`):** Extract defensively (handle `None`, missing keys, negative sentinels), gate on `_supports(device, ...)` if watch-dependent, and include in the `INSERT ... ON CONFLICT DO UPDATE` statement.
4. **Consumers:** Surface the field in `llm_engine.py` (`build_daily_context` / `build_full_context`), `main.py` (`_format_metrics_checklist`), and `web/app.js` (KPI card / chart / table).
5. **Tests:** Add offline unit tests in `tests/` (never requiring network access or credentials), then run:
   ```bash
   ruff check .
   pytest
   ```
