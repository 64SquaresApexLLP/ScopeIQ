from collections import OrderedDict
from datetime import datetime

import httpx

from scopeiq.services import site_weather, weather_risk
from tests.test_scheduling import PROVIDER, SITE_ID, SITE_PATH, START_DATE, auth, finalize_scheduling, schedule, schedule_client, set_dates


def test_weather_review_uses_planned_crane_days_shifts_and_alert_intervals():
    now = datetime.fromisoformat("2027-01-11T12:00:00+00:00")
    decision = {"start_date": "2027-01-11", "work_end_date": "2027-01-14",
                "weather_hold_history": [{"work_date": "2027-01-13"}]}
    shift = [{"start_time": "09:00", "end_time": "15:00"}]
    crew = {"access_method": "CRANE", "work_plan": {"days": [
        {"crane": False}, {"crane": True, "phases": shift}, {"crane": True, "phases": shift},
    ]}}
    weather = {
        "available": True, "time_zone": "America/Chicago",
        "hours": [
            {"start_time": "2027-01-11T10:00:00-06:00", "conditions": "Clear", "gust_mph": 54},
            {"start_time": "2027-01-12T08:00:00-06:00", "conditions": "Thunderstorms", "gust_mph": 60},
            {"start_time": "2027-01-12T10:00:00-06:00", "conditions": "Clear", "wind_speed": "10 to 20 mph", "gust_mph": 27},
            {"start_time": "2027-01-13T11:00:00-06:00", "conditions": "Thunderstorms", "gust_mph": 60},
            {"start_time": "2027-01-14T10:00:00-06:00", "conditions": "Clear", "wind_speed": "15 mph"},
        ],
        "alerts": [
            {"id": "notice", "event": "High Wind Warning", "starts_at": "2027-01-14T13:00:00-06:00",
             "ends_at": "2027-01-14T16:00:00-06:00"},
        ],
    }
    result = weather_risk.assess(weather, decision, crew, {"crane": {"gust_mph": 25, "sustained_mph": 18}}, now=now)
    assert set(result) == {"2027-01-12", "2027-01-14"}
    assert result["2027-01-12"]["reasons"] == [{
        "severity": "risk", "at": "2027-01-12T16:00:00+00:00",
        "message": "Crane lift forecast wind gust 27 mph. Approved maximum 25 mph.",
    }]
    assert result["2027-01-12"]["default_shift"] is None
    assert result["2027-01-14"]["wind_data_incomplete"]
    assert result["2027-01-14"]["reasons"][0]["at"] == "2027-01-14T19:00:00+00:00"
    assert result["2027-01-14"]["reasons"][0]["message"] == "NWS High Wind Warning overlaps the workday review window."


def test_weather_review_defaults_to_eight_to_five_in_the_site_time_zone():
    weather = {
        "available": True, "time_zone": "America/Chicago",
        "hours": [
            {"start_time": "2027-01-11T07:00:00-06:00", "conditions": "Freezing Rain"},
            {"start_time": "2027-01-11T08:00:00-06:00", "conditions": "Rain Showers"},
            {"start_time": "2027-01-11T16:00:00-06:00", "conditions": "Thunderstorms"},
            {"start_time": "2027-01-11T17:00:00-06:00", "conditions": "Snow"},
        ],
        "alerts": [
            {"id": "evening", "event": "High Wind Warning", "starts_at": "2027-01-11T17:00:00-06:00",
             "ends_at": "2027-01-11T19:00:00-06:00"},
        ],
    }
    days = weather_risk.assess(weather, {}, {}, {}, now=datetime.fromisoformat("2027-01-11T12:00:00+00:00"))
    review = days["2027-01-11"]
    assert review["default_shift"] == {"start": "2027-01-11T14:00:00+00:00", "end": "2027-01-11T23:00:00+00:00"}
    assert [item["at"] for item in review["reasons"]] == ["2027-01-11T22:00:00+00:00", "2027-01-11T14:00:00+00:00"]


def test_missing_wind_limit_does_not_mask_thunder_review_or_treat_rain_chance_as_a_hold():
    weather = {
        "available": True, "time_zone": "America/Chicago",
        "hours": [
            {"start_time": "2027-01-11T10:00:00-06:00", "conditions": "Chance Showers And Thunderstorms", "gust_mph": 31},
            {"start_time": "2027-01-12T10:00:00-06:00", "conditions": "Clear", "precipitation_chance": 1, "gust_mph": 40},
        ],
    }
    days = weather_risk.assess(weather, {"start_date": "2027-01-11", "work_end_date": "2027-01-12"},
                               {"access_method": "CLIMB"}, {}, now=datetime.fromisoformat("2027-01-11T12:00:00+00:00"))
    assert days["2027-01-11"]["wind_limit_pending"] == "Tower climb"
    assert days["2027-01-11"]["reasons"][0]["severity"] == "risk"
    assert days["2027-01-12"]["wind_limit_pending"] == "Tower climb"
    assert days["2027-01-12"]["reasons"] == []


def test_verified_limits_are_pm_managed_and_weather_does_not_change_the_schedule(schedule_client, monkeypatch):
    client, _ = schedule_client
    finalize_scheduling(client)
    assert set_dates(client, start_date=START_DATE).status_code == 200
    before = schedule(client)["admin_decision"]
    path = f"{SITE_PATH}/weather"

    async def mocked_weather(site):
        return {"available": True, "time_zone": "America/Chicago", "hours": [], "alerts": []}

    monkeypatch.setattr(site_weather, "for_site", mocked_weather)
    pm = auth("PROJECT_MANAGER")
    worker = auth("CX_SP", PROVIDER)
    review = client.get(path, headers=worker).json()["review"]
    assert review["activities"] == ["climb"]
    assert not review["limits"]
    endpoint = f"{path}/wind-limits/climb"
    body = {"crew_version": review["crew_version"], "limit": {"sustained_mph": 20, "gust_mph": 25, "source": "Approved site plan"}}
    assert client.post(endpoint, headers=worker, json=body).status_code == 403
    assert client.post(endpoint, headers=pm, json={**body, "crew_version": "stale"}).status_code == 409
    saved = client.post(endpoint, headers=pm, json=body)
    assert saved.status_code == 200, saved.text
    revision = saved.json()["revision"]
    assert client.post(endpoint, headers=pm, json=body).json()["revision"] == revision
    assert client.post(endpoint, headers=pm, json={**body, "limit": None}).status_code == 409
    for headers in (worker, auth("SCOPER"), auth("ADMIN")):
        review = client.get(path, headers=headers).json()["review"]
        assert review["limits"]["climb"]["gust_mph"] == 25
    assert schedule(client)["admin_decision"] == before
    assert client.post(endpoint, headers=pm, json={**body, "revision": revision, "limit": None}).status_code == 200
    assert client.get(path, headers=worker).json()["review"]["limits"] == {}


def test_nws_grid_fills_missing_hours_without_replacing_hourly_forecast():
    now = datetime.fromisoformat("2026-12-18T10:00:00+00:00")
    hourly = {"periods": [{
        "startTime": "2026-12-24T15:00:00-06:00", "temperature": 43,
        "temperatureUnit": "F", "shortForecast": "Sunny",
    }]}
    start = "2026-12-24T21:00:00+00:00"
    grid = {
        "temperature": {"uom": "wmoUnit:degC", "values": [
            {"validTime": f"{start}/PT1H", "value": 20},
            {"validTime": "2026-12-25T06:00:00+00:00/P1D", "value": 10},
        ]},
        "probabilityOfPrecipitation": {"values": [{"validTime": "2026-12-25T06:00:00+00:00/P1D", "value": 5}]},
        "windGust": {"uom": "wmoUnit:km_h-1", "values": [{"validTime": "2026-12-25T06:00:00+00:00/P1D", "value": 40}]},
    }
    hours = site_weather._forecast_hours(hourly, grid, now)
    assert len(hours) == 25
    assert hours[0]["temperature"] == 43
    assert hours[0]["conditions"] == "Sunny"
    assert not hours[0].get("grid_forecast")
    assert hours[1]["start_time"] == "2026-12-25T06:00:00+00:00"
    assert hours[1]["temperature"] == 50
    assert hours[1]["grid_forecast"]
    assert hours[1]["precipitation_chance"] == 5 and hours[1]["precipitation_period_hours"] == 24
    assert hours[1]["gust_mph"] == 25
    assert hours[-1]["start_time"] == "2026-12-26T05:00:00+00:00"


def test_timeline_weather_is_site_scoped_and_uses_one_cached_nws_forecast(schedule_client, monkeypatch):
    client, repository = schedule_client
    path = f"{SITE_PATH}/weather"
    admin = auth("ADMIN")
    point = "32.7767,-96.7970"
    grid_path = "/gridpoints/FWD/88,100"
    station_path = "/stations/KDAL"
    base = site_weather.NWS
    stamp = "2027-01-12T06:00:00-06:00"
    responses = {
        f"/points/{point}": {"properties": {
            "timeZone": "America/Chicago", "forecastHourly": f"{base}{grid_path}/forecast/hourly",
            "forecastGridData": f"{base}{grid_path}", "observationStations": f"{base}{grid_path}/stations",
        }},
        f"{grid_path}/forecast/hourly": {"properties": {"updateTime": stamp, "periods": [{
            "startTime": stamp, "shortForecast": "Sunny", "temperature": 45, "temperatureUnit": "F",
            "windSpeed": "15 mph", "windDirection": "N", "probabilityOfPrecipitation": {"value": 0},
        }]}},
        grid_path: {"properties": {"windGust": {
            "uom": "wmoUnit:km_h-1",
            "values": [{"validTime": "2027-01-12T12:00:00+00:00/PT3H", "value": 40}],
        }}},
        f"{grid_path}/stations": {"features": [{"id": f"{base}{station_path}", "properties": {"name": "Dallas Love Field"}}]},
        f"{station_path}/observations/latest": {"properties": {
            "timestamp": stamp, "textDescription": "Clear", "temperature": {"value": 7, "unitCode": "wmoUnit:degC"},
            "windSpeed": {"value": 15, "unitCode": "wmoUnit:km_h-1"},
        }},
        "/alerts": {"features": [{"id": "wind-advisory", "properties": {"event": "Wind Advisory", "expires": stamp}}]},
    }
    requests = []

    def respond(request):
        requests.append(request)
        if request.url.path == "/alerts":
            assert request.url.params["point"] == point
            assert request.url.params["active"] == "true"
        return httpx.Response(200, json=responses[request.url.path])

    http_client = httpx.AsyncClient
    monkeypatch.setattr(site_weather.httpx, "AsyncClient",
                        lambda **kwargs: http_client(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(site_weather, "_cache", OrderedDict())

    assert client.get(path, headers=admin).json() == {"available": False, "reason": "missing_coordinates"}
    repository.update("CORE.SITE", {"LATITUDE": 32.7767, "LONGITUDE": -96.797}, {"SITE_ID": SITE_ID})
    assert client.get(path, headers=auth("CX_SP", "Another provider")).status_code == 403
    assert client.get(path, headers=auth("AE_ENGINEER")).status_code == 403
    assert not requests
    for headers in (admin, auth("PROJECT_MANAGER"), auth("SCOPER"), auth("CX_SP", PROVIDER)):
        result = client.get(path, headers=headers)
        assert result.status_code == 200, result.text
        weather = result.json()
        assert weather["available"] and weather["time_zone"] == "America/Chicago"
        assert weather["hours"][0]["precipitation_chance"] == 0
        assert weather["hours"][0]["gust_mph"] == 25
        assert weather["observation"]["station"] == "Dallas Love Field"
        assert weather["observation"]["temperature"] == 45
        assert weather["alerts"][0]["event"] == "Wind Advisory"
    assert len(requests) == len(responses)


def test_timeline_weather_handles_an_upstream_failure_without_blocking_retry(schedule_client, monkeypatch):
    client, repository = schedule_client
    path = f"{SITE_PATH}/weather"
    repository.update("CORE.SITE", {"LATITUDE": 32.7767, "LONGITUDE": -96.797}, {"SITE_ID": SITE_ID})
    attempts = []

    def respond(request):
        attempts.append(request)
        raise httpx.ConnectError("Upstream unavailable", request=request)

    http_client = httpx.AsyncClient
    monkeypatch.setattr(site_weather.httpx, "AsyncClient",
                        lambda **kwargs: http_client(transport=httpx.MockTransport(respond), **kwargs))
    monkeypatch.setattr(site_weather, "_cache", OrderedDict())
    for _ in range(2):
        assert client.get(path, headers=auth("ADMIN")).json() == {"available": False, "reason": "unavailable"}
    assert len(attempts) == 2


def test_weather_history_filters_to_the_site_local_day_and_uses_archive_for_older_dates(schedule_client, monkeypatch):
    client, repository = schedule_client
    path = f"{SITE_PATH}/weather/history"
    repository.update("CORE.SITE", {"LATITUDE": 32.7767, "LONGITUDE": -96.797}, {"SITE_ID": SITE_ID})
    monkeypatch.setattr(site_weather, "_history_cache", OrderedDict())
    monkeypatch.setattr(site_weather, "_archive_cache", OrderedDict())

    class WeatherClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromisoformat("2026-12-18T10:00:00+00:00").astimezone(tz)

    monkeypatch.setattr(site_weather, "datetime", WeatherClock)
    requests = []

    def respond(request):
        requests.append(request)
        root = site_weather.NWS
        if request.url.path == "/points/32.7767,-96.7970":
            return httpx.Response(200, json={"properties": {
                "timeZone": "America/Chicago", "observationStations": f"{root}/gridpoints/FWD/88,100/stations",
            }})
        if request.url.path == "/gridpoints/FWD/88,100/stations":
            return httpx.Response(200, json={"features": [{
                "id": f"{root}/stations/KDAL", "properties": {"name": "Dallas Love Field", "stationIdentifier": "KDAL"},
            }]})
        if request.url.path == "/stations/KDAL/observations":
            assert request.url.params["start"] == "2026-12-17T06:00:00+00:00"
            assert request.url.params["end"] == "2026-12-18T06:00:00+00:00"
            return httpx.Response(200, json={"features": [
                {"properties": {"timestamp": stamp, "textDescription": "Clear",
                                "temperature": {"value": 10, "unitCode": "wmoUnit:degC"}}}
                for stamp in ("2026-12-17T05:53:00+00:00", "2026-12-17T06:53:00+00:00",
                              "2026-12-18T05:53:00+00:00", "2026-12-18T06:00:00+00:00")
            ]})
        assert str(request.url).startswith(site_weather.IEM_ASOS)
        assert request.url.params["station"] == "KDAL"
        return httpx.Response(200, text=(
            "station,valid,tmpf,sknt,gust,p01i,skyc1\n"
            "DAL,2026-11-01 04:53,40,5,M,0,CLR\n"
            "DAL,2026-11-01 06:53,45,10,15,0,OVC\n"
            "DAL,2026-11-01 07:53,46,10,15,T,OVC\n"
            "DAL,2026-11-02 06:00,52,5,M,0,CLR\n"
        ))

    http_client = httpx.AsyncClient
    monkeypatch.setattr(site_weather.httpx, "AsyncClient",
                        lambda **kwargs: http_client(transport=httpx.MockTransport(respond), **kwargs))
    assert client.get(path, params={"work_date": "2026-12-17"}, headers=auth("CX_SP", "Other provider")).status_code == 403
    assert not requests
    recent = client.get(path, params={"work_date": "2026-12-17"}, headers=auth("CX_SP", PROVIDER)).json()
    assert recent["time_zone"] == "America/Chicago"
    assert recent["source"] == "National Weather Service"
    assert [reading["at"] for reading in recent["readings"]] == ["2026-12-17T06:53:00+00:00", "2026-12-18T05:53:00+00:00"]
    assert recent["readings"][0]["temperature"] == 50
    prior = client.get(path, params={"work_date": "2026-11-01"}, headers=auth("SCOPER")).json()
    assert prior["source"] == "Iowa Environmental Mesonet archive"
    assert [reading["temperature"] for reading in prior["readings"]] == [45, 46]
    assert prior["readings"][0]["wind_mph"] == 12
    assert prior["readings"][1]["precipitation_trace"]
    count = len(requests)
    assert client.get(path, params={"work_date": "2026-11-01"}, headers=auth("ADMIN")).json() == prior
    assert len(requests) == count
    assert client.get(path, params={"work_date": "2026-12-18"}, headers=auth("PROJECT_MANAGER")).json()["reason"] == "not_past"
