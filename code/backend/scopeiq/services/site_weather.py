"""Forecasts and nearby station observations for a site's stored coordinates."""
import asyncio
from collections import OrderedDict
import csv
from datetime import date, datetime, time, timedelta, timezone
from math import ceil, isfinite
import os
import re
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

NWS = "https://api.weather.gov"
IEM_ASOS = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
_cache: OrderedDict[tuple[float, float], tuple[float, dict]] = OrderedDict()
_history_cache: OrderedDict[tuple[float, float, date], tuple[float, dict]] = OrderedDict()
_archive_cache: OrderedDict[tuple[str, date], tuple[float, list[dict]]] = OrderedDict()
_duration = re.compile(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?")
_mph_per_unit = {"wmoUnit:km_h-1": 0.621371, "wmoUnit:m_s-1": 2.236936,
                 "wmoUnit:mi_h-1": 1, "wmoUnit:kn": 1.150779}
_wind_directions = ("N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW")
GridInterval = tuple[datetime, datetime, Any]


async def _read(client: httpx.AsyncClient, url: str | None, *, params: dict | None = None) -> dict | None:
    if not url or not url.startswith(f"{NWS}/"):
        return None
    try:
        response = await client.get(url, params=params)
        response.raise_for_status()
        payload = response.json()
        return payload if isinstance(payload, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


def _mph(value: float | None, unit: str | None) -> int | None:
    factor = _mph_per_unit.get(unit)
    return round(value * factor) if value is not None and factor is not None else None


def _intervals(series: dict) -> list[GridInterval]:
    intervals = []
    for item in series.get("values", []):
        value = item.get("value")
        start, _, duration = item["validTime"].partition("/")
        match = _duration.fullmatch(duration)
        if value is not None and match:
            days, hours, minutes, seconds = (int(part or 0) for part in match.groups())
            begins = datetime.fromisoformat(start)
            intervals.append((begins, begins + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds), value))
    return intervals


def _period_at(intervals: list[GridInterval], hour: datetime) -> GridInterval | None:
    return next((period for period in intervals if period[0] <= hour < period[1]), None)


def _at(intervals: list[GridInterval], hour: datetime):
    period = _period_at(intervals, hour)
    return period[2] if period else None


def _forecast_hours(forecast: dict, grid: dict, now: datetime) -> list[dict]:
    fields = {name: grid.get(name) or {} for name in (
        "temperature", "probabilityOfPrecipitation", "windSpeed", "windDirection", "windGust", "weather", "skyCover",
    )}
    intervals = {name: _intervals(series) for name, series in fields.items()}
    gusts = intervals["windGust"]
    gust_unit = fields["windGust"].get("uom")
    hours = {}
    for period in forecast.get("periods") or []:
        start = datetime.fromisoformat(period["startTime"])
        hours[start] = {
            "start_time": period["startTime"], "conditions": period.get("shortForecast"),
            "end_time": period.get("endTime"),
            "temperature": period.get("temperature"), "temperature_unit": period.get("temperatureUnit"),
            "precipitation_chance": (period.get("probabilityOfPrecipitation") or {}).get("value"),
            "wind_speed": period.get("windSpeed"), "wind_direction": period.get("windDirection"),
            "gust_mph": _mph(_at(gusts, start), gust_unit),
        }

    temperatures = intervals["temperature"]
    wind_speeds = intervals["windSpeed"]
    coverage = temperatures + wind_speeds
    if coverage:
        current_hour = now.replace(minute=0, second=0, microsecond=0)
        first = max(current_hour, min(period[0] for period in coverage))
        end = min(current_hour + timedelta(days=8), max(period[1] for period in coverage))
        temperature_unit = fields["temperature"].get("uom")
        wind_unit = fields["windSpeed"].get("uom")
        for offset in range(ceil((end - first) / timedelta(hours=1))):
            start = first + timedelta(hours=offset)
            if start in hours:
                continue
            temperature = _at(temperatures, start)
            if temperature is not None and temperature_unit == "wmoUnit:degC":
                temperature = temperature * 9 / 5 + 32
            elif temperature_unit != "wmoUnit:degF":
                temperature = None
            wind = _mph(_at(wind_speeds, start), wind_unit)
            if temperature is None and wind is None:
                continue
            precip = _period_at(intervals["probabilityOfPrecipitation"], start)
            wind_degrees = _at(intervals["windDirection"], start)
            sky = _at(intervals["skyCover"], start)
            weather = _at(intervals["weather"], start) or []
            conditions = ", ".join(item["weather"].replace("_", " ").capitalize() for item in weather if item.get("weather"))
            hours[start] = {
                "start_time": start.isoformat(),
                "end_time": (start + timedelta(hours=1)).isoformat(),
                "conditions": conditions or (f"{sky}% cloud cover" if sky is not None else None),
                "temperature": temperature, "temperature_unit": "F",
                "precipitation_chance": precip[2] if precip else None,
                "precipitation_period_hours": (precip[1] - precip[0]) / timedelta(hours=1) if precip else None,
                "wind_speed": f"{wind} mph" if wind is not None else None,
                "wind_direction": _wind_directions[round(wind_degrees / 22.5) % 16] if wind_degrees is not None else None,
                "gust_mph": _mph(_at(gusts, start), gust_unit),
                "grid_forecast": True,
            }
    return [hours[hour] for hour in sorted(hours)]


async def _stations(client: httpx.AsyncClient, stations_url: str | None) -> list[tuple[str, str, str]]:
    stations = await _read(client, stations_url)
    found = []
    for station in ((stations or {}).get("features") or [])[:2]:
        info = station.get("properties") or {}
        station_url = station.get("id") or info.get("@id")
        if station_url:
            station_id = info.get("stationIdentifier") or station_url.rsplit("/", 1)[-1]
            found.append((station_url, station_id, info.get("name") or station_id))
    return found


def _nws_reading(data: dict) -> dict:
    temp = data.get("temperature") or {}
    temperature = temp.get("value")
    if temperature is not None and temp.get("unitCode") == "wmoUnit:degC":
        temperature = round(temperature * 9 / 5 + 32)
    wind = data.get("windSpeed") or {}
    gust = data.get("windGust") or {}
    return {
        "at": data["timestamp"], "conditions": data.get("textDescription"),
        "temperature": temperature, "wind_mph": _mph(wind.get("value"), wind.get("unitCode")),
        "gust_mph": _mph(gust.get("value"), gust.get("unitCode")),
    }


async def _observation(client: httpx.AsyncClient, stations_url: str | None) -> dict | None:
    for station_url, _, name in await _stations(client, stations_url):
        reading = await _read(client, f"{station_url}/observations/latest")
        data = (reading or {}).get("properties") or {}
        if data.get("timestamp"):
            return {"station": name, **_nws_reading(data)}
    return None


def _weather_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=4, headers={
        "Accept": "application/geo+json",
        "User-Agent": os.getenv("SCOPEIQ_WEATHER_USER_AGENT") or "ScopeIQ/1.0 (US site weather)",
    })


async def _fetch(latitude: float, longitude: float) -> dict:
    point = f"{latitude:.4f},{longitude:.4f}"
    async with _weather_client() as client:
        lookup = await _read(client, f"{NWS}/points/{point}")
        location = (lookup or {}).get("properties") or {}
        if not location:
            return {"available": False, "reason": "unavailable"}
        hourly, grid, observation, alerts = await asyncio.gather(
            _read(client, location.get("forecastHourly")),
            _read(client, location.get("forecastGridData")),
            _observation(client, location.get("observationStations")),
            _read(client, f"{NWS}/alerts", params={"active": "true", "point": point}),
        )

    forecast = (hourly or {}).get("properties") or {}
    now = datetime.now(timezone.utc)
    hours = _forecast_hours(forecast, (grid or {}).get("properties") or {}, now)
    active_alerts = None
    if alerts is not None and isinstance(alerts.get("features"), list):
        active_alerts = [
            {"id": alert.get("id") or alert["properties"]["id"], "event": alert["properties"]["event"],
             "headline": alert["properties"].get("headline"), "starts_at": alert["properties"].get("onset")
             or alert["properties"].get("effective"), "ends_at": alert["properties"].get("ends")
             or alert["properties"].get("expires")}
            for alert in alerts["features"] if (alert.get("properties") or {}).get("event")
        ]
    if not hours and observation is None and active_alerts is None:
        return {"available": False, "reason": "unavailable"}
    return {"available": True, "time_zone": location.get("timeZone"),
            "fetched_at": now.isoformat(), "forecast_updated_at": forecast.get("updateTime"),
            "hours": hours, "observation": observation, "alerts": active_alerts}


def _site_coordinates(site: dict) -> tuple[float, float] | None:
    try:
        latitude = float(site.get("LATITUDE"))
        longitude = float(site.get("LONGITUDE"))
    except (TypeError, ValueError):
        return None
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180) or (latitude, longitude) == (0, 0):
        return None
    return round(latitude, 4), round(longitude, 4)


def _store(cache: OrderedDict, key: Any, value: Any, ttl: int) -> None:
    cache[key] = (monotonic() + ttl, value)
    cache.move_to_end(key)
    if len(cache) > 256:
        cache.popitem(last=False)


async def for_site(site: dict) -> dict:
    key = _site_coordinates(site)
    if key is None:
        return {"available": False, "reason": "missing_coordinates"}
    cached = _cache.get(key)
    if cached and cached[0] > monotonic():
        return cached[1]
    try:
        async with asyncio.timeout(12):
            result = await _fetch(*key)
    except (TimeoutError, TypeError, ValueError, KeyError):
        result = {"available": False, "reason": "unavailable"}
    if not result["available"]:
        return result
    ttl = 300 if result["hours"] and result["alerts"] is not None else 60
    _store(_cache, key, result, ttl)
    return result


def _number(raw: str | None) -> float | None:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if isfinite(value) else None


async def _archived_week(client: httpx.AsyncClient, station_id: str, day: date) -> list[dict]:
    week_start = day - timedelta(days=day.weekday())
    key = (station_id, week_start)
    cached = _archive_cache.get(key)
    if cached and cached[0] > monotonic():
        return cached[1]
    # Include neighboring UTC dates because a site's local day can cross midnight UTC.
    first = week_start - timedelta(days=1)
    last = week_start + timedelta(days=8)
    try:
        response = await client.get(IEM_ASOS, params={
            "station": station_id, "data": ["tmpf", "sknt", "gust", "p01i", "skyc1"],
            "year1": first.year, "month1": first.month, "day1": first.day,
            "year2": last.year, "month2": last.month, "day2": last.day,
            "tz": "Etc/UTC", "format": "onlycomma", "missing": "M", "trace": "T", "report_type": 3,
        })
        response.raise_for_status()
    except httpx.HTTPError:
        _store(_archive_cache, key, [], 60)
        return []
    sky = {"CLR": "Clear", "SKC": "Clear", "FEW": "Few clouds", "SCT": "Scattered clouds",
           "BKN": "Broken clouds", "OVC": "Overcast"}
    readings = []
    for row in csv.DictReader(response.text.splitlines()):
        if not row.get("valid"):
            continue
        at = datetime.fromisoformat(row["valid"]).replace(tzinfo=timezone.utc)
        readings.append({
            "at": at.isoformat(), "conditions": sky.get(row.get("skyc1")),
            "temperature": _number(row.get("tmpf")), "wind_mph": _mph(_number(row.get("sknt")), "wmoUnit:kn"),
            "gust_mph": _mph(_number(row.get("gust")), "wmoUnit:kn"),
            "precipitation_inches": _number(row.get("p01i")), "precipitation_trace": row.get("p01i") == "T",
        })
    _store(_archive_cache, key, readings, 21_600 if readings else 60)
    return readings


async def _historical_readings(client: httpx.AsyncClient, station_url: str, start: datetime, end: datetime) -> list[dict]:
    payload = await _read(client, f"{station_url}/observations",
                          params={"start": start.isoformat(), "end": end.isoformat(), "limit": 500})
    readings = []
    for feature in (payload or {}).get("features") or []:
        report = feature.get("properties") or {}
        if not report.get("timestamp"):
            continue
        rain = report.get("precipitationLastHour") or {}
        amount = rain.get("value")
        inches = amount / 25.4 if amount is not None and rain.get("unitCode") == "wmoUnit:mm" else None
        readings.append({**_nws_reading(report), "precipitation_inches": inches})
    return readings


async def history_for_site(site: dict, work_date: date) -> dict:
    coordinates = _site_coordinates(site)
    if coordinates is None:
        return {"available": False, "reason": "missing_coordinates"}
    key = (*coordinates, work_date)
    cached = _history_cache.get(key)
    if cached and cached[0] > monotonic():
        return cached[1]
    unavailable = {"available": False, "reason": "observations_unavailable"}
    try:
        async with asyncio.timeout(15), _weather_client() as client:
            point = f"{coordinates[0]:.4f},{coordinates[1]:.4f}"
            lookup = await _read(client, f"{NWS}/points/{point}")
            location = (lookup or {}).get("properties") or {}
            if not location.get("timeZone"):
                return unavailable
            zone = ZoneInfo(location["timeZone"])
            now = datetime.now(timezone.utc)
            if work_date >= now.astimezone(zone).date():
                return {"available": False, "reason": "not_past"}
            start = datetime.combine(work_date, time.min, zone).astimezone(timezone.utc)
            end = datetime.combine(work_date + timedelta(days=1), time.min, zone).astimezone(timezone.utc)
            stations = await _stations(client, location.get("observationStations"))
            for station_url, station_id, name in stations:
                source = "National Weather Service"
                readings = await _historical_readings(client, station_url, start, end) if start >= now - timedelta(days=7) else []
                if not readings and re.fullmatch(r"[A-Z][A-Z0-9]{3}", station_id):
                    source = "Iowa Environmental Mesonet archive"
                    readings = await _archived_week(client, station_id, work_date)
                in_day = {datetime.fromisoformat(row["at"]): row for row in readings
                          if start <= datetime.fromisoformat(row["at"]) < end}
                if in_day:
                    result = {"available": True, "time_zone": zone.key, "station": name, "source": source,
                              "readings": [in_day[at] for at in sorted(in_day)]}
                    _store(_history_cache, key, result, 3600)
                    return result
    except (TimeoutError, TypeError, ValueError, KeyError, ZoneInfoNotFoundError, OverflowError):
        return unavailable
    return unavailable
