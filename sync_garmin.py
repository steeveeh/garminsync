import json
import os
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import requests
from google.oauth2.service_account import Credentials

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_URL = f"{BASE_URL}/personalapitoken-service/personal-api/personal-api-key/token"
TAB_NAME = "Garmin_Rich"

HEADERS = [
    "Date",
    "Resting HR (bpm)",
    "HRV Last Night (ms)",
    "HRV 7d Avg (ms)",
    "HRV Status",
    "Sleep Score",
    "Total Sleep (min)",
    "Deep Sleep (min)",
    "REM Sleep (min)",
    "Body Battery High",
    "Body Battery Low",
    "Avg Stress",
    "Steps",
    "VO2 Max",
    "Activities",
    "Run Distance (km)",
    "Run Duration (min)",
    "Run Avg Pace (min/km)",
    "Run Avg HR (bpm)",
    "Run Max HR (bpm)",
    "Run Avg Cadence (spm)",
]


def get_access_token(api_key: str) -> str:
    resp = requests.post(
        TOKEN_URL,
        headers={"Authorization": f"ApiKey {api_key}"},
        timeout=30,
    )
    resp.raise_for_status()
    text = resp.text.strip().strip('"')
    if text.startswith("{"):
        return resp.json().get("access_token", "")
    return text


def api_get(token: str, path: str, params: dict | None = None):
    for attempt in range(3):
        resp = requests.get(
            f"{BASE_URL}{path}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params=params,
            timeout=30,
        )
        if resp.status_code in (204, 404):
            return None
        if resp.status_code == 429:
            wait_s = 15 * (attempt + 1)
            print(f"Rate limited on {path}; sleeping {wait_s}s...")
            time.sleep(wait_s)
            continue
        resp.raise_for_status()
        return resp.json() if resp.text.strip() else None
    resp.raise_for_status()
    return None


def format_pace(speed_mps: float | None) -> str:
    if not speed_mps or speed_mps <= 0:
        return ""
    sec_per_km = 1000.0 / speed_mps
    mins = int(sec_per_km // 60)
    secs = int(round(sec_per_km % 60))
    if secs == 60:
        mins += 1
        secs = 0
    return f"{mins}:{secs:02d}"


def build_row_for_date(token: str, date_str: str) -> list:
    # 1. Daily summary (RHR, steps, stress)
    summary = api_get(
        token,
        "/usersummary-service/usersummary/daily",
        params={"calendarDate": date_str},
    ) or {}
    if isinstance(summary, list):
        summary = summary[0] if summary else {}

    rhr = summary.get("restingHeartRate") or ""
    steps = summary.get("totalSteps") or ""
    avg_stress = summary.get("averageStressLevel") or ""

    # 2. HRV
    hrv_raw = api_get(token, f"/hrv-service/hrv/{date_str}") or {}
    hrv_summary = hrv_raw.get("hrvSummary") or hrv_raw
    hrv_last_night = hrv_summary.get("lastNightAvg") or ""
    hrv_weekly_avg = hrv_summary.get("weeklyAvg") or ""
    hrv_status = hrv_summary.get("status") or ""

    # 3. Sleep
    sleep_raw = api_get(
        token,
        "/sleep-service/sleep/dailySleep",
        params={"date": date_str},
    ) or {}
    sleep_dto = sleep_raw.get("dailySleepDTO") or sleep_raw
    sleep_scores = sleep_dto.get("sleepScores") or {}
    overall_score = (
        sleep_scores.get("overall", {}).get("value")
        if isinstance(sleep_scores.get("overall"), dict)
        else ""
    )
    deep_min = round(sleep_dto["deepSleepSeconds"] / 60) if sleep_dto.get("deepSleepSeconds") else ""
    rem_min = round(sleep_dto["remSleepSeconds"] / 60) if sleep_dto.get("remSleepSeconds") else ""
    light_min = round(sleep_dto["lightSleepSeconds"] / 60) if sleep_dto.get("lightSleepSeconds") else 0
    total_sleep_min = (
        (deep_min or 0) + (rem_min or 0) + light_min
        if any([deep_min, rem_min, light_min])
        else ""
    )

    # 4. Body Battery
    bb_raw = api_get(
        token,
        "/wellness-service/wellness/bodyBattery/reports/daily",
        params={"startDate": date_str, "endDate": date_str},
    )
    bb_entry = bb_raw[0] if isinstance(bb_raw, list) and bb_raw else (bb_raw or {})
    bb_values = [
        pt[1] for pt in (bb_entry.get("bodyBatteryValuesArray") or [])
        if isinstance(pt, list) and len(pt) >= 2 and pt[1] is not None
    ]
    bb_high = bb_entry.get("charged") if not bb_values else max(bb_values)
    bb_low = bb_entry.get("drained") if not bb_values else min(bb_values)
    if bb_high is None:
        bb_high = ""
    if bb_low is None:
        bb_low = ""

    # 5. VO2 Max
    vo2_raw = api_get(token, f"/metrics-service/metrics/maxmet/daily/{date_str}/{date_str}")
    vo2_entry = vo2_raw[0] if isinstance(vo2_raw, list) and vo2_raw else (vo2_raw or {})
    generic_vo2 = vo2_entry.get("generic") or vo2_entry
    vo2_max = generic_vo2.get("vo2MaxPreciseValue") or generic_vo2.get("vo2MaxValue") or ""

    # 6. Activities (Running + Strength)
    activities = api_get(
        token,
        "/activitylist-service/activities/search/activities",
        params={"start": 0, "limit": 20, "startDate": date_str, "endDate": date_str},
    ) or []
    if isinstance(activities, dict):
        activities = activities.get("activityList") or []

    activity_names = []
    run_dist_m = 0.0
    run_dur_s = 0.0
    run_weighted_hr = 0.0
    run_max_hr = 0
    run_weighted_cadence = 0.0
    run_cadence_dur = 0.0

    for act in activities:
        type_key = (act.get("activityType") or {}).get("typeKey", "")
        name = act.get("activityName") or type_key or "Activity"
        activity_names.append(name)

        if "running" in type_key.lower() or "running" in name.lower():
            dist = float(act.get("distance") or 0)
            dur = float(act.get("duration") or 0)
            avg_hr = float(act.get("averageHR") or 0)
            max_hr = int(act.get("maxHR") or 0)
            cadence = float(
                act.get("averageRunningCadenceInStepsPerMinute")
                or act.get("avgRunCadence")
                or 0
            )

            run_dist_m += dist
            run_dur_s += dur
            if avg_hr and dur:
                run_weighted_hr += avg_hr * dur
            if max_hr > run_max_hr:
                run_max_hr = max_hr
            if cadence and dur:
                run_weighted_cadence += cadence * dur
                run_cadence_dur += dur

    run_dist_km = round(run_dist_m / 1000.0, 2) if run_dist_m > 0 else ""
    run_dur_min = round(run_dur_s / 60.0, 1) if run_dur_s > 0 else ""
    run_avg_pace = format_pace(run_dist_m / run_dur_s) if run_dist_m > 0 and run_dur_s > 0 else ""
    run_avg_hr = round(run_weighted_hr / run_dur_s) if run_weighted_hr > 0 and run_dur_s > 0 else ""
    run_max_hr_out = run_max_hr if run_max_hr > 0 else ""
    run_avg_cadence = (
        round(run_weighted_cadence / run_cadence_dur)
        if run_weighted_cadence > 0 and run_cadence_dur > 0
        else ""
    )

    return [
        date_str,
        rhr,
        hrv_last_night,
        hrv_weekly_avg,
        hrv_status,
        overall_score,
        total_sleep_min,
        deep_min,
        rem_min,
        bb_high,
        bb_low,
        avg_stress,
        steps,
        vo2_max,
        ", ".join(activity_names),
        run_dist_km,
        run_dur_min,
        run_avg_pace,
        run_avg_hr,
        run_max_hr_out,
        run_avg_cadence,
    ]


def resolve_target_dates() -> list[str]:
    london_today = datetime.now(ZoneInfo("Europe/London")).date()
    start_str = os.environ.get("START_DATE", "").strip()
    end_str = os.environ.get("END_DATE", "").strip()

    if start_str or end_str:
        start_d = date.fromisoformat(start_str) if start_str else london_today - timedelta(days=2)
        end_d = date.fromisoformat(end_str) if end_str else london_today
        if end_d < start_d:
            raise ValueError(f"END_DATE ({end_d}) cannot be earlier than START_DATE ({start_d})")
        num_days = (end_d - start_d).days + 1
        return [(start_d + timedelta(days=i)).isoformat() for i in range(num_days)]

    # Default daily rolling window: D-2, D-1, Today
    return [(london_today - timedelta(days=offset)).isoformat() for offset in (2, 1, 0)]


def main():
    garmin_api_key = os.environ["GARMIN_PERSONAL_API_KEY"].strip()
    sheet_id = os.environ["GOOGLE_SHEET_ID"].strip()
    sa_info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])

    target_dates = resolve_target_dates()
    print(f"Syncing {len(target_dates)} day(s): {target_dates[0]} -> {target_dates[-1]}")

    creds = Credentials.from_service_account_info(
        sa_info,
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )
    gc = gspread.authorize(creds)
    spreadsheet = gc.open_by_key(sheet_id)

    try:
        ws = spreadsheet.worksheet(TAB_NAME)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=TAB_NAME, rows=3000, cols=len(HEADERS))
        ws.append_row(HEADERS, value_input_option="USER_ENTERED")

    existing_values = ws.get_all_values()
    if not existing_values:
        ws.append_row(HEADERS, value_input_option="USER_ENTERED")
        existing_values = [HEADERS]
    elif existing_values[0] != HEADERS:
        ws.update("A1", [HEADERS], value_input_option="USER_ENTERED")

    date_to_row_idx = {
        row[0]: idx + 1
        for idx, row in enumerate(existing_values[1:], start=1)
        if row and row[0]
    }

    token = get_access_token(garmin_api_key)
    is_backfill = len(target_dates) > 5

    batch_updates = []
    rows_to_append = []

    for i, date_str in enumerate(target_dates, start=1):
        row_data = build_row_for_date(token, date_str)
        if date_str in date_to_row_idx:
            row_num = date_to_row_idx[date_str]
            batch_updates.append({"range": f"A{row_num}", "values": [row_data]})
        else:
            rows_to_append.append(row_data)

        if is_backfill:
            if i % 15 == 0 or i == len(target_dates):
                print(f"Fetched {i}/{len(target_dates)} days ({date_str})...")
            time.sleep(0.25)  # Gentle pacing on multi-month backfills

    if batch_updates:
        ws.batch_update(batch_updates, value_input_option="USER_ENTERED")
        print(f"Batch-updated {len(batch_updates)} existing row(s).")

    if rows_to_append:
        ws.append_rows(rows_to_append, value_input_option="USER_ENTERED")
        print(f"Batch-appended {len(rows_to_append)} new row(s).")


if __name__ == "__main__":
    main()
