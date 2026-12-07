"""
garmin_sync.py

Ingestion module: authenticates against Garmin Connect, inspects the user's
registered Garmin watch capabilities (`device_profile`), and performs a
capability-aware delta sync into the local SQLite database.

  * Device profile & capabilities are synced from Garmin's own
    `get_primary_training_device()` capability matrix, so unsupported
    endpoints (e.g. Training Readiness / Acute Load on a Forerunner 165)
    are skipped automatically without hardcoding watch models.
  * Activities are synced by walking the activity feed newest-first and
    stopping as soon as an already-enriched activity_id is seen.
  * Daily wellness metrics capture both summary and high-signal intraday
    aggregates (peak HR & peak stress clock times, sleep duration & stages,
    overnight HRV ms, Body Battery high/low, calories, VO2 Max, etc.).

All Garmin field extraction is defensive: python-garminconnect wraps an
unofficial, undocumented API, and Garmin is free to reshape any response
at any time. A failure to parse one metric logs a warning and stores NULL
for that field rather than aborting the whole sync.
"""

import datetime as dt
import logging
import os

from garminconnect import Garmin

try:
    from garminconnect import (
        GarminConnectAuthenticationError,
        GarminConnectConnectionError,
        GarminConnectTooManyRequestsError,
    )
except ImportError:  # pragma: no cover - defensive import for older/newer versions
    GarminConnectAuthenticationError = GarminConnectConnectionError = (
        GarminConnectTooManyRequestsError
    ) = Exception

from butwhygarmin import secrets_store
from butwhygarmin.db_setup import DB_PATH, get_connection, init_db

logger = logging.getLogger(__name__)

TOKEN_STORE = os.path.expanduser(os.getenv("GARMIN_TOKEN_STORE", "~/.garminconnect"))
BATCH_SIZE = 25
# Safety cap on activities pulled in a single run so an empty database
# (first-ever sync) can't turn into an unbounded loop against Garmin's API.
MAX_ACTIVITIES_PER_SYNC = 500
# How many recent days to check for missing daily_metrics on every sync.
BACKFILL_DAYS = 7

# Used to decide "does this day have real data" (skip re-fetching /
# fall back to an earlier day). Deliberately excludes steps_goal and
# intensity_minutes_weekly_goal: those are static weekly targets from the
# user's Garmin settings, populated even on a day with zero actual
# measurements -- including them would make an all-empty day look synced.
_METRIC_COLUMNS = (
    "rhr",
    "hrv_status",
    "hrv_last_night_avg",
    "sleep_score",
    "sleep_duration_mins",
    "training_readiness",
    "acute_load",
    "dsw_prompt",
    "body_battery_charged",
    "body_battery_drained",
    "body_battery_highest",
    "stress_avg",
    "stress_max",
    "steps",
    "intensity_minutes_weekly",
    "hr_max",
    "calories_active",
)

# Maps Garmin's RegisteredDevices capability flag names -> device_profile columns.
_DEVICE_CAPABILITY_MAP = {
    "training_readiness_capable": "trainingReadinessCapable",
    "training_status_capable": "trainingStatusCapable",
    "acute_load_capable": "acuteTrainingLoadCapable",
    "hrv_status_capable": "hrvStatusCapable",
    "sleep_score_capable": "sleepScoreCapable",
    "body_battery_capable": "bodyBatteryCapable",
    "stress_capable": "allDayStressCapable",
    "vo2max_run_capable": "vo2MaxRunCapable",
    "vo2max_bike_capable": "vo2MaxBikeCapable",
    "race_predictions_capable": "racePredictionsRunCapable",
    "respiration_capable": "respirationCapable",
    "pulse_ox_capable": "pulseOxSleepCapable",
}


class GarminSyncError(Exception):
    """Raised for any unrecoverable failure talking to Garmin Connect."""


def _prompt_mfa() -> str:
    code = os.getenv("GARMIN_MFA_CODE")
    if code:
        return code
    return input("Enter Garmin Connect MFA code: ")


def _resolve_token_store() -> str:
    return os.path.expanduser(os.getenv("GARMIN_TOKEN_STORE") or TOKEN_STORE)


def get_client() -> Garmin:
    """Authenticate against Garmin Connect, resuming a cached session if possible."""
    email = secrets_store.get_secret("GARMIN_EMAIL")
    password = secrets_store.get_secret("GARMIN_PASSWORD")
    token_store = _resolve_token_store()

    client = Garmin(email=email, password=password, prompt_mfa=_prompt_mfa)
    try:
        # login() tries to resume tokens from token_store first without needing
        # email/password; only falls back to a full credential (+ MFA) login if
        # cached tokens are missing or rejected.
        client.login(token_store)
    except (GarminConnectAuthenticationError, GarminConnectConnectionError) as exc:
        if not email or not password:
            raise GarminSyncError(
                "Garmin Connect session is missing or expired and no credentials are stored. "
                "Run `python secrets_store.py garmin-login` to authenticate interactively."
            ) from exc
        raise GarminSyncError(f"Garmin Connect login failed: {exc}") from exc
    return client


def _safe_fetch(fn, *args, label: str):
    try:
        return fn(*args)
    except Exception:
        logger.exception("Failed to fetch %s from Garmin Connect", label)
        return None


def _supports(device: dict | None, capability: str) -> bool:
    """
    True if the user's device supports `capability`. Fails open (True) when
    no device profile has been synced yet or the flag is unknown, so callers
    remain backwards-compatible.
    """
    if not device:
        return True
    flag = device.get(capability)
    if flag is None:
        return True
    return bool(flag)


# --------------------------------------------------------------------------
# Device profile & capabilities
# --------------------------------------------------------------------------


def _parse_device_profile(primary_payload: dict | None) -> dict | None:
    """
    Parse Garmin's `get_primary_training_device()` payload into a normalized
    primary device + merged capability dict.

    When an account has multiple active devices (e.g., a Forerunner watch plus
    an Edge bike computer), the display name comes from the primary training or
    wearable device while capability flags are OR-merged across active devices.
    """
    if not isinstance(primary_payload, dict):
        return None

    registered = [
        d for d in (primary_payload.get("RegisteredDevices") or []) if isinstance(d, dict)
    ]
    if not registered:
        return None

    active = [
        d for d in registered if (d.get("deviceStatus") or "active").lower() == "active"
    ] or registered

    primary_id = (primary_payload.get("PrimaryTrainingDevice") or {}).get("deviceId")
    if primary_id is None:
        for w in (primary_payload.get("WearableDevices") or {}).get("deviceWeights") or []:
            if isinstance(w, dict) and w.get("primaryWearableDevice"):
                primary_id = w.get("deviceId")
                break

    primary = next((d for d in active if d.get("deviceId") == primary_id), active[0])

    caps: dict[str, int | None] = {}
    for col, garmin_key in _DEVICE_CAPABILITY_MAP.items():
        vals = [d.get(garmin_key) for d in active if garmin_key in d and d.get(garmin_key) is not None]
        if vals:
            caps[col] = 1 if any(bool(v) for v in vals) else 0
        else:
            caps[col] = None

    return {
        "device_id": primary.get("deviceId") or 0,
        "display_name": (
            primary.get("productDisplayName")
            or primary.get("displayName")
            or primary.get("deviceTypeSimpleName")
            or "Garmin Device"
        ),
        "application_key": primary.get("applicationKey"),
        "is_primary": 1,
        **caps,
        "updated_at": dt.datetime.now().isoformat(timespec="seconds"),
    }


def sync_device_profile(client: Garmin, db_path: str = DB_PATH) -> dict | None:
    """Fetch and store the user's primary Garmin watch and its capability flags."""
    payload = _safe_fetch(client.get_primary_training_device, label="primary training device")
    profile = _parse_device_profile(payload)
    if not profile:
        return None

    with get_connection(db_path) as conn:
        conn.execute("UPDATE device_profile SET is_primary = 0")
        conn.execute(
            """
            INSERT INTO device_profile (
                device_id, display_name, application_key, is_primary,
                training_readiness_capable, training_status_capable, acute_load_capable,
                hrv_status_capable, sleep_score_capable, body_battery_capable,
                stress_capable, vo2max_run_capable, vo2max_bike_capable,
                race_predictions_capable, respiration_capable, pulse_ox_capable,
                updated_at
            )
            VALUES (
                :device_id, :display_name, :application_key, :is_primary,
                :training_readiness_capable, :training_status_capable, :acute_load_capable,
                :hrv_status_capable, :sleep_score_capable, :body_battery_capable,
                :stress_capable, :vo2max_run_capable, :vo2max_bike_capable,
                :race_predictions_capable, :respiration_capable, :pulse_ox_capable,
                :updated_at
            )
            ON CONFLICT(device_id) DO UPDATE SET
                display_name=excluded.display_name,
                application_key=excluded.application_key,
                is_primary=excluded.is_primary,
                training_readiness_capable=excluded.training_readiness_capable,
                training_status_capable=excluded.training_status_capable,
                acute_load_capable=excluded.acute_load_capable,
                hrv_status_capable=excluded.hrv_status_capable,
                sleep_score_capable=excluded.sleep_score_capable,
                body_battery_capable=excluded.body_battery_capable,
                stress_capable=excluded.stress_capable,
                vo2max_run_capable=excluded.vo2max_run_capable,
                vo2max_bike_capable=excluded.vo2max_bike_capable,
                race_predictions_capable=excluded.race_predictions_capable,
                respiration_capable=excluded.respiration_capable,
                pulse_ox_capable=excluded.pulse_ox_capable,
                updated_at=excluded.updated_at
            """,
            profile,
        )

    logger.info(
        "Device profile synced: %s (readiness=%s, acute_load=%s, hrv=%s, vo2max_run=%s)",
        profile["display_name"],
        bool(profile["training_readiness_capable"]),
        bool(profile["acute_load_capable"]),
        bool(profile["hrv_status_capable"]),
        bool(profile["vo2max_run_capable"]),
    )
    return profile


# --------------------------------------------------------------------------
# Activities
# --------------------------------------------------------------------------


def _get_known_activity_ids(db_path: str) -> tuple[set[int], bool]:
    """Return (set of known activity_ids, whether any existing rows lack enrichment)."""
    with get_connection(db_path) as conn:
        rows = conn.execute("SELECT activity_id, name FROM activities").fetchall()
    known = {row["activity_id"] for row in rows}
    needs_enrichment = any(row["name"] is None for row in rows)
    return known, needs_enrichment


def _round_int(val) -> int | None:
    return int(round(val)) if val is not None else None


def _extract_activity_row(activity: dict) -> tuple:
    activity_id = activity.get("activityId")
    start_time_local = activity.get("startTimeLocal") or ""
    parts = start_time_local.split(" ")
    date = parts[0] if parts and parts[0] else None
    start_hhmm = parts[1][:5] if len(parts) > 1 and len(parts[1]) >= 5 else None

    activity_type = (activity.get("activityType") or {}).get("typeKey")
    duration_seconds = activity.get("duration")
    duration_mins = round(duration_seconds / 60.0, 2) if duration_seconds is not None else None
    aerobic_te = activity.get("aerobicTrainingEffect")
    anaerobic_te = activity.get("anaerobicTrainingEffect")

    name = activity.get("activityName")
    distance_m = activity.get("distance")
    distance_km = round(distance_m / 1000.0, 2) if distance_m is not None else None
    avg_hr = _round_int(activity.get("averageHR"))
    max_hr = _round_int(activity.get("maxHR"))
    calories = _round_int(activity.get("calories"))
    elevation_raw = activity.get("elevationGain")
    elevation_gain_m = round(elevation_raw, 1) if elevation_raw is not None else None
    load_raw = activity.get("activityTrainingLoad")
    training_load = round(load_raw, 1) if load_raw is not None else None

    return (
        activity_id,
        date,
        activity_type,
        duration_mins,
        aerobic_te,
        anaerobic_te,
        name,
        start_hhmm,
        distance_km,
        avg_hr,
        max_hr,
        calories,
        elevation_gain_m,
        training_load,
    )


def sync_activities(client: Garmin, db_path: str = DB_PATH) -> int:
    """
    Pull new activities newest-first, stopping at the first already-known
    activity (unless older rows need one-time enrichment for newly added
    columns). Returns the count of genuinely new rows inserted.
    """
    known_ids, needs_enrichment = _get_known_activity_ids(db_path)
    logger.info(
        "Activity delta sync starting. Known=%d, needs_enrichment=%s",
        len(known_ids),
        needs_enrichment,
    )

    upsert_rows = []
    new_count = 0
    start = 0
    found_existing = False

    while not found_existing and start < MAX_ACTIVITIES_PER_SYNC:
        try:
            batch = client.get_activities(start, BATCH_SIZE)
        except GarminConnectTooManyRequestsError as exc:
            logger.warning("Rate limited while paging activities: %s", exc)
            break
        if not batch:
            break

        for activity in batch:
            activity_id = activity.get("activityId")
            if activity_id is None:
                continue
            is_known = activity_id in known_ids
            if is_known and not needs_enrichment:
                found_existing = True
                break
            upsert_rows.append(_extract_activity_row(activity))
            if not is_known:
                new_count += 1

        if needs_enrichment and len(batch) < BATCH_SIZE:
            break
        start += BATCH_SIZE

    if upsert_rows:
        with get_connection(db_path) as conn:
            conn.executemany(
                """
                INSERT INTO activities (
                    activity_id, date, type, duration_mins, aerobic_te, anaerobic_te,
                    name, start_time, distance_km, avg_hr, max_hr, calories,
                    elevation_gain_m, training_load
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(activity_id) DO UPDATE SET
                    date=excluded.date,
                    type=excluded.type,
                    duration_mins=excluded.duration_mins,
                    aerobic_te=excluded.aerobic_te,
                    anaerobic_te=excluded.anaerobic_te,
                    name=excluded.name,
                    start_time=excluded.start_time,
                    distance_km=excluded.distance_km,
                    avg_hr=excluded.avg_hr,
                    max_hr=excluded.max_hr,
                    calories=excluded.calories,
                    elevation_gain_m=excluded.elevation_gain_m,
                    training_load=excluded.training_load
                """,
                upsert_rows,
            )

    logger.info(
        "Activity delta sync complete: %d new activities stored (%d total upserted).",
        new_count,
        len(upsert_rows),
    )
    return new_count


# --------------------------------------------------------------------------
# Daily wellness metrics & intraday peak helpers
# --------------------------------------------------------------------------


def _none_if_negative(value):
    """
    Garmin uses -1/-2 sentinels for "not measured" on some fields (a
    well-documented quirk, most commonly seen on stress). Treat those as
    missing rather than storing a nonsensical negative reading.
    """
    return value if (value is None or value >= 0) else None


def _seconds_to_mins(seconds) -> int | None:
    if seconds is None or seconds < 0:
        return None
    return int(round(seconds / 60.0))


def _tz_offset_from_payload(data: dict) -> dt.timedelta:
    """
    Compute the exact GMT -> local timedelta embedded in Garmin's intraday
    payloads (`startTimestampLocal` - `startTimestampGMT`), avoiding reliance
    on the host machine's timezone.
    """
    gmt_str = data.get("startTimestampGMT")
    local_str = data.get("startTimestampLocal")
    if isinstance(gmt_str, str) and isinstance(local_str, str):
        try:
            t_gmt = dt.datetime.fromisoformat(gmt_str.replace("Z", ""))
            t_local = dt.datetime.fromisoformat(local_str.replace("Z", ""))
            return t_local - t_gmt
        except ValueError:
            pass
    return dt.timedelta(0)


def _epoch_ms_to_hhmm(ts_ms, offset: dt.timedelta = dt.timedelta(0)) -> str | None:
    if ts_ms is None:
        return None
    try:
        local_dt = dt.datetime.fromtimestamp(ts_ms / 1000.0, tz=dt.UTC) + offset
        return local_dt.strftime("%H:%M")
    except (OSError, OverflowError, TypeError, ValueError):
        return None


def _extract_peak_from_series(series, offset: dt.timedelta) -> tuple[int | None, str | None]:
    """
    Given a Garmin intraday array of `[epoch_ms_utc, value]` pairs, return
    `(max_value, local_HH_MM)` ignoring None and negative sentinel values.
    """
    if not isinstance(series, list):
        return None, None
    best_val = None
    best_ts = None
    for item in series:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        ts_ms, val = item[0], item[1]
        if val is None or val < 0:
            continue
        if best_val is None or val > best_val:
            best_val = int(round(val))
            best_ts = ts_ms
    if best_val is None:
        return None, None
    return best_val, _epoch_ms_to_hhmm(best_ts, offset)


def _extract_heart_rate_fields(data: dict | None) -> dict:
    if not isinstance(data, dict):
        return {"rhr": None, "hr_min": None, "hr_max": None, "hr_max_time": None}
    offset = _tz_offset_from_payload(data)
    series_max, series_max_time = _extract_peak_from_series(data.get("heartRateValues"), offset)
    return {
        "rhr": _none_if_negative(data.get("restingHeartRate")),
        "hr_min": _none_if_negative(data.get("minHeartRate")),
        "hr_max": _none_if_negative(data.get("maxHeartRate")) or series_max,
        "hr_max_time": series_max_time,
    }


def _extract_hrv_fields(data: dict | None) -> dict:
    if not isinstance(data, dict):
        return {
            "hrv_status": None,
            "hrv_last_night_avg": None,
            "hrv_weekly_avg": None,
            "hrv_feedback": None,
        }
    summary = data.get("hrvSummary") or {}
    return {
        "hrv_status": summary.get("status"),
        "hrv_last_night_avg": _round_int(summary.get("lastNightAvg")),
        "hrv_weekly_avg": _round_int(summary.get("weeklyAvg")),
        "hrv_feedback": summary.get("feedbackPhrase"),
    }


def _extract_sleep_fields(data: dict | None) -> dict:
    if not isinstance(data, dict):
        return {
            "sleep_score": None,
            "sleep_duration_mins": None,
            "sleep_deep_mins": None,
            "sleep_light_mins": None,
            "sleep_rem_mins": None,
            "sleep_awake_mins": None,
            "sleep_start_local": None,
            "sleep_end_local": None,
            "sleep_overnight_hrv": None,
            "sleep_respiration": None,
            "sleep_spo2": None,
        }
    daily = data.get("dailySleepDTO") or {}
    overall = (daily.get("sleepScores") or {}).get("overall") or {}
    # sleepStartTimestampLocal / sleepEndTimestampLocal are already shifted to
    # local wall-clock epoch ms by Garmin, so render them with zero extra offset.
    return {
        "sleep_score": overall.get("value"),
        "sleep_duration_mins": _seconds_to_mins(daily.get("sleepTimeSeconds")),
        "sleep_deep_mins": _seconds_to_mins(daily.get("deepSleepSeconds")),
        "sleep_light_mins": _seconds_to_mins(daily.get("lightSleepSeconds")),
        "sleep_rem_mins": _seconds_to_mins(daily.get("remSleepSeconds")),
        "sleep_awake_mins": _seconds_to_mins(daily.get("awakeSleepSeconds")),
        "sleep_start_local": _epoch_ms_to_hhmm(daily.get("sleepStartTimestampLocal")),
        "sleep_end_local": _epoch_ms_to_hhmm(daily.get("sleepEndTimestampLocal")),
        "sleep_overnight_hrv": _round_int(data.get("avgOvernightHrv")),
        "sleep_respiration": daily.get("averageRespirationValue"),
        "sleep_spo2": daily.get("averageSpO2Value"),
    }


def _extract_stress_fields(data: dict | None) -> dict:
    if not isinstance(data, dict):
        return {"stress_avg": None, "stress_max": None, "stress_max_time": None}
    offset = _tz_offset_from_payload(data)
    series_max, series_max_time = _extract_peak_from_series(data.get("stressValuesArray"), offset)
    return {
        "stress_avg": _none_if_negative(data.get("avgStressLevel")),
        "stress_max": _none_if_negative(data.get("maxStressLevel")) or series_max,
        "stress_max_time": series_max_time,
    }


def _extract_stats_fields(data: dict | None) -> dict:
    if not isinstance(data, dict):
        return {
            "body_battery_highest": None,
            "body_battery_lowest": None,
            "calories_total": None,
            "calories_active": None,
            "floors_ascended": None,
            "respiration_avg": None,
            "spo2_avg": None,
            "stress_rest_mins": None,
            "stress_low_mins": None,
            "stress_medium_mins": None,
            "stress_high_mins": None,
            "hr_min": None,
            "hr_max": None,
        }
    floors_raw = data.get("floorsAscended")
    return {
        "body_battery_highest": _none_if_negative(data.get("bodyBatteryHighestValue")),
        "body_battery_lowest": _none_if_negative(data.get("bodyBatteryLowestValue")),
        "calories_total": _round_int(data.get("totalKilocalories")),
        "calories_active": _round_int(data.get("activeKilocalories")),
        "floors_ascended": round(floors_raw, 1) if floors_raw is not None else None,
        "respiration_avg": data.get("avgWakingRespirationValue"),
        "spo2_avg": data.get("averageSpo2"),
        "stress_rest_mins": _seconds_to_mins(data.get("restStressDuration")),
        "stress_low_mins": _seconds_to_mins(data.get("lowStressDuration")),
        "stress_medium_mins": _seconds_to_mins(data.get("mediumStressDuration")),
        "stress_high_mins": _seconds_to_mins(data.get("highStressDuration")),
        "hr_min": _none_if_negative(data.get("minHeartRate")),
        "hr_max": _none_if_negative(data.get("maxHeartRate")),
    }


def _extract_body_battery(client, date_str):
    data = _safe_fetch(client.get_body_battery, date_str, date_str, label="body battery")
    if not data or not isinstance(data, list):
        return None, None
    entry = data[0]
    return entry.get("charged"), entry.get("drained")


def _extract_steps(client, date_str):
    data = _safe_fetch(client.get_daily_steps, date_str, date_str, label="steps")
    if not data or not isinstance(data, list):
        return None, None
    entry = data[0]
    return entry.get("totalSteps"), entry.get("stepGoal")


def _extract_intensity_minutes(client, date_str):
    data = _safe_fetch(client.get_intensity_minutes_data, date_str, label="intensity minutes")
    if not data:
        return None, None
    return data.get("weeklyTotal"), data.get("weekGoal")


def _extract_vo2max_latest(client) -> tuple[str | None, float | None]:
    """Fetch Garmin's latest running VO2 Max value and the calendarDate it was computed on."""
    data = _safe_fetch(client.get_max_metrics_latest, label="latest VO2 Max")
    if not isinstance(data, dict):
        return None, None
    generic = data.get("generic") or {}
    val = generic.get("vo2MaxPreciseValue") or generic.get("vo2MaxValue")
    if val is None:
        return None, None
    return generic.get("calendarDate"), round(float(val), 1)


def _extract_readiness_fields(readiness_data):
    """
    Pull training readiness score, acute training load, AND a readiness
    "why" summary out of a single get_training_readiness() call.

    Returns (score, acute_load, readiness_summary), each None if the day
    has no reading yet or the watch does not support Training Readiness.
    """
    if not isinstance(readiness_data, list) or not readiness_data:
        return None, None, None

    latest = readiness_data[0]
    score = latest.get("score")
    acute_load = latest.get("acuteLoad")

    level = latest.get("level")
    feedback_short = (latest.get("feedbackShort") or "").replace("_", " ").title()
    recovery_minutes = latest.get("recoveryTime")
    recovery_str = (
        f", {recovery_minutes / 60:.1f}h recovery remaining"
        if recovery_minutes is not None
        else ""
    )
    readiness_summary = (
        f"{level} readiness ({score}/100) -- {feedback_short}{recovery_str}"
        if level and feedback_short
        else None
    )
    return score, acute_load, readiness_summary


def sync_daily_metrics(
    client: Garmin,
    db_path: str = DB_PATH,
    date_str: str = None,
    device: dict | None = None,
    vo2max_running: float | None = None,
) -> tuple:
    """Fetch and upsert today's (or a given date's) capability-aware wellness metrics."""
    date_str = date_str or dt.date.today().isoformat()

    if _supports(device, "training_readiness_capable") or _supports(device, "acute_load_capable"):
        readiness_data = _safe_fetch(
            client.get_training_readiness, date_str, label="training readiness"
        )
        training_readiness, acute_load, readiness_summary = _extract_readiness_fields(
            readiness_data
        )
        if training_readiness is None:
            logger.info("No training readiness reading available yet for %s", date_str)
    else:
        training_readiness = acute_load = readiness_summary = None

    hr_raw = _safe_fetch(client.get_heart_rates, date_str, label="heart rates")
    hr = _extract_heart_rate_fields(hr_raw)

    hrv_raw = (
        _safe_fetch(client.get_hrv_data, date_str, label="HRV")
        if _supports(device, "hrv_status_capable")
        else None
    )
    hrv = _extract_hrv_fields(hrv_raw)

    sleep_raw = (
        _safe_fetch(client.get_sleep_data, date_str, label="sleep")
        if _supports(device, "sleep_score_capable")
        else None
    )
    sleep = _extract_sleep_fields(sleep_raw)

    stress_raw = (
        _safe_fetch(client.get_stress_data, date_str, label="stress")
        if _supports(device, "stress_capable")
        else None
    )
    stress = _extract_stress_fields(stress_raw)

    stats_raw = _safe_fetch(client.get_stats, date_str, label="daily stats")
    stats = _extract_stats_fields(stats_raw)

    if _supports(device, "body_battery_capable"):
        body_battery_charged, body_battery_drained = _extract_body_battery(client, date_str)
    else:
        body_battery_charged = body_battery_drained = None

    steps, steps_goal = _extract_steps(client, date_str)
    im_weekly, im_weekly_goal = _extract_intensity_minutes(client, date_str)

    # Prefer HRV summary avg, falling back to sleep's avgOvernightHrv if needed.
    hrv_last_night = hrv["hrv_last_night_avg"] or sleep["sleep_overnight_hrv"]
    hr_min = hr["hr_min"] if hr["hr_min"] is not None else stats["hr_min"]
    hr_max = hr["hr_max"] if hr["hr_max"] is not None else stats["hr_max"]
    respiration_avg = (
        stats["respiration_avg"] if stats["respiration_avg"] is not None else sleep["sleep_respiration"]
    )
    spo2_avg = stats["spo2_avg"] if stats["spo2_avg"] is not None else sleep["sleep_spo2"]

    row = (
        date_str,
        hr["rhr"],
        hrv["hrv_status"],
        sleep["sleep_score"],
        training_readiness,
        acute_load,
        readiness_summary,
        body_battery_charged,
        body_battery_drained,
        stress["stress_avg"],
        stress["stress_max"],
        steps,
        steps_goal,
        im_weekly,
        im_weekly_goal,
        hr_min,
        hr_max,
        hr["hr_max_time"],
        stress["stress_max_time"],
        stats["stress_rest_mins"],
        stats["stress_low_mins"],
        stats["stress_medium_mins"],
        stats["stress_high_mins"],
        sleep["sleep_duration_mins"],
        sleep["sleep_deep_mins"],
        sleep["sleep_light_mins"],
        sleep["sleep_rem_mins"],
        sleep["sleep_awake_mins"],
        sleep["sleep_start_local"],
        sleep["sleep_end_local"],
        hrv_last_night,
        hrv["hrv_weekly_avg"],
        hrv["hrv_feedback"],
        stats["body_battery_highest"],
        stats["body_battery_lowest"],
        stats["calories_total"],
        stats["calories_active"],
        stats["floors_ascended"],
        respiration_avg,
        spo2_avg,
        vo2max_running,
    )

    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO daily_metrics (
                date, rhr, hrv_status, sleep_score, training_readiness, acute_load, dsw_prompt,
                body_battery_charged, body_battery_drained, stress_avg, stress_max,
                steps, steps_goal, intensity_minutes_weekly, intensity_minutes_weekly_goal,
                hr_min, hr_max, hr_max_time, stress_max_time,
                stress_rest_mins, stress_low_mins, stress_medium_mins, stress_high_mins,
                sleep_duration_mins, sleep_deep_mins, sleep_light_mins, sleep_rem_mins,
                sleep_awake_mins, sleep_start_local, sleep_end_local,
                hrv_last_night_avg, hrv_weekly_avg, hrv_feedback,
                body_battery_highest, body_battery_lowest,
                calories_total, calories_active, floors_ascended,
                respiration_avg, spo2_avg, vo2max_running
            )
            VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            ON CONFLICT(date) DO UPDATE SET
                rhr=excluded.rhr,
                hrv_status=excluded.hrv_status,
                sleep_score=excluded.sleep_score,
                training_readiness=excluded.training_readiness,
                acute_load=excluded.acute_load,
                dsw_prompt=excluded.dsw_prompt,
                body_battery_charged=excluded.body_battery_charged,
                body_battery_drained=excluded.body_battery_drained,
                stress_avg=excluded.stress_avg,
                stress_max=excluded.stress_max,
                steps=excluded.steps,
                steps_goal=excluded.steps_goal,
                intensity_minutes_weekly=excluded.intensity_minutes_weekly,
                intensity_minutes_weekly_goal=excluded.intensity_minutes_weekly_goal,
                hr_min=excluded.hr_min,
                hr_max=excluded.hr_max,
                hr_max_time=excluded.hr_max_time,
                stress_max_time=excluded.stress_max_time,
                stress_rest_mins=excluded.stress_rest_mins,
                stress_low_mins=excluded.stress_low_mins,
                stress_medium_mins=excluded.stress_medium_mins,
                stress_high_mins=excluded.stress_high_mins,
                sleep_duration_mins=excluded.sleep_duration_mins,
                sleep_deep_mins=excluded.sleep_deep_mins,
                sleep_light_mins=excluded.sleep_light_mins,
                sleep_rem_mins=excluded.sleep_rem_mins,
                sleep_awake_mins=excluded.sleep_awake_mins,
                sleep_start_local=excluded.sleep_start_local,
                sleep_end_local=excluded.sleep_end_local,
                hrv_last_night_avg=excluded.hrv_last_night_avg,
                hrv_weekly_avg=excluded.hrv_weekly_avg,
                hrv_feedback=excluded.hrv_feedback,
                body_battery_highest=excluded.body_battery_highest,
                body_battery_lowest=excluded.body_battery_lowest,
                calories_total=excluded.calories_total,
                calories_active=excluded.calories_active,
                floors_ascended=excluded.floors_ascended,
                respiration_avg=excluded.respiration_avg,
                spo2_avg=excluded.spo2_avg,
                vo2max_running=COALESCE(excluded.vo2max_running, daily_metrics.vo2max_running)
            """,
            row,
        )

    logger.info("Daily metrics upserted for %s", date_str)
    return row


# --------------------------------------------------------------------------
# Race predictions & personal records
# --------------------------------------------------------------------------


def sync_race_predictions(client: Garmin, db_path: str = DB_PATH):
    """
    Upsert Garmin's current rolling race-time predictions (5K/10K/half/
    full marathon, in seconds), keyed by the date Garmin computed them on.
    """
    data = _safe_fetch(client.get_race_predictions, label="race predictions")
    if not data:
        return None

    date_str = data.get("calendarDate") or dt.date.today().isoformat()
    row = (
        date_str,
        data.get("time5K"),
        data.get("time10K"),
        data.get("timeHalfMarathon"),
        data.get("timeMarathon"),
    )
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO race_predictions
                (date, time_5k_sec, time_10k_sec, time_half_marathon_sec, time_marathon_sec)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(date) DO UPDATE SET
                time_5k_sec=excluded.time_5k_sec,
                time_10k_sec=excluded.time_10k_sec,
                time_half_marathon_sec=excluded.time_half_marathon_sec,
                time_marathon_sec=excluded.time_marathon_sec
            """,
            row,
        )
    logger.info("Race predictions upserted for %s", date_str)
    return row


PR_TYPE_LABELS = {
    1: "Fastest 1km",
    2: "Fastest 1 mile",
    3: "Fastest 5K",
    4: "Fastest 10K",
}


def sync_personal_records(client: Garmin, db_path: str = DB_PATH) -> int:
    """Upsert Garmin Connect's personal-record list (small, changes rarely)."""
    records = _safe_fetch(client.get_personal_record, label="personal records")
    if not records:
        return 0

    rows = []
    for pr in records:
        date_source = (
            pr.get("activityStartDateTimeLocalFormatted")
            or pr.get("prStartTimeLocalFormatted")
            or pr.get("prStartTimeGmtFormatted")
            or ""
        )
        pr_date = date_source[:10] or None
        rows.append(
            (
                pr.get("id"),
                pr.get("typeId"),
                pr.get("activityId"),
                pr.get("activityName"),
                pr.get("activityType"),
                pr.get("value"),
                pr_date,
            )
        )

    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO personal_records
                (id, type_id, activity_id, activity_name, activity_type, value, pr_date)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                type_id=excluded.type_id,
                activity_id=excluded.activity_id,
                activity_name=excluded.activity_name,
                activity_type=excluded.activity_type,
                value=excluded.value,
                pr_date=excluded.pr_date
            """,
            rows,
        )
    logger.info("%d personal records upserted", len(rows))
    return len(rows)


# --------------------------------------------------------------------------
# Calendar events (races)
# --------------------------------------------------------------------------

EVENTS_MONTHS_AHEAD = 6
_DISTANCE_TO_KM = {"kilometer": 1.0, "meter": 0.001, "mile": 1.609344, "yard": 0.0009144}


def _distance_km(completion_target: dict):
    if not completion_target:
        return None
    value = completion_target.get("value")
    unit = completion_target.get("unit")
    if value is None or unit not in _DISTANCE_TO_KM:
        return None
    return round(value * _DISTANCE_TO_KM[unit], 2)


def _fetch_activity_type_labels(client: Garmin) -> dict:
    types = _safe_fetch(client.get_activity_types, label="activity types")
    if not types:
        return {}
    return {t.get("typeId"): t.get("typeKey") for t in types if t.get("typeId") is not None}


def sync_events(client: Garmin, db_path: str = DB_PATH, months_ahead: int = EVENTS_MONTHS_AHEAD) -> int:
    """
    Sync calendar events (races) from Garmin's scheduled-workouts calendar,
    scanning the current month plus `months_ahead` months forward.
    """
    type_labels = _fetch_activity_type_labels(client)

    year, month = dt.date.today().year, dt.date.today().month
    rows = []
    for _ in range(months_ahead + 1):
        data = _safe_fetch(
            client.get_scheduled_workouts, year, month, label=f"scheduled workouts {year}-{month:02d}"
        )
        if data:
            for item in data.get("calendarItems", []):
                if item.get("itemType") != "event":
                    continue
                event_time = item.get("eventTimeLocal") or {}
                rows.append(
                    (
                        item.get("id"),
                        item.get("title"),
                        item.get("date"),
                        event_time.get("startTimeHhMm"),
                        event_time.get("timeZoneId"),
                        item.get("location"),
                        type_labels.get(item.get("activityTypeId"), f"type_{item.get('activityTypeId')}"),
                        _distance_km(item.get("completionTarget")),
                        1 if item.get("isRace") else 0,
                    )
                )
        month += 1
        if month > 12:
            month = 1
            year += 1

    if not rows:
        return 0

    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT INTO events
                (id, title, date, start_time, timezone, location, activity_type, distance_km, is_race)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                title=excluded.title,
                date=excluded.date,
                start_time=excluded.start_time,
                timezone=excluded.timezone,
                location=excluded.location,
                activity_type=excluded.activity_type,
                distance_km=excluded.distance_km,
                is_race=excluded.is_race
            """,
            rows,
        )
    logger.info("%d calendar events upserted (races: %d)", len(rows), sum(r[8] for r in rows))
    return len(rows)


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def _has_real_metrics(db_path: str, date_str: str) -> bool:
    """
    True if date_str already has enriched daily metrics stored.
    Returns False if the row is missing, all-NULL, or predates the enriched
    schema (has RHR/sleep_score but lacks hr_max and sleep_duration_mins) so
    existing recent days get backfilled automatically once.
    """
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM daily_metrics WHERE date = ?", (date_str,)
        ).fetchone()
    if row is None:
        return False
    has_any = any(row[col] is not None for col in _METRIC_COLUMNS)
    if not has_any:
        return False
    # Trigger one-time enrichment for pre-migration rows that lack newer columns.
    if (
        (row["rhr"] is not None or row["sleep_score"] is not None)
        and row["hr_max"] is None
        and row["sleep_duration_mins"] is None
        and row["calories_total"] is None
    ):
        return False
    return True


def get_last_sync_at(db_path: str = DB_PATH) -> dt.datetime | None:
    """Return the UTC datetime of the last completed full sync, or None."""
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT value FROM sync_meta WHERE key = 'last_sync_at'"
        ).fetchone()
    if not row:
        return None
    try:
        parsed = dt.datetime.fromisoformat(row["value"])
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def _record_last_sync_at(db_path: str = DB_PATH) -> str:
    now = dt.datetime.now(dt.UTC).isoformat(timespec="seconds")
    with get_connection(db_path) as conn:
        conn.execute(
            """
            INSERT INTO sync_meta (key, value) VALUES ('last_sync_at', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (now,),
        )
    return now


def is_sync_stale(db_path: str = DB_PATH, max_age_mins: int = 60) -> bool:
    """
    True if the local DB has never completed a sync, was last synced on an
    earlier calendar day, or was last synced at least `max_age_mins` ago.
    Setting `max_age_mins <= 0` disables automatic staleness checks.
    """
    if max_age_mins <= 0:
        return False
    last_sync = get_last_sync_at(db_path)
    if last_sync is None:
        return True
    now_utc = dt.datetime.now(dt.UTC)
    if last_sync.astimezone().date() < dt.date.today():
        return True
    return (now_utc - last_sync) >= dt.timedelta(minutes=max_age_mins)


def run_full_sync(db_path: str = DB_PATH, progress_callback=None) -> dict:
    """
    Log in once, detect watch capabilities, sync new activities, refresh
    today's daily metrics, backfill any missing recent days, and update
    race predictions, PRs, and calendar events.
    """
    init_db(db_path)

    def notify(message: str) -> None:
        logger.info(message)
        if progress_callback:
            try:
                progress_callback(message)
            except Exception:
                logger.exception("progress_callback raised an exception")

    notify("Logging into Garmin Connect...")
    client = get_client()

    notify("Detecting Garmin device capabilities...")
    device = sync_device_profile(client, db_path)

    notify("Checking for new activities...")
    new_activities = sync_activities(client, db_path)
    notify(f"{new_activities} new activit{'y' if new_activities == 1 else 'ies'} found.")

    vo2_date, vo2_val = (
        _extract_vo2max_latest(client)
        if _supports(device, "vo2max_run_capable")
        else (None, None)
    )

    today_str = dt.date.today().isoformat()
    notify("Fetching today's wellness metrics...")
    daily_row = sync_daily_metrics(
        client,
        db_path,
        date_str=today_str,
        device=device,
        vo2max_running=vo2_val,
    )

    backfilled_days = []
    for offset in range(1, BACKFILL_DAYS + 1):
        date_str = (dt.date.today() - dt.timedelta(days=offset)).isoformat()
        if _has_real_metrics(db_path, date_str):
            continue
        notify(f"Backfilling metrics for {date_str}...")
        sync_daily_metrics(
            client,
            db_path,
            date_str=date_str,
            device=device,
            vo2max_running=vo2_val if date_str == vo2_date else None,
        )
        backfilled_days.append(date_str)

    notify("Fetching race predictions and personal records...")
    if _supports(device, "race_predictions_capable"):
        sync_race_predictions(client, db_path)
    num_records = sync_personal_records(client, db_path)

    notify("Checking calendar for upcoming events...")
    num_events = sync_events(client, db_path)

    _record_last_sync_at(db_path)

    return {
        "device": device["display_name"] if device else None,
        "new_activities": new_activities,
        "daily_metrics": daily_row,
        "backfilled_days": backfilled_days,
        "personal_records": num_records,
        "events": num_events,
    }


def cli_main() -> None:
    from dotenv import load_dotenv

    load_dotenv()
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
    result = run_full_sync()
    print(result)


if __name__ == "__main__":
    cli_main()
