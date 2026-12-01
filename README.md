# ButWhyGarmin

[![CI](https://github.com/Brieden/ButWhyGarmin/actions/workflows/ci.yml/badge.svg)](https://github.com/Brieden/ButWhyGarmin/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue.svg)

**Garmin tells you *what* to train today. This bot tells you *why*.**

ButWhyGarmin is a self-hosted Telegram bot that syncs your data from Garmin Connect into a local
SQLite database and lets an LLM (Google Gemini) explain it: why your watch suggests today's
workout, what an equivalent session in another sport would look like, or anything else you want to
ask about your own training history.

```
You:  /dsw
Bot:  📊 Metrics for 2026-03-02:
      ✅ RHR: 48 bpm
      ✅ HRV Status: BALANCED
      ✅ Sleep Score: 81
      ✅ Training Readiness: 62
      ...
      🤖 Your readiness is moderate because ...

You:  /swap cycling
Bot:  An equivalent bike session: 60 min at ...

You:  /ask how has my resting heart rate trended this month?
```

> **Unofficial.** This project is not affiliated with or endorsed by Garmin. It talks to Garmin
> Connect through the unofficial [`python-garminconnect`](https://github.com/cyberjunky/python-garminconnect)
> library, which can break whenever Garmin changes its web API. The LLM output is **not medical
> advice**.

## Features

| Command | What it does |
| --- | --- |
| `/dataupdate` | Delta-syncs activities, daily wellness metrics (RHR, HRV, sleep, readiness, body battery, stress, steps, intensity minutes), race predictions, personal records and calendar events. Streams progress live into the chat. |
| `/dsw` | Explains the physiology behind today's training readiness / suggested workout. |
| `/swap <activity>` | Calculates an equivalent workout for a different sport (e.g. `/swap HIIT`). |
| `/ask <question>` | Free-form questions answered from the last 30 days of metrics, recent activities, PRs, race predictions and upcoming races. |

Also in the box:

- **Automatic watch capability detection.** Reads your watch's official Garmin capability flags on sync
  (works generically across Forerunner 965, Forerunner 165, Fenix, Venu, and multi-device setups),
  automatically skipping unsupported endpoints and adapting Telegram, Gemini prompts, and the web UI.
- **Fallback to the last real data.** Garmin only computes HRV/sleep/readiness after you wake up, so
  "today" is often empty early in the day. The bot automatically uses the most recent day that has data
  and tells you so.
- **Resilient Gemini failover.** Fast per-model timeout and automatic failover across
  `GEMINI_FALLBACK_MODELS` whenever a Gemini tier hits a `503`/`504`/`429` spike or read timeout.
- **Grounded answers.** Data is passed to the LLM as labelled plain text and the system prompt forbids
  inventing missing values.
- **Localhost web dashboard (`web_dashboard.py`).** Browse metrics, interactive SVG trend charts,
  activities, PRs, race predictions, prompt context, and Gemini coaching directly in your browser.
- `export_garmin.py` – bulk-export (almost) everything the Garmin API exposes into JSON files, handy as
  raw material for your own analysis or training-plan work.
- `push_workouts.py` – example script that builds structured workouts with heart-rate targets and
  schedules them on your watch.

## Quick start

You need Python **3.12 or newer** (a requirement of `garminconnect`).

```bash
git clone https://github.com/Brieden/ButWhyGarmin.git
cd ButWhyGarmin

python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# edit .env for non-sensitive settings (e.g. TELEGRAM_ALLOWED_CHAT_IDS)

# Store secrets in your OS Keychain (macOS Keychain / SecretService / Windows Locker)
# and authenticate Garmin once without saving your password on disk:
python secrets_store.py setup

python main.py
```

Then open your bot in Telegram, send `/start`, then `/dataupdate`.

### Configuration & Secrets

Non-sensitive settings are configured via environment variables (or `.env`). Secrets (`TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY`, and optionally `GARMIN_EMAIL`/`GARMIN_PASSWORD`) are resolved from:

1. **Environment variables** (if set — convenient for headless servers, Docker, systemd, or `op run`)
2. **OS Keychain** via `keyring` (recommended for local use — encrypted at rest, never stored in plaintext in `.env`)

Run `python secrets_store.py setup` to store your Telegram and Gemini keys in the OS Keychain and cache your Garmin session tokens without ever saving your Garmin password. Other helpful commands:

```bash
python secrets_store.py status          # see where each secret is loaded from (never prints values)
python secrets_store.py garmin-login    # re-authenticate Garmin interactively when tokens expire
python secrets_store.py set GEMINI_API_KEY
python secrets_store.py delete GEMINI_API_KEY
python secrets_store.py clear           # remove all stored secrets from OS Keychain
```

| Variable | Required | Description |
| --- | --- | --- |
| `GARMIN_EMAIL`, `GARMIN_PASSWORD` | initial login only | Not needed once session tokens are cached via `python secrets_store.py garmin-login`. Optional in Keychain/env for automatic re-login. |
| `GARMIN_TOKEN_STORE` | no | Where the session tokens are cached with `0600` permissions (default `~/.garminconnect`). After the first login you are not asked for credentials/MFA again until the tokens expire. |
| `GARMIN_MFA_CODE` | no | Only for a non-interactive first login with MFA enabled. Otherwise you are prompted on stdin. |
| `TELEGRAM_BOT_TOKEN` | yes (Keychain or env) | Create a bot with [@BotFather](https://t.me/BotFather). |
| `TELEGRAM_ALLOWED_CHAT_IDS` | **strongly recommended** | Comma-separated Telegram chat IDs that may use the bot. |
| `GEMINI_API_KEY` | yes (Keychain or env) | Get one at [Google AI Studio](https://aistudio.google.com/apikey). |
| `GEMINI_MODEL` | no | Default `gemini-3.5-flash-lite`. |
| `GEMINI_FALLBACK_MODELS` | no | Comma-separated fallback models tried automatically on timeouts or `503`/`504`/`429`/`404` spikes (default `gemini-3.1-flash-lite,gemini-3.5-flash,gemini-3.8-flash`). |
| `DATABASE_PATH` | no | Default `garmin_data.db`. |
| `LOG_LEVEL`, `LOG_FILE` | no | Default `INFO` and `bot.log` (rotating, 5 MB × 3). Empty `LOG_FILE` = console only. |

**First login:** run `python secrets_store.py setup` (or `python secrets_store.py garmin-login`) once in a terminal. If your account uses MFA you can enter the code interactively; the OAuth tokens are cached with owner-only permissions (`0600`) so the bot can run unattended without storing your Garmin password.

**Finding your chat ID:** message [@userinfobot](https://t.me/userinfobot) on Telegram – it replies with your numeric ID. Alternatively, send your bot a message while the allowlist is set to something else: the rejection is logged with the sender's `chat_id`.

## Privacy and security

This bot handles personal health data. Please read this before exposing it:

- **Set `TELEGRAM_ALLOWED_CHAT_IDS`.** If it's empty, *anyone* who finds your bot can read your Garmin
  data and spend your Gemini quota. The bot logs a warning at startup in that case.
- **Your data goes to Google.** For `/dsw`, `/swap` and `/ask` a text summary of your metrics and
  activities is sent to the Gemini API. If that's not acceptable, don't use the bot (or swap the LLM
  backend in `llm_engine.py` – `ask_llm()` is the single place that talks to it).
- **Local files stay local.** `.env`, `*.db`, `*.log` and `garmin_export/` are git-ignored. Never commit
  them – they contain credentials and health data. Garmin session tokens live outside the repo in
  `GARMIN_TOKEN_STORE`.
- Your Garmin password is only used for the initial login; afterwards cached tokens are used.

## Architecture

```
main.py          Telegram handlers, allowlist, capability-aware checklists
web_dashboard.py Localhost-only (127.0.0.1) HTTP server + JSON API
web/             Static dashboard UI (index.html, styles.css, app.js)
secrets_store.py OS Keychain (keyring) secret resolver + interactive setup CLI
garmin_sync.py   Garmin Connect -> SQLite (device capabilities, delta sync, intraday peaks)
db_setup.py      SQLite schema, idempotent migrations, connection helper
llm_engine.py    SQLite -> plain-text context -> Gemini (with automatic model failover)
export_garmin.py Standalone bulk JSON export (independent of the DB)
push_workouts.py Standalone example: create + schedule structured workouts
```

For full design details, schema migration rules, Garmin timestamp quirks, and a checklist for adding new metrics, see [ARCHITECTURE.md](ARCHITECTURE.md).

Design notes:

- Garmin's API is unofficial and undocumented. Every field extraction in `garmin_sync.py` is defensive: a
  failure to parse one metric stores `NULL` and logs a warning instead of aborting the sync.
- Watch capabilities (`Training Readiness`, `Acute Load`, `HRV`, `VO2 Max`, etc.) are detected generically
  from Garmin's own device metadata (`device_profile`), not hardcoded by model name.
- Garmin's actual "Daily Suggested Workout" text has no known API endpoint. `/dsw` therefore reasons
  from Garmin's readiness feedback on watches that support it (e.g. Forerunner 965), or synthesizes
  readiness directly from sleep, overnight HRV, RHR, Body Battery, stress, and recent activities on
  watches that don't (e.g. Forerunner 165).
- Personal-record `type_id`s are undocumented; only the confirmed running ones are labelled, the rest
  are kept raw and flagged to the LLM as "unlabeled".

## Optional scripts

### Local web dashboard

Browse your synced Garmin data, interactive trend charts, race predictions, personal records, and query Gemini directly from your browser:

```bash
python web_dashboard.py                 # http://127.0.0.1:8765
python web_dashboard.py --port 8000     # custom port
```

Binds to `127.0.0.1` only (localhost) and reads straight from `garmin_data.db`.

### Bulk export

```bash
python export_garmin.py                         # everything, resumable
python export_garmin.py --stages static,range   # only some stages
python export_garmin.py --range-days 730 --activity-days 365
```

Writes JSON files to `garmin_export/` (git-ignored). Existing results are kept, so an interrupted run
can simply be restarted. Menstrual/pregnancy, ECG, nutrition log and challenges are deliberately not
exported.

### Push workouts to your watch

`push_workouts.py` is a template: edit `plan()` and the `HR_*` constants, then

```bash
python push_workouts.py            # dry run – validates and writes JSON to workouts_out/
python push_workouts.py --upload   # upload + schedule in Garmin Connect
python push_workouts.py --remove   # delete everything named "<PREFIX> ..."
```

## Running it permanently

The bot uses long polling, so it needs no public URL – a Raspberry Pi, a small VPS or an always-on
machine is enough. Example systemd unit:

```ini
[Unit]
Description=ButWhyGarmin Telegram bot
After=network-online.target

[Service]
WorkingDirectory=/opt/ButWhyGarmin
ExecStart=/opt/ButWhyGarmin/.venv/bin/python main.py
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Development

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check .
pytest
```

Tests cover the database layer, the context building / fallback logic and the Garmin payload parsing –
none of them need network access or credentials. Issues and pull requests are welcome.

## License

[MIT](LICENSE)
