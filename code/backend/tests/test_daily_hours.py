from datetime import date

from api.routers import daily_hours
from tests.test_scheduling import (
    SITE_ID, SITE_PATH, START_DATE, PROVIDER, auth, finalize_scheduling, schedule, schedule_client, send_offer, set_dates,
)


def test_daily_hours_revision_approval_and_budget(schedule_client, monkeypatch):
    client, repository = schedule_client
    pm = auth("PROJECT_MANAGER")
    provider = auth("CX_SP", PROVIDER)
    path = f"{SITE_PATH}/daily-hours"

    class WorkDateClock(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 13)

    monkeypatch.setattr(daily_hours, "date", WorkDateClock)
    assert client.get(path, headers=pm).json() == {"available": False}
    assert client.get(path, headers=auth("CX_SP", "Unassigned provider")).status_code == 403

    rates = {"Site Supervisor": 64000, "Ground Technicians": 64000}
    send_offer(client, rates=rates)
    finalize_scheduling(client, work_plan={"days": [{"activity": "Install"}, {"activity": "Inspect"}],
                                          "role_rates_cents": rates})
    assert set_dates(client, start_date=START_DATE).status_code == 200
    work_date = START_DATE
    submit_path = f"{path}/{work_date}/submit"
    review_path = f"{path}/{work_date}/review"
    view_path = f"{path}?work_date={work_date}"
    view = client.get(view_path, headers=provider).json()
    first, second = view["members"]
    version = view["schedule_version"]
    assert view["can_enter"] and view["budget"] is None
    entries = [{"member_id": first["id"], "worked_minutes": 360},
               {"member_id": second["id"], "worked_minutes": 600, "note": "Installation ran late"}]
    payload = {"schedule_version": version, "entries": entries}
    assert client.post(submit_path, headers=pm, json=payload).status_code == 403
    assert client.post(f"{path}/2027-01-14/submit", headers=provider, json=payload).status_code == 400
    assert client.post(submit_path, headers=provider, json={**payload, "entries": [entries[0], entries[0]]}).status_code == 400

    submitted = client.post(submit_path, headers=provider, json=payload)
    assert submitted.status_code == 200, submitted.text
    report = submitted.json()
    assert [entry["cost_cents"] for entry in report["entries"]] == [48000, 88000]
    assert report["entries"][1]["overtime_cents"] == 24000
    assert report["labor_cents"] == 136000
    assert client.post(submit_path, headers=provider, json=payload).json() == report

    inbox = client.get(path, headers=pm).json()
    assert inbox["pending_dates"] == [work_date]
    assert inbox["budget"] == {"original_cents": 256000, "approved_labor_cents": 0,
                                "pending_labor_cents": 136000, "forecast_cents": 256000}

    review = {"schedule_version": version, "revision": report["revision"]}
    assert client.post(review_path, headers=provider, json={**review, "decision": "APPROVED"}).status_code == 403
    assert client.post(review_path, headers=pm, json={**review, "decision": "CHANGES_REQUESTED"}).status_code == 400
    returned = client.post(review_path, headers=pm, json={**review, "decision": "CHANGES_REQUESTED", "note": "Check the second shift"})
    assert returned.status_code == 200, returned.text
    assert client.get(view_path, headers=provider).json()["report"]["review_note"] == "Check the second shift"
    other_day = client.get(f"{path}?work_date={WorkDateClock.today().isoformat()}", headers=provider).json()
    assert other_day["report"] is None
    assert other_day["changes_requested_dates"] == [work_date]
    assert client.get(path, headers=pm).json()["budget"]["pending_labor_cents"] == 0
    assert client.post(submit_path, headers=provider, json=payload).status_code == 409

    corrected = {**payload, "revision": returned.json()["revision"],
                 "entries": [entries[0], {**entries[1], "worked_minutes": 0, "note": ""}]}
    resubmitted = client.post(submit_path, headers=provider, json=corrected)
    assert resubmitted.status_code == 200, resubmitted.text
    assert client.get(path, headers=provider).json()["changes_requested_dates"] == []
    assert client.post(review_path, headers=pm, json={**review, "decision": "APPROVED"}).status_code == 409
    approval = {**review, "revision": resubmitted.json()["revision"], "decision": "APPROVED"}
    approved = client.post(review_path, headers=pm, json=approval)
    assert approved.status_code == 200, approved.text
    assert client.post(review_path, headers=pm, json=approval).json() == approved.json()
    assert client.post(submit_path, headers=provider, json={**corrected, "revision": approved.json()["revision"]}).status_code == 409
    assert client.get(view_path, headers=pm).json()["budget"] == {
        "original_cents": 256000, "approved_labor_cents": 48000, "pending_labor_cents": 0, "forecast_cents": 176000,
    }

    # CX SP can submit on the current workday, and that day's overtime enters the forecast on approval.
    today_path = f"{path}/{WorkDateClock.today().isoformat()}"
    today_entries = [{**entries[0], "worked_minutes": 480}, entries[1]]
    today_report = client.post(f"{today_path}/submit", headers=provider, json={**payload, "entries": today_entries})
    assert today_report.status_code == 200, today_report.text
    assert today_report.json()["labor_cents"] == 152000
    assert client.get(path, headers=pm).json()["budget"] == {
        "original_cents": 256000, "approved_labor_cents": 48000, "pending_labor_cents": 152000, "forecast_cents": 176000,
    }
    today_approval = {**approval, "revision": today_report.json()["revision"]}
    assert client.post(f"{today_path}/review", headers=pm, json=today_approval).status_code == 200
    assert client.get(path, headers=pm).json()["budget"] == {
        "original_cents": 256000, "approved_labor_cents": 200000, "pending_labor_cents": 0, "forecast_cents": 200000,
    }
    assert len(repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ENTITY_TYPE": daily_hours.ENTITY_TYPE})) == 6


def test_weather_hold_extends_work_dates_only_after_pm_approval(schedule_client, monkeypatch):
    client, _ = schedule_client
    pm = auth("PROJECT_MANAGER")
    provider = auth("CX_SP", PROVIDER)
    admin = auth("ADMIN")
    path = f"{SITE_PATH}/daily-hours"

    class WorkDateClock(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 18)

    monkeypatch.setattr(daily_hours, "date", WorkDateClock)
    finalize_scheduling(client)
    assert set_dates(client, start_date=START_DATE, work_end_date="2027-01-15").status_code == 200
    day = client.get(f"{path}?work_date={START_DATE}", headers=provider).json()
    version = day["schedule_version"]
    submit_path = f"{path}/{START_DATE}/submit"
    review_path = f"{path}/{START_DATE}/review"
    hold = {"schedule_version": version, "entries": [], "weather_hold_note": "High winds stopped work."}
    assert day["can_mark_weather_hold"]
    assert client.post(submit_path, headers=provider, json={**hold, "weather_hold_note": " "}).status_code == 400
    assert client.post(submit_path, headers=provider, json={**hold, "entries": [
        {"member_id": day["members"][0]["id"], "worked_minutes": 60},
    ]}).status_code == 400
    assert client.post(submit_path, headers=admin, json=hold).status_code == 403
    assert client.post(f"{path}/2027-01-18/submit", headers=provider, json=hold).status_code == 400

    submitted = client.post(submit_path, headers=provider, json=hold)
    assert submitted.status_code == 200, submitted.text
    assert client.post(submit_path, headers=provider, json=hold).json() == submitted.json()
    assert client.get(path, headers=pm).json()["pending_dates"] == [START_DATE]
    assert any("submitted a weather hold" in notice["MESSAGE"] for notice in client.get("/workflow/inbox", headers=pm).json())
    assert schedule(client)["admin_decision"]["work_end_date"] == "2027-01-15"
    assert not schedule(client)["admin_decision"].get("weather_hold_history")

    revision = submitted.json()["revision"]
    review = {"schedule_version": version, "revision": revision}
    returned = client.post(review_path, headers=pm, json={**review, "decision": "CHANGES_REQUESTED", "note": "Add the weather details."})
    assert returned.status_code == 200, returned.text
    assert schedule(client)["admin_decision"]["work_end_date"] == "2027-01-15"
    corrected = client.post(submit_path, headers=provider, json={
        **hold, "revision": returned.json()["revision"], "weather_hold_note": "High winds throughout the shift.",
    })
    assert corrected.status_code == 200, corrected.text
    approval = {**review, "revision": corrected.json()["revision"], "decision": "APPROVED"}
    for headers in (admin, provider):
        assert client.post(review_path, headers=headers, json=approval).status_code == 403
    approved = client.post(review_path, headers=pm, json=approval)
    assert approved.status_code == 200, approved.text
    assert client.post(review_path, headers=pm, json=approval).json() == approved.json()
    assert client.post(submit_path, headers=provider, json=hold).status_code == 409
    assert not client.get(f"{path}?work_date=2027-01-16", headers=provider).json()["can_mark_weather_hold"]
    assert client.post(f"{path}/2027-01-16/submit", headers=provider, json=hold).status_code == 400

    for headers in (pm, admin, provider, auth("SCOPER")):
        active = client.get("/scheduling/sites", headers=headers).json()[0]
        decision = active["admin_decision"]
        assert decision["start_date"] == START_DATE
        assert decision["work_end_date"] == active["work_date_review"]["work_end_date"] == "2027-01-18"
        assert decision["weather_hold_history"] == [{
            "work_date": START_DATE, "note": "High winds throughout the shift.",
            "previous_end_date": "2027-01-15", "work_end_date": "2027-01-18",
            "approved_at": approved.json()["updated_at"], "approved_by": "project_manager",
        }]

    # The planned labor moves to the next workday, so a regular shift there keeps the original forecast.
    hours = {"schedule_version": version, "entries": [
        {"member_id": member["id"], "worked_minutes": 480} for member in day["members"]
    ]}
    worked = client.post(f"{path}/2027-01-13/submit", headers=provider, json=hours)
    assert worked.status_code == 200, worked.text
    assert client.post(f"{path}/2027-01-13/review", headers=pm,
                       json={**approval, "revision": worked.json()["revision"]}).status_code == 200
    budget = client.get(path, headers=pm).json()["budget"]
    assert budget["forecast_cents"] == budget["original_cents"] == budget["approved_labor_cents"]

    second = client.post(f"{path}/2027-01-18/submit", headers=provider, json={**hold, "weather_hold_note": "Heavy rain."})
    assert second.status_code == 200, second.text
    assert schedule(client)["admin_decision"]["work_end_date"] == "2027-01-18"
    assert client.post(f"{path}/2027-01-18/review", headers=pm,
                       json={**approval, "revision": second.json()["revision"]}).status_code == 200
    decision = schedule(client)["admin_decision"]
    assert decision["work_end_date"] == "2027-01-19"
    assert [change["work_end_date"] for change in decision["weather_hold_history"]] == ["2027-01-19", "2027-01-18"]
    assert decision["weather_hold_history"][0]["previous_end_date"] == "2027-01-18"
