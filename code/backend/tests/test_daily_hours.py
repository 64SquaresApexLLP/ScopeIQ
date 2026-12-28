from datetime import date

from api.routers import daily_hours
from tests.test_scheduling import (
    CLIMB_WORK_PLAN, COUNTS, DATES, PROVIDER, ROSTER, SITE_ID, SITE_PATH, START_DATE, auth, finalize_scheduling,
    schedule, schedule_client, send_offer, set_dates, submit_roster,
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


def test_budget_closeout_reconciles_planned_overtime_and_one_cx_sp_invoice(schedule_client, monkeypatch):
    client, repository = schedule_client
    pm, admin, provider = auth("PROJECT_MANAGER"), auth("ADMIN"), auth("CX_SP", PROVIDER)
    path = f"{SITE_PATH}/daily-hours"
    invoice_path, payment_path, finalize_path = (f"{path}/budget/{action}" for action in ("invoice", "payment", "finalize"))

    class WorkDateClock(date):
        current = date(2027, 1, 13)

        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(daily_hours, "date", WorkDateClock)
    rates = {"Site Supervisor": 64000, "Ground Technicians": 64000}
    send_offer(client, rates=rates)
    finalize_scheduling(client, work_plan={"days": [{"activity": "Install"}, {"activity": "Inspect"}],
                                          "role_rates_cents": rates, "planned_workday_hours": 10})
    assert set_dates(client, start_date=START_DATE, work_end_date="2027-01-14").status_code == 200
    initial = client.get(path, headers=pm).json()
    version = initial["schedule_version"]
    assert initial["budget"]["original_cents"] == 352000
    assert initial["budget_details"]["original_regular_cents"] == 256000
    assert initial["budget_details"]["original_overtime_cents"] == 96000
    assert initial["budget_details"]["approved_at"]
    assert initial["payee"] == PROVIDER

    early = {"schedule_version": version, "report_version": initial["budget_details"]["report_version"]}
    assert client.post(finalize_path, headers=pm, json=early).status_code == 400
    assert client.post(finalize_path, headers=provider, json=early).status_code == 403
    WorkDateClock.current = date(2027, 1, 14)
    assert client.post(finalize_path, headers=pm, json=early).status_code == 400

    first, second = initial["members"]
    ten_hours = [{"member_id": member["id"], "worked_minutes": 600, "note": "Scheduled overtime"}
                 for member in (first, second)]
    missing_reason = [{**ten_hours[0], "note": " "}, ten_hours[1]]
    assert client.post(f"{path}/{START_DATE}/submit", headers=provider,
                       json={"schedule_version": version, "entries": missing_reason}).status_code == 400

    for work_date, entries, expected_overtime in (
        (START_DATE, ten_hours, 48000),
        ("2027-01-13", [ten_hours[0], {**ten_hours[1], "worked_minutes": 720, "note": "Inspection ran late"}], 72000),
    ):
        submitted = client.post(f"{path}/{work_date}/submit", headers=provider,
                                json={"schedule_version": version, "entries": entries})
        assert submitted.status_code == 200, submitted.text
        pm_view = client.get(f"{path}?work_date={work_date}", headers=pm).json()
        assert pm_view["day_cost"]["planned"]["overtime_cents"] == 48000
        assert pm_view["day_cost"]["reported"]["overtime_cents"] == expected_overtime
        assert pm_view["budget_details"]["pending_overtime_cents"] == expected_overtime
        approved = client.post(f"{path}/{work_date}/review", headers=pm,
                               json={"schedule_version": version, "revision": submitted.json()["revision"], "decision": "APPROVED"})
        assert approved.status_code == 200, approved.text

    assert client.post(finalize_path, headers=pm, json=early).status_code == 409
    ready = client.get(path, headers=pm).json()
    assert ready["budget"]["forecast_cents"] == 376000
    assert ready["budget_details"]["approved_overtime_cents"] == 120000
    assert ready["budget_details"]["unapproved_dates"] == []
    close = {"schedule_version": version, "report_version": ready["budget_details"]["report_version"],
             "adjustment_cents": -6000}
    assert client.post(finalize_path, headers=pm, json=close).status_code == 400
    close["adjustment_note"] = "Approved site credit"
    finalized = client.post(finalize_path, headers=pm, json=close)
    assert finalized.status_code == 200, finalized.text
    final = finalized.json()
    assert final["status"] == "AWAITING_INVOICE"
    assert final["payee"] == PROVIDER
    assert final["regular_cents"] == 256000
    assert final["overtime_cents"] == 120000
    assert final["labor_variance_cents"] == 24000
    assert final["final_cents"] == 370000 and final["variance_cents"] == 18000
    assert client.post(finalize_path, headers=pm, json=close).json() == final
    assert client.post(f"{path}/2027-01-14/submit", headers=provider,
                       json={"schedule_version": version, "entries": ten_hours}).status_code == 409

    invoice = {"schedule_version": version, "revision": final["revision"], "reference": "CX-101",
               "invoice_date": "2027-01-14", "amount_cents": 370000}
    payment = {"schedule_version": version, "revision": final["revision"], "reference": "ACH-20",
               "payment_date": "2027-01-14", "amount_cents": 100000}
    assert client.post(payment_path, headers=pm, json=payment).status_code == 409
    assert client.post(invoice_path, headers=admin, json=invoice).status_code == 403
    assert client.post(invoice_path, headers=pm, json={**invoice, "amount_cents": 376000}).status_code == 400
    issued = client.post(invoice_path, headers=pm, json=invoice)
    assert issued.status_code == 200, issued.text
    billed = issued.json()
    assert billed["status"] == "INVOICED" and billed["outstanding_cents"] == 370000
    assert client.post(invoice_path, headers=pm, json=invoice).json() == billed
    assert client.post(invoice_path, headers=pm, json={**invoice, "reference": "CX-102"}).status_code == 409

    assert client.post(payment_path, headers=pm, json=payment).status_code == 409
    payment["revision"] = billed["revision"]
    assert client.post(payment_path, headers=provider, json=payment).status_code == 403
    assert client.post(payment_path, headers=pm, json={**payment, "amount_cents": 370001}).status_code == 400
    first_payment = client.post(payment_path, headers=pm, json=payment)
    assert first_payment.status_code == 200, first_payment.text
    partial = first_payment.json()
    assert partial["status"] == "INVOICED" and partial["paid_cents"] == 100000 and partial["outstanding_cents"] == 270000
    assert client.post(payment_path, headers=pm, json=payment).json() == partial
    assert client.post(payment_path, headers=pm, json={**payment, "amount_cents": 150000}).status_code == 409
    second_payment = {**payment, "revision": partial["revision"], "reference": "ACH-21", "amount_cents": 270000}
    settled = client.post(payment_path, headers=pm, json=second_payment)
    assert settled.status_code == 200, settled.text
    assert settled.json()["status"] == "PAID" and settled.json()["outstanding_cents"] == 0
    assert client.get(path, headers=provider).json()["closeout"] == settled.json()
    assert client.get(path, headers=auth("CX_SP", "Unassigned provider")).status_code == 403
    events = repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ENTITY_TYPE": daily_hours.CLOSEOUT_ENTITY_TYPE})
    assert sorted(event["ACTION"] for event in events) == [
        "CX_SP_INVOICE_RECORDED", "CX_SP_PAYMENT_RECORDED", "CX_SP_PAYMENT_RECORDED", "FINAL_BUDGET_APPROVED",
    ]


def test_budget_closeout_requires_confirmed_crane_rental(schedule_client, monkeypatch):
    client, _ = schedule_client
    pm, provider = auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER)
    path = f"{SITE_PATH}/daily-hours"

    class WorkDateClock(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 13)

    monkeypatch.setattr(daily_hours, "date", WorkDateClock)
    crane_roles = {"Crane operator": 30000, "Signal persons": 12000, "Spotter": 8000}
    rates = {**CLIMB_WORK_PLAN["role_rates_cents"], **crane_roles}
    days = [{"activity": "Complete crane lift", "crane": True}]
    send_offer(client, rates=rates, counts={**COUNTS, **dict.fromkeys(crane_roles, 1)},
               method="CRANE", crane_rate=125000, days=days)
    submit_roster(client, members=[*ROSTER, *[{"name": f"Crew member {i}", "role": role} for i, role in enumerate(crane_roles)]])
    finalize_scheduling(client, work_plan={"days": days, "role_rates_cents": rates, "crane_rate_cents": 125000},
                        dates={**DATES, "crane_date": START_DATE})
    assert set_dates(client, start_date=START_DATE).status_code == 200
    day = client.get(path, headers=pm).json()
    version = day["schedule_version"]
    hours = {"schedule_version": version, "entries": [
        {"member_id": member["id"], "worked_minutes": 480} for member in day["members"]
    ]}
    submitted = client.post(f"{path}/{START_DATE}/submit", headers=provider, json=hours)
    assert submitted.status_code == 200, submitted.text
    assert client.post(f"{path}/{START_DATE}/review", headers=pm, json={
        "schedule_version": version, "revision": submitted.json()["revision"], "decision": "APPROVED",
    }).status_code == 200
    budget = client.get(path, headers=pm).json()["budget_details"]
    assert budget["original_crane_cents"] == 125000 and budget["has_planned_crane"]
    body = {"schedule_version": version, "report_version": budget["report_version"]}
    assert client.post(f"{path}/budget/finalize", headers=pm, json=body).status_code == 400
    final = client.post(f"{path}/budget/finalize", headers=pm, json={**body, "crane_cents": 100000})
    assert final.status_code == 200, final.text
    assert final.json()["crane_variance_cents"] == -25000
    assert final.json()["final_cents"] == sum(rates.values()) + 100000


def test_crane_hours_follow_the_approved_workday_plan(schedule_client, monkeypatch):
    client, _ = schedule_client
    pm, provider = auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER)
    path = f"{SITE_PATH}/daily-hours"

    class WorkDateClock(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 15)

    monkeypatch.setattr(daily_hours, "date", WorkDateClock)
    crane_roles = {"Crane operator": 30000, "Signal persons": 12000, "Spotter": 8000}
    rates = {**CLIMB_WORK_PLAN["role_rates_cents"], **crane_roles}
    days = [{"activity": "Mobilize"}, {"activity": "Lift equipment", "crane": True},
            {"activity": "Finish lifting", "crane": True}]
    send_offer(client, rates=rates, counts={**COUNTS, **dict.fromkeys(crane_roles, 1)},
               method="CRANE", crane_rate=125000, days=days)
    submit_roster(client, members=[*ROSTER, *[{"name": f"Crane member {i}", "role": role} for i, role in enumerate(crane_roles)]])
    finalize_scheduling(client, work_plan={"days": days, "role_rates_cents": rates, "crane_rate_cents": 125000},
                        dates={**DATES, "crane_date": "2027-01-13"})
    assert set_dates(client, start_date=START_DATE).status_code == 200

    def view(day, headers=provider):
        response = client.get(f"{path}?work_date={day}", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    first = view(START_DATE)
    crane_ids = {member["id"] for member in first["members"] if member["role"] in crane_roles}
    assert set(first["unscheduled_crane_member_ids"]) == crane_ids
    assert view("2027-01-13")["unscheduled_crane_member_ids"] == []
    assert view("2027-01-14")["unscheduled_crane_member_ids"] == []
    entries = [{"member_id": member["id"], "worked_minutes": 480} for member in first["members"]]
    hours = {"schedule_version": first["schedule_version"], "entries": entries}
    first_submit, first_review = f"{path}/{START_DATE}/submit", f"{path}/{START_DATE}/review"
    blocked = client.post(first_submit, headers=provider, json=hours)
    assert blocked.status_code == 400 and "Crane crew hours" in blocked.json()["error"]["message"]

    # A report submitted before this validation can still be returned and corrected.
    with monkeypatch.context() as legacy:
        legacy.setattr(daily_hours, "_has_unscheduled_hours", lambda entries, member_ids: False)
        submitted = client.post(first_submit, headers=provider, json=hours)
    assert submitted.status_code == 200, submitted.text
    assert view(START_DATE, pm)["crane_hours_outside_plan"]
    review = {"schedule_version": first["schedule_version"], "revision": submitted.json()["revision"]}
    assert client.post(first_review, headers=pm, json={**review, "decision": "APPROVED"}).status_code == 400
    returned = client.post(first_review, headers=pm, json={**review, "decision": "CHANGES_REQUESTED", "note": "Crane work starts on day 2."})
    assert returned.status_code == 200, returned.text
    corrected = [{**entry, "worked_minutes": 0} if entry["member_id"] in crane_ids else entry for entry in entries]
    resubmitted = client.post(first_submit, headers=provider, json={**hours, "entries": corrected, "revision": returned.json()["revision"]})
    assert resubmitted.status_code == 200, resubmitted.text
    assert not view(START_DATE, pm)["crane_hours_outside_plan"]
    assert client.post(first_review, headers=pm, json={
        **review, "revision": resubmitted.json()["revision"], "decision": "APPROVED",
    }).status_code == 200

    hold_day = "2027-01-13"
    held = client.post(f"{path}/{hold_day}/submit", headers=provider,
                       json={**hours, "entries": [], "weather_hold_note": "High winds stopped the lift."})
    assert held.status_code == 200, held.text
    assert client.post(f"{path}/{hold_day}/review", headers=pm, json={
        **review, "revision": held.json()["revision"], "decision": "APPROVED",
    }).status_code == 200
    assert set(view(hold_day)["unscheduled_crane_member_ids"]) == crane_ids
    assert view("2027-01-15")["unscheduled_crane_member_ids"] == []
    assert client.post(f"{path}/2027-01-15/submit", headers=provider, json=hours).status_code == 200


def test_sender_can_resubmit_pending_hours_before_pm_approval(schedule_client, monkeypatch):
    client, repository = schedule_client
    pm = auth("PROJECT_MANAGER")
    sender = auth("CX_SP", PROVIDER, username="original_sender")
    colleague = auth("CX_SP", PROVIDER, username="other_sender")
    path = f"{SITE_PATH}/daily-hours"
    day_path = f"{path}?work_date={START_DATE}"
    submit_path, review_path = f"{path}/{START_DATE}/submit", f"{path}/{START_DATE}/review"

    class WorkDateClock(date):
        @classmethod
        def today(cls):
            return cls(2027, 1, 13)

    monkeypatch.setattr(daily_hours, "date", WorkDateClock)
    finalize_scheduling(client)
    assert set_dates(client, start_date=START_DATE).status_code == 200
    day = client.get(day_path, headers=sender).json()
    assert not day["can_edit_submission"]
    version = day["schedule_version"]
    hours = {"schedule_version": version, "entries": [
        {"member_id": member["id"], "worked_minutes": 480} for member in day["members"]
    ]}
    initial = client.post(submit_path, headers=sender, json=hours)
    assert initial.status_code == 200, initial.text
    original = initial.json()
    assert client.get(day_path, headers=sender).json()["can_edit_submission"]
    assert not client.get(day_path, headers=colleague).json()["can_edit_submission"]
    assert not client.get(day_path, headers=pm).json()["can_edit_submission"]

    amended = {**hours, "revision": original["revision"], "entries": [
        hours["entries"][0], {**hours["entries"][1], "worked_minutes": 600, "note": "Inspection ran late"},
    ]}
    assert client.post(submit_path, headers=colleague, json=amended).status_code == 409
    updated = client.post(submit_path, headers=sender, json=amended)
    assert updated.status_code == 200, updated.text
    revision = updated.json()
    assert revision["status"] == "SUBMITTED" and revision["revision"] != original["revision"]
    assert revision["previous_revision"] == original["revision"]
    assert revision["entries"][1]["note"] == "Inspection ran late"
    assert revision["labor_cents"] == original["labor_cents"] + 3750
    assert client.post(submit_path, headers=sender, json=amended).json() == revision
    events = repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ENTITY_TYPE": daily_hours.ENTITY_TYPE},
                               order_by="EVENT_TS ASC")
    assert [event["ACTION"] for event in events] == ["DAILY_HOURS_SUBMITTED", "DAILY_HOURS_RESUBMITTED"]

    approve = {"schedule_version": version, "decision": "APPROVED", "revision": original["revision"]}
    assert client.post(review_path, headers=pm, json=approve).status_code == 409
    approved = client.post(review_path, headers=pm, json={**approve, "revision": revision["revision"]})
    assert approved.status_code == 200, approved.text
    assert not client.get(day_path, headers=sender).json()["can_edit_submission"]
    assert client.post(submit_path, headers=sender, json={**amended, "revision": approved.json()["revision"]}).status_code == 409
