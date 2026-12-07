"""
web_dashboard.py

Localhost-only web dashboard for ButWhyGarmin. Serves a static frontend from
src/butwhygarmin/web/ and exposes a small JSON API backed by garmin_data.db,
garmin_sync, memory_store, and llm_engine.

Run:
    python -m butwhygarmin.web_dashboard                 # http://127.0.0.1:8765
    python -m butwhygarmin.web_dashboard --port 8000     # custom port
"""

import argparse
import datetime as dt
import json
import logging
import mimetypes
import os
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from dotenv import load_dotenv

load_dotenv()

from butwhygarmin import db_setup, garmin_sync, llm_engine, memory_store

logger = logging.getLogger(__name__)

PACKAGE_DIR = Path(__file__).resolve().parent
WEB_DIR = PACKAGE_DIR / "web"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = int(os.getenv("DASHBOARD_PORT", "8765"))
MAX_BODY_BYTES = 64 * 1024
WEB_SESSION_ID = "web"

_ALLOWED_STATIC_FILES = {
    "/": "index.html",
    "/index.html": "index.html",
    "/styles.css": "styles.css",
    "/app.js": "app.js",
}


def _row_to_dict(row) -> dict | None:
    return dict(row) if row is not None else None


def get_dashboard_data(db_path: str = db_setup.DB_PATH, days: int = 30, activity_limit: int = 100) -> dict:
    """Query SQLite and return a JSON-serializable snapshot for the browser UI."""
    today = dt.date.today().isoformat()
    device = llm_engine.get_device_profile(db_path)
    effective_date = llm_engine.resolve_metrics_date(today, db_path)
    latest_row = llm_engine.get_metrics_row(effective_date, db_path) if effective_date else None

    with db_setup.get_connection(db_path) as conn:
        daily_rows = conn.execute(
            "SELECT * FROM daily_metrics ORDER BY date DESC LIMIT ?",
            (days,),
        ).fetchall()
        activity_rows = conn.execute(
            "SELECT * FROM activities ORDER BY date DESC, activity_id DESC LIMIT ?",
            (activity_limit,),
        ).fetchall()
        race_row = conn.execute(
            "SELECT * FROM race_predictions ORDER BY date DESC LIMIT 1"
        ).fetchone()
        pr_rows = conn.execute(
            "SELECT * FROM personal_records ORDER BY type_id ASC, pr_date DESC"
        ).fetchall()
        event_rows = conn.execute(
            "SELECT * FROM events ORDER BY date ASC"
        ).fetchall()

    # Reverse daily_metrics so charts plot oldest -> newest left-to-right.
    daily_series = [dict(r) for r in reversed(daily_rows)]

    race_predictions = None
    if race_row is not None:
        race_predictions = {
            "date": race_row["date"],
            "time_5k_sec": race_row["time_5k_sec"],
            "time_5k": llm_engine._format_seconds(race_row["time_5k_sec"]),
            "time_10k_sec": race_row["time_10k_sec"],
            "time_10k": llm_engine._format_seconds(race_row["time_10k_sec"]),
            "time_half_marathon_sec": race_row["time_half_marathon_sec"],
            "time_half_marathon": llm_engine._format_seconds(race_row["time_half_marathon_sec"]),
            "time_marathon_sec": race_row["time_marathon_sec"],
            "time_marathon": llm_engine._format_seconds(race_row["time_marathon_sec"]),
        }

    personal_records = []
    for pr in pr_rows:
        type_id = pr["type_id"]
        is_known = type_id in garmin_sync.PR_TYPE_LABELS
        label = garmin_sync.PR_TYPE_LABELS.get(type_id, f"Record type #{type_id}")
        raw_val = pr["value"]
        formatted = (
            llm_engine._format_seconds(raw_val)
            if is_known
            else (f"{round(raw_val, 2)}" if raw_val is not None else "N/A")
        )
        personal_records.append(
            {
                "id": pr["id"],
                "type_id": type_id,
                "label": label,
                "is_labeled": is_known,
                "activity_name": pr["activity_name"],
                "activity_type": pr["activity_type"],
                "value": raw_val,
                "formatted_value": formatted,
                "pr_date": pr["pr_date"],
            }
        )

    events = []
    for ev in event_rows:
        item = dict(ev)
        item["is_upcoming"] = bool(item.get("date") and item["date"] >= today)
        events.append(item)

    return {
        "generated_at": dt.datetime.now().isoformat(timespec="seconds"),
        "today": today,
        "device": device,
        "effective_date": effective_date,
        "latest_metrics": _row_to_dict(latest_row),
        "daily_metrics": daily_series,
        "activities": [dict(a) for a in activity_rows],
        "race_predictions": race_predictions,
        "personal_records": personal_records,
        "events": events,
    }


def _is_allowed_local_origin(origin: str | None) -> bool:
    """Reject cross-origin write requests so untrusted sites cannot hit local endpoints."""
    if not origin:
        return True
    parsed = urlparse(origin)
    return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost", "::1")


def create_server(
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    db_path: str = db_setup.DB_PATH,
    web_dir: Path = WEB_DIR,
) -> ThreadingHTTPServer:
    """Create and configure a ThreadingHTTPServer bound to host:port."""
    db_setup.init_db(db_path)

    class DashboardHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args) -> None:
            logger.info("%s - %s", self.address_string(), fmt % args)

        def _send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, filename: str) -> None:
            file_path = web_dir / filename
            if not file_path.is_file():
                self._send_json({"error": "Asset not found"}, HTTPStatus.NOT_FOUND)
                return
            data = file_path.read_bytes()
            mime, _ = mimetypes.guess_type(str(file_path))
            content_type = f"{mime or 'application/octet-stream'}; charset=utf-8"
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict:
            length = int(self.headers.get("Content-Length", "0") or "0")
            if length > MAX_BODY_BYTES:
                raise ValueError("Request body too large.")
            if length == 0:
                return {}
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("JSON body must be an object.")
            return data

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path

            if path in _ALLOWED_STATIC_FILES:
                self._send_static(_ALLOWED_STATIC_FILES[path])
                return

            if path == "/api/dashboard":
                params = parse_qs(parsed.query)
                try:
                    days = max(1, min(365, int(params.get("days", ["30"])[0])))
                    limit = max(1, min(500, int(params.get("activities", ["100"])[0])))
                except ValueError:
                    self._send_json({"error": "Invalid query parameter."}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(get_dashboard_data(db_path=db_path, days=days, activity_limit=limit))
                return

            if path == "/api/context":
                params = parse_qs(parsed.query)
                mode = params.get("mode", ["full"])[0]
                today = dt.date.today().isoformat()
                if mode == "daily":
                    text = llm_engine.build_daily_context(today, db_path=db_path)
                else:
                    text = llm_engine.build_full_context(db_path=db_path)
                self._send_json({"mode": mode, "context": text})
                return

            if path == "/api/memories":
                items = memory_store.list_memories(db_path=db_path)
                history = memory_store.list_recent_history_all(limit=24, db_path=db_path)
                self._send_json(
                    {
                        "memories": items,
                        "history": history,
                        "history_turns": len(history) // 2,
                    }
                )
                return

            if path == "/api/traces":
                params = parse_qs(parsed.query)
                try:
                    limit = max(1, min(100, int(params.get("limit", ["25"])[0])))
                except ValueError:
                    self._send_json({"error": "Invalid limit parameter."}, HTTPStatus.BAD_REQUEST)
                    return
                traces = memory_store.list_agent_traces(limit=limit, db_path=db_path)
                self._send_json({"traces": traces})
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            if not _is_allowed_local_origin(self.headers.get("Origin")):
                self._send_json({"error": "Cross-origin requests are not allowed."}, HTTPStatus.FORBIDDEN)
                return

            path = urlparse(self.path).path

            if path == "/api/sync":
                try:
                    summary = garmin_sync.run_full_sync(db_path=db_path)
                except garmin_sync.GarminSyncError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
                    return
                except Exception as exc:
                    logger.exception("Unexpected error during web sync")
                    self._send_json({"error": f"Sync failed: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return
                self._send_json(
                    {
                        "ok": True,
                        "new_activities": summary["new_activities"],
                        "backfilled_days": summary.get("backfilled_days", []),
                        "personal_records": summary.get("personal_records", 0),
                        "events": summary.get("events", 0),
                    }
                )
                return

            if path == "/api/memories":
                try:
                    body = self._read_json_body()
                    fact = (body.get("fact") or "").strip()
                    mem_id = memory_store.add_memory(fact, db_path=db_path)
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "id": mem_id, "fact": fact}, HTTPStatus.CREATED)
                return

            if path == "/api/history/clear":
                try:
                    body = self._read_json_body()
                except (ValueError, json.JSONDecodeError):
                    body = {}
                scope = body.get("scope", "web")
                target = None if scope == "all" else WEB_SESSION_ID
                removed = memory_store.clear_history(target, db_path=db_path)
                self._send_json({"ok": True, "removed_turns": removed // 2})
                return

            if path == "/api/ask":
                try:
                    body = self._read_json_body()
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return

                action = (body.get("action") or "ask").strip().lower()
                today = dt.date.today().isoformat()
                try:
                    if action == "dsw":
                        answer = llm_engine.explain_dsw(
                            today, db_path=db_path, session_id=WEB_SESSION_ID
                        )
                    elif action == "swap":
                        activity = (body.get("activity") or "").strip()
                        if not activity:
                            self._send_json(
                                {"error": "Please specify an activity to swap to (e.g. cycling)."},
                                HTTPStatus.BAD_REQUEST,
                            )
                            return
                        answer = llm_engine.swap_workout(
                            activity, today, db_path=db_path, session_id=WEB_SESSION_ID
                        )
                    elif action == "ask":
                        question = (body.get("question") or "").strip()
                        if not question:
                            self._send_json(
                                {"error": "Please enter a question."},
                                HTTPStatus.BAD_REQUEST,
                            )
                            return
                        answer = llm_engine.answer_question(
                            question, db_path=db_path, session_id=WEB_SESSION_ID
                        )
                    else:
                        self._send_json({"error": f"Unknown action: {action}"}, HTTPStatus.BAD_REQUEST)
                        return
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                except Exception as exc:
                    logger.exception("Gemini request failed in web dashboard")
                    self._send_json({"error": f"Gemini error: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
                    return

                self._send_json({"ok": True, "action": action, "answer": answer})
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_PUT(self) -> None:  # noqa: N802
            if not _is_allowed_local_origin(self.headers.get("Origin")):
                self._send_json({"error": "Cross-origin requests are not allowed."}, HTTPStatus.FORBIDDEN)
                return

            path = urlparse(self.path).path
            if path.startswith("/api/memories/"):
                raw_id = path.removeprefix("/api/memories/").strip("/")
                try:
                    mem_id = int(raw_id)
                except ValueError:
                    self._send_json({"error": "Invalid memory ID."}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    body = self._read_json_body()
                    fact = (body.get("fact") or "").strip()
                    updated = memory_store.update_memory(mem_id, fact, db_path=db_path)
                except (ValueError, json.JSONDecodeError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                    return
                if not updated:
                    self._send_json({"error": "Memory not found."}, HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"ok": True, "id": mem_id, "fact": fact})
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

        def do_DELETE(self) -> None:  # noqa: N802
            if not _is_allowed_local_origin(self.headers.get("Origin")):
                self._send_json({"error": "Cross-origin requests are not allowed."}, HTTPStatus.FORBIDDEN)
                return

            path = urlparse(self.path).path
            if path.startswith("/api/memories/"):
                raw_id = path.removeprefix("/api/memories/").strip("/")
                try:
                    mem_id = int(raw_id)
                except ValueError:
                    self._send_json({"error": "Invalid memory ID."}, HTTPStatus.BAD_REQUEST)
                    return
                deleted = memory_store.delete_memory(mem_id, db_path=db_path)
                if not deleted:
                    self._send_json({"error": "Memory not found."}, HTTPStatus.NOT_FOUND)
                    return
                self._send_json({"ok": True, "id": mem_id})
                return

            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)

    return ThreadingHTTPServer((host, port), DashboardHandler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the local ButWhyGarmin web dashboard.")
    parser.add_argument(
        "--host",
        default=DEFAULT_HOST,
        help=f"Bind address (default: {DEFAULT_HOST} -- localhost only)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"Port to listen on (default: {DEFAULT_PORT})",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    server = create_server(host=args.host, port=args.port)
    url = f"http://{args.host}:{args.port}"
    logger.info("ButWhyGarmin dashboard running at %s (Ctrl+C to stop)", url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down dashboard...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
