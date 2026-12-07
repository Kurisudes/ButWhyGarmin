from butwhygarmin import garmin_sync


def test_none_if_negative():
    assert garmin_sync._none_if_negative(None) is None
    assert garmin_sync._none_if_negative(-1) is None
    assert garmin_sync._none_if_negative(0) == 0
    assert garmin_sync._none_if_negative(42) == 42


def test_extract_activity_row():
    activity = {
        "activityId": 123,
        "activityName": "Morning Run",
        "startTimeLocal": "2026-03-01 07:30:00",
        "activityType": {"typeKey": "running"},
        "duration": 1800.0,
        "distance": 5420.0,
        "averageHR": 148.6,
        "maxHR": 169.2,
        "calories": 385.4,
        "elevationGain": 42.3,
        "activityTrainingLoad": 68.4,
        "aerobicTrainingEffect": 3.2,
        "anaerobicTrainingEffect": 0.4,
    }
    assert garmin_sync._extract_activity_row(activity) == (
        123,
        "2026-03-01",
        "running",
        30.0,
        3.2,
        0.4,
        "Morning Run",
        "07:30",
        5.42,
        149,
        169,
        385,
        42.3,
        68.4,
    )


def test_extract_activity_row_tolerates_missing_fields():
    assert garmin_sync._extract_activity_row({"activityId": 1}) == (
        1,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
        None,
    )


def test_readiness_fields():
    data = [
        {
            "score": 62,
            "acuteLoad": 410,
            "level": "MODERATE",
            "feedbackShort": "GOOD_SLEEP_HISTORY",
            "recoveryTime": 600,
        }
    ]
    score, load, summary = garmin_sync._extract_readiness_fields(data)
    assert (score, load) == (62, 410)
    assert summary == "MODERATE readiness (62/100) -- Good Sleep History, 10.0h recovery remaining"


def test_readiness_fields_without_data():
    assert garmin_sync._extract_readiness_fields([]) == (None, None, None)
    assert garmin_sync._extract_readiness_fields(None) == (None, None, None)


def test_parse_device_profile_forerunner_165():
    payload = {
        "PrimaryTrainingDevice": {"deviceId": None},
        "WearableDevices": {
            "deviceWeights": [{"deviceId": 111, "primaryWearableDevice": True}]
        },
        "RegisteredDevices": [
            {
                "deviceId": 111,
                "productDisplayName": "Forerunner 165",
                "applicationKey": "forerunner165",
                "deviceStatus": "active",
                "trainingReadinessCapable": False,
                "trainingStatusCapable": False,
                "acuteTrainingLoadCapable": False,
                "hrvStatusCapable": True,
                "sleepScoreCapable": True,
                "bodyBatteryCapable": True,
                "allDayStressCapable": True,
                "vo2MaxRunCapable": True,
                "vo2MaxBikeCapable": False,
                "racePredictionsRunCapable": True,
                "respirationCapable": True,
                "pulseOxSleepCapable": True,
            }
        ],
    }
    profile = garmin_sync._parse_device_profile(payload)
    assert profile["display_name"] == "Forerunner 165"
    assert profile["training_readiness_capable"] == 0
    assert profile["acute_load_capable"] == 0
    assert profile["hrv_status_capable"] == 1
    assert profile["vo2max_run_capable"] == 1
    assert garmin_sync._supports(profile, "training_readiness_capable") is False
    assert garmin_sync._supports(profile, "hrv_status_capable") is True


def test_parse_device_profile_forerunner_965_merges_multi_device():
    payload = {
        "PrimaryTrainingDevice": {"deviceId": 965},
        "RegisteredDevices": [
            {
                "deviceId": 965,
                "productDisplayName": "Forerunner 965",
                "applicationKey": "forerunner965",
                "deviceStatus": "active",
                "trainingReadinessCapable": True,
                "acuteTrainingLoadCapable": True,
                "vo2MaxRunCapable": True,
                "vo2MaxBikeCapable": False,
            },
            {
                "deviceId": 540,
                "productDisplayName": "Edge 540",
                "applicationKey": "edge540",
                "deviceStatus": "active",
                "trainingReadinessCapable": False,
                "acuteTrainingLoadCapable": True,
                "vo2MaxRunCapable": False,
                "vo2MaxBikeCapable": True,
            },
        ],
    }
    profile = garmin_sync._parse_device_profile(payload)
    assert profile["display_name"] == "Forerunner 965"
    assert profile["training_readiness_capable"] == 1
    assert profile["vo2max_run_capable"] == 1
    assert profile["vo2max_bike_capable"] == 1


def test_extract_heart_rate_and_stress_peak_times():
    # Offset is +01:00 (2026-11-30 00:00 local == 2026-11-29 23:00 GMT).
    # 1796039160000 ms UTC == 2026-11-30 11:46 UTC == 12:46 local (+1h).
    hr_payload = {
        "startTimestampGMT": "2026-11-29T23:00:00.0",
        "startTimestampLocal": "2026-11-30T00:00:00.0",
        "restingHeartRate": 56,
        "minHeartRate": 51,
        "maxHeartRate": 124,
        "heartRateValues": [
            [1795993200000, 61],
            [1796039160000, 124],
            [1796039220000, None],
        ],
    }
    hr = garmin_sync._extract_heart_rate_fields(hr_payload)
    assert hr == {"rhr": 56, "hr_min": 51, "hr_max": 124, "hr_max_time": "12:46"}

    stress_payload = {
        "startTimestampGMT": "2026-11-29T23:00:00.0",
        "startTimestampLocal": "2026-11-30T00:00:00.0",
        "avgStressLevel": 26,
        "maxStressLevel": 98,
        "stressValuesArray": [
            [1795993200000, -1],
            [1796039160000, 87],
        ],
    }
    stress = garmin_sync._extract_stress_fields(stress_payload)
    assert stress == {"stress_avg": 26, "stress_max": 98, "stress_max_time": "12:46"}


def test_extract_sleep_and_hrv_fields():
    sleep_payload = {
        "dailySleepDTO": {
            "sleepTimeSeconds": 23220,
            "deepSleepSeconds": 6600,
            "lightSleepSeconds": 10500,
            "remSleepSeconds": 6120,
            "awakeSleepSeconds": 0,
            "sleepStartTimestampLocal": 1795990280000,
            "sleepEndTimestampLocal": 1796013500000,
            "sleepScores": {"overall": {"value": 82}},
            "averageRespirationValue": 12.0,
        },
        "avgOvernightHrv": 50.0,
    }
    sl = garmin_sync._extract_sleep_fields(sleep_payload)
    assert sl["sleep_score"] == 82
    assert sl["sleep_duration_mins"] == 387
    assert sl["sleep_deep_mins"] == 110
    assert sl["sleep_rem_mins"] == 102
    assert sl["sleep_overnight_hrv"] == 50
    assert sl["sleep_start_local"] is not None

    hrv_payload = {
        "hrvSummary": {
            "status": "NONE",
            "weeklyAvg": 49,
            "lastNightAvg": 50,
            "feedbackPhrase": "ONBOARDING_1",
        }
    }
    hrv = garmin_sync._extract_hrv_fields(hrv_payload)
    assert hrv == {
        "hrv_status": "NONE",
        "hrv_last_night_avg": 50,
        "hrv_weekly_avg": 49,
        "hrv_feedback": "ONBOARDING_1",
    }


def test_sync_staleness_tracking(db_path):
    assert garmin_sync.get_last_sync_at(db_path) is None
    assert garmin_sync.is_sync_stale(db_path, max_age_mins=60) is True
    assert garmin_sync.is_sync_stale(db_path, max_age_mins=0) is False

    garmin_sync._record_last_sync_at(db_path)
    assert garmin_sync.get_last_sync_at(db_path) is not None
    assert garmin_sync.is_sync_stale(db_path, max_age_mins=60) is False
