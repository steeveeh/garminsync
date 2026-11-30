import json
import os
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import gspread
import requests
from google.oauth2.service_account import Credentials

BASE_URL = "https://personal.connectapi.garmin.com"
TOKEN_URL = f"{BASE_URL}/personalapitoken-service/personal-api/personal-api-key/token"
TAB_NAME = "Garmin_Rich"
MONTHLY_TAB_NAME = "Monthly_Summary"
YEARLY_TAB_NAME = "Yearly_Summary"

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
    "Awake Sleep (min)",
    "Body Battery High",
    "Body Battery Low",
    "Avg Stress",
    "Steps",
    "VO2 Max",
    "Training Status",
    "Acute Load",
    "Load Ratio",
    "Activities",
    "Strength Duration (min)",
    "Run Distance (km)",
    "Run Duration (min)",
    "Run Avg Pace (min/km)",
    "Run Avg HR (bpm)",
    "Run Max HR (bpm)",
    "Run Avg Cadence (spm)",
    "Run Elevation Gain (m)",
]

SUMMARY_HEADERS = [
    "Period",
    "Days Tracked",
    "Run Days",
    "Total Run (km)",
    "Avg Run Pace (min/km)",
    "Avg Run HR (bpm)",
    "Avg Run Cadence (spm)",
    "Total Run Elevation (m)",
    "Strength Days",
    "Total Strength (min)",
    "Avg VO2 Max",
    "Peak VO2 Max",
    "Avg Resting HR (bpm)",
    "Avg HRV (ms)",
    "Avg Sleep Score",
    "Avg Total Sleep (min)",
    "Avg Body Battery High",
    "Avg Stress",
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
    for attempt in range(6):
        resp = requests.get(
            f"{BASE_URL}{path}",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            params=params,
            timeout=30,
        )
        if resp.status_code in (204, 404):
            return None
        if resp.status_code == 429:
            retry_after = resp.headers.get("Retry-After")
            wait_s = (
                int(retry_after) + 2
                if (retry_after and retry_after.isdigit())
                else min(65, 20 * (attempt + 1))
            )
            print(f"Rate limited (429) on {path}; sleeping {wait_s}s...")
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


def iter_subranges(start_d: date, end_d: date, max_days: int = 28):
    cur = start_d
    while cur <= end_d:
        sub_end = min(end_d, cur + timedelta(days=max_days - 1))
        yield cur.isoformat(), sub_end.isoformat()
        cur = sub_end + timedelta(days=1)


def prefetch_bulk_maps(token: str, start_d: date, end_d: date):
    bb_map = {}
    vo2_map = {}
    acts_by_date = defaultdict(list)

    for s_str, e_str in iter_subranges(start_d, end_d, max_days=28):
        bb_raw = api_get(
            token,
            "/wellness-service/wellness/bodyBattery/reports/daily",
            params={"startDate": s_str, "endDate": e_str},
        ) or []
        if isinstance(bb_raw, dict):
            bb_raw = [bb_raw]
        for entry in bb_raw:
            d_key = (entry.get("calendarDate") or entry.get("date") or "")[:10]
            if not d_key:
                continue
            vals = [
                pt[1]
                for pt in (entry.get("bodyBatteryValuesArray") or [])
                if isinstance(pt, list) and len(pt) >= 2 and pt[1] is not None
            ]
            high = entry.get("charged") if not vals else max(vals)
            low = entry.get("drained") if not vals else min(vals)
            bb_map[d_key] = (
                "" if high is None else high,
                "" if low is None else low,
            )

    for s_str, e_str in iter_subranges(start_d, end_d, max_days=28):
        vo2_raw = api_get(token, f"/metrics-service/metrics/maxmet/daily/{s_str}/{e_str}") or []
        if isinstance(vo2_raw, dict):
            vo2_raw = [vo2_raw]
        for entry in vo2_raw:
            generic = entry.get("generic") or entry
            d_key = (generic.get("calendarDate") or entry.get("calendarDate") or "")[:10]
            val = generic.get("vo2MaxPreciseValue") or generic.get("vo2MaxValue")
            if d_key and val is not None:
                vo2_map[d_key] = val

    for s_str, e_str in iter_subranges(start_d, end_d, max_days=28):
        acts = api_get(
            token,
            "/activitylist-service/activities/search/activities",
            params={"start": 0, "limit": 100, "startDate": s_str, "endDate": e_str},
        ) or []
        if isinstance(acts, dict):
            acts = acts.get("activityList") or []
        for act in acts:
            start_local = act.get("startTimeLocal") or act.get("startTimeGMT") or ""
            d_key = start_local[:10]
            if d_key:
                acts_by_date[d_key].append(act)

    return bb_map, vo2_map, acts_by_date


def build_row_for_date(token: str, date_str: str, bb_map: dict, vo2_map: dict, acts_by_date: dict) -> list:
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

    hrv_raw = api_get(token, f"/hrv-service/hrv/{date_str}") or {}
    hrv_summary = hrv_raw.get("hrvSummary") or hrv_raw
    hrv_last_night = hrv_summary.get("lastNightAvg") or ""
    hrv_weekly_avg = hrv_summary.get("weeklyAvg") or ""
    hrv_status = hrv_summary.get("status") or ""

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
    awake_min = round(sleep_dto["awakeSleepSeconds"] / 60) if sleep_dto.get("awakeSleepSeconds") else ""
    light_min = round(sleep_dto["lightSleepSeconds"] / 60) if sleep_dto.get("lightSleepSeconds") else 0
    total_sleep_min = (
        (deep_min or 0) + (rem_min or 0) + light_min
        if any([deep_min, rem_min, light_min])
        else ""
    )

    ts_raw = api_get(token, f"/metrics-service/metrics/trainingstatus/aggregated/{date_str}") or {}
    latest_ts = (ts_raw.get("mostRecentTrainingStatus") or {}).get("latestTrainingStatusData") or {}
    device_ts = next(iter(latest_ts.values()), {}) if isinstance(latest_ts, dict) else {}
    training_status = device_ts.get("trainingStatusFeedbackPhrase") or ""
    acute_load_dto = device_ts.get("acuteTrainingLoadDTO") or {}
    acute_load = acute_load_dto.get("dailyTrainingLoadAcute") or ""
    load_ratio = acute_load_dto.get("dailyAcuteChronicWorkloadRatio") or ""

    bb_high, bb_low = bb_map.get(date_str, ("", ""))
    vo2_max = vo2_map.get(date_str, "")
    activities = acts_by_date.get(date_str, [])

    activity_names = []
    strength_dur_s = 0.0
    run_dist_m = 0.0
    run_dur_s = 0.0
    run_elev_m = 0.0
    run_weighted_hr = 0.0
    run_max_hr = 0
    run_weighted_cadence = 0.0
    run_cadence_dur = 0.0

    for act in activities:
        type_key = (act.get("activityType") or {}).get("typeKey", "")
        name = act.get("activityName") or type_key or "Activity"
        activity_names.append(name)

        dur = float(act.get("duration") or 0)
        if "strength" in type_key.lower() or "strength" in name.lower():
            strength_dur_s += dur

        if "running" in type_key.lower() or "running" in name.lower():
            dist = float(act.get("distance") or 0)
            elev = float(act.get("elevationGain") or 0)
            avg_hr = float(act.get("averageHR") or 0)
            max_hr = int(act.get("maxHR") or 0)
            cadence = float(
                act.get("averageRunningCadenceInStepsPerMinute")
                or act.get("avgRunCadence")
                or 0
            )

            run_dist_m += dist
            run_dur_s += dur
            run_elev_m += elev
            if avg_hr and dur:
                run_weighted_hr += avg_hr * dur
            if max_hr > run_max_hr:
                run_max_hr = max_hr
            if cadence and dur:
                run_weighted_cadence += cadence * dur
                run_cadence_dur += dur

    strength_dur_min = round(strength_dur_s / 60.0, 1) if strength_dur_s > 0 else ""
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
    run_elev_out = round(run_elev_m) if run_elev_m > 0 else ""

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
        awake_min,
        bb_high,
        bb_low,
        avg_stress,
        steps,
        vo2_max,
        training_status,
        acute_load,
        load_ratio,
        ", ".join(activity_names),
        strength_dur_min,
        run_dist_km,
        run_dur_min,
        run_avg_pace,
        run_avg_hr,
        run_max_hr_out,
        run_avg_cadence,
        run_elev_out,
    ]


def to_float(val) -> float | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def mean_or_blank(vals: list[float], decimals: int = 1):
    if not vals:
        return ""
    avg = sum(vals) / len(vals)
    return round(avg) if decimals == 0 else round(avg, decimals)


def aggregate_rows(rows: list[list], key_len: int) -> list[list]:
    """Roll up daily Garmin_Rich rows by YYYY-MM (key_len=7) or YYYY (key_len=4)."""
    buckets = defaultdict(list)
    for row in rows:
        if not row or not row[0] or len(str(row[0]).strip()) < key_len:
            continue
        period = str(row[0]).strip()[:key_len]
        buckets[period].append(row)

    out_rows = []
    # Sort newest period first so top rows are always the most recent months/years
    for period in sorted(buckets.keys(), reverse=True):
        p_rows = buckets[period]
        days_tracked = len(p_rows)

        rhr_vals, hrv_vals, sleep_scores, sleep_mins = [], [], [], []
        bb_highs, stress_vals, vo2_vals = [], [], []
        strength_days, strength_mins = 0, 0.0
        run_days, run_km_total, run_min_total, run_elev_total = 0, 0.0, 0.0, 0.0
        run_hr_vals, run_cad_vals = [], []

        for r in p_rows:
            # Pad short rows safely
            r = r + [""] * max(0, len(HEADERS) - len(r))
            if (v := to_float(r[1])) is not None:
                rhr_vals.append(v)
            if (v := to_float(r[2])) is not None:
                hrv_vals.append(v)
            if (v := to_float(r[5])) is not None:
                sleep_scores.append(v)
            if (v := to_float(r[6])) is not None:
                sleep_mins.append(v)
            if (v := to_float(r[10])) is not None:
                bb_highs.append(v)
            if (v := to_float(r[12])) is not None:
                stress_vals.append(v)
            if (v := to_float(r[14])) is not None:
                vo2_vals.append(v)

            s_dur = to_float(r[19])
            if s_dur is not None and s_dur > 0:
                strength_days += 1
                strength_mins += s_dur

            r_km = to_float(r[20])
            r_min = to_float(r[21])
            if r_km is not None and r_km > 0:
                run_days += 1
                run_km_total += r_km
                if r_min is not None and r_min > 0:
                    run_min_total += r_min
            if (v := to_float(r[23])) is not None:
                run_hr_vals.append(v)
            if (v := to_float(r[25])) is not None:
                run_cad_vals.append(v)
            if (v := to_float(r[26])) is not None:
                run_elev_total += v

        avg_pace = ""
        if run_km_total > 0 and run_min_total > 0:
            speed_mps = (run_km_total * 1000.0) / (run_min_total * 60.0)
            avg_pace = format_pace(speed_mps)

        out_rows.append([
            period,
            days_tracked,
            run_days,
            round(run_km_total, 1),
            avg_pace,
            mean_or_blank(run_hr_vals, 1),
            mean_or_blank(run_cad_vals, 0),
            round(run_elev_total) if run_elev_total > 0 else 0,
            strength_days,
            round(strength_mins, 1),
            mean_or_blank(vo2_vals, 1),
            round(max(vo2_vals), 1) if vo2_vals else "",
            mean_or_blank(rhr_vals, 1),
            mean_or_blank(hrv_vals, 1),
            mean_or_blank(sleep_scores, 1),
            mean_or_blank(sleep_mins, 0),
            mean_or_blank(bb_highs, 1),
            mean_or_blank(stress_vals, 1),
        ])

    return out_rows


def write_summary_tab(spreadsheet, title: str, rows: list[list]):
    try:
        ws = spreadsheet.worksheet(title)
    except gspread.WorksheetNotFound:
        ws = spreadsheet.add_worksheet(title=title, rows=max(200, len(rows) + 10), cols=len(SUMMARY_HEADERS))
    ws.clear()
    ws.update("A1", [SUMMARY_HEADERS] + rows, value_input_option="USER_ENTERED")
    print(f"Rebuilt {title} with {len(rows)} row(s).")


def rebuild_summaries_and_sort(spreadsheet, ws_rich):
    all_values = ws_rich.get_all_values()
    if len(all_values) <= 1:
        return

    data_rows = [r for r in all_values[1:] if r and r[0].strip()]
    # Deduplicate by Date (keep latest) and sort chronologically
    by_date = {r[0].strip()[:10]: r for r in data_rows}
    sorted_rows = [by_date[d] for d in sorted(by_date.keys())]

    if sorted_rows != data_rows:
        ws_rich.clear()
        ws_rich.update("A1", [HEADERS] + sorted_rows, value_input_option="USER_ENTERED")
        print(f"Sorted {TAB_NAME} chronologically ({len(sorted_rows)} rows).")

    monthly_rows = aggregate_rows(sorted_rows, key_len=7)
    yearly_rows = aggregate_rows(sorted_rows, key_len=4)

    write_summary_tab(spreadsheet, MONTHLY_TAB_NAME, monthly_rows)
    write_summary_tab(spreadsheet, YEARLY_TAB_NAME, yearly_rows)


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

    return [(london_today - timedelta(days=offset)).isoformat() for offset in (2, 1, 0)]


def main():
    garmin_api_key = os.environ["GARMIN_PERSONAL_API_KEY"].strip()
    sheet_id = os.environ["GOOGLE_SHEET_ID"].strip()
    sa_info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])

    target_dates = resolve_target_dates()
    start_d = date.fromisoformat(target_dates[0])
    end_d = date.fromisoformat(target_dates[-1])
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

    print("Pre-fetching Body Battery, VO2 Max, and Activities in range chunks...")
    bb_map, vo2_map, acts_by_date = prefetch_bulk_maps(token, start_d, end_d)

    batch_updates = []
    rows_to_append = []

    for i, date_str in enumerate(target_dates, start=1):
        row_data = build_row_for_date(token, date_str, bb_map, vo2_map, acts_by_date)
        if date_str in date_to_row_idx:
            row_num = date_to_row_idx[date_str]
            batch_updates.append({"range": f"A{row_num}", "values": [row_data]})
        else:
            rows_to_append.append(row_data)

        if is_backfill:
            if i % 15 == 0 or i == len(target_dates):
                print(f"Fetched {i}/{len(target_dates)} days ({date_str})...")
            time.sleep(2.2)

    if batch_updates:
        ws.batch_update(batch_updates, value_input_option="USER_ENTERED")
        print(f"Batch-updated {len(batch_updates)} existing row(s).")

    if rows_to_append:
        ws.append_rows(rows_to_append, value_input_option="USER_ENTERED")
        print(f"Batch-appended {len(rows_to_append)} new row(s).")

    # Sort Garmin_Rich chronologically and rebuild Monthly_Summary + Yearly_Summary
    rebuild_summaries_and_sort(spreadsheet, ws)


if __name__ == "__main__":
    main()
