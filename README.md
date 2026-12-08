# ButWhyGarmin

[![CI](https://github.com/Brieden/ButWhyGarmin/actions/workflows/ci.yml/badge.svg)](https://github.com/Brieden/ButWhyGarmin/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)

**Garmin tells you *what* to train today. This bot tells you *why*.**

ButWhyGarmin is a self-hosted Telegram bot and local web dashboard that syncs your data from Garmin
Connect into a local SQLite database and lets an LLM (Google Gemini) answer concise, grounded
questions about your training — remembering your personal goals, injuries, and follow-up context.

```
You:  /dsw
Bot:  📊 Metrics for 2026-12-01 (Forerunner 165):
      ✅ Heart Rate: RHR 56 bpm, max 126 bpm at 07:10
      ✅ HRV: 54 ms overnight
      ✅ Sleep: Score 81 · 6h 01m · (22:16–04:20)
      ✅ Body Battery: 12–82 · +31 / -70
      ...

You:  /swap cycling
Bot:  An equivalent bike session: 45 min easy Zone 2 ...

You:  /remember Training for a sub-50 10K in May; left knee dislikes steep hills
You:  How has my sleep trended this week?   (plain DM messages work too!)
```

> **Unofficial.** This project is not affiliated with or endorsed by Garmin. It talks to Garmin
> Connect through the unofficial [`python-garminconnect`](https://github.com/cyberjunky/python-garminconnect)
> library, which can break whenever Garmin changes its web API. The LLM output is **not medical
> advice**.

## Features

| Command | What it does |
| --- | --- |
| *(Any message)* | Ask anything naturally about your Garmin metrics, activities, PRs, races, diary/habits, or reminders — the assistant calls tools on demand, auto-remembers durable facts, logs your diary, and manages reminders. |
| `/dsw` | Explains today's physiological readiness and workout guidance (adapts automatically to watches with or without Garmin Training Readiness). |
| `/swap <activity>` | Calculates an equivalent workout for a different sport (e.g. `/swap HIIT`). |
| `/reminders` | Lists active reminders with one-tap **Done / +1d / +1w** buttons. |
| `/remember <fact>` | Explicitly saves a persistent personal note (goals, injuries, schedule, preferences) in local SQLite. |
| `/memory` | Lists everything saved in Coach Memory. |
| `/forget <id\|all>` | Deletes a saved memory item or clears all saved facts. |
| `/clear` | Starts a fresh conversation by clearing short-term chat history (keeps saved `/memory` facts). |
| `/proactive` | View status or control proactive nudges (`on`, `off`, `mute 24h`, `check`). |

*Garmin Connect data syncs automatically before any command whenever cached data is older than `AUTO_SYNC_INTERVAL_MINS` (default 60 minutes) or from an earlier day — no manual sync command needed.*

Also in the box:

- **Automatic watch capability detection.** Reads Garmin's official device capability flags on sync
  (works generically across Forerunner 965, Forerunner 165, Fenix, Venu, and multi-device setups),
  skipping unsupported endpoints and adapting Telegram, Gemini prompts, and the web dashboard.
- **Clean Telegram HTML formatting.** Converts Gemini Markdown into native Telegram HTML (`<b>`,
  `<i>`, `<code>`, `•` bullets) with tag-safe message chunking — no raw `**` or `###` clutter.
- **Automatic Memory & Agentic Tools (`tools.py` + `butwhygarmin-mcp`).** Uses a bounded ping-pong tool-calling loop so Gemini fetches only the Garmin/diary/reminder data it needs, auto-saves durable facts with subtle `🧠 Noted:` receipts, and exposes the same tools over an optional MCP server (`pip install -e ".[mcp]"`).
- **Daily Diary & Habit Tracking.** Track what you did each day, office vs. remote days, who you carpooled with, subjective perceived stress (`1–5`), intermittent fasting, and custom repeatable habits via natural Telegram chat or the web dashboard.
- **Smart Reminders.** Set one-off or recurring reminders (e.g., contract cancellation deadlines with `30,7,1`-day advance warnings) via natural chat or the web dashboard, delivered with Telegram **Done / +1d / +1w** inline buttons.
- **Localhost web dashboard (`butwhygarmin-web`).** Browse metrics, interactive SVG trend charts,
  activities, PRs, race predictions, Coach Memory, Agent Traces, Daily Diary & Habits, Smart Reminders,
  prompt context, and Gemini coaching at `http://127.0.0.1:8765`.
- `export_garmin` & `push_workouts` — optional bulk JSON exporter and structured workout uploader.

## Quick start

You need Python **3.12 or newer** (a requirement of `garminconnect`).

```bash
git clone https://github.com/Brieden/ButWhyGarmin.git
cd ButWhyGarmin

python3.12 -m venv .venv
source .venv/bin/activate
pip install -e .

cp .env.example .env
# edit .env for non-sensitive settings (e.g. TELEGRAM_ALLOWED_CHAT_IDS)

# Store secrets in your OS Keychain (macOS Keychain / SecretService / Windows Locker)
# and authenticate Garmin once without saving your password on disk:
python -m butwhygarmin.secrets_store setup

# Start the Telegram bot:
python -m butwhygarmin
```

*(With `pip install -e .`, you can also use the short CLI commands `butwhygarmin`, `butwhygarmin-web`, `butwhygarmin-secrets`, `butwhygarmin-sync`, and `butwhygarmin-mcp`.)*

Then open your bot in Telegram and send `/start` or `/dsw` (your Garmin data will sync automatically on first use).

### Configuration & Secrets

Non-sensitive settings live in `.env` (or environment variables). Secrets (`TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, and optionally `GARMIN_EMAIL`/`GARMIN_PASSWORD`) are resolved in order:

1. **Environment variables** (if set — ideal for headless servers, Docker, systemd, or `op run`)
2. **OS Keychain** via `keyring` (recommended locally — encrypted at rest, never plaintext in `.env`)

```bash
python -m butwhygarmin.secrets_store setup          # guided interactive setup
python -m butwhygarmin.secrets_store status         # show secret sources (never prints values)
python -m butwhygarmin.secrets_store garmin-login   # refresh Garmin session tokens without saving password
python -m butwhygarmin.secrets_store set GEMINI_API_KEY
python -m butwhygarmin.secrets_store delete GEMINI_API_KEY
python -m butwhygarmin.secrets_store clear
```

| Variable | Required | Description |
| --- | --- | --- |
| `GARMIN_EMAIL`, `GARMIN_PASSWORD` | initial login only | Not needed once session tokens are cached via `secrets_store garmin-login`. Optional in Keychain/env for automatic re-login. |
| `GARMIN_TOKEN_STORE` | no | Where OAuth session tokens are cached with `0600` permissions (default `~/.garminconnect`). |
| `GARMIN_MFA_CODE` | no | Only for non-interactive first login with MFA enabled. Otherwise prompted on stdin. |
| `TELEGRAM_BOT_TOKEN` | yes (Keychain or env) | Create a bot with [@BotFather](https://t.me/BotFather). |
| `TELEGRAM_ALLOWED_CHAT_IDS` | **strongly recommended** | Comma-separated numeric Telegram chat IDs allowed to use the bot. |
| `GEMINI_API_KEY` | yes (Keychain or env) | Get one at [Google AI Studio](https://aistudio.google.com/apikey). |
| `GEMINI_MODEL` | no | Default `gemini-3.5-flash-lite`. |
| `GEMINI_FALLBACK_MODELS` | no | Comma-separated fallback models tried automatically on timeouts or `503`/`504`/`429`/`404` spikes (default `gemini-3.1-flash-lite,gemini-3.5-flash,gemini-3.8-flash`). |
| `DATABASE_PATH` | no | Default `garmin_data.db`. |
| `AUTO_SYNC_INTERVAL_MINS` | no | Auto-sync Garmin before answering if last sync is older than N minutes (default `60`; set `0` to disable). |
| `PROACTIVE_ENABLED`, `PROACTIVE_CHECK_INTERVAL_MINS` | no | Proactive coach toggle (`true`) and background check interval in minutes (`30`). Requires `TELEGRAM_ALLOWED_CHAT_IDS`. |
| `PROACTIVE_QUIET_START`, `PROACTIVE_QUIET_END`, `PROACTIVE_MAX_PER_DAY` | no | Anti-spam guardrails: quiet hours (`21`–`8`), max proactive messages/day (`2`), min gap (`3h`), per-hint cooldown (`3d`). |
| `DASHBOARD_ENABLED`, `DASHBOARD_PORT` | no | Auto-start local web dashboard with the bot (`true`, port `8765`). |
| `LOG_LEVEL`, `LOG_FILE` | no | Default `INFO` and `bot.log` (rotating, 5 MB × 3). Empty `LOG_FILE` = console only. |

**Finding your chat ID:** message [@userinfobot](https://t.me/userinfobot) on Telegram, or send your bot a message while the allowlist is set to another value (the rejection logs your `chat_id`).

## Privacy and security

This bot handles personal health data:

- **Set `TELEGRAM_ALLOWED_CHAT_IDS`.** If empty, *anyone* who finds your bot can read your Garmin data and spend your Gemini quota.
- **Your data goes to Google.** For `/dsw`, `/swap`, and chat questions, a plain-text summary of your metrics, activities, and saved `/memory` notes is sent to Gemini (`llm_engine.ask_llm()` is the single place that calls the LLM if you want to swap providers).
- **Local files stay local.** `.env`, `*.db`, `*.log`, `garmin_export/`, and `workouts_out/` are git-ignored. Garmin tokens live outside the repo in `GARMIN_TOKEN_STORE` (`0700`/`0600`).

## Project Structure & Documentation

```text
ButWhyGarmin/
├── src/butwhygarmin/
│   ├── main.py              Telegram handlers, allowlist, /reminders, 60s reminder & proactive loops
│   ├── telegram_format.py   Markdown -> Telegram HTML converter & chunker
│   ├── llm_engine.py        Agentic ping-pong tool loop + Gemini failover
│   ├── tools.py             Shared pure-Python tool layer (Garmin, Memory, Diary/Habits, Reminders)
│   ├── mcp_server.py        Optional MCP server (stdio / Streamable HTTP) wrapping tools.py
│   ├── memory_store.py      Long-term auto/manual memory, rolling chat history & agent traces
│   ├── journal_store.py     Daily diary (office/carpool, stress 1-5, fasting) & habit tracking
│   ├── reminder_store.py    One-off/recurring reminders with advance-notice scheduling
│   ├── proactive_coach.py   Signal-driven proactive nudges with anti-spam guardrails
│   ├── garmin_sync.py       Garmin Connect -> SQLite (device capabilities & delta sync)
│   ├── db_setup.py          SQLite schema, idempotent migrations, connection helper
│   ├── secrets_store.py     OS Keychain secret resolver + interactive CLI
│   ├── web_dashboard.py     Localhost-only (127.0.0.1) HTTP server + JSON API
│   ├── web/                 Static dashboard UI (index.html, styles.css, app.js)
│   ├── export_garmin.py     Standalone bulk JSON export
│   └── push_workouts.py     Standalone structured workout uploader
├── docs/
│   ├── ARCHITECTURE.md      System design, Garmin quirks, extension checklist
│   ├── MAINTAINABILITY.md   Maintainability requirements, standards, PR checklist
│   └── ROADMAP.md           Personal assistant roadmap & phase status (Phases 0–5)
└── tests/                   Offline unit tests (no network/credentials required)
```

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — system design, data flow, watch capability detection, schema migrations, and Garmin API quirks.
- [docs/MAINTAINABILITY.md](docs/MAINTAINABILITY.md) — engineering standards, code quality gates, security rules, and PR checklist.
- [docs/ROADMAP.md](docs/ROADMAP.md) — personal assistant feature roadmap and implementation status.

## Optional tools

### MCP server (optional)

```bash
pip install -e ".[mcp]"
python -m butwhygarmin.mcp_server                                              # stdio (local MCP clients)
python -m butwhygarmin.mcp_server --transport streamable-http --port 8766      # Streamable HTTP
```

Exposes all 16 shared tools (`tools.py`) to external MCP clients (Antigravity, Claude Desktop, Cursor, etc.).

### Local web dashboard

```bash
python -m butwhygarmin.web_dashboard                 # http://127.0.0.1:8765
python -m butwhygarmin.web_dashboard --port 8000     # custom port
```

Binds strictly to `127.0.0.1` (localhost) and reads straight from `garmin_data.db`.

### Bulk export

```bash
python -m butwhygarmin.export_garmin                         # everything, resumable
python -m butwhygarmin.export_garmin --stages static,range   # only some stages
python -m butwhygarmin.export_garmin --range-days 730 --activity-days 365
```

### Push workouts to your watch

Edit `plan()` and the `HR_*` constants in `src/butwhygarmin/push_workouts.py`, then:

```bash
python -m butwhygarmin.push_workouts            # dry run – validates and writes JSON to workouts_out/
python -m butwhygarmin.push_workouts --upload   # upload + schedule in Garmin Connect
python -m butwhygarmin.push_workouts --remove   # delete everything named "<PREFIX> ..."
```

## Running it permanently

The bot uses long polling (no public URL required). Example systemd unit:

```ini
[Unit]
Description=ButWhyGarmin Telegram bot
After=network-online.target

[Service]
WorkingDirectory=/opt/ButWhyGarmin
ExecStart=/opt/ButWhyGarmin/.venv/bin/python -m butwhygarmin
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Development

```bash
pip install -e . -r requirements-dev.txt
ruff check .
pytest
```

All tests are offline and need no network access or credentials. Issues and pull requests are welcome — please check [docs/MAINTAINABILITY.md](docs/MAINTAINABILITY.md) before opening a PR.

## License

[MIT](LICENSE)
