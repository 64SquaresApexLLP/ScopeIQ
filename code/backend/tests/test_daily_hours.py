from datetime import date

from api.routers import daily_hours
from tests.test_scheduling import (
    SITE_ID, SITE_PATH, START_DATE, PROVIDER, auth, finalize_scheduling, schedule_client, send_offer, set_dates,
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
    assert client.get(path, headers=pm).json()["budget"]["pending_labor_cents"] == 0
    assert client.post(submit_path, headers=provider, json=payload).status_code == 409

    corrected = {**payload, "revision": returned.json()["revision"],
                 "entries": [entries[0], {**entries[1], "worked_minutes": 0, "note": ""}]}
    resubmitted = client.post(submit_path, headers=provider, json=corrected)
    assert resubmitted.status_code == 200, resubmitted.text
    assert client.post(review_path, headers=pm, json={**review, "decision": "APPROVED"}).status_code == 409
    approval = {**review, "revision": resubmitted.json()["revision"], "decision": "APPROVED"}
    approved = client.post(review_path, headers=pm, json=approval)
    assert approved.status_code == 200, approved.text
    assert client.post(review_path, headers=pm, json=approval).json() == approved.json()
    assert client.post(submit_path, headers=provider, json={**corrected, "revision": approved.json()["revision"]}).status_code == 409
    assert client.get(view_path, headers=pm).json()["budget"] == {
        "original_cents": 256000, "approved_labor_cents": 48000, "pending_labor_cents": 0, "forecast_cents": 176000,
    }
    assert len(repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ENTITY_TYPE": daily_hours.ENTITY_TYPE})) == 4
