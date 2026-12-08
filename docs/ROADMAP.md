# Personal Assistant Feature Roadmap & Design Plan

This roadmap lives on the `feat/personal-assistant` branch (kept separate from upstream Garmin PR #1) and tracks the evolution of **ButWhyGarmin** into a self-hosted **Personal Health, Daily Diary, Habit, Reminder & Home Assistant** bot that runs cleanly both on macOS locally and in **Docker on a NAS**.

All phases follow [MAINTAINABILITY.md](MAINTAINABILITY.md): single-responsibility modules under `src/butwhygarmin/`, idempotent SQLite migrations, secret hygiene, localhost/Tailscale-only web UI, and 100% offline tests.

---

## Implementation Status

| Phase | Feature | Status | Primary Modules |
| --- | --- | --- | --- |
| **Phase 0** | Shared Tool Layer, Agentic Ping-Pong Loop, Agent Traces & Optional MCP Server | ✅ Done | `tools.py`, `llm_engine.py`, `mcp_server.py`, `memory_store.py`, `web/` |
| **Phase 1** | Automatic (Implicit) Memory | ✅ Done | `db_setup.py`, `memory_store.py`, `tools.py`, `web/` |
| **Phase 2** | Daily Diary, Office/Carpool, Perceived Stress & Habit Tracking | ✅ Done | `db_setup.py`, `journal_store.py`, `tools.py`, `mcp_server.py`, `web_dashboard.py`, `web/` |
| **Phase 3** | Smart Reminders (Contracts, Deadlines & Recurring Tasks) | ✅ Done | `db_setup.py`, `reminder_store.py`, `tools.py`, `mcp_server.py`, `main.py`, `web_dashboard.py`, `web/` |
| **Phase 4** | Home Assistant via Tailscale (Smart Scale Weight) | ⏳ Planned | `ha_sync.py` (new), `db_setup.py`, `tools.py`, `mcp_server.py`, `secrets_store.py`, `web/` |
| **Phase 5** | NAS & Docker Deployment | ⏳ Planned | `Dockerfile`, `docker-compose.yml`, `docs/DOCKER.md`, `secrets_store.py`, `web_dashboard.py` |

*(Container-readiness conventions from Phase 5 — `/data`-friendly paths, `TZ`-aware timestamps, and `*_FILE` Docker secrets — are respected across all phases so moving to the NAS is drop-in.)*

---

## Phase 0: Shared Tool Layer, Agentic Ping-Pong Loop & Optional MCP Server — ✅ Done

**Goal:** Replace static 30-day prompt stuffing with a lean **agentic tool-calling loop ("ping-pong")** backed by a single pure-Python domain tool layer (`tools.py`) that powers both the in-process Telegram/Web Gemini agent and an optional **MCP server** (`mcp_server.py`).

### Implemented Architecture
```text
                    src/butwhygarmin/tools.py
              (pure, typed, offline-tested ToolSession)
                       /                    \
                      ▼                      ▼
       llm_engine.py (Agent Loop)     mcp_server.py (Optional MCP Server)
       Direct Gemini tool calling     Connect Antigravity / Claude Desktop /
       for Telegram & Web Dashboard   Cursor / NAS over Tailscale
```

- **Lean baseline prompt:** `SYSTEM_PROMPT` + `Today's date` + active `athlete_memory` (with `[#id]` tags) + recent `chat_history` + user message.
- **Bounded ping-pong loop (`run_agent_turn`, `max_rounds=5`):** Gemini calls only the read/write tools needed across 16 shared tools (Garmin metrics/activities/PRs/events/device, Memory, Diary/Habits, Reminders), with fast per-model failover on every round and concise side-effect receipts.
- **Full observability (`agent_traces`):** Every agent turn logs per-round timing, tool arguments, tool output, receipts, and final reply both to `bot.log` and into SQLite (`agent_traces`), viewable in the web dashboard's **Agent Traces** tab (`GET /api/traces`).
- **Optional MCP server (`butwhygarmin-mcp`):** Exposes all 16 `ToolSession` tools over stdio or Streamable HTTP via `mcp.server.mcpserver.MCPServer` (`mcp 2.x`, with `FastMCP` 1.x fallback).

---

## Phase 1: Automatic Memory Extraction — ✅ Done

**Goal:** Automatically remember durable personal facts from normal chat messages without requiring `/remember`.

### Implemented Behavior
- Integrated directly into the Phase 0 ping-pong loop: Gemini proactively calls `save_memory`, `update_memory`, or `delete_memory` whenever the user shares or updates a durable personal fact, goal, injury, health issue, routine, schedule, or preference.
  - **Categories:** `general`, `goal`, `injury`, `preference`, `health`, `schedule`, `personal`
  - **Noise filtering:** Prompt instructions forbid saving pure questions, greetings, transient banter, or one-day diary events as memories.
  - **Expiry support:** Temporary states (e.g., a cold or short-term soreness) use `expires_in_days` → stored as `expires_at` (`YYYY-MM-DD`); expired rows are automatically excluded from prompts.
  - **Deduplication & in-place updates:** Case-insensitive deduplication in `memory_store.add_memory()` plus ID-tagged updates via `update_memory` / `delete_memory`.
- **Transparent receipts:** Appends a subtle footer line whenever memory changes (e.g., `🧠 Noted: ...`, `🧠 Updated #id: ...`, `🧠 Removed memory #id`).
- **Full manual control:** Users can inspect/edit/delete via `/memory`, `/remember`, `/forget`, or the web dashboard's **Coach Memory** panel (showing category, `auto-remembered`/`manual` badge, and expiry date).

### Schema (`db_setup.py`)
Idempotent `ALTER TABLE` columns on `athlete_memory`:
- `category TEXT DEFAULT 'general'`
- `source TEXT DEFAULT 'manual'` (`'manual'` | `'auto'`)
- `expires_at TEXT` (optional `YYYY-MM-DD`)

---

## Phase 2: Daily Diary, Office/Carpool, Perceived Stress & Habit Tracking — ✅ Done

**Goal:** Track what you did each day, office attendance & carpool partner, subjective stress, and repeatable habits (including Monday intermittent fasting) alongside Garmin biometrics.

### Implemented Schema (`db_setup.py` + `journal_store.py`)
- **`daily_diary` (one row per `YYYY-MM-DD`):**
  - `summary` (`TEXT`) — what you did that day (appends cleanly across multiple chat messages; replaces cleanly from web form edits)
  - `went_to_office` (`INTEGER`, `0`/`1`/`NULL`) — office vs. home/remote (auto-set to `1` when `commute_with` is logged)
  - `commute_with` (`TEXT`) — who you drove with to the office (powers 30-day `carpool_summary` counts)
  - `perceived_stress` (`INTEGER`, `1–5`) — subjective stress feeling for comparison against Garmin `stress_avg`/`stress_max` & HRV
  - `intermittent_fasting` (`INTEGER`, `0`/`1`/`NULL`) — mirrors automatically into the `"Intermittent Fasting"` (`mon`) habit log
  - `updated_at` (`TEXT`)
- **`habits` & `habit_logs`:**
  - `habits (id, name, schedule, active, created_at)` — supports any schedule (`daily`, `mon`, `3/week`, etc.) and soft archiving
  - `habit_logs (id, habit_id, date, completed, note, logged_at)` with `UNIQUE(habit_id, date)`

### Implemented UX (Telegram + Web + MCP)
- **Natural chat logging (`log_diary`, `log_habit`, `get_diary_and_habits`):** Partial updates throughout the day merge without wiping earlier fields, returning concise receipts (`📔 Diary YYYY-MM-DD: office w/ Alex, stress 2/5, IF ✓, ...`).
- **On-demand Gemini correlation:** Gemini calls `get_diary_and_habits` alongside `get_garmin_metrics` when asked questions like *"Am I more stressed on office days?"*, *"How does Monday fasting affect my HRV/sleep?"*, or *"Who did I carpool with this month?"*.
- **Web dashboard (`/api/diary`, `/api/habits`, `/api/habits/log`):** **Daily Diary & Habits** panel with date picker (loads existing entries on click/change), Office/Home selector, Drove-with field, Stress `1–5` selector, Intermittent Fasting toggle, 30-day carpool summary pills, and a Habits tab with one-click Today toggle and Archive.

*(Optional opt-in evening diary check-in nudge can be added later to `proactive_coach.py` if desired.)*

---

## Phase 3: Smart Reminders (Contracts, Deadlines & Recurring Life Admin) — ✅ Done

**Goal:** Reliable reminders for contract cancellations, subscriptions, and recurring tasks on exact dates or intervals.

### Implemented Behavior (`reminder_store.py` + `main.py` + `tools.py` + `web/`)
- **Natural creation & management (`create_reminder`, `list_reminders`, `complete_reminder`, `snooze_reminder`, `delete_reminder`):**
  - Supports one-off dates (`YYYY-MM-DD`, defaulting to `09:00` local, or `YYYY-MM-DD HH:MM`), recurring rules (`daily`, `weekly`, `monthly`, `yearly`, `every N days/weeks/months/years` with calendar month-end clamping), and multi-day **advance notice** (`advance_days`, e.g., `30,7,1`).
  - Returns receipts such as `⏰ Reminder #1: Cancel gym contract (2027-03-31 09:00, warn -30,7,1d)`.
- **Actionable Telegram notifications & `/reminders`:**
  - Dedicated 60-second lightweight local SQLite loop (`_reminder_loop` in `main.py`, zero external API calls when nothing is due).
  - Alerts include inline buttons: **`✅ Done`**, **`💤 +1d`**, **`💤 +1w`** (`CallbackQueryHandler`).
  - Marking a recurring reminder `Done` automatically advances `due_at` to the next future occurrence and resets `notified_stages`.
  - Respects `PROACTIVE_QUIET_START`/`PROACTIVE_QUIET_END` (`21:00–08:00`) unless an explicit clock time was set (`has_explicit_time == 1`), and is completely separate from the proactive fitness-nudge daily cap.
- **Web dashboard (`/api/reminders`, `/done`, `/snooze`, `DELETE`):** **Smart Reminders** panel with Quick Add form, `Show done` toggle, status/recurrence/advance-warning pills, and one-click `Done`, `+1d`, `+1w`, and `Delete` actions.

### Implemented Schema (`db_setup.py`)
- `reminders (id, title, notes, due_at, has_explicit_time, recurrence, advance_days, status, snoozed_until, last_notified_at, notified_stages, created_at)`

---

## Phase 4: Home Assistant Integration via Tailscale (Smart Scale Weight) — ⏳ Planned

**Goal:** Pull weight (and optionally body composition / bedroom environment sensors) from Home Assistant over **Tailscale**.

### Planned Configuration & Security
- `HA_URL` in `.env` — Tailscale MagicDNS or Tailscale IP URL (e.g., `http://homeassistant.tail12345.ts.net:8123` or `http://100.x.y.z:8123`). Optional: disabled cleanly when unset.
- `HA_TOKEN` (Home Assistant Long-Lived Access Token) — stored encrypted in **OS Keychain** on macOS via `secrets_store.py`, or as a **Docker Secret** (`HA_TOKEN_FILE=/run/secrets/ha_token`) on the NAS.
- `HA_WEIGHT_ENTITY` (e.g., `sensor.scale_weight`) + optional `HA_BODY_FAT_ENTITY` / `HA_BEDROOM_TEMP_ENTITY`.

### Planned Sync, Tools & Storage (`src/butwhygarmin/ha_sync.py`)
- Queries HA REST API (`GET /api/states/<entity_id>` and `GET /api/history/period/<start>?filter_entity_id=...`) during auto-syncs and background checks.
- Fails softly with a warning log if Tailscale/HA is temporarily unreachable (never blocks Garmin sync or bot replies).
- **Schema (`db_setup.py`):**
  - `body_measurements (id, measured_at UNIQUE, date, weight_kg, body_fat_pct, source, entity_id)` — supports Home Assistant scale readings, Garmin weigh-ins, and manual logs.
- **Tools, MCP & Web:** Add `get_weight_history` / `log_weight` tools to `tools.py` & `mcp_server.py`, plus a Weight trend chart (with 7-day moving average) on the dashboard.

---

## Phase 5: NAS & Docker Deployment — ⏳ Planned

**Goal:** Run the entire assistant 24/7 on a NAS inside Docker with zero data loss across rebuilds, proper local timezone, secure secrets, and Tailscale reachability to Home Assistant.

### Planned Container Design
- **Single persistent data volume (`/data`):**
  - `DATABASE_PATH=/data/garmin_data.db`
  - `GARMIN_TOKEN_STORE=/data/garmin_tokens` (owner-only `0700`/`0600`)
  - `LOG_FILE=/data/bot.log` (or empty to rely on `docker logs`)
- **Secret management in headless Linux containers (`secrets_store.py`):**
  - Extend `get_secret(name)` resolution order to:
    1. `<NAME>_FILE` (reads secret from mounted Docker Secret file, e.g., `/run/secrets/gemini_api_key`, stripped)
    2. Direct environment variable `<NAME>`
    3. OS Keychain (`keyring`, for local macOS/desktop dev)
  - Avoids plaintext secrets in `docker-compose.yml` while keeping macOS Keychain working unchanged locally.
- **Networking & Web Dashboard:**
  - Make bind address configurable (`DASHBOARD_HOST=127.0.0.1` default locally; set `DASHBOARD_HOST=0.0.0.0` inside Docker and bind port only to LAN/Tailscale interface in `docker-compose.yml`).
  - Allow configurable `DASHBOARD_ALLOWED_ORIGINS` for same-origin `POST`/`PUT`/`DELETE` checks when accessing the NAS dashboard over Tailscale.
  - Set `TZ=Europe/Berlin` in `docker-compose.yml` so quiet hours (`21:00–08:00`), diary dates, and reminders align with local time.
- **Artifacts:**
  - Multi-stage `Dockerfile` (Python 3.12-slim, non-root user, `pip install .`, healthcheck hitting `/api/dashboard`).
  - `docker-compose.yml` + `docs/DOCKER.md` deployment guide (including copying `~/.garminconnect/garmin_tokens.json` once or running interactive `garmin-login` via `docker compose run --rm`).

---

## Cross-Cutting: Unified Tool Dispatcher — ✅ Implemented (Phase 0)

Natural messages spanning multiple domains (*"Drove to the office with Alex, stress 2/5, did Monday fasting, and remind me to cancel my gym contract by 2027-03-31"*) are handled cleanly by `llm_engine.run_agent_turn()` dispatching into `tools.ToolSession` (`memory_store`, `journal_store`, `reminder_store`, and Garmin SQLite queries) in a single turn with concise receipts and full `agent_traces` observability. Phase 4 will plug `ha_sync` / weight tools into the exact same `ToolSession` registry.
