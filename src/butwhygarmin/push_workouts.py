"""
push_workouts.py

Example: builds a small training week as structured Garmin workouts with
heart-rate targets, uploads them to Garmin Connect and schedules them in the
calendar -- the watch picks them up on its next sync. Use it as a template
and replace plan() with your own sessions.

    python push_workouts.py                    # dry run: build + validate, write JSON, upload nothing
    python push_workouts.py --upload           # upload + schedule (skips names that already exist)
    python push_workouts.py --start 2026-12-07 # first day of the plan (default: next Monday)
    python push_workouts.py --remove           # undo: delete every workout whose name starts with PREFIX

Heart-rate targets are custom bpm ranges. Adjust the HR_* constants below to
the zones configured on your watch (the defaults assume HRmax 190:
Z1 95-113, Z2 114-132, Z3 133-151, Z4 152-170, Z5 171-190).
Sprints/strides have no HR target on purpose: heart rate lags far behind
in 20-second efforts, so they are steered by speed/feel instead.
"""

import argparse
import datetime as dt
import json
import os
import sys
from pathlib import Path

from dotenv import load_dotenv
from garminconnect import Garmin
from garminconnect.workout import (
    ConditionType,
    CyclingWorkout,
    ExecutableStep,
    RepeatGroup,
    RunningWorkout,
    StepType,
    StrengthWorkout,
    TargetType,
    WorkoutSegment,
    create_repeat_group,
    create_strength_exercise_step,
    create_strength_rest_step,
    create_strength_timed_step,
)

from butwhygarmin import secrets_store

PROJECT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT / ".env")
OUT = PROJECT / "workouts_out"  # JSON copies of what was built (git-ignored)
PREFIX = "Example"  # every workout is named "<PREFIX> <name>"; --remove deletes by this prefix

# --------------------------------------------------------------------------
# step builders
# --------------------------------------------------------------------------

_STEP = {
    "warmup": (StepType.WARMUP, "warmup", 1),
    "cooldown": (StepType.COOLDOWN, "cooldown", 2),
    "interval": (StepType.INTERVAL, "interval", 3),
    "recovery": (StepType.RECOVERY, "recovery", 4),
}


def step(kind: str, minutes: float, hr: tuple[int, int] | None = None, note: str | None = None) -> ExecutableStep:
    """Timed step, optionally with a custom heart-rate range (bpm)."""
    type_id, key, order = _STEP[kind]
    if hr:
        target = {"workoutTargetTypeId": TargetType.HEART_RATE_ZONE,
                  "workoutTargetTypeKey": "heart.rate.zone", "displayOrder": 1}
    else:
        target = {"workoutTargetTypeId": TargetType.NO_TARGET,
                  "workoutTargetTypeKey": "no.target", "displayOrder": 1}
    return ExecutableStep(
        stepOrder=0,  # renumbered later
        stepType={"stepTypeId": type_id, "stepTypeKey": key, "displayOrder": order},
        endCondition={"conditionTypeId": ConditionType.TIME, "conditionTypeKey": "time",
                      "displayOrder": 2, "displayable": True},
        endConditionValue=float(round(minutes * 60)),
        targetType=target,
        targetValueOne=float(hr[0]) if hr else None,
        targetValueTwo=float(hr[1]) if hr else None,
        description=note,
    )


def repeat(times: int, *steps) -> RepeatGroup:
    return create_repeat_group(times, list(steps), 0)


def reps(category: str, exercise: str, n: int, note: str | None = None) -> ExecutableStep:
    return create_strength_exercise_step(category, 0, n, exercise_name=exercise, description=note)


def hold(category: str, exercise: str, seconds: int, note: str | None = None) -> ExecutableStep:
    return create_strength_timed_step(category, 0, seconds, exercise_name=exercise, description=note)


def rest(seconds: int) -> ExecutableStep:
    return create_strength_rest_step(seconds, 0)


def renumber(steps, start: int = 1) -> int:
    """Garmin needs a unique, depth-first stepOrder across the whole workout."""
    n = start
    for s in steps:
        s.stepOrder = n
        n += 1
        if isinstance(s, RepeatGroup):
            n = renumber(s.workoutSteps, n)
    return n


def duration(steps) -> int:
    total = 0
    for s in steps:
        if isinstance(s, RepeatGroup):
            total += s.numberOfIterations * duration(s.workoutSteps)
        elif s.endCondition and s.endCondition.get("conditionTypeKey") == "time":
            total += int(s.endConditionValue or 0)
        elif s.endCondition and s.endCondition.get("conditionTypeKey") == "reps":
            total += int((s.endConditionValue or 0) * 3)  # ~3 s per rep, estimate only
    return total


def build(cls, sport: dict, name: str, steps, note: str):
    renumber(steps)
    return cls(
        workoutName=f"{PREFIX} {name}",
        description=note,
        estimatedDurationInSecs=duration(steps),
        workoutSegments=[WorkoutSegment(segmentOrder=1, sportType=sport, workoutSteps=steps)],
    )


RUN = {"sportTypeId": 1, "sportTypeKey": "running", "displayOrder": 1}
BIKE = {"sportTypeId": 2, "sportTypeKey": "cycling", "displayOrder": 2}
STRENGTH = {"sportTypeId": 5, "sportTypeKey": "strength_training", "displayOrder": 5}

# heart-rate ranges (bpm) -- adjust to your own zones
HR_WARM = (100, 130)
HR_EASY = (114, 135)      # Z2 with a little headroom
HR_Z2 = (114, 132)        # strict Z2 for low-impact cardio
HR_THRESH = (150, 160)    # top Z3 / low Z4, threshold effort
HR_VO2 = (160, 175)       # Z4-Z5; HR lags ~2 min into each rep

# --------------------------------------------------------------------------
# the plan
# --------------------------------------------------------------------------


def plan(start: dt.date):
    """Return [(date, workout), ...]. Day offsets are relative to `start`."""

    def day(offset: int) -> str:
        return (start + dt.timedelta(days=offset)).isoformat()

    return [
        (day(0), build(RunningWorkout, RUN, "Hill Sprints", [
            step("warmup", 10, HR_WARM, "Treadmill 1 %, easy pace"),
            repeat(6,
                   step("interval", 1 / 3, None, "Hill sprint: 6 % incline, strong but NOT all-out"),
                   step("recovery", 100 / 60, None, "Walk, incline down")),
            step("cooldown", 10, HR_WARM, "Easy jog"),
        ], "Neuromuscular stimulus at low volume.")),

        (day(0), build(StrengthWorkout, STRENGTH, "Core Activation", [
            repeat(2, reps("SQUAT", "SQUAT", 8, "Light (RPE 5-6), clean technique"), rest(60)),
            repeat(2, reps("CALF_RAISE", "STANDING_CALF_RAISE", 15, "Lower slowly (3 s)"), rest(45)),
            repeat(2, hold("PLANK", "PLANK", 40), rest(30)),
            repeat(2, hold("PLANK", "SIDE_PLANK", 60, "30 s per side"), rest(30)),
            repeat(2, reps("HIP_STABILITY", "DEAD_BUG", 10, "Per side, back flat"), rest(30)),
        ], "Right after the hill sprints, about 15 min.")),

        (day(1), build(CyclingWorkout, BIKE, "Bike Threshold 3x10", [
            step("warmup", 15, (100, 135), "Cadence 85-95, last 3 min a bit faster"),
            repeat(3,
                   step("interval", 10, HR_THRESH, "Threshold: RPE 7"),
                   step("recovery", 4, None, "Very easy spinning")),
            step("cooldown", 10, None, "Cool down"),
        ], "Key bike session of the week.")),

        (day(2), build(RunningWorkout, RUN, "Easy Run 60", [
            step("warmup", 10, (105, 130), "Start very easy"),
            step("interval", 44, HR_EASY, "Zone 2, conversational pace"),
            repeat(4,
                   step("interval", 1 / 3, None, "Stride: fast but relaxed, not a sprint"),
                   step("recovery", 70 / 60, None, "Easy jog")),
        ], "Longest run of the week.")),

        (day(3), build(CyclingWorkout, BIKE, "Bike Easy 40", [
            step("warmup", 5, (95, 115), "Very light gear, high cadence (90+)"),
            step("interval", 30, (100, 125), "Z1-Z2, steady. No pressure -- if HR goes above 125, shift down"),
            step("cooldown", 5, None, "Cool down"),
        ], "Recovery day: blood flow only.")),
    ]


# --------------------------------------------------------------------------


def summarize(date: str, w) -> str:
    lines = [f"{date}  {w.workoutName}  (~{w.estimatedDurationInSecs // 60} min, {w.sportType['sportTypeKey']})"]

    def walk(steps, indent=4):
        for s in steps:
            if isinstance(s, RepeatGroup):
                lines.append(" " * indent + f"{s.numberOfIterations}x [")
                walk(s.workoutSteps, indent + 4)
                lines.append(" " * indent + "]")
            else:
                ec = s.endCondition.get("conditionTypeKey")
                amt = f"{s.endConditionValue / 60:.1f} min" if ec == "time" else f"{int(s.endConditionValue)} {ec}"
                what = getattr(s, "exerciseName", None) or s.stepType["stepTypeKey"]
                hr = f"  HR {int(s.targetValueOne)}-{int(s.targetValueTwo)}" if s.targetValueOne else ""
                lines.append(" " * indent + f"{what:<30} {amt:>9}{hr}")
    walk(w.workoutSegments[0].workoutSteps)
    return "\n".join(lines)


def login() -> Garmin:
    client = Garmin(
        email=secrets_store.get_secret("GARMIN_EMAIL"),
        password=secrets_store.get_secret("GARMIN_PASSWORD"),
    )
    client.login(os.path.expanduser(os.getenv("GARMIN_TOKEN_STORE", "~/.garminconnect")))
    return client


def existing_workouts(client: Garmin) -> dict:
    items = client.get_workouts(0, 200, my_workouts_only=True) or []
    return {w.get("workoutName"): w.get("workoutId") for w in items if (w.get("workoutName") or "").startswith(PREFIX)}


def _next_monday() -> dt.date:
    today = dt.date.today()
    return today + dt.timedelta(days=7 - today.weekday())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--upload", action="store_true", help="upload and schedule (default: dry run)")
    ap.add_argument("--remove", action="store_true", help=f"delete all workouts named '{PREFIX} ...'")
    ap.add_argument("--start", type=dt.date.fromisoformat, default=_next_monday(),
                    help="first day of the plan, YYYY-MM-DD (default: next Monday)")
    args = ap.parse_args()

    workouts = plan(args.start)
    OUT.mkdir(parents=True, exist_ok=True)
    for date, w in workouts:
        print(summarize(date, w), "\n")
        (OUT / f"{date}_{w.workoutName.replace(' ', '_')}.json").write_text(
            json.dumps(w.to_dict(), ensure_ascii=False, indent=1))

    if args.remove:
        client = login()
        for name, wid in existing_workouts(client).items():
            client.delete_workout(wid)
            print("deleted", name, wid)
        return 0

    if not args.upload:
        print(f"Dry run OK: {len(workouts)} workouts validated, JSON in {OUT}. Nothing uploaded.")
        return 0

    client = login()
    already = existing_workouts(client)
    log = []
    for date, w in workouts:
        if w.workoutName in already:
            print(f"skip (exists): {w.workoutName}")
            continue
        created = client.upload_workout(w.to_dict())
        wid = created["workoutId"]
        sched = client.schedule_workout(wid, date)
        log.append({"date": date, "name": w.workoutName, "workoutId": wid,
                    "scheduleId": (sched or {}).get("workoutScheduleId")})
        print(f"uploaded + scheduled {date}: {w.workoutName} (id {wid})")
    (OUT / "uploaded.json").write_text(json.dumps(log, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
