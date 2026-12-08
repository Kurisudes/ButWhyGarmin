# Maintainability Requirements & Engineering Standards

This document defines the maintainability requirements for **ButWhyGarmin**. All new features, bug fixes, and pull requests should follow these standards so the project stays small, reliable, device-agnostic, and easy to understand as it grows.

---

## 1. Repository & Package Layout

- **Source code lives under `src/butwhygarmin/`.** Do not add new `.py` modules to the repository root.
- **Documentation lives under `docs/`** (with `README.md` kept at the repository root as the user-facing entry point).
- **Tests live under `tests/`** and mirror module boundaries (`test_<module>.py`).
- **Runtime data stays at the working directory root and git-ignored:** `.env`, `*.db`, `*.log`, `garmin_export/`, `workouts_out/` must never be committed or written inside `src/`.
- **Single responsibility per module:**
  - Storage & migrations → `db_setup.py`
  - Secrets & Keychain → `secrets_store.py`
  - Garmin API ingestion → `garmin_sync.py`
  - Athlete, chat & trace memory → `memory_store.py`
  - Daily diary & habit tracking → `journal_store.py`
  - Smart reminders & scheduling → `reminder_store.py`
  - Shared domain tools & MCP → `tools.py`, `mcp_server.py`
  - Proactive triggers & guardrails → `proactive_coach.py`
  - LLM context & failover → `llm_engine.py`
  - Telegram formatting → `telegram_format.py`
  - Telegram transport & handlers → `main.py`
  - Local web server & frontend → `web_dashboard.py` + `web/`
- **No circular imports.** Dependency flow must stay strictly layered: `db_setup` / `secrets_store` → `memory_store` / `journal_store` / `reminder_store` / `garmin_sync` → `tools` → `llm_engine` / `mcp_server` → `proactive_coach` → `main` / `web_dashboard`.

---

## 2. Code Quality & Static Analysis

- **Python version:** Target Python **3.12+**.
- **Linting:** `ruff check .` must pass with **zero warnings or errors** (`select = ["E", "F", "I", "B", "UP"]`, line length 110).
- **Type annotations:** Add clear type hints on all new public functions and return types (`str | None`, `list[dict]`, etc.).
- **Explicit error handling:** Never use silent bare `except:`. Catch specific exceptions, log context via `logging`, and return actionable user-facing errors without leaking secrets or stack traces into chat replies.
- **Minimal dependencies:** Prefer the Python standard library (e.g., `sqlite3`, `http.server`, `html`) and zero-CDN frontend assets unless a third-party dependency solves a substantial, well-scoped problem.

---

## 3. Database & Schema Evolution

- **Single connection gateway:** All SQLite reads and writes must go through `db_setup.get_connection(db_path)` so `row_factory`, foreign keys, commit, and rollback behavior stay uniform.
- **Backwards-compatible migrations:** Every new column added to an existing table must be added both to `SCHEMA` and to the corresponding `_NEW_*_COLUMNS` migration dict in `db_setup.py`. Existing user databases must upgrade cleanly on startup with zero manual SQL steps.
- **Idempotency:** `db_setup.init_db()` and all sync upserts (`INSERT ... ON CONFLICT DO UPDATE`) must be safe to re-run repeatedly.
- **Bounded growth:** Rolling tables (such as `chat_history`) must enforce retention limits (per-session message caps and age cutoffs) so the database and LLM prompts cannot grow unboundedly.

---

## 4. Device-Agnostic Garmin Integration

- **Never hardcode watch model names** (e.g., `"Forerunner 165"` vs. `"Forerunner 965"`) to gate features or UI elements.
- **Drive behavior from `device_profile` capabilities:** Read Garmin's official `*Capable` flags, OR-merge across active devices for multi-device users, and fail open (`True`) when `device_profile` is absent.
- **Defensive parsing:** `python-garminconnect` wraps an unofficial API. Every extractor must tolerate missing keys, `None`, empty lists, and Garmin's `-1`/`-2` sentinel values — storing `NULL` on failure rather than aborting the sync.
- **Verified payload fields only:** Never guess Garmin JSON keys or undocumented PR `type_id` meanings. Confirm fields against real payloads (or `export_garmin.py`) and preserve unknown IDs raw.
- **Timezone accuracy:** Always compute intraday local times from Garmin's payload offset (`startTimestampLocal - startTimestampGMT`) rather than assuming the host machine's timezone.

---

## 5. LLM Prompting, Formatting & Memory

- **Strict grounding (no hallucinations):** System prompts must forbid inventing or estimating missing metrics. If information needed to answer a question is missing, the model must state briefly what is missing.
- **Concise, direct output:** Prompts must avoid injecting repetitive boilerplate (such as repeating the user's watch model or unsupported features on every question). Answer only what the athlete asked.
- **Resilient failover:** Keep `ask_llm()` as the single gateway to the LLM provider with bounded per-model timeouts (`attempts=1`) and automatic failover across `GEMINI_FALLBACK_MODELS` on transient HTTP errors (`404`/`429`/`5xx`) and transport/read timeouts.
- **Clean Telegram rendering:** Always send LLM output through `telegram_format.render_telegram_chunks()` using `ParseMode.HTML` so headings, bold, inline code, and `•` bullets render cleanly without raw `**` or `###` artifacts. Never split chunks inside an HTML tag.
- **Transparent, user-controlled memory:** Long-term athlete facts (`athlete_memory`) and short-term conversation turns (`chat_history`) must remain local in SQLite, fully inspectable (`/memory` or dashboard **Coach Memory** / **Gemini Context**), and deletable (`/forget`, `/clear`). Never persist error replies into conversation history.

---

## 6. Security & Privacy

- **No plaintext secrets required in `.env`:** All credentials must resolve via `secrets_store.get_secret()` (environment variable precedence for servers/CI, OS Keychain via `keyring` for local machines).
- **Passwordless Garmin resumption:** Never require `GARMIN_EMAIL`/`GARMIN_PASSWORD` when valid cached OAuth tokens exist in `GARMIN_TOKEN_STORE` (`0700`/`0600`).
- **Localhost web hardening:** `web_dashboard.py` must default to `127.0.0.1`, restrict static serving to an explicit file allowlist, enforce same-origin checks on all `POST`/`DELETE` routes, and render dynamic/LLM text in `web/app.js` using safe DOM APIs (`textContent`) with zero raw `innerHTML`.
- **Bot access control:** Keep the `TELEGRAM_ALLOWED_CHAT_IDS` allowlist check on every Telegram command and message handler, and warn loudly at startup if empty.

---

## 7. Testing & Pull Request Checklist

- **100% offline test suite:** Every test in `tests/` must run fast and deterministically with **no network access, no real Garmin/Telegram/Gemini credentials, and no writes to the user's OS Keychain or real `garmin_data.db`**.
- **Required test coverage for changes:**
  - New DB tables/columns → test creation & migration from an older schema in `tests/test_db_setup.py`.
  - New Garmin extractors or capability flags → test with realistic payloads & missing-field edge cases in `tests/test_garmin_sync.py`.
  - Prompt/context/failover changes → test in `tests/test_llm_engine.py`.
  - Formatting changes → test HTML escaping, bullets, headings, code blocks, and chunk balancing in `tests/test_telegram_format.py`.
  - Memory or web API changes → test in `tests/test_memory_store.py` / `tests/test_web_dashboard.py`.
- **Before opening or updating a PR:**
  1. Run `ruff check .` (must pass with 0 issues).
  2. Run `pytest` (all tests must pass).
  3. Inspect `git status` and `git diff` to confirm no `.env`, `*.db`, `*.log`, personal IDs, or API keys are staged.
  4. Update `README.md`, `docs/ARCHITECTURE.md`, `docs/ROADMAP.md`, and `docs/MAINTAINABILITY.md` whenever phases, modules, commands, or env variables change so documentation never drifts from the codebase.
