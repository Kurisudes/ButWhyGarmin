# Personal Assistant Feature Roadmap & Design Plan

This roadmap lives on the `feat/personal-assistant` branch (kept separate from upstream Garmin PR #1) and defines the incremental plan to evolve **ButWhyGarmin** into a self-hosted **Personal Health, Daily Diary, Habit, Reminder & Home Assistant** bot that runs cleanly both on macOS locally and in **Docker on a NAS**.

All phases follow [MAINTAINABILITY.md](MAINTAINABILITY.md): single-responsibility modules under `src/butwhygarmin/`, idempotent SQLite migrations, secret hygiene, localhost/Tailscale-only web UI, and 100% offline tests.

---

## Implementation Order

| Phase | Feature | Effort | Depends On | Primary Modules |
| --- | --- | --- | --- | --- |
| **Phase 0** | Shared Tool Layer, Agentic Ping-Pong Loop & Optional MCP Server | Small–Medium | `llm_engine.py`, `memory_store.py` | `tools.py` (new), `llm_engine.py`, `mcp_server.py` (new) |
| **Phase 1** | Automatic (Implicit) Memory | Small | Phase 0, `memory_store.py` | `db_setup.py`, `memory_store.py`, `tools.py`, `web/` |
| **Phase 2** | Daily Diary, Office/Carpool & Habit Tracking | Medium | Phase 0, `db_setup.py`, `web_dashboard.py` | `journal_store.py` (new), `tools.py`, `web/` |
| **Phase 3** | Smart Reminders (Contracts & Recurring Tasks) | Medium | Phase 0, `proactive_coach.py` scheduler | `reminder_store.py` (new), `tools.py`, `main.py`, `web/` |
| **Phase 4** | Home Assistant via Tailscale (Smart Scale Weight) | Medium | `secrets_store.py`, `db_setup.py` | `ha_sync.py` (new), `tools.py`, `secrets_store.py`, `web/` |
| **Phase 5** | NAS & Docker Deployment | Small–Medium | Phases 0–4 | `Dockerfile`, `docker-compose.yml`, `secrets_store.py`, `web_dashboard.py` |

*(Note: Container-readiness conventions from Phase 5 — `/data`-friendly paths, `TZ`-aware timestamps, and `*_FILE` Docker secrets — will be respected throughout Phases 0–4 so moving to the NAS is drop-in.)*

---

## Phase 0: Shared Tool Layer, Agentic Ping-Pong Loop & Optional MCP Server

**Goal:** Replace static 30-day prompt stuffing with a lean **agentic tool-calling loop ("ping-pong")** backed by a single pure-Python domain tool layer (`tools.py`) that powers both the in-process Telegram/Web Gemini agent and an optional **MCP server** (`mcp_server.py`).

### Architecture
```text
                    src/butwhygarmin/tools.py
              (pure, typed, offline-tested tool functions)
                       /                    \
                      ▼                      ▼
       llm_engine.py (Agent Loop)     mcp_server.py (Optional FastMCP)
       Direct Gemini tool calling     Connect Antigravity / Claude Desktop /
       for Telegram & Web Dashboard   Cursor / NAS over Tailscale
```

- **Baseline prompt (lean):** Updated `SYSTEM_PROMPT` + `Today's date` + active `athlete_memory` (with IDs for updates/dedup) + recent `chat_history` + user message.
- **On-demand ping-pong loop (`max_rounds=5`):** Model calls only the read/write tools needed (`get_garmin_metrics`, `get_activities`, `get_race_predictions_and_prs`, `get_upcoming_events`, `get_device_info`, `save_memory`, `update_memory`, `delete_memory`), with full multi-model failover on every round and transparent side-effect receipts (`🧠 Noted: ...`).
- **Optional MCP server (`butwhygarmin-mcp`):** Wraps the exact same `tools.py` via `FastMCP` (stdio or Streamable HTTP).

---

## Phase 1: Automatic Memory Extraction

**Goal:** Automatically remember durable personal facts from normal chat messages without requiring `/remember`.

### Behavior
- After each user message in Telegram or Web, run a lightweight structured extraction pass (Gemini Flash-Lite JSON) that captures durable facts:
  - **Categories:** `goal`, `injury`, `preference`, `health`, `schedule`, `personal`
  - **Noise filtering:** Ignore pure questions (*"how was my sleep?"*), greetings, and ephemeral banter.
  - **Expiry support:** Temporary states (e.g., *"have a cold this week"*) get an `expires_at` date; permanent facts stay indefinitely.
  - **Deduplication & updates:** Compare against existing `athlete_memory` rows so changed facts update in-place rather than duplicating.
- **Confirmed UX:** Append a subtle one-line confirmation footer when a fact is auto-saved:
  > `🧠 Noted: Left knee sore today (edit/remove in /memory or Web)`
- Users retain full manual control via `/memory`, `/forget`, and inline editing on the web dashboard.

### Schema Changes (`db_setup.py`)
Idempotent `ALTER TABLE` columns on `athlete_memory`:
- `category TEXT DEFAULT 'general'`
- `source TEXT DEFAULT 'manual'` (`'manual'` | `'auto'`)
- `expires_at TEXT` (optional `YYYY-MM-DD`; expired rows excluded from prompts)

---

## Phase 2: Daily Diary, Office/Carpool & Habit Tracking

**Goal:** Track what you did each day, office attendance & carpool partner, subjective stress, and habits (starting with Monday intermittent fasting) alongside Garmin biometrics.

### Tracked Daily Fields (`daily_diary` table)
One upsertable row per `YYYY-MM-DD` (plus optional multiple timestamped notes):
- `summary` (`TEXT`) — what you did today (free-text daily log; appends cleanly if you log multiple updates during the day)
- `went_to_office` (`INTEGER`, `0`/`1`/`NULL`) — office vs. remote/off day
- `commute_with` (`TEXT`) — who you drove with when going to the office (enables easy history like *"How many times did I drive with Max this month?"* or *"Whose turn is it to drive?"*)
- `perceived_stress` (`INTEGER`, `1–5`) — how stressed you *felt* (Gemini can directly compare subjective stress vs. Garmin's physiological `stress_avg`/`stress_max` & HRV!)
- `intermittent_fasting` (`INTEGER`, `0`/`1`/`NULL`) — whether you did intermittent fasting today (default schedule: **Mondays**, also tracked as a first-class habit)
- `updated_at` (`TEXT`)

### General Habit Tracking (`habits` & `habit_logs` tables)
- `habits (id, name, schedule, active, created_at)` — supports `daily`, `weekdays`, specific days like `mon` (pre-seeded/configurable for **Intermittent Fasting — Mondays**), or `N/week`.
- `habit_logs (id, habit_id, date, completed, note, logged_at)` with `UNIQUE(habit_id, date)`.

### UX (Telegram + Web)
- **Natural chat logging:** Write normally in Telegram — e.g.:
  - *"Went to the office with Alex today, stressful afternoon (4/5), did my Monday fast and finished the presentation."*
  - The bot extracts and upserts today's diary fields + habit completion cleanly and confirms briefly (`📝 Logged: Office (with Alex) · Perceived stress 4/5 · Intermittent fasting ✅`).
- **Web dashboard:**
  - **Daily Diary card** (date picker, Office toggle + "Drove with" field, Perceived Stress 1–5 selector, Intermittent Fasting toggle, daily notes textarea, plus searchable past entries & carpool summary).
  - **Habit Tracker** strip showing weekly/monthly streaks and completion history.
- **Gemini correlation:** Last 14 days of diary & habits included cleanly in `llm_engine.build_full_context()` so you can ask *"Am I more stressed on office days?"*, *"How does Monday fasting affect my sleep/HRV?"*, or *"Who did I carpool with this month?"*.
- **Optional non-annoying evening check-in:** Off or opt-in gentle evening prompt (e.g., `20:00`) only if today's diary hasn't been logged yet.

---

## Phase 3: Smart Reminders (Contracts, Deadlines & Recurring Life Admin)

**Goal:** Reliable reminders for contract cancellations, subscriptions, and recurring tasks on exact dates or intervals.

### Behavior
- **Natural creation in Telegram or Web:**
  - *"Remind me to cancel my gym contract before March 15, warn me 30 and 7 days early."*
  - *"Remind me every 1st of the month to check invoices."*
  - *"Remind me every 6 months to rotate tires."*
- **Schedules supported:**
  - One-off date/time (`YYYY-MM-DD HH:MM`)
  - Recurring (`daily`, `weekly`, `monthly`, `yearly`, `every N days/weeks/months`)
  - Multi-stage **advance notice** (`advance_days`, e.g., `30,7,1`) for contract notice periods
- **Actionable Telegram messages:**
  - Inline buttons: **`✅ Done`**, **`⏰ Snooze 1d`**, **`⏰ Snooze 1w`**
  - Marking a recurring reminder `Done` advances `due_at` automatically to the next occurrence.
- **Guardrails:**
  - Lightweight SQLite check every 5 minutes in the existing background loop (zero external API calls when nothing is due).
  - Respects quiet hours (`21:00–08:00`) unless a specific clock time is set inside quiet hours.
  - Separate from fitness-nudge daily cap so contract deadlines are never suppressed.
- **Web dashboard:** Upcoming & recurring reminders table with quick Add / Edit / Done / Snooze / Delete.

### Schema (`db_setup.py`)
- `reminders (id, title, notes, due_at, recurrence, advance_days, status, snoozed_until, last_notified_at, created_at)`

---

## Phase 4: Home Assistant Integration via Tailscale (Smart Scale Weight)

**Goal:** Pull weight (and optionally body composition / bedroom environment sensors) from Home Assistant over **Tailscale**.

### Configuration & Security
- `HA_URL` in `.env` — Tailscale MagicDNS or Tailscale IP URL (e.g., `http://homeassistant.tail12345.ts.net:8123` or `http://100.x.y.z:8123`). Optional: disabled cleanly when unset.
- `HA_TOKEN` (Home Assistant Long-Lived Access Token) — stored encrypted in **OS Keychain** on macOS via `secrets_store.py`, or as a **Docker Secret** (`HA_TOKEN_FILE=/run/secrets/ha_token`) on the NAS.
- `HA_WEIGHT_ENTITY` (e.g., `sensor.scale_weight`) + optional `HA_BODY_FAT_ENTITY` / `HA_BEDROOM_TEMP_ENTITY`.

### Sync & Storage (`src/butwhygarmin/ha_sync.py`)
- Queries HA REST API (`GET /api/states/<entity_id>` and `GET /api/history/period/<start>?filter_entity_id=...`) during auto-syncs and background checks.
- Fails softly with a warning log if Tailscale/HA is temporarily unreachable (never blocks Garmin sync or bot replies).
- **Schema (`db_setup.py`):**
  - `body_measurements (id, measured_at UNIQUE, date, weight_kg, body_fat_pct, source, entity_id)` — supports Home Assistant scale readings, Garmin weigh-ins, and manual logs.
- **Web & Gemini:** Weight trend chart (with 7-day moving average) on the dashboard, and recent weight + 30-day delta in Gemini context.

---

## Phase 5: NAS & Docker Deployment

**Goal:** Run the entire assistant 24/7 on a NAS inside Docker with zero data loss across rebuilds, proper local timezone, secure secrets, and Tailscale reachability to Home Assistant.

### Container Design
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
  - Make bind address configurable (`DASHBOARD_HOST=127.0.0.1` default locally; set `DASHBOARD_HOST=0.0.0.0` inside Docker and bind port only to LAN/Tailscale interface in `docker-compose.yml`, e.g., `100.x.y.z:8765:8765` or LAN IP).
  - Allow configurable `DASHBOARD_ALLOWED_ORIGINS` (or LAN/Tailscale hostname) for same-origin `POST`/`PUT`/`DELETE` checks when accessing the NAS dashboard from your phone/laptop over Tailscale!
  - Set `TZ=Europe/Berlin` in `docker-compose.yml` so quiet hours (`21:00–08:00`), diary dates, and reminders align with local time.
- **Artifacts:**
  - Multi-stage `Dockerfile` (Python 3.12-slim, non-root user, `pip install .`, healthcheck hitting `/api/dashboard`).
  - `docker-compose.yml` + `docs/DOCKER.md` deployment guide (including copying `~/.garminconnect/garmin_tokens.json` once or running interactive `garmin-login` via `docker compose run --rm`).

---

## Cross-Cutting: Unified Intent / Action Dispatcher

Because natural messages can span multiple domains (*"Drove to the office with Alex, stress 4/5, did Monday fasting, weighed 76.2 kg, and remind me to cancel Spotify on Jan 15"*), `llm_engine.py` will introduce a small, validated **structured action dispatcher** (Gemini JSON / tool calls) that routes cleanly into `memory_store`, `journal_store`, and `reminder_store` while keeping every reply concise, grounded, and transparently confirmed.
