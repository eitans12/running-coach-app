"""
TrainingPeaks (coach plan) -> Supabase -> Google Sheet, for ai-running-coach.

Why: Eitan's human coach plans his workouts in TrainingPeaks. TrainingPeaks
auto-syncs the next ~15 days of structured workouts into his Garmin Connect
calendar. This script READS that calendar (it never creates, moves or deletes
anything in Garmin), keeps the workouts that came from TrainingPeaks, and:

  1. upserts them into Supabase `coach_planned_workouts` (source of truth),
  2. mirrors them into a separate tab of the workouts Google Sheet that the
     Gemini coach (Spark) already reads, so Spark can learn the coach's method
     and compare it with what was actually run,
  3. keeps one Google Calendar event per upcoming coach workout at 18:30
     Israel time (created, updated, or removed as the coach changes the plan;
     only events carrying this script's private tag are ever touched).

It is separate from Spark's own plan (`planned_workouts`), so nothing here is
ever pushed back into Garmin by garmin_workout_builder.py.

No new accounts or paid services: it reuses the Garmin login, the Supabase
service key and the Google service account the other workflows already use.

Env:   GARMIN_EMAIL, GARMIN_PASSWORD, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY,
       APP_USER_ID
       TP_LOOKBACK_DAYS (default 21), TP_LOOKAHEAD_DAYS (default 21)
       CALENDAR_ID (default "primary"), TP_EVENT_TIME (default "18:30")
       DRY_RUN=1 -> only print what was found (raw fields too), write nothing.
File:  google_credentials.json (optional; without it the sheet step is skipped)
"""

import json
import os
from datetime import date, datetime, timedelta, timezone

from garminconnect import Garmin

DRY_RUN = os.environ.get("DRY_RUN", "") not in ("", "0", "false")
LOOKBACK = int(os.environ.get("TP_LOOKBACK_DAYS", "21"))
LOOKAHEAD = int(os.environ.get("TP_LOOKAHEAD_DAYS", "21"))
USER_ID = os.environ.get("APP_USER_ID")

WORKOUTS_SHEET_ID = "1_u5tOrkLwZTlwcK-I8ubLQ_2QgkOAvVbhBkvCw4jOOQ"   # same sheet Spark reads
TAB_TITLE = "תוכנית המאמן (TrainingPeaks)"
TAB_HEADER = ["תאריך", "יום", "שם האימון", "ספורט", "משך מתוכנן (דק')",
              "מרחק מתוכנן (ק\"מ)", "מבנה האימון", "הערות המאמן", "עודכן"]
HEB_DAYS = ["שני", "שלישי", "רביעי", "חמישי", "שישי", "שבת", "ראשון"]


# --------------------------------------------------------------------------
# Garmin reads
# --------------------------------------------------------------------------
def _get(client, path, params=None):
    return client.connectapi(path, params=params) if params else client.connectapi(path)


def _months(start, end):
    out, y, m = [], start.year, start.month
    while (y, m) <= (end.year, end.month):
        out.append((y, m - 1))                      # Garmin month is 0-indexed
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def calendar_workouts(client, start, end):
    """Distinct workout calendar items between start and end (inclusive)."""
    seen, out = set(), []
    for (y, m0) in _months(start, end):
        data = _get(client, f"/calendar-service/year/{y}/month/{m0}") or {}
        for it in data.get("calendarItems", []) or []:
            if (it or {}).get("itemType") != "workout":
                continue
            d = it.get("date")
            if not d or not (start.isoformat() <= d <= end.isoformat()):
                continue
            key = it.get("id") or (d, it.get("workoutId"))
            if key in seen:
                continue
            seen.add(key)
            out.append(it)
    return out


def _scalars(d):
    return {k: v for k, v in (d or {}).items()
            if not isinstance(v, (dict, list)) and v not in (None, "")}


def _mentions_tp(*dicts):
    for d in dicts:
        for k, v in _scalars(d).items():
            if "trainingpeaks" in f"{k} {v}".lower().replace(" ", ""):
                return True
        for k in ("workoutProvider", "author", "sportType"):
            sub = (d or {}).get(k)
            if isinstance(sub, dict) and "trainingpeaks" in json.dumps(sub).lower():
                return True
    return False


# --------------------------------------------------------------------------
# Workout detail -> readable summary
# --------------------------------------------------------------------------
def _pace(mps):
    if not mps:
        return None
    sec = 1000.0 / mps
    return f"{int(sec // 60)}:{int(round(sec % 60)):02d}"


def _end(step):
    key = ((step.get("endCondition") or {}).get("conditionTypeKey") or "")
    val = step.get("endConditionValue")
    if key == "distance" and val:
        return f"{val / 1000:.2f} ק\"מ"
    if key == "time" and val:
        m, s = divmod(int(val), 60)
        return f"{m}:{s:02d} דק'"
    if key == "lap.button":
        return "עד לחיצת הקפה"
    return key or ""


def _target(step):
    key = ((step.get("targetType") or {}).get("workoutTargetTypeKey") or "")
    a, b = step.get("targetValueOne"), step.get("targetValueTwo")
    zone = step.get("zoneNumber")
    if key == "pace.zone" and a and b:
        lo, hi = sorted([a, b])                      # m/s: faster = bigger
        return f"קצב {_pace(hi)}-{_pace(lo)} לק\"מ"
    if key == "heart.rate.zone":
        if a and b:
            return f"דופק {int(min(a, b))}-{int(max(a, b))}"
        if zone:
            return f"אזור דופק {zone}"
    if key and key != "no.target":
        return f"{key}{f' {zone}' if zone else ''}"
    return ""


def _steps_text(steps, indent=""):
    lines = []
    for st in steps or []:
        if st.get("type") == "RepeatGroupDTO" or st.get("numberOfIterations"):
            lines.append(f"{indent}{st.get('numberOfIterations')}x:")
            lines += _steps_text(st.get("workoutSteps"), indent + "  ")
            continue
        kind = ((st.get("stepType") or {}).get("stepTypeKey") or "")
        parts = [p for p in (kind, _end(st), _target(st), st.get("description")) if p]
        lines.append(indent + " | ".join(parts))
    return lines


def summarize(detail):
    steps = []
    for seg in detail.get("workoutSegments") or []:
        steps += seg.get("workoutSteps") or []
    dur = detail.get("estimatedDurationInSecs")
    dist = detail.get("estimatedDistanceInMeters")
    return {
        "title": detail.get("workoutName"),
        "sport": ((detail.get("sportType") or {}).get("sportTypeKey")),
        "description": detail.get("description"),
        "planned_duration_sec": int(dur) if dur else None,
        "planned_distance_km": round(dist / 1000.0, 2) if dist else None,
        "steps_summary": "\n".join(_steps_text(steps)) or None,
        "structure": steps or None,
    }


# --------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------
def write_supabase(rows, start, end):
    from supabase import create_client
    sb = create_client(os.environ["SUPABASE_URL"], os.environ["SUPABASE_SERVICE_ROLE_KEY"])
    now = datetime.now(timezone.utc).isoformat()
    for r in rows:
        r.update(user_id=USER_ID, last_seen_at=now, removed_at=None)
    if rows:
        sb.table("coach_planned_workouts").upsert(
            rows, on_conflict="user_id,garmin_schedule_id").execute()
    # A workout the coach deleted/moved disappears from the calendar: mark it,
    # never delete it (the history of what was planned is useful to Spark).
    present = {r["garmin_schedule_id"] for r in rows}
    old = (sb.table("coach_planned_workouts").select("id,garmin_schedule_id")
           .eq("user_id", USER_ID).is_("removed_at", "null")
           .gte("workout_date", start.isoformat()).lte("workout_date", end.isoformat())
           .execute().data) or []
    gone = [o["id"] for o in old if o["garmin_schedule_id"] not in present]
    if gone:
        sb.table("coach_planned_workouts").update({"removed_at": now}).in_("id", gone).execute()
    print(f"supabase: upserted {len(rows)}, marked {len(gone)} as removed.")
    return (sb.table("coach_planned_workouts").select("*").eq("user_id", USER_ID)
            .is_("removed_at", "null").order("workout_date").execute().data) or []


def write_sheet(rows):
    if not os.path.exists("google_credentials.json"):
        print("sheet step skipped (no google_credentials.json).")
        return
    import gspread
    from google.oauth2.service_account import Credentials
    creds = Credentials.from_service_account_file(
        "google_credentials.json", scopes=["https://www.googleapis.com/auth/spreadsheets"])
    sh = gspread.authorize(creds).open_by_key(WORKOUTS_SHEET_ID)
    try:
        ws = sh.worksheet(TAB_TITLE)                 # only this tab is ever touched
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=TAB_TITLE, rows=400, cols=len(TAB_HEADER))
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    values = [TAB_HEADER]
    for r in rows:
        d = date.fromisoformat(r["workout_date"])
        dur = r.get("planned_duration_sec")
        values.append([
            r["workout_date"], HEB_DAYS[d.weekday()], r.get("title") or "",
            r.get("sport") or "", round(dur / 60) if dur else "",
            r.get("planned_distance_km") or "", r.get("steps_summary") or "",
            r.get("description") or "", stamp,
        ])
    ws.clear()
    ws.update(values=values, range_name="A1")
    print(f"sheet: wrote {len(values) - 1} row(s) to tab '{TAB_TITLE}'.")


# --------------------------------------------------------------------------
# Google Calendar: one event per coach workout, at 18:30 Israel time
# --------------------------------------------------------------------------
CALENDAR_ID = os.environ.get("CALENDAR_ID") or "primary"
TZ = "Asia/Jerusalem"
EVENT_TIME = os.environ.get("TP_EVENT_TIME", "18:30")
TAG = "tp_sync"                                    # private extended property


def _event_body(r, keep_extra=""):
    lines = []
    if r.get("planned_distance_km"):
        lines.append(f"מרחק מתוכנן: {r['planned_distance_km']} ק\"מ")
    if r.get("planned_duration_sec"):
        lines.append(f"משך מתוכנן: {round(r['planned_duration_sec'] / 60)} דק'")
    if r.get("steps_summary"):
        lines += ["", "מבנה האימון:", r["steps_summary"]]
    if r.get("description"):
        lines += ["", "הערות המאמן:", r["description"]]
    lines += ["", "נוסף אוטומטית מתוכנית המאמן ב-TrainingPeaks. "
                  "שינוי של המאמן יעדכן או יסיר את האירוע."]
    desc = "\n".join(lines)
    if keep_extra:
        desc += "\n\n" + keep_extra
    return desc


def _post_run_block(desc):
    """Keep any athlete feedback block Spark wrote into the event."""
    import re
    m = re.search(r"###POST_RUN###.*?###END_POST_RUN###", desc or "", re.S)
    return m.group(0) if m else ""


def _times(day, start_hhmm, minutes):
    from zoneinfo import ZoneInfo
    h, m = (int(x) for x in start_hhmm.split(":"))
    st = datetime.combine(date.fromisoformat(day), datetime.min.time()).replace(
        hour=h, minute=m, tzinfo=ZoneInfo(TZ))
    en = st + timedelta(minutes=minutes)
    return ({"dateTime": st.isoformat(), "timeZone": TZ},
            {"dateTime": en.isoformat(), "timeZone": TZ})


def write_calendar(rows):
    """Create/update/remove events this script owns. It never touches an event
    without its own private tag, and never touches past days."""
    if not os.path.exists("google_credentials.json"):
        print("calendar step skipped (no google_credentials.json).")
        return
    from zoneinfo import ZoneInfo
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_service_account_file(
        "google_credentials.json", scopes=["https://www.googleapis.com/auth/calendar.events"])
    cal = build("calendar", "v3", credentials=creds, cache_discovery=False)

    today = datetime.now(ZoneInfo(TZ)).date().isoformat()
    wanted = {r["garmin_schedule_id"]: r for r in rows if r["workout_date"] >= today}

    existing, token = {}, None
    while True:
        resp = cal.events().list(
            calendarId=CALENDAR_ID, privateExtendedProperty=f"{TAG}=1",
            timeMin=_times(today, "00:00", 0)[0]["dateTime"], singleEvents=True,
            showDeleted=False, pageToken=token).execute()
        for ev in resp.get("items", []):
            sid = ((ev.get("extendedProperties") or {}).get("private") or {}).get("tp_schedule_id")
            if sid:
                existing.setdefault(sid, []).append(ev)
        token = resp.get("nextPageToken")
        if not token:
            break

    created = updated = removed = 0
    for sid, r in wanted.items():
        minutes = round((r.get("planned_duration_sec") or 3600) / 60)
        evs = existing.pop(sid, [])
        for dup in evs[1:]:                          # never keep duplicates
            cal.events().delete(calendarId=CALENDAR_ID, eventId=dup["id"]).execute()
            removed += 1
        ev = evs[0] if evs else None
        hhmm = EVENT_TIME
        if ev:                                       # keep a time he moved it to by hand
            st = (ev.get("start") or {}).get("dateTime") or ""
            if st[:10] == r["workout_date"]:
                hhmm = st[11:16]
        start, end = _times(r["workout_date"], hhmm, minutes)
        body = {
            "summary": f"🏃 {r.get('title') or 'אימון'}",
            "description": _event_body(r, _post_run_block(ev.get("description") if ev else "")),
            "start": start, "end": end,
            "extendedProperties": {"private": {TAG: "1", "tp_schedule_id": sid}},
        }
        if ev:
            changed = (ev.get("summary") != body["summary"]
                       or (ev.get("description") or "") != body["description"]
                       or (ev.get("start") or {}).get("dateTime", "")[:16] != start["dateTime"][:16]
                       or (ev.get("end") or {}).get("dateTime", "")[:16] != end["dateTime"][:16])
            if changed:
                cal.events().patch(calendarId=CALENDAR_ID, eventId=ev["id"], body=body).execute()
                updated += 1
        else:
            cal.events().insert(calendarId=CALENDAR_ID, body=body).execute()
            created += 1

    for sid, evs in existing.items():               # coach removed/moved it
        for ev in evs:
            cal.events().delete(calendarId=CALENDAR_ID, eventId=ev["id"]).execute()
            removed += 1
    print(f"calendar: {created} created, {updated} updated, {removed} removed "
          f"(calendar '{CALENDAR_ID}', {EVENT_TIME} {TZ}).")


# --------------------------------------------------------------------------
def main():
    today = date.today()
    start, end = today - timedelta(days=LOOKBACK), today + timedelta(days=LOOKAHEAD)

    client = Garmin(os.environ["GARMIN_EMAIL"], os.environ["GARMIN_PASSWORD"])
    client.login()

    items = calendar_workouts(client, start, end)
    print(f"{len(items)} workout(s) on the Garmin calendar {start}..{end}.")

    rows, details = [], {}
    for it in items:
        wid = it.get("workoutId")
        if wid not in details:
            try:
                details[wid] = _get(client, f"/workout-service/workout/{wid}") or {}
            except Exception as e:
                print(f"  ! could not read workout {wid}: {e}")
                details[wid] = {}
        det = details[wid]
        is_tp = _mentions_tp(it, det)
        if DRY_RUN:
            print(f"- {it.get('date')} '{it.get('title')}' wid={wid} tp={is_tp}")
            print(f"    item:   {json.dumps(_scalars(it), ensure_ascii=False)}")
            print(f"    detail: {json.dumps(_scalars(det), ensure_ascii=False)}")
            for k in ("workoutProvider", "author", "sharedWithUsers"):
                if det.get(k) is not None:
                    print(f"    {k}: {json.dumps(det.get(k), ensure_ascii=False)[:300]}")
        if not is_tp:
            continue
        row = summarize(det)
        row.update(source="trainingpeaks", workout_date=it.get("date"),
                   garmin_workout_id=str(wid), garmin_schedule_id=str(it.get("id")))
        row["title"] = row["title"] or it.get("title")
        rows.append(row)
        if DRY_RUN:
            print("    summary:\n      " + (row["steps_summary"] or "").replace("\n", "\n      "))

    print(f"{len(rows)} of them came from TrainingPeaks.")
    if DRY_RUN:
        print("DRY_RUN: nothing written.")
        return
    current = write_supabase(rows, start, end)
    try:
        write_sheet(current)
    except Exception as e:                           # never fail the DB step over the sheet
        print(f"sheet step failed: {e}")
    try:
        write_calendar(current)
    except Exception as e:                           # e.g. calendar not shared for writing yet
        print(f"calendar step failed: {e}")


if __name__ == "__main__":
    main()
