"""Planning advisories from NWS data and verified work-plan limits."""
from datetime import date, datetime, time, timedelta, timezone
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


ACTIVITIES = {"climb": "Tower climb", "crane": "Crane lift"}
_warning = re.compile(r"^(?:high wind|extreme wind|tornado|severe thunderstorm|ice storm|winter storm|blizzard|"
                      r"flash flood|extreme heat|excessive heat|extreme cold|snow squall) (?:warning|watch)$", re.I)
_advisory = re.compile(r"^(?:wind|winter weather|freezing rain|dense fog|heat|cold weather) advisory$", re.I)
_storm = re.compile(r"\b(thunderstorms?|lightning)\b", re.I)
_snow_ice = re.compile(r"\b(freezing rain|freezing drizzle|sleet|ice|snow|hail)\b", re.I)
_wet_low_visibility = re.compile(r"\b(rain|showers?|drizzle|fog)\b", re.I)
_wind_mph = re.compile(r"(?:(?:\d+(?:\.\d+)?) to )?(\d+(?:\.\d+)?) mph", re.I)


def wind_activities(crew: dict) -> list[str]:
    if crew.get("access_method") in ("CLIMB", "CLIMB_GIN_POLE"):
        return ["climb"]
    if any(day.get("crane") for day in (crew.get("work_plan") or {}).get("days", [])):
        return ["crane"]
    return []


def _timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _plan_by_date(start: date | None, crew: dict, holds: set[str]) -> dict[date, dict]:
    if start is None:
        return {}
    planned = {}
    day = start
    for work_day in (crew.get("work_plan") or {}).get("days", []):
        while day.weekday() >= 5 or day.isoformat() in holds:
            day += timedelta(days=1)
        planned[day] = work_day
        day += timedelta(days=1)
    return planned


def _work_windows(day: date, work_day: dict, zone: ZoneInfo) -> list[tuple[datetime, datetime]]:
    midnight = datetime.combine(day, time.min, zone)
    phases = work_day.get("phases") or []
    if not phases:
        start = datetime.combine(day, time(8), zone)
        end = datetime.combine(day, time(17), zone)
        return [(start.astimezone(timezone.utc), end.astimezone(timezone.utc))]
    windows = []
    for phase in phases:
        hour, minute = map(int, phase["start_time"].split(":"))
        start = midnight + timedelta(hours=hour, minutes=minute)
        hour, minute = map(int, phase["end_time"].split(":"))
        end = midnight + timedelta(hours=hour, minutes=minute)
        windows.append((start.astimezone(timezone.utc), end.astimezone(timezone.utc)))
    return windows


def _overlap(windows: list[tuple[datetime, datetime]], start: datetime, end: datetime) -> datetime | None:
    return min((max(start, a) for a, b in windows if max(start, a) < min(end, b)), default=None)


def _wind_reason(hour: dict, activity: str, limits: dict, at: datetime) -> tuple[dict | None, bool]:
    sustained = _wind_mph.fullmatch(hour.get("wind_speed") or "")
    checks = {
        "sustained_mph": (float(sustained[1]) if sustained else None, "sustained wind"),
        "gust_mph": (hour.get("gust_mph"), "wind gust"),
    }
    missing = False
    exceeded = []
    for key, (reading, label) in checks.items():
        limit = limits.get(key)
        if limit is None:
            continue
        if reading is None:
            missing = True
        elif reading >= limit:
            exceeded.append((reading - limit, reading, label, limit))
    if not exceeded:
        return None, missing
    excess, reading, label, limit = max(exceeded)
    return {
        "severity": "risk", "at": at.isoformat(), "strength": excess,
        "message": f"{ACTIVITIES[activity]} forecast {label} {reading:g} mph. Approved maximum {limit:g} mph.",
    }, missing


def assess(weather: dict, decision: dict, crew: dict, limits: dict, *, now: datetime | None = None) -> dict:
    if not weather.get("available") or not weather.get("time_zone"):
        return {}
    try:
        zone = ZoneInfo(weather["time_zone"])
    except ZoneInfoNotFoundError:
        return {}
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(zone).date()
    start = date.fromisoformat(decision["start_date"]) if decision.get("start_date") else None
    end = date.fromisoformat(decision["work_end_date"]) if decision.get("work_end_date") else None
    holds = {entry["work_date"] for entry in decision.get("weather_hold_history", [])}
    planned = _plan_by_date(start, crew, holds)
    available_activities = wind_activities(crew)
    hours = [(at, _timestamp(hour.get("end_time")) or at + timedelta(hours=1), hour)
             for hour in weather.get("hours", []) if (at := _timestamp(hour.get("start_time")))]
    alerts = [(a, b, alert) for alert in weather.get("alerts") or []
              if (a := _timestamp(alert.get("starts_at"))) and (b := _timestamp(alert.get("ends_at")))]
    days = {}
    for offset in range(8):
        day = today + timedelta(days=offset)
        if day.weekday() >= 5 or day.isoformat() in holds or (start and day < start) or (end and day > end):
            continue
        work_day = planned.get(day, {})
        windows = _work_windows(day, work_day, zone)
        activity = None
        if start and work_day.get("crane"):
            activity = "crane"
        elif start and "climb" in available_activities:
            activity = "climb"
        approved = limits.get(activity) if activity else None
        flags = {}
        wind_checked = False
        wind_missing = False
        for a, b, alert in alerts:
            at = _overlap(windows, max(a, now), b)
            event = alert["event"]
            if at and (_warning.fullmatch(event) or _advisory.fullmatch(event)):
                flags[alert["id"]] = {"severity": "risk" if _warning.fullmatch(event) else "check",
                                      "at": at.isoformat(), "message": f"NWS {event} overlaps the workday review window."}
        for a, b, hour in hours:
            at = _overlap(windows, max(a, now), b)
            if not at:
                continue
            conditions = hour.get("conditions") or ""
            if _storm.search(conditions):
                flags.setdefault("storm", {"severity": "risk", "at": at.isoformat(),
                                           "message": f"{conditions}. Review outdoor work and the lightning plan."})
            elif _snow_ice.search(conditions):
                flags.setdefault("winter", {"severity": "check", "at": at.isoformat(),
                                            "message": f"{conditions}. Check footing and equipment on site."})
            elif _wet_low_visibility.search(conditions):
                flags.setdefault("visibility", {"severity": "check", "at": at.isoformat(),
                                                "message": f"{conditions}. Check footing and visibility."})
            if approved:
                wind_checked = True
                reason, missing = _wind_reason(hour, activity, approved, at)
                wind_missing = wind_missing or missing
                if reason and reason["strength"] > flags.get("wind", {}).get("strength", -1):
                    flags["wind"] = reason
        if flags or activity:
            days[day.isoformat()] = {
                "reasons": [{k: v for k, v in flag.items() if k != "strength"}
                            for flag in sorted(flags.values(), key=lambda flag: (flag["severity"] != "risk", flag["at"]))],
                "wind_limit_pending": ACTIVITIES[activity] if activity and not approved else None,
                "wind_data_incomplete": wind_checked and wind_missing,
                "default_shift": {"start": windows[0][0].isoformat(), "end": windows[0][1].isoformat()}
                if not work_day.get("phases") else None,
            }
    return days
