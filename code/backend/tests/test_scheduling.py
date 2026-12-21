from datetime import date, datetime, timedelta
from itertools import count
import json

import pytest
from fastapi.testclient import TestClient

from api.deps import issue_token
from api.main import create_app
from api.routers import scheduling
from scopeiq.common import audit
from scopeiq.db.repository import SqliteRepository, set_repository
from scopeiq.services import crew_directory


SITE_ID = "TXZZ0501"
SITE_PATH = f"/scheduling/sites/{SITE_ID}"
START_DATE = "2027-01-12"
NEW_DATE = "2027-01-19"
END_DATE = "2027-01-14"
PROVIDER = "Assigned Provider"
DATES = {"material_date": "2026-01-09", "crew_date": "2027-01-11"}
ROSTER = [
    {"name": "Alex Rivera", "role": "Site Supervisor"},
    {"name": "Jamie Malik", "role": "Ground Technicians"},
]
COUNTS = {"Site Supervisor": 1, "Tower Technicians/Riggers": 0, "Ground Technicians": 1}
CLIMB_WORK_PLAN = {"days": [{"activity": "Complete installation"}],
                   "role_rates_cents": {"Site Supervisor": 15000, "Ground Technicians": 10000}}


def auth(role, provider="", *, username=None):
    token = issue_token({"USER_ID": username or role.lower(), "ROLE_CODE": role, "DISPLAY_NAME": role, "SERVICE_PROVIDER": provider})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def schedule_client(repo, monkeypatch):
    ticks = count()
    audit_start = datetime.fromisoformat("2026-01-01T00:00:00+00:00")

    class AuditClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (audit_start + timedelta(microseconds=next(ticks))).astimezone(tz)

    monkeypatch.setattr(audit, "datetime", AuditClock)
    isolated = SqliteRepository(":memory:")
    isolated.init_schema()
    isolated.insert("CORE.SITE", [{"SITE_ID": SITE_ID, "CX_SP": PROVIDER, "WORKFLOW_STATE": "FBA_APPROVED"}])
    set_repository(isolated)
    try:
        with TestClient(create_app()) as client:
            yield client, isolated
    finally:
        set_repository(repo)
        isolated.close()


def schedule(client, role="ADMIN"):
    response = client.get("/scheduling/sites", headers=auth(role, PROVIDER))
    assert response.status_code == 200, response.text
    return response.json()[0]


def handoff(client):
    return schedule(client, "PROJECT_MANAGER")["crew_handoff"]


def send_offer(client, *, rates=None, counts=None, method="CLIMB", crane_rate=None, days=None, note=""):
    if not handoff(client).get("scope"):
        response = client.post(f"{SITE_PATH}/ready", headers=auth("SCOPER"),
                               json={"estimated_work_days": 1, "note": "Scope for the field crew."})
        assert response.status_code == 200, response.text
    response = client.post(f"{SITE_PATH}/rate-offer", headers=auth("PROJECT_MANAGER"),
                           json={"revision": handoff(client)["revision"], "access_method": method,
                                 "role_counts": counts or COUNTS, "role_rates_cents": rates or CLIMB_WORK_PLAN["role_rates_cents"],
                                 "crane_rate_cents": crane_rate, "note": note,
                                 "work_days": days or [{"activity": "Complete installation", "crane": method == "CRANE"}]})
    assert response.status_code == 200, response.text
    return handoff(client)["revision"]


def accept_offer(client):
    response = client.post(f"{SITE_PATH}/accept-rates", headers=auth("CX_SP", PROVIDER),
                           json={"offer_id": handoff(client)["offer"]["id"]})
    assert response.status_code == 200, response.text
    return handoff(client)["revision"]


def send_availability(client, *, dates=DATES):
    return client.post(f"{SITE_PATH}/plan", headers=auth("CX_SP", PROVIDER),
                       json={**dates, "revision": handoff(client)["revision"], "mos_ready": True, "finalized": True})


def test_crew_directory_scopes_members_and_reuses_submitted_certificate(schedule_client, monkeypatch, tmp_path):
    client, _ = schedule_client
    monkeypatch.setattr(crew_directory, "certificate_path", lambda certificate_id: tmp_path / certificate_id)
    cxsp, other, pm = auth("CX_SP", PROVIDER), auth("CX_SP", "Other Provider"), auth("PROJECT_MANAGER")
    directory_path = "/crew-directory"
    member_data = {"name": "Alex Rivera", "roles": ["Site Supervisor"]}
    created = client.post(directory_path, headers=cxsp, json=member_data)
    assert created.status_code == 201, created.text
    member_id = created.json()["id"]
    assert client.get(directory_path, headers=other).json()["members"] == []
    assert client.get(directory_path, headers=pm).status_code == 403
    member_path = f"{directory_path}/members/{member_id}"
    assert client.patch(member_path, headers=other, json=member_data).status_code == 404
    uploaded = client.post(f"{member_path}/certificates", headers=cxsp, data={"name": "Safety training", "expires_on": "2028-01-01"},
                           files={"file": ("training.pdf", b"training evidence", "application/pdf")})
    assert uploaded.status_code == 201, uploaded.text
    certificate = uploaded.json()
    assert client.get(certificate["url"], headers=other).status_code == 404
    assert client.get(certificate["url"], headers=cxsp).content == b"training evidence"
    non_expiring = client.post(f"{member_path}/certificates", headers=cxsp, data={"name": "Site induction", "non_expiring": "true"},
                               files={"file": ("induction.pdf", b"induction evidence", "application/pdf")})
    assert non_expiring.status_code == 201, non_expiring.text
    send_offer(client)
    revision = accept_offer(client)
    selection = {**ROSTER[0], "name": "Stale client name", "directory_member_id": member_id}
    submit_path = f"{SITE_PATH}/submit-crew"
    wrong_role = {"revision": revision, "members": [ROSTER[0], {**selection, "role": ROSTER[1]["role"]}]}
    assert client.post(submit_path, headers=cxsp, json=wrong_role).status_code == 400
    assert client.patch(member_path, headers=cxsp, json={**member_data, "active": False}).status_code == 200
    body = {"revision": revision, "members": [selection, ROSTER[1]]}
    assert client.post(submit_path, headers=cxsp, json=body).status_code == 400
    assert client.patch(member_path, headers=cxsp, json=member_data).status_code == 200
    response = client.post(submit_path, headers=cxsp, json=body)
    assert response.status_code == 200, response.text
    saved_member = handoff(client)["roster"]["members"][0]
    assert saved_member["name"] == "Alex Rivera"
    attachments = {document["name"]: document for document in saved_member["documents"]}
    assert set(attachments) == {"Safety training", "Site induction"}
    attachment = attachments["Safety training"]
    assert attachment["expires_on"] == "2028-01-01"
    assert client.get(attachment["url"], headers=pm).content == b"training evidence"
    assert attachments["Site induction"]["non_expiring"] is True
    assert attachments["Site induction"]["expires_on"] is None
    assert client.get(attachments["Site induction"]["url"], headers=pm).content == b"induction evidence"
    assert client.patch(member_path, headers=cxsp, json={**member_data, "name": "Alex R.", "active": False}).status_code == 200
    assert handoff(client)["roster"]["members"][0]["name"] == "Alex Rivera"
    assert client.get(attachment["url"], headers=pm).content == b"training evidence"

    source = f"{directory_path}/source-sites/{SITE_ID}"
    assert client.get(source, headers=other).status_code == 403
    assert {doc["id"] for doc in client.get(source, headers=cxsp).json()[0]["documents"]} == {
        doc["document_id"] for doc in attachments.values()
    }
    new_member = client.post(directory_path, headers=cxsp, json={**member_data, "name": "Jamie Malik"}).json()
    import_path = f"{directory_path}/members/{new_member['id']}/import-certificate"
    import_data = {"site_id": SITE_ID, "document_id": attachment["document_id"], "expires_on": "2028-01-01"}
    imported = client.post(import_path, headers=cxsp, json=import_data)
    assert imported.status_code == 201, imported.text
    assert client.post(import_path, headers=cxsp, json=import_data).json() == imported.json()
    assert client.get(imported.json()["url"], headers=cxsp).content == b"training evidence"


def test_crew_directory_edits_existing_certificate_expiry(schedule_client, monkeypatch, tmp_path):
    client, _ = schedule_client
    monkeypatch.setattr(crew_directory, "certificate_path", lambda certificate_id: tmp_path / certificate_id)
    provider = auth("CX_SP", PROVIDER)
    member = client.post("/crew-directory", headers=provider, json={"name": "Alex Rivera", "roles": ["Site Supervisor"]}).json()
    upload = client.post(f"/crew-directory/members/{member['id']}/certificates", headers=provider,
                         data={"name": "Safety training"}, files={"file": ("training.pdf", b"training evidence", "application/pdf")})
    assert upload.status_code == 201, upload.text
    certificate = upload.json()
    assert certificate["expires_on"] is None and certificate["non_expiring"] is False
    expiry_path = f"{certificate['url']}/expiry"
    dated = {"expires_on": "2028-01-01", "non_expiring": False}
    response = client.patch(expiry_path, headers=provider, json=dated)
    assert response.status_code == 200, response.text
    assert response.json() == certificate | dated
    assert client.patch(expiry_path, headers=auth("CX_SP", "Other Provider"), json=dated).status_code == 404
    assert client.patch(expiry_path, headers=auth("PROJECT_MANAGER"), json=dated).status_code == 403
    assert client.patch(expiry_path, headers=provider, json={**dated, "non_expiring": True}).status_code == 400
    assert client.patch(expiry_path, headers=provider, json={**dated, "expires_on": "2028-02-30"}).status_code == 400
    assert client.get("/crew-directory", headers=provider).json()["members"][0]["certificates"] == [certificate | dated]

    no_expiry = {"expires_on": None, "non_expiring": True}
    assert client.patch(expiry_path, headers=provider, json=no_expiry).json() == certificate | no_expiry
    assert client.patch(expiry_path, headers=provider, json=dated).json() == certificate | dated
    unknown = {"expires_on": None, "non_expiring": False}
    assert client.patch(expiry_path, headers=provider, json=unknown).json() == certificate
    assert client.get(certificate["url"], headers=provider).content == b"training evidence"
    assert client.get("/crew-directory", headers=provider).json()["members"][0]["certificates"] == [certificate]


def submit_roster(client, *, members=ROSTER):
    current = handoff(client)
    revision = current["revision"] if current["rates_accepted"] else accept_offer(client)
    cxsp = auth("CX_SP", PROVIDER)
    response = client.post(f"{SITE_PATH}/submit-crew", headers=cxsp, json={"revision": revision, "members": members})
    assert response.status_code == 200, response.text
    return handoff(client)["revision"]


def finalize_scheduling(client, *, work_plan=CLIMB_WORK_PLAN, dates=DATES):
    if not handoff(client).get("offer"):
        send_offer(client)
    if not handoff(client).get("roster"):
        submit_roster(client)
    response = client.post(f"{SITE_PATH}/crew-plan", headers=auth("PROJECT_MANAGER"),
                           json={"roster_version": handoff(client)["revision"], "work_plan": work_plan,
                                 "crew_version": schedule(client, "PROJECT_MANAGER")["crew"]["version"], "finalized": True})
    assert response.status_code == 200, response.text
    if dates is not None:
        sent = send_availability(client, dates=dates)
        assert sent.status_code == 200, sent.text
    return response.json()["work_plan"]


def propose_dates(client, **dates):
    return client.post(f"{SITE_PATH}/start-date", headers=auth("SCOPER"),
                       json={"handoff_version": schedule(client)["handoff_version"], **dates})


def review_dates(client, proposal_id, decision="APPROVED", **fields):
    return client.post(f"{SITE_PATH}/work-date-review", headers=auth("PROJECT_MANAGER"),
                       json={"proposal_id": proposal_id, "decision": decision, **fields})


def set_dates(client, **dates):
    proposal = propose_dates(client, **dates)
    return review_dates(client, proposal.json()["proposal_id"]) if proposal.status_code == 200 else proposal


def test_timeline_site_summaries_include_site_identity_and_keep_provider_scope(schedule_client):
    client, repository = schedule_client
    repository.update("CORE.SITE", {"SITE_NAME": "Uptown Plaza", "ADDRESS": "15600 Dallas Pkwy", "CITY": "Addison",
                                    "STATE": "TX", "STRUCTURE_TYPE": "Rooftop", "HEIGHT_FT": 60}, {"SITE_ID": SITE_ID})
    other_site = "TXZZ0502"
    repository.insert("CORE.SITE", [{"SITE_ID": other_site, "CX_SP": "Other Provider", "WORKFLOW_STATE": "ASSIGNED"}])

    path = "/sites?summary=true"
    assert client.get(path).status_code == 401
    provider_sites = client.get(path, headers=auth("CX_SP", PROVIDER)).json()
    assert [site["SITE_ID"] for site in provider_sites] == [SITE_ID]
    assert provider_sites == client.get("/sites", headers=auth("CX_SP", PROVIDER)).json()
    for role in ("ADMIN", "SCOPER", "PROJECT_MANAGER"):
        response = client.get(path, headers=auth(role))
        assert response.status_code == 200, response.text
        sites = {site["SITE_ID"]: site for site in response.json()}
        assert set(sites) == {SITE_ID, other_site}
        assert sites[SITE_ID] == provider_sites[0]
        assert sites[SITE_ID]["ADDRESS"] == "15600 Dallas Pkwy"
        assert sites[SITE_ID]["HEIGHT_FT"] == 60
        assert sites[SITE_ID]["PHASE"] == "APPROVED"
        assert "DOC_COUNT" not in sites[SITE_ID]


def test_project_manager_login_is_provisioned_by_admin(schedule_client):
    client, _ = schedule_client
    role = "PROJECT_MANAGER"
    users = client.get("/auth/users").json()
    assert any(user["role"] == role and user["password_required"] for user in users)
    credentials = {"username": "pm-test", "password": "schedule-test", "role": role}
    response = client.post("/admin/logins", headers=auth("ADMIN"),
                           json={**credentials, "display_name": "Test Project Manager"})
    assert response.status_code == 200, response.text
    login = client.post("/auth/login", json=credentials)
    assert login.status_code == 200, login.text
    assert login.json()["user"]["role"] == role
    assert client.get("/scheduling/sites", headers={"Authorization": f"Bearer {login.json()['token']}"}).status_code == 200


def test_priced_work_plan_charges_crane_only_on_scheduled_days(schedule_client):
    client, repository = schedule_client
    cxsp, pm = auth("CX_SP", PROVIDER), auth("PROJECT_MANAGER")
    crew_path = f"{SITE_PATH}/crew-plan"
    counts = {**COUNTS, "Crane operator": 1, "Signal persons": 1, "Spotter": 1}
    members = [*ROSTER, {"name": "Rowan Hill", "role": "Crane operator"},
               {"name": "Devin Ross", "role": "Signal persons"}, {"name": "Morgan Lane", "role": "Spotter"}]
    rates = {"Site Supervisor": 15000, "Ground Technicians": 10000, "Crane operator": 30000,
             "Signal persons": 12000, "Spotter": 8000}
    days = [{"activity": "Mobilisation"}, {"activity": "Remove existing equipment", "crane": True},
            {"activity": "Inspection", "role_counts": {"Ground Technicians": 0}}, {"activity": "Install equipment", "crane": True}]
    quote = {"days": days, "role_rates_cents": rates, "crane_rate_cents": 125000, "costs": {"total_cents": 1}}
    send_offer(client, rates=rates, counts=counts, method="CRANE", crane_rate=125000)
    roster_version = submit_roster(client, members=members)
    edits = {"roster_version": roster_version, "finalized": True, "work_plan": quote}

    assert client.post(crew_path, headers=cxsp, json=edits).status_code == 403
    assert client.post(crew_path, headers=auth("ADMIN"), json=edits).status_code == 403
    assert client.post(crew_path, headers=pm, json={**edits, "work_plan": {**quote, "crane_rate_cents": None}}).status_code == 400
    invalid = {**quote, "days": [{**days[0], "role_counts": {"Crane operator": 1}}, *days[1:]]}
    assert client.post(crew_path, headers=pm, json={**edits, "work_plan": invalid}).status_code == 400
    draft = client.post(crew_path, headers=pm, json={**edits, "finalized": False})
    assert draft.status_code == 200, draft.text
    assert schedule(client)["handoff_version"] is None
    assert "work_plan" not in schedule(client, "CX_SP")["crew"]
    assert client.post(crew_path, headers=pm, json=edits).status_code == 400
    plan = finalize_scheduling(client, work_plan=quote, dates={**DATES, "crane_date": "2027-01-18"})

    assert plan["role_rates_cents"] == rates
    assert plan["costs"]["crew_cents"] == 190000
    assert plan["costs"]["crane_days"] == 2
    assert plan["costs"]["crane_cents"] == 250000
    assert plan["costs"]["total_cents"] == 440000
    assert "Crane operator" not in plan["days"][0]["staffing"]
    assert plan["days"][1]["staffing"]["Crane operator"] == 1
    assert schedule(client)["crew"]["work_plan"] == plan
    assert schedule(client, "CX_SP")["crew"]["work_plan"] == plan
    assert schedule(client, "SCOPER")["crew"]["planned_work_days"] == 4
    assert "work_plan" not in schedule(client, "SCOPER")["crew"]
    notifications = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "CX_SP"})
    assert any("Work plan: 4 working day(s)." in entry["MESSAGE"] for entry in notifications)

    unavailable = set_dates(client, start_date="2027-01-14")
    assert unavailable.status_code == 400
    assert unavailable.json()["error"]["message"] == "Equipment must be available by its first planned workday (15-01-2027)."
    assert set_dates(client, start_date="2027-01-16").status_code == 400
    too_short = set_dates(client, start_date="2027-01-15", work_end_date="2027-01-19")
    assert too_short.status_code == 400
    assert too_short.json()["error"]["message"] == "The work end date must allow for all planned workdays, through 20-01-2027."
    booked = set_dates(client, start_date="2027-01-15")
    assert booked.status_code == 200, booked.text
    assert booked.json()["work_end_date"] == "2027-01-20"
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**DATES, "revision": roster_version}).status_code == 409


def test_rate_offer_uses_eight_hours_and_states_overtime_terms(schedule_client):
    client, _ = schedule_client
    pm = auth("PROJECT_MANAGER")
    role = "Site Supervisor"
    counts = {role: 1}
    rates = {role: 32000}
    days = [{"activity": "Install equipment"}]
    revision = send_offer(client, counts=counts, rates=rates, days=days)
    initial = schedule(client, "CX_SP")["crew_handoff"]["offer"]
    assert initial["crew_pay_terms"] == {"workday_hours": 8, "overtime_premium_percent": 50}
    assert initial["work_plan"]["planned_workday_hours"] == 8
    assert initial["work_plan"]["costs"]["crew_cents"] == 32000

    offer = {"revision": revision, "role_counts": counts, "role_rates_cents": rates, "work_days": days}
    path = f"{SITE_PATH}/rate-offer"
    assert client.post(path, headers=pm, json={**offer, "planned_workday_hours": 10.1}).status_code == 400
    assert client.post(path, headers=pm, json={**offer, "planned_workday_hours": 10}).status_code == 400
    response = client.post(path, headers=pm, json={**offer, "planned_workday_hours": 8})
    assert response.status_code == 200, response.text
    estimate = schedule(client, "CX_SP")["crew_handoff"]["offer"]["work_plan"]
    assert estimate == initial["work_plan"]
    assert estimate["costs"]["roles"][0]["overtime_cents"] == 0

    submit_roster(client, members=[ROSTER[0]])
    # Clients that omit the hours retain the duration from the accepted offer.
    final = finalize_scheduling(client, work_plan={"days": days, "role_rates_cents": rates}, dates=None)
    assert final["planned_workday_hours"] == 8
    assert final["costs"] == estimate["costs"]
    assert schedule(client, "CX_SP")["crew"]["work_plan"] == final


def test_cxsp_can_accept_rates_and_submit_crew_later(schedule_client):
    client, repository = schedule_client
    pm, cxsp = auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER)
    accept_path = f"{SITE_PATH}/accept-rates"
    submit_path = f"{SITE_PATH}/submit-crew"
    first_offer_id = send_offer(client)
    offer = {"offer_id": first_offer_id}
    assert client.post(accept_path, headers=pm, json=offer).status_code == 403
    assert client.post(accept_path, headers=auth("CX_SP", "Other Provider"), json=offer).status_code == 403
    assert client.post(submit_path, headers=cxsp, json={"revision": first_offer_id, "members": ROSTER}).status_code == 400

    for _ in range(2):
        assert client.post(accept_path, headers=cxsp, json=offer).json() == {"status": "accepted"}
    for role in ("CX_SP", "PROJECT_MANAGER"):
        saved = schedule(client, role)["crew_handoff"]
        assert saved["action"] == "RATE_ACCEPTED" and saved["rates_accepted"] and saved["roster"] is None
    assert len(repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ACTION": "RATE_ACCEPTED"})) == 1
    assert len(repository.select("WF.NOTIFICATION", {"ENTITY_ID": f"RATE_ACCEPTED:{first_offer_id}"})) == 1

    revised_offer_id = send_offer(client, rates=CLIMB_WORK_PLAN["role_rates_cents"] | {"Site Supervisor": 16000})
    assert not handoff(client)["rates_accepted"]
    assert client.post(accept_path, headers=cxsp, json=offer).status_code == 400
    assert client.post(submit_path, headers=cxsp, json={"revision": revised_offer_id, "members": ROSTER}).status_code == 400

    accept_offer(client)
    returned_to_timeline = schedule(client, "CX_SP")["crew_handoff"]
    assert returned_to_timeline["rates_accepted"] and returned_to_timeline["roster"] is None
    response = client.post(submit_path, headers=cxsp, json={"revision": returned_to_timeline["revision"], "members": ROSTER})
    assert response.status_code == 200, response.text
    assert handoff(client)["roster"]["offer_id"] == revised_offer_id


def test_pm_can_approve_budget_after_rate_acceptance_and_before_crew_is_submitted(schedule_client):
    client, repository = schedule_client
    pm, cxsp = auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER)
    first_offer = send_offer(client)
    budget_path = f"{SITE_PATH}/approve-offered-budget"
    assert client.post(budget_path, headers=cxsp, json={"offer_id": first_offer}).status_code == 403
    waiting = client.post(budget_path, headers=pm, json={"offer_id": first_offer})
    assert waiting.status_code == 400
    assert waiting.json()["error"]["message"] == "CX SP must accept the current rate offer before you can approve the budget."
    assert handoff(client)["approved_budget"] is None
    old_offer = repository.select("AUDIT.AUDIT_LOG", {"AUDIT_ID": first_offer})[0]["AFTER_VALUE"]
    old_offer["work_plan"].pop("costs")
    repository.update("AUDIT.AUDIT_LOG", {"AFTER_VALUE": old_offer}, {"AUDIT_ID": first_offer})
    accept_offer(client)
    assert client.post(budget_path, headers=pm, json={"offer_id": first_offer}).status_code == 200
    assert handoff(client)["approved_budget"]["costs"]["total_cents"] == 25000
    assert not schedule(client, "PROJECT_MANAGER")["crew"]["crew_approved"]

    revised_offer = send_offer(client, rates=CLIMB_WORK_PLAN["role_rates_cents"] | {"Site Supervisor": 16000})
    assert handoff(client)["approved_budget"] is None
    assert client.post(budget_path, headers=pm, json={"offer_id": first_offer}).status_code == 400
    assert client.post(budget_path, headers=pm, json={"offer_id": revised_offer}).status_code == 400
    accept_offer(client)
    assert client.post(budget_path, headers=pm, json={"offer_id": revised_offer}).status_code == 200
    budget = handoff(client)["approved_budget"]
    assert budget["costs"]["total_cents"] == 26000

    submitted = submit_roster(client)
    assert client.post(f"{SITE_PATH}/return-crew", headers=pm,
                       json={"revision": submitted, "reason": "Confirm roster availability."}).status_code == 200
    assert handoff(client)["approved_budget"] == budget
    roster_version = submit_roster(client)
    assert not schedule(client, "PROJECT_MANAGER")["crew"]["finalized"]

    approval = {"roster_version": roster_version, "approval": "CREW", "work_plan": budget}
    crew_path = f"{SITE_PATH}/crew-plan"
    changed_price = {**budget, "planned_workday_hours": 10}
    assert client.post(crew_path, headers=pm, json={**approval, "work_plan": changed_price}).status_code == 400
    phase = {"activity": "Site walkthrough", "start_time": "08:00", "end_time": "09:00", "crew_indices": [0]}
    staffed_plan = {**budget, "days": [{**budget["days"][0], "phases": [phase]}]}
    response = client.post(crew_path, headers=pm, json={**approval, "work_plan": staffed_plan})
    assert response.status_code == 200, response.text
    crew = schedule(client, "PROJECT_MANAGER")["crew"]
    assert crew["crew_approved"] and crew["finalized"]
    assert crew["work_plan"]["costs"] == budget["costs"]
    assert crew["work_plan"]["days"][0]["phases"] == [phase]


def test_pm_can_approve_crew_before_budget(schedule_client):
    client, _ = schedule_client
    pm = auth("PROJECT_MANAGER")
    send_offer(client)
    roster_version = submit_roster(client)
    crew_path = f"{SITE_PATH}/crew-plan"
    plan = {"roster_version": roster_version, "work_plan": CLIMB_WORK_PLAN}
    response = client.post(crew_path, headers=pm, json={**plan, "approval": "CREW"})
    assert response.status_code == 200, response.text
    state = schedule(client, "PROJECT_MANAGER")
    assert state["crew"]["crew_approved"] and not state["crew"]["finalized"]
    assert state["crew_handoff"]["approved_budget"] is None
    assert send_availability(client).status_code == 409

    response = client.post(crew_path, headers=pm, json={**plan, "crew_version": state["crew"]["version"], "approval": "BUDGET"})
    assert response.status_code == 200, response.text
    state = schedule(client, "PROJECT_MANAGER")
    assert state["crew"]["finalized"]
    assert state["crew_handoff"]["approved_budget"]["costs"]["total_cents"] == 25000
    assert send_availability(client).status_code == 200


def test_pm_can_finalize_crew_and_budget_in_one_action(schedule_client):
    client, repository = schedule_client
    send_offer(client)
    roster_version = submit_roster(client)
    response = client.post(f"{SITE_PATH}/crew-plan", headers=auth("PROJECT_MANAGER"),
                           json={"roster_version": roster_version, "work_plan": CLIMB_WORK_PLAN, "approval": "BOTH"})
    assert response.status_code == 200, response.text
    crew_row = repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ACTION": "CREW_PLAN"})[0]["AFTER_VALUE"]
    assert crew_row["crew_approved"] and crew_row["budget_approved"] and crew_row["finalized"]
    assert handoff(client)["approved_budget"]["costs"] == response.json()["work_plan"]["costs"]
    assert len(repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ENTITY_ID": f"HANDOFF:{crew_row['version']}"})) == 1
    assert send_availability(client).status_code == 200
    assert schedule(client, "PROJECT_MANAGER")["cxsp_plan"] is None
    proposal = propose_dates(client, start_date=START_DATE)
    assert proposal.status_code == 200, proposal.text
    assert schedule(client, "PROJECT_MANAGER")["cxsp_plan"]["finalized"]
    assert review_dates(client, proposal.json()["proposal_id"]).status_code == 200


def test_timeline_peak_counts_distinct_members_in_overlapping_phases(schedule_client):
    client, _ = schedule_client
    counts = {**COUNTS, "Ground Technicians": 4}
    send_offer(client, counts=counts)
    roster_version = submit_roster(client, members=[
        *ROSTER,
        {"name": "Taylor Kim", "role": "Ground Technicians"},
        {"name": "Jordan Lee", "role": "Ground Technicians"},
        {"name": "Casey Wood", "role": "Ground Technicians"},
    ])
    phases = [
        {"activity": "Stage materials", "start_time": "08:00", "end_time": "10:00", "crew_indices": [0, 1]},
        {"activity": "Install equipment", "start_time": "09:00", "end_time": "11:00", "crew_indices": [0, 2]},
        {"activity": "Inspect work", "start_time": "11:00", "end_time": "12:00", "crew_indices": [3, 4]},
    ]
    days = [
        {"activity": "Installation", "phases": phases},
        {"activity": "Closeout", "role_counts": {"Ground Technicians": 1}},
    ]
    plan = {**CLIMB_WORK_PLAN, "days": days}
    payload = {"roster_version": roster_version, "work_plan": plan, "finalized": True}
    route = f"{SITE_PATH}/crew-plan"
    pm = auth("PROJECT_MANAGER")
    assert schedule(client)["crew"]["peak_headcount"] == 5

    for changes in ({"end_time": "08:00"}, {"crew_indices": [5]}):
        invalid_phases = [{**phases[0], **changes}, *phases[1:]]
        invalid_plan = {**plan, "days": [{**days[0], "phases": invalid_phases}, days[1]]}
        assert client.post(route, headers=pm, json={**payload, "work_plan": invalid_plan}).status_code == 400

    limited_plan = {**plan, "days": [{**days[0], "role_counts": {"Ground Technicians": 3}}, days[1]]}
    assert client.post(route, headers=pm, json={**payload, "work_plan": limited_plan}).status_code == 400

    daily_plan = {**plan, "days": [days[1]]}
    draft = client.post(route, headers=pm, json={**payload, "finalized": False, "work_plan": daily_plan})
    assert draft.status_code == 200, draft.text
    draft_crew = schedule(client)["crew"]
    assert draft_crew["peak_headcount"] == 2

    saved = client.post(route, headers=pm, json={**payload, "crew_version": draft_crew["version"]})
    assert saved.status_code == 200, saved.text
    crew = schedule(client)["crew"]
    assert crew["peak_headcount"] == 3
    assert crew["work_plan"]["days"][0]["phases"] == phases
    assert crew["work_plan"]["costs"]["crew_cents"] == 80000
    assert schedule(client, "SCOPER")["crew"]["peak_headcount"] == 3


def test_rate_negotiation_requires_fresh_provider_acceptance(schedule_client):
    client, _ = schedule_client
    cxsp, pm, admin = auth("CX_SP", PROVIDER), auth("PROJECT_MANAGER"), auth("ADMIN")
    original_revision = send_offer(client)
    offered_rates = CLIMB_WORK_PLAN["role_rates_cents"]
    changed_rates = {**offered_rates, "Ground Technicians": 11000}
    change = {"revision": original_revision, "role_rates_cents": changed_rates, "reason": " "}
    assert client.post(f"{SITE_PATH}/rate-change", headers=cxsp, json=change).status_code == 400
    change["reason"] = "Higher travel cost."
    assert client.post(f"{SITE_PATH}/rate-change", headers=admin, json=change).status_code == 403
    assert client.post(f"{SITE_PATH}/rate-change", headers=cxsp,
                       json={**change, "crane_rate_cents": 320000}).status_code == 400
    assert client.post(f"{SITE_PATH}/rate-change", headers=cxsp, json=change).status_code == 200
    pending = handoff(client)
    assert pending["offer"]["role_rates_cents"] == offered_rates
    assert pending["rate_request"]["role_rates_cents"] == changed_rates
    assert client.post(f"{SITE_PATH}/approve-offered-budget", headers=pm,
                       json={"offer_id": original_revision}).status_code == 400
    received = pending["offer_messages"][-1]
    assert (received["id"], received["role"], received["message"]) == (pending["revision"], "CX_SP", change["reason"])
    assert schedule(client, "CX_SP")["crew_handoff"]["offer_messages"] == pending["offer_messages"]
    assert "offer_messages" not in schedule(client, "SCOPER")["crew_handoff"]
    decline = {"revision": pending["revision"], "reason": "Original rate is still available."}
    assert client.post(f"{SITE_PATH}/decline-rate-change", headers=pm, json=decline).status_code == 200
    assert handoff(client)["offer"]["role_rates_cents"] == offered_rates
    declined = schedule(client, "CX_SP")["crew_handoff"]
    assert declined["rate_request"] is None
    reply = declined["offer_messages"][-1]
    assert (reply["action"], reply["reply_to_id"], reply["message"]) == (
        "RATE_CHANGE_DECLINED", received["id"], decline["reason"],
    )
    assert handoff(client)["offer_messages"] == declined["offer_messages"]
    revised = send_offer(client, rates=changed_rates)
    assert revised != original_revision
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp,
                       json={**DATES, "revision": original_revision, "finalized": True}).status_code == 400
    roster_version = submit_roster(client)
    assert client.post(f"{SITE_PATH}/crew-plan", headers=pm,
                       json={"roster_version": roster_version, "finalized": True, "work_plan": CLIMB_WORK_PLAN}).status_code == 400
    plan = finalize_scheduling(client, work_plan={**CLIMB_WORK_PLAN, "role_rates_cents": changed_rates})
    assert plan["costs"]["total_cents"] == 26000
    admin_history = schedule(client)["crew_handoff"]["history"]
    assert [event["action"] for event in admin_history] == [
        "SCHEDULING_READY", "RATE_OFFER", "RATE_CHANGE_REQUEST", "RATE_CHANGE_DECLINED", "RATE_OFFER",
        "RATE_ACCEPTED", "CREW_SUBMITTED", "CREW_PLAN", "CXSP_PLAN",
    ]
    assert "package" not in admin_history[0]
    assert admin_history[-2]["budget_cents"] == 26000
    for role in ("PROJECT_MANAGER", "SCOPER", "CX_SP"):
        assert not schedule(client, role)["crew_handoff"].get("history")


def test_crane_rental_can_be_proposed_without_changing_crew_rates(schedule_client):
    client, _ = schedule_client
    cxsp = auth("CX_SP", PROVIDER)
    days = [{"activity": "Pre-mobilisation"}, {"activity": "Crane lift", "crane": True},
            {"activity": "Equipment installation", "crane": True}]
    revision = send_offer(client, method="CRANE", crane_rate=320000, days=days)
    rates = handoff(client)["offer"]["role_rates_cents"]
    request = {"revision": revision, "role_rates_cents": rates, "reason": "Updated equipment quote."}
    assert client.post(f"{SITE_PATH}/rate-change", headers=cxsp,
                       json={**request, "crane_rate_cents": 320000}).status_code == 400
    response = client.post(f"{SITE_PATH}/rate-change", headers=cxsp,
                           json={**request, "crane_rate_cents": 350000})
    assert response.status_code == 200, response.text
    pending = handoff(client)
    assert pending["offer"]["crane_rate_cents"] == 320000
    assert pending["rate_request"]["crane_rate_cents"] == 350000
    assert pending["rate_request"]["role_rates_cents"] == rates
    assert schedule(client)["crew_handoff"]["history"][-1]["crane_rate_cents"] == 350000

    send_offer(client, method="CRANE", crane_rate=350000, days=days)
    revised = schedule(client, "CX_SP")["crew_handoff"]["offer"]
    assert revised["crane_rate_cents"] == 350000
    assert revised["work_plan"]["costs"]["crane_cents"] == 700000
    assert revised["role_rates_cents"] == rates


def test_cxsp_can_request_a_crew_change_without_editing_rates(schedule_client):
    client, _ = schedule_client
    cxsp = auth("CX_SP", PROVIDER)
    counts = {**COUNTS, "Crane operator": 1, "Spotter": 1}
    rates = {**CLIMB_WORK_PLAN["role_rates_cents"], "Crane operator": 92000, "Spotter": 52000}
    revision = send_offer(client, method="CRANE", counts=counts, rates=rates, crane_rate=320000)
    assert handoff(client)["offer"]["is_revised"] is False

    change = {"revision": revision, "role_rates_cents": rates, "crane_rate_cents": 320000,
              "crew_change_requested": True, "reason": "Please remove the spotter from the offer."}
    assert client.post(f"{SITE_PATH}/rate-change", headers=cxsp, json={**change, "reason": " "}).status_code == 400
    response = client.post(f"{SITE_PATH}/rate-change", headers=cxsp, json=change)
    assert response.status_code == 200, response.text
    pending = handoff(client)
    assert pending["action"] == "RATE_CHANGE_REQUEST"
    assert pending["rate_request"]["crew_change_requested"] is True
    assert pending["rate_request"]["reason"] == change["reason"]
    assert pending["offer"]["role_counts"]["Spotter"] == 1
    assert pending["offer"]["role_rates_cents"] == rates

    revised_counts = {role: count for role, count in counts.items() if role != "Spotter"}
    revised_rates = {role: rate for role, rate in rates.items() if role != "Spotter"}
    note = "The revised offer reflects your requested crew change."
    revised_id = send_offer(client, method="CRANE", counts=revised_counts, rates=revised_rates, crane_rate=320000, note=note)
    for role in ("PROJECT_MANAGER", "CX_SP"):
        revised = schedule(client, role)["crew_handoff"]
        assert revised["action"] == "RATE_OFFER" and revised["revision"] == revised_id
        assert revised["rate_request"] is None and revised["offer"]["is_revised"] is True
        assert revised["offer"]["role_counts"]["Spotter"] == 0
        assert revised["offer"]["role_rates_cents"] == revised_rates
        request_message, reply = revised["offer_messages"]
        assert request_message["message"] == change["reason"]
        assert (reply["id"], reply["reply_to_id"], reply["message"]) == (revised_id, request_message["id"], note)


def test_roster_documents_follow_their_members(schedule_client, monkeypatch, tmp_path):
    client, _ = schedule_client
    monkeypatch.setattr(scheduling, "_crew_roster_document_directory", lambda site_id: tmp_path / site_id)
    send_offer(client)
    revision = accept_offer(client)
    cxsp = auth("CX_SP", PROVIDER)
    pm = auth("PROJECT_MANAGER")
    path = f"{SITE_PATH}/submit-crew-with-documents"
    entered_crew = [{**ROSTER[0], "qualifications": "Site safety and rigging lead"}, ROSTER[1]]
    roster = {"revision": revision, "members": entered_crew, "file_member_indexes": [1, 0, 1]}
    files = [("files", ("rigging.pdf", b"rigging certificate", "application/pdf")),
             ("files", ("supervisor.pdf", b"supervisor certificate", "application/pdf")),
             ("files", ("training.pdf", b"training certificate", "application/pdf"))]

    assert client.post(path, headers=pm, data={"roster": json.dumps(roster)}, files=files).status_code == 403
    bad = {**roster, "file_member_indexes": [2, 0, 1]}
    assert client.post(path, headers=cxsp, data={"roster": json.dumps(bad)}, files=files).status_code == 400
    empty = [*files[:2], ("files", ("empty.pdf", b"", "application/pdf"))]
    assert client.post(path, headers=cxsp, data={"roster": json.dumps(roster)}, files=empty).status_code == 400
    assert handoff(client)["revision"] == revision
    assert not list((tmp_path / SITE_ID).iterdir())

    response = client.post(path, headers=cxsp, data={"roster": json.dumps(roster)}, files=files)
    assert response.status_code == 200, response.text
    submitted = handoff(client)["roster"]
    assert submitted["submitted_by"] == "cx_sp"
    assert datetime.fromisoformat(submitted["submitted_at"]).tzinfo is not None
    members = submitted["members"]
    assert members[0]["qualifications"] == "Site safety and rigging lead"
    assert [doc["name"] for doc in members[0]["documents"]] == ["supervisor.pdf"]
    assert [doc["name"] for doc in members[1]["documents"]] == ["rigging.pdf", "training.pdf"]
    document = members[1]["documents"][0]
    download = client.get(document["url"], headers=pm)
    assert download.content == b"rigging certificate"
    assert client.get(document["url"], headers=cxsp).status_code == 200
    assert client.get(document["url"], headers=auth("SCOPER")).status_code == 403
    assert client.get(document["url"], headers=auth("CX_SP", "Other Provider")).status_code == 403
    assert client.post(path, headers=cxsp, data={"roster": json.dumps(roster)}, files=files).status_code == 400
    assert len(list((tmp_path / SITE_ID).iterdir())) == 3
    finalize_scheduling(client, dates=None)
    supervisor = next(member for member in schedule(client, "PROJECT_MANAGER")["crew"]["members"]
                      if member["role"] == "Site Supervisor")
    verified = client.post(f"{SITE_PATH}/crew-qualifications/{supervisor['id']}", headers=pm,
                           json={"qualifications": "Supervisor certificate", "non_expiring": True})
    assert verified.status_code == 200, verified.text
    assert verified.json()["document_ids"] == [members[0]["documents"][0]["document_id"]]


def test_certificate_request_skips_crew_with_roster_attachments(schedule_client, monkeypatch, tmp_path):
    client, repository = schedule_client
    monkeypatch.setattr(scheduling, "_crew_roster_document_directory", lambda site_id: tmp_path / site_id)
    pm, cxsp = auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER)
    send_offer(client)
    roster = {"revision": accept_offer(client), "members": ROSTER, "file_member_indexes": [0]}
    sent = client.post(f"{SITE_PATH}/submit-crew-with-documents", headers=cxsp, data={"roster": json.dumps(roster)},
                       files={"files": ("supervisor.pdf", b"supervisor certificate", "application/pdf")})
    assert sent.status_code == 200, sent.text
    finalize_scheduling(client, dates=None)
    crew = schedule(client, "PROJECT_MANAGER")["crew"]
    supervisor, technician = crew["members"]
    document = supervisor["documents"][0]
    assert not technician.get("documents")
    preview = client.get(document["url"], headers=pm, params={"inline": "true"})
    assert preview.content == b"supervisor certificate"
    assert preview.headers["content-disposition"].startswith("inline")

    request = {"keys": ["CREW_QUALIFICATIONS"], "to_role": "CX_SP", "crew_version": crew["version"]}
    path = f"{SITE_PATH}/request"
    received = client.post(path, headers=pm, json={**request, "crew_member_ids": [supervisor["id"]]})
    assert received.status_code == 200 and received.json()["status"] == "already_received"
    assert schedule(client, "CX_SP")["qualification_request"] is None
    mixed = client.post(path, headers=pm, json={**request, "crew_member_ids": [supervisor["id"], technician["id"]]})
    assert mixed.status_code == 200, mixed.text
    assert mixed.json()["requested_member_ids"] == [technician["id"]]
    assert schedule(client, "CX_SP")["qualification_request"]["crew_member_ids"] == [technician["id"]]
    notices = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "CX_SP"})
    assert len([notice for notice in notices if notice["ENTITY_ID"].startswith("QUALIFICATIONS:")]) == 1

    verified = client.post(f"{SITE_PATH}/crew-qualifications/{supervisor['id']}", headers=pm,
                           json={"crew_version": crew["version"], "qualifications": "Supervisor certificate",
                                 "document_ids": [document["document_id"]], "non_expiring": True})
    assert verified.status_code == 200, verified.text
    assert verified.json()["document_ids"] == [document["document_id"]]


def test_scoper_sends_working_days_before_pm_prices_the_offer(schedule_client):
    client, repository = schedule_client
    scoper, pm = auth("SCOPER"), auth("PROJECT_MANAGER")
    assert client.post(f"{SITE_PATH}/ready", headers=scoper, json={}).status_code == 400
    phases = schedule(client, "SCOPER")["crew_handoff"]["scope_preview"]["tasks"]
    estimated_days = {str(phase["phase"]): index % 2 for index, phase in enumerate(phases)}
    package = {"phase_days": estimated_days, "estimated_work_days": 2}
    assert client.post(f"{SITE_PATH}/ready", headers=scoper, json={**package, "estimated_work_days": 3}).status_code == 409
    sent = client.post(f"{SITE_PATH}/ready", headers=scoper, json=package)
    assert sent.status_code == 200, sent.text
    pending = handoff(client)
    assert pending["scope"]["estimated_work_days"] == 2
    assert pending["scope"]["tasks"] == [
        {**phase, "duration_days": estimated_days[str(phase["phase"])]} for phase in phases
    ]
    assert "documents" not in pending["scope"]
    assert {role["name"] for role in pending["scope"]["roles"]} >= COUNTS.keys()
    old_scope = repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ACTION": "SCHEDULING_READY"})[0]
    assert "documents" not in old_scope["AFTER_VALUE"]["package"]
    old_scope["AFTER_VALUE"]["package"]["documents"] = [{"id": "doc-id", "name": "legacy.pdf"}]
    repository.update("AUDIT.AUDIT_LOG", {"AFTER_VALUE": old_scope["AFTER_VALUE"]}, {"AUDIT_ID": old_scope["AUDIT_ID"]})
    assert "documents" not in handoff(client)["scope"]
    assert "package" not in schedule(client)["crew_handoff"]["history"][0]
    assert schedule(client)["admin_decision"] is None

    rates = CLIMB_WORK_PLAN["role_rates_cents"]
    incomplete = {"revision": pending["revision"], "role_counts": COUNTS, "role_rates_cents": rates}
    assert client.post(f"{SITE_PATH}/rate-offer", headers=pm, json=incomplete).status_code == 400
    days = [{"activity": "Stage equipment", "role_counts": {"Ground Technicians": 0}}, {"activity": "Install equipment"}]
    pay_terms = {"workday_hours": 8, "overtime_premium_percent": 50}
    sent_offer = client.post(f"{SITE_PATH}/rate-offer", headers=pm,
                             json={**incomplete, "access_method": "CLIMB", "work_days": days, "crew_pay_terms": pay_terms})
    assert sent_offer.status_code == 200, sent_offer.text
    offer = handoff(client)["offer"]
    assert [day["activity"] for day in offer["work_plan"]["days"]] == [day["activity"] for day in days]
    assert offer["work_plan"]["costs"]["total_cents"] == 40000
    cxsp_offer = schedule(client, "CX_SP")["crew_handoff"]["offer"]
    assert offer["crew_pay_terms"] == cxsp_offer["crew_pay_terms"] == pay_terms
    assert cxsp_offer["work_plan"] == offer["work_plan"]
    assert "offer" not in schedule(client, "SCOPER")["crew_handoff"]
    estimate = schedule(client)["crew_handoff"]["history"][-1]
    assert estimate["estimated_budget_cents"] == 40000 and estimate["budget_cents"] is None
    assert estimate["planned_work_days"] == 2
    assert schedule(client)["admin_decision"] is None

    submit_roster(client)
    final_plan = finalize_scheduling(client, work_plan=offer["work_plan"])
    assert final_plan["costs"]["total_cents"] == 40000


def test_start_date_does_not_open_a_site_permit_workflow(schedule_client):
    client, repository = schedule_client
    pm = auth("PROJECT_MANAGER")
    finalize_scheduling(client)
    assert set_dates(client, start_date="2027-02-30").status_code == 400
    assert set_dates(client, start_date=START_DATE).status_code == 200

    notifications = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID})
    start_date_notices = [entry for entry in notifications if entry["ENTITY_ID"].startswith("WORK_DATES_APPROVED:")]
    assert {entry["ROLE_CODE"] for entry in start_date_notices} == {"ADMIN", "CX_SP", "SCOPER"}
    assert all(START_DATE in entry["MESSAGE"] for entry in start_date_notices)

    for role in ("ADMIN", "SCOPER", "CX_SP"):
        schedule = client.get("/scheduling/sites", headers=auth(role, PROVIDER)).json()[0]
        assert "SITE_PERMITS" not in {item["key"] for item in schedule["requirements"]}
        assert "Site permits and approvals" not in schedule["work_readiness_pending"]
        assert "permit_document_request" not in schedule
        assert "permit_review" not in schedule
        assert schedule["permits"] == []

    for key, to_role in (("SITE_PERMITS", "ADMIN"), ("NTP_MOP", "ADMIN"), ("SITE_PERMIT_DOCUMENTS", "CX_SP")):
        request = {"keys": [key], "to_role": to_role, "start_date": START_DATE}
        assert client.post(f"{SITE_PATH}/request", headers=pm, json=request).status_code == 400
    assert repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID}) == notifications

    upload = {"document_name": "Site access approval", "start_date": START_DATE}
    files = {"file": ("approval.pdf", b"example approval", "application/pdf")}
    assert client.post(f"{SITE_PATH}/permits", headers=pm, data=upload, files=files).status_code == 403
    review = {"start_date": START_DATE, "status": "NOT_REQUIRED"}
    assert client.post(f"{SITE_PATH}/permit-review", headers=pm, json=review).status_code == 404


def test_scoper_handoff_and_admin_read_only_timeline(schedule_client):
    client, repository = schedule_client
    admin, scoper, pm, cxsp = auth("ADMIN"), auth("SCOPER"), auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER)
    for headers in (admin, pm, cxsp):
        assert client.post(f"{SITE_PATH}/ready", headers=headers, json={}).status_code == 403
    for _ in range(2):
        assert client.post(f"{SITE_PATH}/ready", headers=scoper, json={"estimated_work_days": 1}).status_code == 200
    notices = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID})
    assert [notice["ROLE_CODE"] for notice in notices] == ["PROJECT_MANAGER"]
    assert not schedule(client, "CX_SP")["crew_handoff"]["history"]
    revision = send_offer(client)
    assert client.post(f"{SITE_PATH}/plan", headers=admin, json={**DATES, "revision": revision}).status_code == 403
    assert send_availability(client).status_code == 400
    invalid = {"revision": accept_offer(client), "members": ROSTER[:1]}
    assert client.post(f"{SITE_PATH}/submit-crew", headers=cxsp, json=invalid).status_code == 400
    assert client.post(f"{SITE_PATH}/submit-crew", headers=auth("CX_SP", "Other Provider"),
                       json={**invalid, "members": ROSTER}).status_code == 403
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={"start_date": START_DATE}).status_code == 403
    assert set_dates(client, start_date=START_DATE).status_code == 400
    submit_roster(client)
    finalize_scheduling(client)
    assert set_dates(client, start_date=DATES["material_date"]).status_code == 400
    assert set_dates(client, start_date=START_DATE).status_code == 200


def test_availability_and_work_date_review_flow(schedule_client):
    client, repository = schedule_client
    cxsp, admin, pm = auth("CX_SP", PROVIDER), auth("ADMIN"), auth("PROJECT_MANAGER")
    offer_revision = send_offer(client)
    plan_path = f"{SITE_PATH}/plan"
    equipment_date = (date.fromisoformat(NEW_DATE) + timedelta(days=3)).isoformat()
    early_draft = {"crew_date": DATES["crew_date"], "crane_date": equipment_date, "notes": "Equipment available if needed."}
    assert client.post(plan_path, headers=cxsp, json={**early_draft, "revision": offer_revision}).status_code == 400
    accepted = accept_offer(client)
    saved_draft = client.post(plan_path, headers=cxsp, json={**early_draft, "revision": accepted})
    assert saved_draft.status_code == 200, saved_draft.text
    assert saved_draft.json()["roster_version"] is None
    revision = submit_roster(client)
    draft_after_roster = schedule(client, "CX_SP")["cxsp_plan"]
    assert draft_after_roster["notes"] == early_draft["notes"] and not draft_after_roster["finalized"]
    assert draft_after_roster["crane_date"] == equipment_date
    assert not schedule(client, "SCOPER")["work_dates_ready"]
    body = {**DATES, "revision": revision, "finalized": True}
    assert send_availability(client).status_code == 409
    draft = {**body, "finalized": False, "mos_ready": True}
    assert client.post(plan_path, headers=cxsp, json=draft).status_code == 200
    assert schedule(client, "PROJECT_MANAGER")["cxsp_plan"] is None
    assert client.post(f"{SITE_PATH}/reply", headers=cxsp,
                       json={"key": "MATERIAL_MOS", "message": "Materials are on site."}).status_code == 400
    assert not schedule(client, "SCOPER")["cxsp_plan"]
    crew_plan_path = f"{SITE_PATH}/crew-plan"
    approval = {"roster_version": revision, "work_plan": CLIMB_WORK_PLAN}
    assert client.post(crew_plan_path, headers=pm, json={**approval, "approval": "CREW"}).status_code == 200
    assert send_availability(client).status_code == 409
    crew_version = schedule(client, "PROJECT_MANAGER")["crew"]["version"]
    response = client.post(crew_plan_path, headers=pm, json={**approval, "crew_version": crew_version, "approval": "BUDGET"})
    assert response.status_code == 200, response.text
    scoper_before_send = schedule(client, "SCOPER")
    assert {item["key"]: item["complete"] for item in scoper_before_send["requirements"]} == {
        "MATERIAL_MOS": False, "CREW_CAPACITY": False, "ACCESS_PERMITS": True,
    }
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json=body).status_code == 400
    expected_mos = (date.today() + timedelta(days=1)).isoformat()
    assert send_availability(client, dates={**DATES, "material_date": expected_mos}).status_code == 400
    pending_delivery = {**body, "mos_ready": False, "material_date": expected_mos, "crane_date": equipment_date,
                        "notes": "Delivery confirmed for the expected MOS date."}
    assert client.post(plan_path, headers=cxsp, json=pending_delivery).status_code == 200
    assert client.post(plan_path, headers=cxsp, json=pending_delivery).status_code == 200
    pending = schedule(client, "SCOPER")
    assert pending["cxsp_plan"]["finalized"] and not pending["cxsp_plan"]["mos_ready"]
    assert pending["cxsp_plan"]["material_date"] == expected_mos
    assert pending["cxsp_plan"]["crew_date"] == DATES["crew_date"]
    assert pending["cxsp_plan"]["notes"] == pending_delivery["notes"]
    assert schedule(client, "PROJECT_MANAGER")["cxsp_plan"] is None
    assert {item["key"]: item["complete"] for item in pending["requirements"]} == {
        "MATERIAL_MOS": False, "CREW_CAPACITY": True, "ACCESS_PERMITS": True,
    }
    assert not pending["work_dates_ready"]
    assert propose_dates(client, start_date=START_DATE).status_code == 400

    sent_dates = {**DATES, "crane_date": equipment_date}
    assert send_availability(client, dates=sent_dates).status_code == 200
    assert send_availability(client, dates=sent_dates).status_code == 200
    current = schedule(client, "SCOPER")
    assert current["work_dates_ready"] and current["cxsp_plan"]["mos_ready"] is True
    assert current["cxsp_plan"]["crane_date"] == equipment_date
    assert all(item["complete"] for item in current["requirements"])
    before_forwarding = schedule(client, "PROJECT_MANAGER")
    assert before_forwarding["cxsp_plan"] is None and before_forwarding["work_date_review"] is None
    assert not before_forwarding["work_dates_ready"]
    assert {item["key"]: item["complete"] for item in before_forwarding["requirements"]} == {
        "MATERIAL_MOS": False, "CREW_CAPACITY": False, "ACCESS_PERMITS": True,
    }
    notices = [notice["MESSAGE"] for notice in repository.select("WF.NOTIFICATION", {"ROLE_CODE": "SCOPER"})
               if notice["ENTITY_ID"].startswith("AVAILABILITY:")]
    assert len(notices) == 2
    assert any("Material delivery is pending" in message for message in notices)
    assert any("Materials are on site" in message for message in notices)
    proposal_body = {"handoff_version": current["handoff_version"], "start_date": START_DATE}
    assert client.post(f"{SITE_PATH}/start-date", headers=pm, json=proposal_body).status_code == 403
    first = propose_dates(client, start_date=START_DATE).json()["proposal_id"]
    assert propose_dates(client, start_date=START_DATE).json()["proposal_id"] == first
    assert propose_dates(client, start_date=NEW_DATE).status_code == 409
    forwarded = schedule(client, "PROJECT_MANAGER")
    assert forwarded["work_date_review"]["status"] == "PENDING"
    assert forwarded["cxsp_plan"] == current["cxsp_plan"] and forwarded["work_dates_ready"]
    forwarding_notices = repository.select("WF.NOTIFICATION", {"ENTITY_ID": f"WORK_DATES_PROPOSED:{first}"})
    assert len(forwarding_notices) == 1 and forwarding_notices[0]["ROLE_CODE"] == "PROJECT_MANAGER"
    assert not schedule(client)["admin_decision"]
    assert not client.get("/workflow/inbox", headers=admin).json()
    assert client.post(f"{SITE_PATH}/work-date-review", headers=admin,
                       json={"proposal_id": first, "decision": "APPROVED"}).status_code == 403
    assert review_dates(client, first, "CHANGES_REQUESTED").status_code == 400
    assert review_dates(client, first, "CHANGES_REQUESTED", note="Use the next approved work window.").status_code == 200
    assert schedule(client, "SCOPER")["work_date_review"]["review_note"] == "Use the next approved work window."
    assert not client.get("/workflow/inbox", headers=admin).json()

    updated_dates = {**sent_dates, "crew_date": START_DATE}
    assert send_availability(client, dates=updated_dates).status_code == 200
    assert schedule(client, "PROJECT_MANAGER")["cxsp_plan"] is None
    assert schedule(client, "SCOPER")["cxsp_plan"]["crew_date"] == START_DATE
    revised = propose_dates(client, start_date=NEW_DATE).json()["proposal_id"]
    assert schedule(client, "PROJECT_MANAGER")["cxsp_plan"]["crew_date"] == START_DATE
    assert review_dates(client, first).status_code == 409
    assert review_dates(client, revised).status_code == 200
    assert review_dates(client, revised).status_code == 200
    assert schedule(client)["admin_decision"]["start_date"] == NEW_DATE
    assert schedule(client, "CX_SP")["work_date_review"]["status"] == "APPROVED"
    assert len(client.get("/workflow/inbox", headers=admin).json()) == 1

    approved = schedule(client)
    assert send_availability(client, dates=updated_dates).status_code == 200
    locked = send_availability(client, dates={**DATES, "crew_date": "2027-01-20"})
    assert locked.status_code == 409
    assert "Availability is locked" in locked.json()["error"]["message"]
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json=draft).status_code == 409
    current = schedule(client)
    assert current["cxsp_plan"] == approved["cxsp_plan"]
    assert current["admin_decision"] == approved["admin_decision"]
    assert current["handoff_version"] == approved["handoff_version"]


def test_admin_can_message_each_timeline_persona_privately(schedule_client):
    client, repository = schedule_client
    admin = auth("ADMIN")
    path = f"{SITE_PATH}/project-messages"
    provider = auth("CX_SP", PROVIDER, username="assigned-cx")
    other_provider = auth("CX_SP", "Other Provider", username="other-cx")
    repository.insert("CORE.USER_LOGIN", [
        {"USERNAME": username, "ROLE_CODE": "CX_SP", "ORGANISATION": organisation, "ACTIVE": True, "PASSWORD_HASH": "unused"}
        for username, organisation in (("assigned-cx", PROVIDER), ("other-cx", "Other Provider"))
    ])
    personas = {"SCOPER": auth("SCOPER"), "PROJECT_MANAGER": auth("PROJECT_MANAGER"), "CX_SP": provider}
    for headers in personas.values():
        unopened = client.get("/scheduling/sites", headers=headers).json()[0]["crew_handoff"]
        assert not unopened["messages"] and unopened["reply_to_message_id"] is None
        assert client.post(path, headers=headers, json={"to_role": "ADMIN", "message": "Start a conversation"}).status_code == 409

    repository.insert("AUDIT.AUDIT_LOG", [{
        "AUDIT_ID": "legacy-pm-message", "EVENT_TS": "2025-01-01T00:00:00+00:00",
        "ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": SITE_ID, "SITE_ID": SITE_ID,
        "ACTION": "PROJECT_MESSAGE", "ACTOR_ROLE": "ADMIN", "AFTER_VALUE": {"message": "Earlier PM message."},
    }])
    legacy = schedule(client, "PROJECT_MANAGER")["crew_handoff"]["messages"]
    assert [message["participant_role"] for message in legacy] == ["PROJECT_MANAGER"]

    for role, headers in personas.items():
        sent = client.post(path, headers=admin, json={"to_role": role, "message": f"Question for {role}"})
        assert sent.status_code == 200, sent.text
        opened = client.get("/scheduling/sites", headers=headers).json()[0]["crew_handoff"]
        pending = opened["reply_to_message_id"]
        assert pending and pending == opened["messages"][-1]["id"]
        if role == "PROJECT_MANAGER":
            stale = {"to_role": "ADMIN", "message": "Reply to an older Admin message", "reply_to_message_id": legacy[0]["id"]}
            assert client.post(path, headers=headers, json=stale).status_code == 409
        reply = {"to_role": "ADMIN", "message": f"Reply from {role}", "reply_to_message_id": pending}
        assert client.post(path, headers=headers, json=reply).status_code == 200
        assert client.post(path, headers=headers, json=reply).status_code == 409
        assert client.post(path, headers=headers, json={"to_role": "SCOPER", "message": "Other role"}).status_code == 403
        assert client.get("/workflow/inbox", headers=headers).json()[0]["ENTITY_ID"].startswith(f"{role}:")
    assert client.post(path, headers=other_provider, json={"to_role": "ADMIN", "message": "Wrong site"}).status_code == 403
    assert client.post(path, headers=auth("EHS"), json={"to_role": "ADMIN", "message": "Wrong role"}).status_code == 403
    assert client.post(path, headers=admin, json={"to_role": "ADMIN", "message": "Invalid recipient"}).status_code == 403
    assert len(schedule(client)["crew_handoff"]["messages"]) == 7

    for role, headers in personas.items():
        conversation = client.get("/scheduling/sites", headers=headers).json()[0]["crew_handoff"]
        assert conversation["reply_to_message_id"] is None
        view = conversation["messages"]
        assert {message["participant_role"] for message in view} == {role}
        assert [message["message"] for message in view][-2:] == [f"Question for {role}", f"Reply from {role}"]
        site_actions = client.get(f"/pipeline/sites/{SITE_ID}/actions", headers=headers)
        if role == "CX_SP":
            assert site_actions.status_code == 403
        else:
            assert site_actions.status_code == 200
            assert all(action["ACTION"] != "PROJECT_MESSAGE" for action in site_actions.json())
    audit_view = client.get(f"/audit?site_id={SITE_ID}", headers=auth("REVIEWER")).json()
    assert all(event["ACTION"] != "PROJECT_MESSAGE" for event in audit_view)

    assert client.post(path, headers=admin, json={"to_role": "SCOPER", "message": "Follow-up"}).status_code == 200
    scoper_thread = schedule(client, "SCOPER")["crew_handoff"]
    assert scoper_thread["reply_to_message_id"] == scoper_thread["messages"][-1]["id"]
    assert client.post(path, headers=personas["SCOPER"],
                       json={"to_role": "ADMIN", "message": "Follow-up reply",
                             "reply_to_message_id": scoper_thread["reply_to_message_id"]}).status_code == 200

    repository.update("CORE.SITE", {"CX_SP": "Other Provider"}, {"SITE_ID": SITE_ID})
    assert not client.get("/scheduling/sites", headers=other_provider).json()[0]["crew_handoff"]["messages"]
    assert not client.get("/workflow/inbox", headers=other_provider).json()
    assert client.post(path, headers=provider, json={"to_role": "ADMIN", "message": "Removed provider"}).status_code == 403
    assert client.post(path, headers=admin, json={"to_role": "CX_SP", "message": "Welcome"}).status_code == 200
    assert [message["message"] for message in client.get("/scheduling/sites", headers=other_provider).json()[0]["crew_handoff"]["messages"]] == ["Welcome"]
    assert len(client.get("/workflow/inbox", headers=other_provider).json()) == 1

    repository.update("CORE.SITE", {"CX_SP": None}, {"SITE_ID": SITE_ID})
    assert client.post(path, headers=admin, json={"to_role": "CX_SP", "message": "No provider"}).status_code == 400


def test_pm_checks_each_crew_member_and_replacement(schedule_client, monkeypatch, tmp_path):
    client, repository = schedule_client
    monkeypatch.setattr(scheduling, "_permit_directory", lambda site_id: tmp_path / site_id)
    pm, scoper, cxsp = auth("PROJECT_MANAGER"), auth("SCOPER"), auth("CX_SP", PROVIDER)
    request = {"keys": ["CREW_QUALIFICATIONS"], "to_role": "CX_SP"}
    assert client.post(f"{SITE_PATH}/request", headers=pm, json=request).status_code == 400
    finalize_scheduling(client, dates=None)
    current = schedule(client, "PROJECT_MANAGER")
    assert current["admin_decision"] is None and current["cxsp_plan"] is None
    assert "Crew qualifications" in current["work_readiness_pending"]
    pm_notices = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "PROJECT_MANAGER"})
    assert sum(item["ENTITY_ID"].startswith("VERIFY_CREW:") for item in pm_notices) == 1
    assert client.post(f"{SITE_PATH}/request", headers=scoper, json=request).status_code == 403

    members = {member["name"]: member for member in current["crew"]["members"]}
    first_id = members["Alex Rivera"]["id"]
    evidence = {"file": ("qualification.pdf", b"example qualification", "application/pdf")}
    upload = {"crew_member_id": first_id, "crew_version": current["crew"]["version"]}
    assert client.post(f"{SITE_PATH}/permits", headers=cxsp, data=upload, files=evidence).status_code == 403
    assert client.post(f"{SITE_PATH}/request", headers=pm, json={**request, "crew_version": current["crew"]["version"]}).status_code == 200
    assert schedule(client, "CX_SP")["qualification_request"] is not None

    uploaded_documents = {}
    for member in members.values():
        member_id = member["id"]
        uploaded = client.post(f"{SITE_PATH}/permits", headers=cxsp, data={**upload, "crew_member_id": member_id}, files=evidence)
        assert uploaded.status_code == 200
        uploaded_documents[member_id] = uploaded.json()["url"]
    sent = client.post(f"{SITE_PATH}/send-certificates", headers=cxsp, json={"crew_version": upload["crew_version"]})
    assert sent.status_code == 200, sent.text

    expiry = max(date.today(), date.fromisoformat(END_DATE))
    for member_id, document_url in uploaded_documents.items():
        url = f"{SITE_PATH}/crew-qualifications/{member_id}"
        qualification = {"qualifications": "Verified role qualification", "valid_through": expiry.isoformat()}
        assert client.get(document_url, headers=scoper).status_code == 403
        assert client.get(document_url, headers=pm).content == evidence["file"][1]
        assert client.post(url, headers=cxsp, json=qualification).status_code == 403
        assert client.post(url, headers=pm, json={**qualification, "valid_through": "2000-01-01"}).status_code == 400
        assert client.post(url, headers=pm, json=qualification).status_code == 200

    assert "Crew qualifications" not in schedule(client, "PROJECT_MANAGER")["work_readiness_pending"]
    assert send_availability(client).status_code == 200
    window = {"start_date": START_DATE, "work_end_date": END_DATE}
    saved = set_dates(client, **window)
    assert saved.status_code == 200
    assert "ehs_cleared" not in saved.json()
    assert not schedule(client, "PROJECT_MANAGER")["work_readiness_pending"]
    assert schedule(client, "CX_SP")["qualification_request"] is not None
    assert client.post(f"{SITE_PATH}/request", headers=pm, json={**request, "start_date": START_DATE}).status_code == 200
    scoper_view = client.get("/scheduling/sites", headers=scoper).json()[0]
    assert not scoper_view["permits"] and all("qualification" not in member for member in scoper_view["crew"]["members"])

    assert set_dates(client, **{**window, "work_end_date": (expiry + timedelta(days=1)).isoformat()}).status_code == 200
    revised = schedule(client, "PROJECT_MANAGER")
    assert "Crew qualifications" in revised["work_readiness_pending"]
    assert all(member["qualification_window_mismatch"] for member in revised["crew"]["members"])
    assert set_dates(client, **window).status_code == 200

    replacement = [ROSTER[0], {"name": "Taylor Singh", "role": ROSTER[1]["role"]}]
    response = client.post(f"{SITE_PATH}/return-crew", headers=pm,
                           json={"revision": handoff(client)["revision"], "reason": "Confirm a replacement member."})
    assert response.status_code == 200, response.text
    assert schedule(client)["handoff_version"] is None
    assert schedule(client)["admin_decision"] is None
    submit_roster(client, members=replacement)
    finalize_scheduling(client)
    assert client.post(f"{SITE_PATH}/request", headers=pm, json={**request, "crew_version": upload["crew_version"]}).status_code == 400
    assert set_dates(client, **window).status_code == 200
    current = schedule(client, "PROJECT_MANAGER")
    members = {member["name"]: member for member in current["crew"]["members"]}
    assert members["Alex Rivera"]["id"] == first_id and members["Alex Rivera"]["qualification"]
    assert "qualification" not in members["Taylor Singh"]
    assert "Crew qualifications" in current["work_readiness_pending"]
    assert current["qualification_request"] is None
    assert client.post(f"{SITE_PATH}/request", headers=pm, json=request).status_code == 200
    messages = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "CX_SP"})
    assert sum(item["ENTITY_ID"].startswith("QUALIFICATIONS:") for item in messages) == 2


def test_certificate_requests_only_allow_uploads_for_selected_crew(schedule_client, monkeypatch, tmp_path):
    client, repository = schedule_client
    monkeypatch.setattr(scheduling, "_permit_directory", lambda site_id: tmp_path / site_id)
    pm, cxsp = auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER)
    finalize_scheduling(client, dates=None)
    crew = schedule(client, "PROJECT_MANAGER")["crew"]
    first, second = (member["id"] for member in crew["members"])
    request = {"keys": ["CREW_QUALIFICATIONS"], "to_role": "CX_SP", "crew_version": crew["version"]}
    path = f"{SITE_PATH}/request"
    evidence = {"file": ("qualification.pdf", b"certificate", "application/pdf")}

    def upload(member_id):
        return client.post(f"{SITE_PATH}/permits", headers=cxsp,
                           data={"crew_member_id": member_id, "crew_version": crew["version"]}, files=evidence)

    for invalid in ([], None, "all", ["invalid"], ["f" * 32]):
        assert client.post(path, headers=pm, json={**request, "crew_member_ids": invalid}).status_code == 400
    selected_request = {**request, "crew_member_ids": [first], "message": "Please include the current supervisor certificate."}
    assert client.post(path, headers=cxsp, json=selected_request).status_code == 403
    assert client.post(path, headers=pm, json=selected_request).status_code == 200
    original_request = schedule(client, "PROJECT_MANAGER")["qualification_request"]
    duplicate = client.post(path, headers=pm, json={**selected_request, "message": "Duplicate reminder."})
    assert duplicate.status_code == 200
    assert duplicate.json()["status"] == "already_requested"
    assert schedule(client, "PROJECT_MANAGER")["qualification_request"] == original_request
    assert client.post(f"{SITE_PATH}/permits", headers=pm,
                       data={"crew_member_id": first, "crew_version": crew["version"]}, files=evidence).status_code == 403
    provider_request = schedule(client, "CX_SP")["qualification_request"]
    assert provider_request["crew_member_ids"] == [first]
    assert provider_request["requested_member_ids"] == [first]
    assert provider_request["message"] == selected_request["message"]
    assert upload(second).status_code == 403
    assert upload(first).status_code == 200
    assert schedule(client, "PROJECT_MANAGER")["qualification_request"]["received_member_ids"] == []

    follow_up = {**request, "crew_member_ids": [first, second]}
    assert client.post(path, headers=pm, json=follow_up).status_code == 200
    provider_request = schedule(client, "CX_SP")["qualification_request"]
    assert set(provider_request["crew_member_ids"]) == {first, second}
    assert provider_request["requested_member_ids"] == [second]
    sent = client.post(f"{SITE_PATH}/send-certificates", headers=cxsp, json={"crew_version": crew["version"]})
    assert sent.status_code == 200, sent.text
    assert schedule(client, "PROJECT_MANAGER")["qualification_request"]["received_member_ids"] == [first]
    assert upload(second).status_code == 200
    assert upload(first).status_code == 200
    messages = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "CX_SP"})
    notices = [item for item in messages if item["ENTITY_ID"].startswith("QUALIFICATIONS:")]
    assert len(notices) == 2
    assert any(crew["members"][0]["name"] in notice["MESSAGE"] and selected_request["message"] in notice["MESSAGE"]
               for notice in notices)

    duplicate = client.post(path, headers=pm, json={**request, "crew_member_ids": [first, second]})
    assert duplicate.status_code == 200
    assert duplicate.json()["status"] == "already_requested"
    assert schedule(client, "CX_SP")["qualification_request"]["requested_member_ids"] == [second]
    assert len([item for item in repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "CX_SP"})
                if item["ENTITY_ID"].startswith("QUALIFICATIONS:")]) == 2


def test_cxsp_sends_uploaded_certificates_as_one_batch(schedule_client, monkeypatch, tmp_path):
    client, repository = schedule_client
    monkeypatch.setattr(scheduling, "_permit_directory", lambda site_id: tmp_path / site_id)
    pm, cxsp = auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER)
    finalize_scheduling(client, dates=None)
    crew = schedule(client, "PROJECT_MANAGER")["crew"]
    payload = {"crew_version": crew["version"]}
    request = {**payload, "keys": ["CREW_QUALIFICATIONS"], "to_role": "CX_SP"}
    send_path = f"{SITE_PATH}/send-certificates"
    assert client.post(send_path, headers=cxsp, json=payload).status_code == 403
    assert client.post(f"{SITE_PATH}/request", headers=pm, json=request).status_code == 200
    assert client.post(send_path, headers=cxsp, json=payload).status_code == 400

    docs = []
    for index, member in enumerate(crew["members"]):
        upload = client.post(f"{SITE_PATH}/permits", headers=cxsp, data={**payload, "crew_member_id": member["id"]},
                             files={"file": (f"certificate-{index}.pdf", b"certificate", "application/pdf")})
        assert upload.status_code == 200, upload.text
        docs.append(upload.json())
    assert len(schedule(client, "CX_SP")["permits"]) == 2
    assert schedule(client, "PROJECT_MANAGER")["permits"] == []
    assert schedule(client, "ADMIN")["permits"] == []
    assert client.get(docs[0]["url"], headers=cxsp).status_code == 200
    assert client.get(docs[0]["url"], headers=pm).status_code == 403
    assert client.get(docs[0]["url"], headers=auth("ADMIN")).status_code == 403
    qualification = {"qualifications": "Role certificate", "non_expiring": True}
    assert client.post(f"{SITE_PATH}/crew-qualifications/{crew['members'][0]['id']}",
                       headers=pm, json=qualification).status_code == 400

    # Existing uploads can have a marker, but neither format is shared without a send event.
    entry = next(row for row in repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ACTION": "PERMIT_UPLOAD"})
                 if row["AFTER_VALUE"]["document_id"] == docs[1]["document_id"])
    repository.update("AUDIT.AUDIT_LOG", {"AFTER_VALUE": {**entry["AFTER_VALUE"], "requires_submission": True}},
                      {"AUDIT_ID": entry["AUDIT_ID"]})
    assert schedule(client, "PROJECT_MANAGER")["permits"] == []
    assert client.get(docs[1]["url"], headers=pm).status_code == 403

    assert client.post(send_path, headers=pm, json=payload).status_code == 403
    submitted = client.post(send_path, headers=cxsp, json=payload)
    assert submitted.status_code == 200, submitted.text
    sent_ids = {document["document_id"] for document in docs}
    assert set(submitted.json()["document_ids"]) == sent_ids
    assert client.post(send_path, headers=cxsp, json=payload).json() == submitted.json()
    assert {document["document_id"] for document in schedule(client, "PROJECT_MANAGER")["permits"]} == sent_ids
    assert set(schedule(client, "PROJECT_MANAGER")["qualification_request"]["received_member_ids"]) == {
        member["id"] for member in crew["members"]
    }
    assert all(document["sent_at"] for document in schedule(client, "CX_SP")["permits"])
    assert client.get(docs[1]["url"], headers=pm).status_code == 200
    assert client.post(f"{SITE_PATH}/crew-qualifications/{crew['members'][0]['id']}",
                       headers=pm, json=qualification).status_code == 200
    inbox = client.get("/workflow/inbox", headers=pm).json()
    assert sum(notice["ENTITY_ID"].startswith("CERTIFICATES_SENT:") for notice in inbox) == 1


def test_pm_reviews_and_returns_a_particular_crew_certificate(schedule_client, monkeypatch, tmp_path):
    client, _ = schedule_client
    monkeypatch.setattr(scheduling, "_permit_directory", lambda site_id: tmp_path / site_id)
    pm, cxsp, admin = auth("PROJECT_MANAGER"), auth("CX_SP", PROVIDER), auth("ADMIN")
    finalize_scheduling(client, dates=None)
    crew = schedule(client, "PROJECT_MANAGER")["crew"]
    first, second = (member["id"] for member in crew["members"])
    version = {"crew_version": crew["version"]}
    request = {**version, "keys": ["CREW_QUALIFICATIONS"], "to_role": "CX_SP"}
    assert client.post(f"{SITE_PATH}/request", headers=pm, json=request).status_code == 200

    def upload(member_id, name):
        response = client.post(f"{SITE_PATH}/permits", headers=cxsp, data={**version, "crew_member_id": member_id},
                               files={"file": (name, b"certificate", "application/pdf")})
        assert response.status_code == 200, response.text
        return response.json()

    first_doc = upload(first, "supervisor.pdf")
    second_doc = upload(second, "technician.pdf")
    assert client.post(f"{SITE_PATH}/send-certificates", headers=cxsp, json=version).status_code == 200
    view = client.get(first_doc["url"], headers=pm, params={"inline": "true"})
    assert view.status_code == 200
    assert view.headers["content-type"] == "application/pdf"
    assert view.headers["content-disposition"].startswith("inline")
    verify_first = f"{SITE_PATH}/crew-qualifications/{first}"
    verify_second = f"{SITE_PATH}/crew-qualifications/{second}"
    qualification = {**version, "qualifications": "Verified certificate", "non_expiring": True}
    assert client.post(verify_first, headers=pm, json=qualification).status_code == 200
    assert client.post(verify_second, headers=pm, json=qualification).status_code == 200

    changes = {**version, "document_id": first_doc["document_id"], "action": "CORRECT_CERTIFICATE", "reason": "Upload the current certificate."}
    assert client.post(f"{verify_first}/request-changes", headers=admin, json=changes).status_code == 403
    assert client.post(f"{verify_second}/request-changes", headers=pm, json=changes).status_code == 400
    correction = client.post(f"{verify_first}/request-changes", headers=pm, json=changes)
    assert correction.status_code == 200, correction.text
    assert client.post(f"{verify_first}/request-changes", headers=pm, json=changes).json() == correction.json()
    assert len([notice for notice in client.get("/workflow/inbox", headers=cxsp).json()
                if notice["ENTITY_ID"].startswith("CERTIFICATE_CHANGES:")]) == 1
    provider_crew = {member["id"]: member for member in schedule(client, "CX_SP")["crew"]["members"]}
    assert provider_crew[first]["certificate_feedback"]["status"] == "CORRECTION_REQUESTED"
    assert "qualification" not in provider_crew[first]
    assert provider_crew[second]["qualification"]
    assert client.post(verify_first, headers=pm, json=qualification).status_code == 400
    corrected = upload(first, "supervisor-corrected.pdf")
    assert client.post(verify_first, headers=pm, json=qualification).status_code == 400
    assert client.post(f"{SITE_PATH}/send-certificates", headers=cxsp, json=version).status_code == 200
    assert client.post(verify_first, headers=pm, json={**qualification, "document_ids": [first_doc["document_id"]]}).status_code == 409
    verified = client.post(verify_first, headers=pm, json={**qualification, "document_ids": [corrected["document_id"]]})
    assert verified.status_code == 200, verified.text
    assert verified.json()["document_ids"] == [corrected["document_id"]]

    replacement = {**changes, "document_id": second_doc["document_id"], "action": "REPLACE_MEMBER", "reason": "A replacement is needed."}
    sent = client.post(f"{verify_second}/request-changes", headers=pm, json=replacement)
    assert sent.status_code == 200, sent.text
    reply_path = f"/scheduling/information-requests/{sent.json()['request_id']}/reply"
    assert client.post(reply_path, headers=cxsp, json={"message": "Proposed replacement: Taylor Singh."}).status_code == 200
    updated = schedule(client, "PROJECT_MANAGER")["crew"]["members"]
    assert updated[1]["id"] == second
    assert updated[1]["certificate_feedback"]["status"] == "REPLACEMENT_PROPOSED"
    assert updated[1]["certificate_feedback"]["replies"][0]["message"] == "Proposed replacement: Taylor Singh."
    assert client.post(verify_second, headers=pm, json=qualification).status_code == 400
    assert updated[0]["qualification"]


def test_access_method_and_scope_changes_require_current_inputs(schedule_client):
    client, repository = schedule_client
    cxsp, scoper = auth("CX_SP", PROVIDER), auth("SCOPER")
    revision = send_offer(client, method="CLIMB_GIN_POLE")
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**DATES, "revision": revision, "finalized": True}).status_code == 400
    submit_roster(client)
    finalize_scheduling(client, dates=None)
    assert send_availability(client).status_code == 400
    assert not next(item for item in schedule(client, "SCOPER")["requirements"] if item["key"] == "ACCESS_PERMITS")["complete"]
    assert send_availability(client, dates={**DATES, "crane_date": START_DATE}).status_code == 200
    assert next(item for item in schedule(client, "SCOPER")["requirements"] if item["key"] == "ACCESS_PERMITS")["complete"]
    assert set_dates(client, start_date=START_DATE).status_code == 200

    repository.update("CORE.SITE", {"LAST_RUN_ID": "revised-scope"}, {"SITE_ID": SITE_ID})
    current = schedule(client)
    assert not current["scheduling_intake"] and not current["handoff_version"] and not current["admin_decision"]
    assert not schedule(client, "CX_SP")["crew_handoff"]["history"]
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**DATES, "revision": revision, "finalized": True}).status_code == 400
    assert client.post(f"{SITE_PATH}/ready", headers=scoper, json={"estimated_work_days": 1}).status_code == 200
    messages = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "PROJECT_MANAGER"})
    assert sum(message["ENTITY_ID"].startswith("PM_SCOPE:") for message in messages) == 2


def test_cxsp_can_share_documents_with_pm_and_admin_before_a_request(schedule_client):
    client, repository = schedule_client
    cxsp, admin, scoper = auth("CX_SP", PROVIDER), auth("ADMIN"), auth("SCOPER")
    other_provider = auth("CX_SP", "Other Provider")
    path = f"{SITE_PATH}/conversation-documents"
    schedule_path = "/scheduling/sites"
    crew_file = {"file": ("crew-certificates.pdf", b"example crew certificates", "application/pdf")}
    other_file = {"file": ("site-reference.xlsx", b"example site reference", "application/octet-stream")}

    assert client.post(path, headers=other_provider, files=crew_file).status_code == 403
    assert client.post(path, headers=admin, files=crew_file).status_code == 403
    empty = {"file": ("empty.pdf", b"", "application/pdf")}
    assert client.post(path, headers=cxsp, files=empty).status_code == 400

    crew_upload = client.post(path, headers=cxsp, files=crew_file)
    other_upload = client.post(path, headers=cxsp, files=other_file)
    assert crew_upload.status_code == other_upload.status_code == 200
    crew_document, other_document = crew_upload.json(), other_upload.json()
    for headers in (admin, auth("PROJECT_MANAGER"), cxsp):
        schedule = client.get(schedule_path, headers=headers).json()[0]
        assert schedule["information_requests"] == []
        assert schedule["conversation_documents"] == [other_document, crew_document]
        download = client.get(crew_document["url"], headers=headers)
        assert download.content == crew_file["file"][1]
        assert "attachment;" in download.headers["content-disposition"]
        assert client.get(other_document["url"], headers=headers).content == other_file["file"][1]
    assert client.get(crew_document["url"]).status_code == 401
    assert client.get(crew_document["url"], headers=scoper).status_code == 403
    assert client.get(crew_document["url"], headers=other_provider).status_code == 403
    assert "conversation_documents" not in client.get(schedule_path, headers=scoper).json()[0]
    inbox = client.get("/workflow/inbox", headers=auth("PROJECT_MANAGER")).json()
    assert {item["ENTITY_ID"] for item in inbox} == {
        f"CONVERSATION_DOCUMENT:{document['document_id']}" for document in (crew_document, other_document)
    }

    repository.update("CORE.SITE", {"CX_SP": "Other Provider"}, {"SITE_ID": SITE_ID})
    assert client.get(schedule_path, headers=other_provider).json()[0]["conversation_documents"] == []
    assert client.get(crew_document["url"], headers=other_provider).status_code == 404


def test_pm_and_assigned_cxsp_share_crew_information_conversation(schedule_client):
    client, repository = schedule_client
    admin, pm, scoper, ehs, cxsp = auth("ADMIN"), auth("PROJECT_MANAGER"), auth("SCOPER"), auth("EHS"), auth("CX_SP", PROVIDER)
    finalize_scheduling(client)
    schedule_path = "/scheduling/sites"
    version = schedule(client)["handoff_version"]
    assert version
    info = {"handoff_version": version, "message": "Confirm the assigned crew members for the first workday."}
    info_path = f"{SITE_PATH}/information-requests"

    for headers in (admin, scoper):
        assert client.post(info_path, headers=headers, json=info).status_code == 403
    for recipient in ("SCOPER", "EHS", "AE_ENGINEER", "RF_ENGINEER"):
        assert client.post(info_path, headers=pm, json={**info, "to_role": recipient}).status_code == 400
    sent = client.post(info_path, headers=pm, json=info)
    assert sent.status_code == 200
    request_id = sent.json()["request_id"]
    recipient_notifications = repository.select("WF.NOTIFICATION", {"ENTITY_ID": request_id})
    assert len(recipient_notifications) == 1 and recipient_notifications[0]["ROLE_CODE"] == "CX_SP"
    assert any(item["ENTITY_ID"] == request_id for item in client.get("/workflow/inbox", headers=cxsp).json())
    reply_url = f"/scheduling/information-requests/{request_id}"
    other_provider = auth("CX_SP", "Other Provider")
    timeline_inbox = f"/workflow/inbox?site_id={SITE_ID}"
    assert any(item["ENTITY_ID"] == request_id for item in client.get(timeline_inbox, headers=cxsp).json())
    assert client.get("/workflow/inbox?site_id=TXZZ9999", headers=cxsp).json() == []
    assert client.get(timeline_inbox, headers=other_provider).json() == []
    assert client.get(reply_url, headers=other_provider).status_code == 403
    assert client.get(reply_url, headers=ehs).status_code == 403
    assert client.get(reply_url, headers=cxsp).json()["message"] == info["message"]
    assert client.get(schedule_path, headers=other_provider).json() == []
    assert "information_requests" not in client.get(schedule_path, headers=scoper).json()[0]
    conversation = client.get(schedule_path, headers=cxsp).json()[0]["information_requests"][0]
    assert conversation["id"] == request_id and conversation["replies"] == []
    messages = ["Alex Rivera and Jamie Malik are assigned.", "Both crew members confirmed the start date."]
    assert client.post(f"{reply_url}/reply", headers=admin, json={"message": messages[0]}).status_code == 403
    assert client.post(f"{reply_url}/reply", headers=other_provider, json={"message": messages[0]}).status_code == 403
    for message in messages:
        assert client.post(f"{reply_url}/reply", headers=cxsp, json={"message": message}).status_code == 200
    for headers in (admin, auth("PROJECT_MANAGER"), cxsp):
        conversation = client.get(schedule_path, headers=headers).json()[0]["information_requests"][0]
        assert [reply["message"] for reply in conversation["replies"]] == messages
        assert conversation["reply"]["message"] == messages[-1]
    assert client.get(reply_url, headers=cxsp).json()["reply"]["message"] == messages[-1]
    assert any(item["ENTITY_ID"].startswith(f"INFORMATION_REPLY:{request_id}:")
               for item in client.get("/workflow/inbox", headers=pm).json())
    assert client.post(f"{SITE_PATH}/return-crew", headers=pm,
                       json={"revision": handoff(client)["revision"], "reason": "Crew became unavailable."}).status_code == 200
    assert schedule(client)["handoff_version"] is None
    assert client.post(info_path, headers=pm, json=info).status_code == 400
