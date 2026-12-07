"""
export_garmin.py

Bulk export of (nearly) everything python-garminconnect can read from
Garmin Connect into plain JSON files under ./garmin_export/, as raw material
for building a training plan. Independent of the SQLite sync in
garmin_sync.py -- it stores the full API responses, not a reduced schema.

Stages (run all, or pick with --stages):
  static      profile, devices, zones, goals, PRs, race predictions, plans, ...
  range       long time series fetched via range endpoints (HRV, RHR, sleep,
              training load, VO2max, endurance score, ...)
  daily       per-day detail for the last --detail-days (sleep stages,
              readiness, training status, body battery, stress, ...)
  activities  summaries for ALL activities + details (splits, HR zones,
              weather, ...) for activities of the last --activity-days
  extra       Garmin-coach plan + scheduled workouts, jet lag, strength/swim
              data, 3-year history of fitness trends, per-activity time
              series (run after the other stages; needs activity summaries)

Resumable: existing results are kept, only missing days / activities are
fetched (today and yesterday are always refreshed). Use --refresh to refetch.

Deliberately NOT exported: menstrual/pregnancy data, ECG, golf, nutrition
log, challenges. Add them if you want them -- they are sensitive/irrelevant
for running-plan purposes.

    python export_garmin.py [--stages static,range,daily,activities]
                            [--range-days 365] [--detail-days 90]
                            [--intraday-days 30] [--activity-days 180]
"""

import argparse
import datetime as dt
import json
import logging
import os
import sys
import time
from pathlib import Path

from dotenv import load_dotenv
from garminconnect import Garmin

from butwhygarmin import secrets_store

try:
    from garminconnect import GarminConnectTooManyRequestsError
except ImportError:  # pragma: no cover
    GarminConnectTooManyRequestsError = ()

PROJECT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT / ".env")
OUT = PROJECT / "garmin_export"
TOKEN_STORE = os.path.expanduser(os.getenv("GARMIN_TOKEN_STORE", "~/.garminconnect"))
PAUSE = 0.4  # seconds between API calls -- Garmin rate-limits aggressive clients

log = logging.getLogger("export")


# --------------------------------------------------------------------------
# plumbing
# --------------------------------------------------------------------------


def _mfa():
    code = os.getenv("GARMIN_MFA_CODE")
    if code:
        return code
    raise RuntimeError("MFA required: set GARMIN_MFA_CODE and re-run")


def login() -> Garmin:
    client = Garmin(
        email=secrets_store.get_secret("GARMIN_EMAIL"),
        password=secrets_store.get_secret("GARMIN_PASSWORD"),
        prompt_mfa=_mfa,
    )
    client.login(TOKEN_STORE)
    return client


MANIFEST: dict = {}


def record(key: str, status: str, **extra) -> None:
    MANIFEST[key] = {"status": status, **extra}


def call(fn, *args, **kwargs):
    """Returns (ok, data_or_error_string). Retries on rate limiting."""
    for attempt in range(4):
        try:
            data = fn(*args, **kwargs)
            time.sleep(PAUSE)
            return True, data
        except GarminConnectTooManyRequestsError:
            wait = 30 * (attempt + 1)
            log.warning("rate limited, sleeping %ss", wait)
            time.sleep(wait)
        except Exception as exc:  # noqa: BLE001 - one bad endpoint must not stop the export
            time.sleep(PAUSE)
            return False, f"{type(exc).__name__}: {str(exc)[:240]}"
    return False, "rate-limited (gave up)"


def is_empty(data) -> bool:
    return data is None or data == [] or data == {} or data == ""


def save(rel: str, data) -> Path:
    path = OUT / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1, default=str))
    return path


def load_existing(rel: str):
    path = OUT / rel
    if path.exists():
        try:
            return json.loads(path.read_text())
        except Exception:  # noqa: BLE001
            return None
    return None


def daterange(start: dt.date, end: dt.date):
    d = start
    while d <= end:
        yield d
        d += dt.timedelta(days=1)


def chunks(start: dt.date, end: dt.date, step_days: int):
    s = start
    while s <= end:
        e = min(s + dt.timedelta(days=step_days - 1), end)
        yield s, e
        s = e + dt.timedelta(days=1)


# --------------------------------------------------------------------------
# stage 1: static / profile data
# --------------------------------------------------------------------------


def static_specs(c: Garmin, today: str, y1: str):
    return [
        ("profile/full_name", lambda: c.get_full_name()),
        ("profile/unit_system", lambda: c.get_unit_system()),
        ("profile/timezone", lambda: c.get_user_timezone()),
        ("profile/user_profile", lambda: c.get_user_profile()),
        ("profile/user_profile_base", lambda: c.get_user_profile_base()),
        ("profile/userprofile_settings", lambda: c.get_userprofile_settings()),
        ("profile/personal_information", lambda: c.get_personal_information()),
        ("profile/user_statistics", lambda: c.get_user_statistics()),
        ("profile/lifetime_totals", lambda: c.get_lifetime_totals()),
        ("profile/current_biometrics", lambda: c.get_current_biometrics()),
        ("profile/privacy_settings", lambda: c.get_privacy_settings()),
        ("zones/heart_rate_zones", lambda: c.get_heart_rate_zones()),
        ("zones/heart_rate_zones_v2", lambda: c.get_heart_rate_zones_v2()),
        ("zones/power_zones", lambda: c.get_power_zones()),
        ("zones/pace_bands", lambda: c.get_pace_bands()),
        ("zones/cycling_ftp", lambda: c.get_cycling_ftp()),
        ("zones/lactate_threshold_latest", lambda: c.get_lactate_threshold(latest=True)),
        ("fitness/max_metrics_latest", lambda: c.get_max_metrics_latest()),
        ("fitness/race_predictions_latest", lambda: c.get_race_predictions()),
        ("fitness/fitness_age_details", lambda: c.get_fitness_age_details()),
        ("fitness/running_economy_latest", lambda: c.get_running_economy()),
        ("fitness/stamina_curve_running", lambda: c.get_stamina_curve()),
        ("fitness/cycling_ability_latest", lambda: c.get_cycling_ability()),
        ("fitness/heat_altitude_acclimation", lambda: c.get_heat_altitude_acclimation()),
        ("records/personal_records", lambda: c.get_personal_record()),
        ("records/personal_record_types", lambda: c.get_personal_record_types()),
        ("records/personal_record_candidates", lambda: c.get_personal_record_candidates()),
        ("goals/goals_active", lambda: c.get_goals("active")),
        ("goals/goals_future", lambda: c.get_goals("future")),
        ("goals/goals_past", lambda: c.get_goals("past")),
        ("goals/user_goals", lambda: c.get_user_goals()),
        ("goals/effective_goals", lambda: c.get_effective_goals()),
        ("goals/steps_goal", lambda: c.get_steps_goal()),
        ("events/primary_event", lambda: c.get_primary_event()),
        ("events/upcoming_events", lambda: c.get_upcoming_events(days_forward=365, limit=50)),
        ("events/calendar_year_current", lambda: c.get_calendar_year(today[:4])),
        ("events/calendar_year_previous", lambda: c.get_calendar_year(int(today[:4]) - 1)),
        ("events/calendar_week", lambda: c.get_calendar_week()),
        ("plans/training_plans", lambda: c.get_training_plans()),
        ("plans/active_training_plans", lambda: c.get_active_training_plans()),
        ("plans/workouts", lambda: c.get_workouts(0, 200)),
        ("plans/workout_count", lambda: c.get_workout_count(include_atp=True)),
        ("plans/next_scheduled_workout", lambda: c.get_next_scheduled_workout()),
        ("plans/workout_types", lambda: c.get_workout_types()),
        ("plans/workout_sport_types", lambda: c.get_workout_sport_types()),
        ("plans/courses", lambda: c.get_courses()),
        ("devices/all_devices", lambda: c.get_all_devices()),
        ("devices/devices", lambda: c.get_devices()),
        ("devices/active_devices", lambda: c.get_active_devices()),
        ("devices/historical_devices", lambda: c.get_historical_devices()),
        ("devices/primary_training_device", lambda: c.get_primary_training_device()),
        ("devices/device_last_used", lambda: c.get_device_last_used()),
        ("devices/sensors", lambda: c.get_sensors()),
        ("gear/gear_list", lambda: c.get_gear_list(0, 100)),
        ("gear/gear_types", lambda: c.get_gear_types()),
        ("meta/activity_types", lambda: c.get_activity_types()),
        ("meta/sync_timestamp", lambda: c.get_sync_timestamp()),
        ("badges/earned_badges", lambda: c.get_earned_badges()),
        ("badges/in_progress_badges", lambda: c.get_in_progress_badges()),
        ("body/weight_first", lambda: c.get_first_weight()),
        ("body/weight_latest", lambda: c.get_latest_weight(today)),
        ("body/weekly_weight", lambda: c.get_weekly_weight()),
    ]


def run_static(c: Garmin, today: str, y1: str, refresh: bool) -> None:
    for key, fn in static_specs(c, today, y1):
        rel = f"{key}.json"
        if (OUT / rel).exists() and not refresh:
            record(key, "cached")
            continue
        ok, data = call(fn)
        if not ok:
            record(key, "error", error=data)
            log.info("static  %-40s ERROR %s", key, data)
        elif is_empty(data):
            record(key, "empty")
            log.info("static  %-40s empty", key)
        else:
            save(rel, data)
            record(key, "ok", file=rel)
            log.info("static  %-40s ok", key)


# --------------------------------------------------------------------------
# stage 2: range endpoints (long history)
# --------------------------------------------------------------------------


def range_specs(c: Garmin):
    """(key, callable(start, end) -> data, chunk_days or None for one call)."""
    return [
        # daily resolution -> chunk to stay below per-request range limits
        ("sleep_daily", lambda s, e: c.get_sleep_daily(s, e), 28),
        ("rhr_daily", lambda s, e: c.get_rhr_daily(s, e), 28),
        ("hrv_range", lambda s, e: c.get_hrv_data_range(s, e), 28),
        ("training_readiness_range", lambda s, e: c.get_training_readiness_range(s, e), 28),
        ("daily_summaries", lambda s, e: c.get_daily_summaries(s, e), 28),
        ("daily_steps", lambda s, e: c.get_daily_steps(s, e), 28),
        ("daily_stress_stats", lambda s, e: c.get_daily_stress_stats(s, e), 28),
        ("daily_heart_rate_stats", lambda s, e: c.get_daily_heart_rate_stats(s, e), 28),
        ("daily_body_battery_stats", lambda s, e: c.get_daily_body_battery_stats(s, e), 28),
        ("daily_respiration_stats", lambda s, e: c.get_daily_respiration_stats(s, e), 28),
        ("daily_intensity_minutes_stats", lambda s, e: c.get_daily_intensity_minutes_stats(s, e), 28),
        ("daily_hydration_stats", lambda s, e: c.get_daily_hydration_stats(s, e), 28),
        ("daily_floors_stats", lambda s, e: c.get_daily_floors_stats(s, e), 28),
        ("daily_last_weight", lambda s, e: c.get_daily_last_weight(s, e), 28),
        ("calories_daily", lambda s, e: c.get_calories_daily(s, e), 28),
        ("body_battery_range", lambda s, e: c.get_body_battery(s, e), 28),
        ("body_composition", lambda s, e: c.get_body_composition(s, e), 90),
        ("weigh_ins", lambda s, e: c.get_weigh_ins(s, e), 90),
        ("max_metrics_range", lambda s, e: c.get_max_metrics_range(s, e), 90),
        ("max_metrics_range_running", lambda s, e: c.get_max_metrics_range(s, e, sport="RUNNING"), 90),
        ("running_economy_range", lambda s, e: c.get_running_economy_range(s, e), 90),
        ("fitness_age_daily", lambda s, e: c.get_fitness_age_daily(s, e), 90),
        ("heat_altitude_acclimation_range", lambda s, e: c.get_heat_altitude_acclimation_range(s, e), 90),
        ("functional_threshold_power_running", lambda s, e: c.get_functional_threshold_power_range(s, e, sport="RUNNING"), 90),
        ("lactate_threshold_range", lambda s, e: c.get_lactate_threshold(latest=False, start_date=s, end_date=e), 90),
        ("race_predictions_daily", lambda s, e: c.get_race_predictions(s, e, "daily"), 90),
        ("race_predictions_monthly", lambda s, e: c.get_race_predictions(s, e, "monthly"), None),
        ("acclimation_stats", lambda s, e: c.get_acclimation_stats(s, e), 90),
        ("biometric_stats", lambda s, e: c.get_biometric_stats(s, e), 90),
        ("power_to_weight_range", lambda s, e: c.get_power_to_weight_range(s, e), 90),
        ("cycling_ability_range", lambda s, e: c.get_cycling_ability_range(s, e), 90),
        # weekly / aggregated -> single call over the whole window
        ("endurance_score_weekly", lambda s, e: c.get_endurance_score(s, e, "weekly"), None),
        ("endurance_score_daily", lambda s, e: c.get_endurance_score(s, e, "daily"), 90),
        ("hill_score", lambda s, e: c.get_hill_score(s, e), 90),
        ("running_tolerance_weekly", lambda s, e: c.get_running_tolerance(s, e, "weekly"), None),
        ("weekly_training_status", lambda s, e: c.get_weekly_training_status(s, e), None),
        ("training_load_activities", lambda s, e: c.get_training_load_activities(s, e), 90),
        ("weekly_intensity_minutes", lambda s, e: c.get_weekly_intensity_minutes(s, e), None),
        ("weekly_activity_stats", lambda s, e: c.get_weekly_activity_stats(s, e), None),
        ("weekly_wellness_stats", lambda s, e: c.get_weekly_wellness_stats(s, e), None),
        ("monthly_wellness_stats", lambda s, e: c.get_monthly_wellness_stats(s, e), None),
        ("stats_averages", lambda s, e: c.get_stats_averages(s, e), None),
        ("sleep_stats_overall", lambda s, e: c.get_sleep_stats_overall(s, e), None),
        ("calorie_summary", lambda s, e: c.get_calorie_summary(s, e), None),
        ("progress_distance_by_activity", lambda s, e: c.get_progress_summary_between_dates(s, e, "distance", True), None),
        ("progress_duration_by_activity", lambda s, e: c.get_progress_summary_between_dates(s, e, "duration", True), None),
        ("available_metrics", lambda s, e: c.get_available_metrics(s, e), None),
        ("fastest_splits_running", lambda s, e: c.get_fastest_splits(s, e, "running", 10), None),
        ("blood_pressure", lambda s, e: c.get_blood_pressure(s, e), None),
        ("power_curve_cycling", lambda s, e: c.get_power_curve(s, e, "cycling"), None),
    ]


def run_range(c: Garmin, start: dt.date, end: dt.date, refresh: bool) -> None:
    # endpoints that take "weeks" instead of a date range
    weeks = max(1, (end - start).days // 7)
    extra = [
        ("weekly_steps", lambda: c.get_weekly_steps(end.isoformat(), weeks)),
        ("weekly_stress", lambda: c.get_weekly_stress(end.isoformat(), weeks)),
        ("weekly_heart_rate_stats", lambda: c.get_weekly_heart_rate_stats(end.isoformat(), weeks)),
        ("weekly_calories_stats", lambda: c.get_weekly_calories_stats(end.isoformat(), weeks)),
        ("weekly_hydration_stats", lambda: c.get_weekly_hydration_stats(end.isoformat(), weeks)),
        ("weekly_floors_stats", lambda: c.get_weekly_floors_stats(end.isoformat(), weeks)),
        ("sleep_stats_weekly", lambda: c.get_sleep_stats_weekly(end.isoformat(), weeks)),
        ("fitness_age_weekly", lambda: c.get_fitness_age_weekly(end.isoformat(), weeks)),
        ("monthly_steps", lambda: c.get_monthly_steps(end.isoformat(), max(1, weeks // 4))),
    ]

    for key, fn, chunk in range_specs(c):
        rel = f"range/{key}.json"
        if (OUT / rel).exists() and not refresh:
            record(f"range/{key}", "cached")
            continue
        windows = list(chunks(start, end, chunk)) if chunk else [(start, end)]
        results, errors = [], []
        for s, e in windows:
            ok, data = call(fn, s.isoformat(), e.isoformat())
            if not ok:
                errors.append(f"{s}..{e}: {data}")
            elif not is_empty(data):
                results.append({"start": s.isoformat(), "end": e.isoformat(), "data": data})
        if results:
            save(rel, results[0]["data"] if len(results) == 1 and not chunk else results)
            record(f"range/{key}", "ok", file=rel, windows=len(windows),
                   failed_windows=len(errors), first_error=errors[0] if errors else None)
            log.info("range   %-40s ok (%d/%d windows)", key, len(results), len(windows))
        else:
            record(f"range/{key}", "error" if errors else "empty",
                   error=errors[0] if errors else None)
            log.info("range   %-40s %s %s", key, "ERROR" if errors else "empty", errors[:1])

    for key, fn in extra:
        rel = f"range/{key}.json"
        if (OUT / rel).exists() and not refresh:
            record(f"range/{key}", "cached")
            continue
        ok, data = call(fn)
        if not ok:
            record(f"range/{key}", "error", error=data)
            log.info("range   %-40s ERROR %s", key, data)
        elif is_empty(data):
            record(f"range/{key}", "empty")
        else:
            save(rel, data)
            record(f"range/{key}", "ok", file=rel)
            log.info("range   %-40s ok", key)


# --------------------------------------------------------------------------
# stage 3: per-day detail
# --------------------------------------------------------------------------


def daily_specs(c: Garmin):
    """(key, callable(date_str), intraday?) -- intraday = big time series."""
    return [
        ("sleep", lambda d: c.get_sleep_data(d), False),
        ("hrv", lambda d: c.get_hrv_data(d), False),
        ("training_readiness", lambda d: c.get_training_readiness(d), False),
        ("morning_training_readiness", lambda d: c.get_morning_training_readiness(d), False),
        ("training_status", lambda d: c.get_training_status(d), False),
        ("daily_training_status", lambda d: c.get_daily_training_status(d), False),
        ("training_four_week_load_balance", lambda d: c.get_training_four_week_load_balance(d), False),
        ("stats", lambda d: c.get_stats(d), False),
        ("stats_and_body", lambda d: c.get_stats_and_body(d), False),
        ("rhr_day", lambda d: c.get_rhr_day(d), False),
        ("intensity_minutes", lambda d: c.get_intensity_minutes_data(d), False),
        ("max_metrics", lambda d: c.get_max_metrics(d), False),
        ("hydration", lambda d: c.get_hydration_data(d), False),
        ("floors", lambda d: c.get_floors(d), False),
        ("naps", lambda d: c.get_naps(d), False),
        ("heart_rates", lambda d: c.get_heart_rates(d), True),
        ("stress", lambda d: c.get_stress_data(d), True),
        ("body_battery_events", lambda d: c.get_body_battery_events(d), True),
        ("respiration", lambda d: c.get_respiration_data(d), True),
        ("spo2", lambda d: c.get_spo2_data(d), True),
        ("steps_intraday", lambda d: c.get_steps_data(d), True),
        ("all_day_events", lambda d: c.get_all_day_events(d), True),
        ("lifestyle_logging", lambda d: c.get_lifestyle_logging_data(d), True),
    ]


def run_daily(c: Garmin, today: dt.date, detail_days: int, intraday_days: int, refresh: bool) -> None:
    always_refresh = {today.isoformat(), (today - dt.timedelta(days=1)).isoformat()}
    for key, fn, intraday in daily_specs(c):
        days = intraday_days if intraday else detail_days
        wanted = [d.isoformat() for d in daterange(today - dt.timedelta(days=days - 1), today)]
        rel = f"daily/{key}.json"
        store = {} if refresh else (load_existing(rel) or {})
        todo = [d for d in wanted if d not in store or d in always_refresh]
        if not todo:
            record(f"daily/{key}", "cached", days=len(store))
            continue
        errors = 0
        first_error = None
        for i, d in enumerate(todo, 1):
            ok, data = call(fn, d)
            if ok:
                if not is_empty(data):
                    store[d] = data
            else:
                errors += 1
                first_error = first_error or f"{d}: {data}"
                # An endpoint that fails on its first 5 days in a row is almost
                # certainly not available for this account -- stop hammering it.
                if errors >= 5 and not store:
                    log.info("daily   %-34s giving up after %d errors: %s", key, errors, first_error)
                    break
            if i % 20 == 0:
                save(rel, store)  # incremental checkpoint
        if store:
            save(rel, dict(sorted(store.items())))
        record(f"daily/{key}", "ok" if store else ("error" if errors else "empty"),
               days_with_data=len(store), errors=errors, first_error=first_error,
               file=rel if store else None)
        log.info("daily   %-34s %d days with data, %d errors", key, len(store), errors)


# --------------------------------------------------------------------------
# stage 4: activities
# --------------------------------------------------------------------------


def run_activities(c: Garmin, activity_days: int, refresh: bool) -> None:
    rel = "activities/summaries.json"
    existing = None if refresh else load_existing(rel)
    known = {a["activityId"]: a for a in existing} if existing else {}

    # Page through the whole feed newest-first; stop once a full page is already known.
    fresh, start, page = [], 0, 100
    while True:
        ok, batch = call(c.get_activities, start, page)
        if not ok:
            record("activities/summaries", "error", error=batch)
            log.info("activities feed ERROR %s", batch)
            break
        if isinstance(batch, dict):
            batch = batch.get("activities") or []
        if not batch:
            break
        new_in_page = [a for a in batch if a.get("activityId") not in known]
        fresh.extend(new_in_page)
        log.info("activities feed: start=%d got=%d new=%d", start, len(batch), len(new_in_page))
        if known and not new_in_page:
            break
        start += page
        if len(batch) < page:
            break
    for a in fresh:
        known[a["activityId"]] = a
    summaries = sorted(known.values(), key=lambda a: a.get("startTimeLocal") or "", reverse=True)
    if summaries:
        save(rel, summaries)
        record("activities/summaries", "ok", count=len(summaries), file=rel)
        log.info("activities: %d summaries total (%d new)", len(summaries), len(fresh))
    else:
        record("activities/summaries", "empty")
        return

    cutoff = (dt.date.today() - dt.timedelta(days=activity_days)).isoformat()
    recent = [a for a in summaries if (a.get("startTimeLocal") or "")[:10] >= cutoff]
    log.info("fetching details for %d activities since %s", len(recent), cutoff)

    detail_specs = [
        ("activity", lambda i: c.get_activity(i)),
        ("splits", lambda i: c.get_activity_splits(i)),
        ("split_summaries", lambda i: c.get_activity_split_summaries(i)),
        ("typed_splits", lambda i: c.get_activity_typed_splits(i)),
        ("hr_in_timezones", lambda i: c.get_activity_hr_in_timezones(i)),
        ("weather", lambda i: c.get_activity_weather(i)),
        ("gear", lambda i: c.get_activity_gear(i)),
    ]
    for key, fn in detail_specs:
        drel = f"activities/detail_{key}.json"
        store = {} if refresh else (load_existing(drel) or {})
        todo = [a["activityId"] for a in recent if str(a["activityId"]) not in store]
        errors, first_error, consecutive = 0, None, 0
        for n, aid in enumerate(todo, 1):
            ok, data = call(fn, str(aid))
            if ok:
                consecutive = 0
                if not is_empty(data):
                    store[str(aid)] = data
            else:
                errors += 1
                consecutive += 1
                first_error = first_error or f"{aid}: {data}"
                if consecutive >= 8 and not store:
                    log.info("activity-%s: giving up after %d consecutive errors: %s", key, consecutive, first_error)
                    break
            if n % 25 == 0:
                save(drel, store)
                log.info("activity-%s: %d/%d", key, n, len(todo))
        if store:
            save(drel, store)
        record(f"activities/detail_{key}", "ok" if store else ("error" if errors else "empty"),
               activities=len(store), errors=errors, first_error=first_error)
        log.info("activity-%-16s %d stored, %d errors", key, len(store), errors)


# --------------------------------------------------------------------------
# stage 5: extras (planned workouts, jet lag, strength/swim, long history,
# fixes for range endpoints that have stricter date limits)
# --------------------------------------------------------------------------


def _simple(prefix: str, specs, refresh: bool) -> None:
    for key, fn in specs:
        rel = f"{prefix}/{key}.json"
        if (OUT / rel).exists() and not refresh:
            record(f"{prefix}/{key}", "cached")
            continue
        ok, data = call(fn)
        if not ok:
            record(f"{prefix}/{key}", "error", error=data)
            log.info("%-7s %-44s ERROR %s", prefix, key, data)
        elif is_empty(data):
            record(f"{prefix}/{key}", "empty")
            log.info("%-7s %-44s empty", prefix, key)
        else:
            save(rel, data)
            record(f"{prefix}/{key}", "ok", file=rel)
            log.info("%-7s %-44s ok", prefix, key)


def _chunked_range(prefix: str, key: str, fn, start: dt.date, end: dt.date, chunk, refresh: bool) -> None:
    rel = f"{prefix}/{key}.json"
    if (OUT / rel).exists() and not refresh:
        record(f"{prefix}/{key}", "cached")
        return
    results, errors = [], []
    for s, e in (chunks(start, end, chunk) if chunk else [(start, end)]):
        ok, data = call(fn, s.isoformat(), e.isoformat())
        if not ok:
            errors.append(f"{s}..{e}: {data}")
        elif not is_empty(data):
            results.append({"start": s.isoformat(), "end": e.isoformat(), "data": data})
    if results:
        save(rel, results)
        record(f"{prefix}/{key}", "ok", file=rel, failed_windows=len(errors),
               first_error=errors[0] if errors else None)
        log.info("%-7s %-44s ok (%d windows, %d failed)", prefix, key, len(results), len(errors))
    else:
        record(f"{prefix}/{key}", "error" if errors else "empty", error=errors[0] if errors else None)
        log.info("%-7s %-44s %s %s", prefix, key, "ERROR" if errors else "empty", errors[:1])


def run_extra(c: Garmin, today: dt.date, refresh: bool) -> None:
    t = today.isoformat()
    plan_id = None
    for rel in ("events/primary_event.json",):
        ev = load_existing(rel) or {}
        plan_id = plan_id or ev.get("trainingPlanId")
    primary_device = None
    dev = load_existing("devices/primary_training_device.json") or {}
    try:
        primary_device = (dev.get("PrimaryTrainingDevice") or {}).get("deviceId") or dev.get("deviceId")
    except AttributeError:
        pass
    profile = load_existing("profile/user_profile.json") or {}
    profile_pk = profile.get("id") or profile.get("userProfileId") or profile.get("profileId")

    # -- the Garmin coach plan + everything scheduled in the calendar --------
    specs = []
    if plan_id:
        # get_training_plan_by_id only works for phased plans (400 "Not a phased
        # plan" for Garmin Coach / adaptive plans), so only the adaptive call is used.
        specs += [
            (f"plan_{plan_id}_adaptive", lambda: c.get_adaptive_training_plan_by_id(plan_id)),
            (f"plan_{plan_id}_tasks", lambda: c.get_training_plan_tasks(plan_id)),
        ]
    specs += [
        ("scheduled_workouts_next_14d", lambda: c.get_scheduled_workouts_by_period(t, (today + dt.timedelta(days=14)).isoformat())),
        ("calendar_events_window", lambda: c.get_calendar_events((today - dt.timedelta(days=14)).isoformat(), (today + dt.timedelta(days=60)).isoformat())),
        ("jetlag_status", lambda: c.get_jetlag_status(t)),
        ("jetlag_trips", lambda: c.get_jetlag_trips()),
        ("strength_benchmarks", lambda: c.get_strength_benchmarks()),
        ("one_rep_max", lambda: c.get_one_rep_max()),
        ("critical_swim_speed", lambda: c.get_critical_swim_speed(t)),
        ("health_snapshots_today", lambda: c.get_health_snapshots(t)),
        ("favorite_activities", lambda: c.get_favorite_activities(20)),
        ("last_activity", lambda: c.get_last_activity()),
        ("daily_movement", lambda: c.get_daily_movement(t)),
        ("daily_sleep_today", lambda: c.get_daily_sleep(t)),
        ("user_gear_types", lambda: c.get_user_gear_types()),
        ("device_alarms", lambda: c.get_device_alarms()),
        ("hr_zones_v2_generated", lambda: c.get_heart_rate_zones_v2(True)),
        ("power_zones_running", lambda: c.get_power_zones_for_sport("RUNNING")),
        ("nutrition_status", lambda: c.get_nutrition_status()),
    ]
    if profile_pk:
        specs += [("gear", lambda: c.get_gear(str(profile_pk))), ("gear_defaults", lambda: c.get_gear_defaults(str(profile_pk)))]
    if primary_device:
        specs += [("primary_device_settings", lambda: c.get_device_settings(str(primary_device)))]
    # every calendar month with scheduled workouts (Garmin Coach plan, 6 months out)
    y, m = today.year, today.month
    for _ in range(7):
        specs.append((f"scheduled_workouts_{y}-{m:02d}", (lambda yy=y, mm=m: c.get_scheduled_workouts(yy, mm))))
        m += 1
        if m > 12:
            m, y = 1, y + 1
    _simple("extra", specs, refresh)

    # -- individual workouts scheduled in the next 14 days -------------------
    sched = load_existing("extra/scheduled_workouts_next_14d.json")
    items = sched if isinstance(sched, list) else (sched or {}).get("calendarItems", [])
    wids = sorted({i.get("workoutId") for i in items if isinstance(i, dict) and i.get("workoutId")})
    _simple("extra", [(f"workout_{w}", (lambda ww=w: c.get_workout_by_id(ww))) for w in wids], refresh)

    # -- fixes: endpoints with stricter date limits --------------------------
    one_year = today - dt.timedelta(days=365)
    _chunked_range("extra", "stats_averages", lambda s, e: c.get_stats_averages(s, e), one_year, today, 31, refresh)
    _chunked_range("extra", "sleep_stats_overall", lambda s, e: c.get_sleep_stats_overall(s, e), one_year, today, 90, refresh)
    _simple("extra", [("monthly_steps_12m", lambda: c.get_monthly_steps(t, 12))], refresh)

    # -- long history (years 2+3) for slow-moving fitness trends -------------
    hist_start = today - dt.timedelta(days=3 * 365)
    hist_end = today - dt.timedelta(days=366)
    hist = [
        ("max_metrics_running", lambda s, e: c.get_max_metrics_range(s, e, sport="RUNNING"), 90),
        # these APIs reject windows of a year or more (race predictions: <1y, endurance: <400d)
        ("race_predictions_monthly", lambda s, e: c.get_race_predictions(s, e, "monthly"), 360),
        ("endurance_score_weekly", lambda s, e: c.get_endurance_score(s, e, "weekly"), 360),
        ("hill_score", lambda s, e: c.get_hill_score(s, e), 90),
        ("rhr_daily", lambda s, e: c.get_rhr_daily(s, e), 28),
        ("hrv_range", lambda s, e: c.get_hrv_data_range(s, e), 28),
        ("training_load_activities", lambda s, e: c.get_training_load_activities(s, e), 90),
        ("weekly_training_status", lambda s, e: c.get_weekly_training_status(s, e), None),
        ("weigh_ins", lambda s, e: c.get_weigh_ins(s, e), 90),
    ]
    for key, fn, chunk in hist:
        _chunked_range("history", key, fn, hist_start, hist_end, chunk, refresh)

    # -- strength / time-series detail for activities ------------------------
    summaries = load_existing("activities/summaries.json") or []
    cutoff90 = (today - dt.timedelta(days=90)).isoformat()
    strength = [a for a in summaries if (a.get("activityType") or {}).get("typeKey") in
                {"strength_training", "fitness_equipment", "indoor_cardio", "hiit"}]
    runs90 = [a for a in summaries if (a.get("activityType") or {}).get("typeKey") in
              {"running", "trail_running", "treadmill_running", "track_running"}
              and (a.get("startTimeLocal") or "")[:10] >= cutoff90]
    swims = [a for a in summaries if "swim" in ((a.get("activityType") or {}).get("typeKey") or "")]
    plans = [
        ("exercise_sets", strength, lambda i: c.get_activity_exercise_sets(i)),
        ("details_timeseries", runs90, lambda i: c.get_activity_details(i)),
        ("power_in_timezones", runs90, lambda i: c.get_activity_power_in_timezones(str(i))),
        ("swim_details", swims, lambda i: c.get_activity_swim_details(i)),
    ]
    for key, acts, fn in plans:
        drel = f"activities/detail_{key}.json"
        store = {} if refresh else (load_existing(drel) or {})
        todo = [a["activityId"] for a in acts if str(a["activityId"]) not in store]
        errors, first_error, consecutive = 0, None, 0
        for n, aid in enumerate(todo, 1):
            ok, data = call(fn, aid)
            if ok:
                consecutive = 0
                if not is_empty(data):
                    store[str(aid)] = data
            else:
                errors += 1
                consecutive += 1
                first_error = first_error or f"{aid}: {data}"
                if consecutive >= 8 and not store:
                    break
            if n % 20 == 0:
                save(drel, store)
        if store:
            save(drel, store)
        record(f"activities/detail_{key}", "ok" if store else ("error" if errors else "empty"),
               activities=len(store), candidates=len(acts), errors=errors, first_error=first_error)
        log.info("activity-%-18s %d stored / %d candidates, %d errors", key, len(store), len(acts), errors)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--stages", default="static,range,daily,activities,extra")
    ap.add_argument("--range-days", type=int, default=365)
    ap.add_argument("--detail-days", type=int, default=90)
    ap.add_argument("--intraday-days", type=int, default=30)
    ap.add_argument("--activity-days", type=int, default=180)
    ap.add_argument("--refresh", action="store_true", help="ignore cached results")
    args = ap.parse_args()

    OUT.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%H:%M:%S",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(OUT / "export.log")],
    )

    today = dt.date.today()
    stages = {s.strip() for s in args.stages.split(",")}
    client = login()
    log.info("logged in; exporting stages: %s", ", ".join(sorted(stages)))

    mpath = OUT / "manifest.json"
    if mpath.exists():
        MANIFEST.update(json.loads(mpath.read_text()))

    try:
        if "static" in stages:
            run_static(client, today.isoformat(), (today - dt.timedelta(days=365)).isoformat(), args.refresh)
        if "range" in stages:
            run_range(client, today - dt.timedelta(days=args.range_days), today, args.refresh)
        if "daily" in stages:
            run_daily(client, today, args.detail_days, args.intraday_days, args.refresh)
        if "activities" in stages:
            run_activities(client, args.activity_days, args.refresh)
        if "extra" in stages:
            run_extra(client, today, args.refresh)
    finally:
        MANIFEST["_meta"] = {"exported_at": dt.datetime.now().isoformat(timespec="seconds"),
                             "range_days": args.range_days, "detail_days": args.detail_days,
                             "intraday_days": args.intraday_days, "activity_days": args.activity_days}
        mpath.write_text(json.dumps(MANIFEST, indent=1, default=str))

    counts = {}
    for k, v in MANIFEST.items():
        if k != "_meta":
            counts[v["status"]] = counts.get(v["status"], 0) + 1
    log.info("DONE. endpoint results: %s -> %s", counts, OUT)
    return 0


if __name__ == "__main__":
    sys.exit(main())
