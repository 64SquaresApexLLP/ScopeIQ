from datetime import datetime, timedelta
from itertools import count

import pytest
from fastapi.testclient import TestClient

from api.deps import issue_token
from api.main import create_app
from scopeiq.common import audit
from scopeiq.db.repository import SqliteRepository, set_repository


SITE_ID = "TXZZ0501"
SITE_PATH = f"/scheduling/sites/{SITE_ID}"
START_DATE = "2027-01-12"
NEW_DATE = "2027-01-19"
END_DATE = "2027-01-14"
PROVIDER = "Assigned Provider"
DATES = {"material_date": "2027-01-10", "crew_date": "2027-01-11"}
ROSTER = [
    {"name": "Alex Rivera", "role": "Site Supervisor"},
    {"name": "Jamie Malik", "role": "Ground Technicians"},
]
CREW = {"access_method": "CLIMB", "role_counts": {"Site Supervisor": 1, "Tower Technicians/Riggers": 0, "Ground Technicians": 1},
        "members": ROSTER, "crew_count_change_reason": "Adjust staffing to the assigned work package."}
CLIMB_WORK_PLAN = {"days": [{"activity": "Complete installation"}],
                   "role_rates_cents": {"Site Supervisor": 15000, "Ground Technicians": 10000}}


def auth(role, provider=""):
    token = issue_token({"USER_ID": role.lower(), "ROLE_CODE": role, "DISPLAY_NAME": role, "SERVICE_PROVIDER": provider})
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


def approve_current_submission(client):
    admin = auth("ADMIN")
    version = client.get("/scheduling/sites", headers=admin).json()[0]["handoff_version"]
    response = client.post(f"{SITE_PATH}/submission-review", headers=admin, json={"handoff_version": version, "decision": "APPROVED"})
    assert response.status_code == 200, response.text


def finalize_cxsp_scheduling(client, *, approve=True):
    cxsp = auth("CX_SP", PROVIDER)
    assert client.post(f"{SITE_PATH}/crew-plan", headers=cxsp,
                       json={**CREW, "work_plan": CLIMB_WORK_PLAN, "finalized": True}).status_code == 200
    response = client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**DATES, "finalized": True})
    assert response.status_code == 200, response.text
    if approve:
        approve_current_submission(client)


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
    for role in ("ADMIN", "SCOPER"):
        response = client.get(path, headers=auth(role))
        assert response.status_code == 200, response.text
        sites = {site["SITE_ID"]: site for site in response.json()}
        assert set(sites) == {SITE_ID, other_site}
        assert sites[SITE_ID] == provider_sites[0]
        assert sites[SITE_ID]["ADDRESS"] == "15600 Dallas Pkwy"
        assert sites[SITE_ID]["HEIGHT_FT"] == 60
        assert sites[SITE_ID]["PHASE"] == "APPROVED"
        assert "DOC_COUNT" not in sites[SITE_ID]


def test_priced_work_plan_charges_crane_only_on_scheduled_days(schedule_client):
    client, repository = schedule_client
    cxsp, admin = auth("CX_SP", PROVIDER), auth("ADMIN")
    crew_path = f"{SITE_PATH}/crew-plan"
    dates_path = f"{SITE_PATH}/start-date"
    crew = {
        **CREW, "access_method": "CRANE", "dedicated_spotter": True, "finalized": True,
        "role_counts": {**CREW["role_counts"], "Crane operator": 1, "Signal persons": 1, "Spotter": 1},
        "members": [*ROSTER, {"name": "Rowan Hill", "role": "Crane operator"},
                    {"name": "Devin Ross", "role": "Signal persons"}, {"name": "Morgan Lane", "role": "Spotter"}],
    }
    rates = {"Site Supervisor": 15000, "Ground Technicians": 10000, "Crane operator": 30000,
             "Signal persons": 12000, "Spotter": 8000}
    days = [{"activity": "Mobilisation"}, {"activity": "Remove existing equipment", "crane": True},
            {"activity": "Inspection", "role_counts": {"Ground Technicians": 0}}, {"activity": "Install new equipment", "crane": True}]
    quote = {"days": days, "role_rates_cents": rates, "crane_rate_cents": 125000, "costs": {"total_cents": 1}}
    availability = {**DATES, "crane_date": "2027-01-18", "finalized": True}

    assert client.post(crew_path, headers=cxsp, json=crew).status_code == 400
    incomplete = {**quote, "crane_rate_cents": None}
    assert client.post(crew_path, headers=cxsp, json={**crew, "work_plan": incomplete}).status_code == 400
    draft = client.post(crew_path, headers=cxsp, json={**crew, "finalized": False, "work_plan": incomplete})
    assert draft.status_code == 200, draft.text
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**availability, "finalized": False}).status_code == 200
    assert client.get("/scheduling/sites", headers=admin).json()[0]["handoff_version"] is None

    invalid = {**quote, "days": [{**days[0], "role_counts": {"Crane operator": 1}}, *days[1:]]}
    assert client.post(crew_path, headers=cxsp, json={**crew, "work_plan": invalid}).status_code == 400
    assert client.post(crew_path, headers=cxsp, json={**crew, "work_plan": {**quote, "crane_rate_cents": -1}}).status_code == 400
    finalized = client.post(crew_path, headers=cxsp, json={**crew, "work_plan": quote})
    assert finalized.status_code == 200, finalized.text
    persisted = finalized.json()["work_plan"]
    assert persisted["role_rates_cents"] == rates
    assert persisted["costs"]["total_cents"] == 440000
    assert client.get("/scheduling/sites", headers=cxsp).json()[0]["crew"]["work_plan"] == persisted
    assert client.get("/scheduling/sites", headers=admin).json()[0]["handoff_version"] is None
    assert client.get("/workflow/inbox", headers=admin).json() == []
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json=availability).status_code == 200
    schedule = client.get("/scheduling/sites", headers=admin).json()[0]
    inbox = client.get("/workflow/inbox", headers=admin).json()
    assert [notice["ENTITY_ID"] for notice in inbox] == [f"HANDOFF:{schedule['handoff_version']}"]
    plan = schedule["crew"]["work_plan"]
    assert plan == persisted
    assert plan["costs"]["crew_cents"] == 190000
    assert plan["costs"]["crane_days"] == 2
    assert plan["costs"]["crane_cents"] == 250000
    assert plan["costs"]["total_cents"] == 440000
    assert "Crane operator" not in plan["days"][0]["staffing"]
    assert plan["days"][1]["staffing"]["Crane operator"] == 1
    scoper = auth("SCOPER")
    for headers in (scoper, admin, cxsp):
        crew_summary = client.get("/scheduling/sites", headers=headers).json()[0]["crew"]
        assert crew_summary["planned_work_days"] == 4
        if headers == scoper:
            assert "work_plan" not in crew_summary
    handoff_notifications = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "ADMIN"})
    assert any("Work plan: 4 working day(s)." in entry["MESSAGE"] for entry in handoff_notifications)
    approve_current_submission(client)

    assert client.post(dates_path, headers=admin, json={"start_date": "2027-01-14"}).status_code == 400
    assert client.post(dates_path, headers=admin, json={"start_date": "2027-01-16"}).status_code == 400
    assert client.post(dates_path, headers=admin, json={"start_date": "2027-01-15", "work_end_date": "2027-01-19"}).status_code == 400
    booked = client.post(dates_path, headers=admin, json={"start_date": "2027-01-15"})
    assert booked.status_code == 200, booked.text
    assert booked.json()["work_end_date"] == "2027-01-20"

    assert client.post(crew_path, headers=cxsp, json={**crew, "work_plan": {**quote, "crane_rate_cents": 120000}}).status_code == 200
    repriced = client.get("/scheduling/sites", headers=admin).json()[0]
    assert repriced["submission_review"] is None
    assert repriced["handoff_version"] != schedule["handoff_version"]


def test_cxsp_must_explain_crew_count_changes(schedule_client):
    client, repository = schedule_client
    cxsp, admin = auth("CX_SP", PROVIDER), auth("ADMIN")
    endpoint = f"{SITE_PATH}/crew-plan"
    assert client.post(endpoint, headers=cxsp, json={"access_method": "CLIMB"}).status_code == 200

    increase = {"access_method": "CLIMB", "role_counts": {"Ground Technicians": 3}}
    missing = client.post(endpoint, headers=cxsp, json=increase)
    assert missing.status_code == 400 and "reason" in missing.json()["error"]["message"]
    assert client.post(endpoint, headers=cxsp, json={**increase, "crew_count_change_reason": "  "}).status_code == 400
    reason = "Extra ground technician for equipment staging."
    assert client.post(endpoint, headers=cxsp, json={**increase, "crew_count_change_reason": f" {reason} "}).status_code == 200
    assert client.post(endpoint, headers=cxsp, json={"access_method": "CLIMB"}).status_code == 200

    crew = client.get("/scheduling/sites", headers=admin).json()[0]["crew"]
    change = crew["crew_count_change"]
    assert change == {"reason": reason, "changes": [{"role": "Ground Technicians", "before": 2, "after": 3}]}
    audit = repository.select("AUDIT.AUDIT_LOG", {"SITE_ID": SITE_ID, "ACTION": "CREW_PLAN"}, order_by="EVENT_TS DESC")[0]
    assert audit["AFTER_VALUE"]["crew_count_change"] == change

    decrease = {"access_method": "CLIMB", "role_counts": {"Ground Technicians": 2}}
    for finalized in (False, True):
        missing = client.post(endpoint, headers=cxsp, json={**decrease, "finalized": finalized})
        assert missing.status_code == 400 and "reason" in missing.json()["error"]["message"]
    assert client.post(endpoint, headers=cxsp, json={**decrease, "crew_count_change_reason": "Staging work is complete."}).status_code == 200
    crew = client.get("/scheduling/sites", headers=admin).json()[0]["crew"]
    assert crew["crew_count_change"]["changes"] == [{"role": "Ground Technicians", "before": 3, "after": 2}]


def test_start_date_does_not_open_a_site_permit_workflow(schedule_client):
    client, repository = schedule_client
    admin = auth("ADMIN")
    finalize_cxsp_scheduling(client)
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={"start_date": "2027-02-30"}).status_code == 400
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={"start_date": START_DATE}).status_code == 200

    notifications = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID})
    start_date_notices = [entry for entry in notifications if entry["MESSAGE"].startswith("Work start date")]
    assert {entry["ROLE_CODE"] for entry in start_date_notices} == {"CX_SP", "SCOPER"}
    assert all(entry["MESSAGE"] == f"Work start date for {SITE_ID} set to {START_DATE}." for entry in start_date_notices)

    for role in ("ADMIN", "SCOPER", "CX_SP"):
        schedule = client.get("/scheduling/sites", headers=auth(role, PROVIDER)).json()[0]
        assert "SITE_PERMITS" not in {item["key"] for item in schedule["requirements"]}
        assert "Site permits and approvals" not in schedule["work_readiness_pending"]
        assert "permit_document_request" not in schedule
        assert "permit_review" not in schedule
        assert schedule["permits"] == []

    for key, to_role in (("SITE_PERMITS", "ADMIN"), ("NTP_MOP", "ADMIN"), ("SITE_PERMIT_DOCUMENTS", "CX_SP")):
        request = {"keys": [key], "to_role": to_role, "start_date": START_DATE}
        assert client.post(f"{SITE_PATH}/request", headers=admin, json=request).status_code == 400
    assert repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID}) == notifications

    upload = {"document_name": "Site access approval", "start_date": START_DATE}
    files = {"file": ("approval.pdf", b"example approval", "application/pdf")}
    assert client.post(f"{SITE_PATH}/permits", headers=admin, data=upload, files=files).status_code == 400
    review = {"start_date": START_DATE, "status": "NOT_REQUIRED"}
    assert client.post(f"{SITE_PATH}/permit-review", headers=admin, json=review).status_code == 404


def test_automatic_requests_and_single_admin_handoff(schedule_client):
    client, repository = schedule_client
    admin, scoper, cxsp = auth("ADMIN"), auth("SCOPER"), auth("CX_SP", PROVIDER)
    assert client.post(f"{SITE_PATH}/ready", headers=auth("CX_SP", "Other Provider")).status_code == 403
    assert client.post(f"{SITE_PATH}/ready", headers=cxsp).status_code == 200
    assert client.post(f"{SITE_PATH}/ready", headers=cxsp).status_code == 200
    requests = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "CX_SP"})
    assert len(requests) == 3
    assert all("certificate" not in item["MESSAGE"].lower() for item in requests)
    schedule = client.get("/scheduling/sites", headers=cxsp).json()[0]
    assert all(item["requested"] for item in schedule["requirements"] if item["responsible_role"] == "CX_SP")
    assert not any(item["complete"] for item in schedule["requirements"])

    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={"material_date": DATES["material_date"]}).status_code == 200
    requirements = client.get("/scheduling/sites", headers=scoper).json()[0]["requirements"]
    assert {item["key"] for item in requirements if item["complete"]} == {"MATERIAL_MOS"}

    assert client.post(f"{SITE_PATH}/crew-plan", headers=cxsp, json=CREW).status_code == 200
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**DATES, "finalized": True}).status_code == 200
    assert not repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "ADMIN"})
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={"start_date": START_DATE}).status_code == 400
    assert client.post(f"{SITE_PATH}/crew-plan", headers=admin, json={**CREW, "finalized": True}).status_code == 403
    assert client.post(f"{SITE_PATH}/crew-plan", headers=cxsp, json={**CREW, "members": ROSTER[:1], "finalized": True}).status_code == 400

    for _ in range(2):
        assert client.post(f"{SITE_PATH}/crew-plan", headers=cxsp,
                           json={**CREW, "work_plan": CLIMB_WORK_PLAN, "finalized": True}).status_code == 200
        assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**DATES, "finalized": True}).status_code == 200
    handoff = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "ADMIN"})
    assert len(handoff) == 1
    requirements = client.get("/scheduling/sites", headers=scoper).json()[0]["requirements"]
    assert all(item["complete"] for item in requirements if item["responsible_role"] == "CX_SP")
    assert DATES["crew_date"] in handoff[0]["MESSAGE"] and "Site Supervisor" in handoff[0]["MESSAGE"]
    approve_current_submission(client)
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={"start_date": DATES["material_date"]}).status_code == 400
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={"start_date": START_DATE}).status_code == 200


def test_admin_checks_each_crew_member_and_replacement(schedule_client):
    client, repository = schedule_client
    admin, scoper, cxsp = auth("ADMIN"), auth("SCOPER"), auth("CX_SP", PROVIDER)
    finalize_cxsp_scheduling(client)
    request = {"keys": ["CREW_QUALIFICATIONS"], "to_role": "CX_SP", "start_date": START_DATE}
    assert client.post(f"{SITE_PATH}/request", headers=admin, json=request).status_code == 400
    window = {"start_date": START_DATE, "work_end_date": END_DATE}
    saved = client.post(f"{SITE_PATH}/start-date", headers=admin, json=window)
    assert saved.status_code == 200
    assert "ehs_cleared" not in saved.json()
    assert client.post(f"{SITE_PATH}/request", headers=scoper, json=request).status_code == 403

    schedule = client.get("/scheduling/sites", headers=admin).json()[0]
    members = {member["name"]: member for member in schedule["crew"]["members"]}
    first_id = members["Alex Rivera"]["id"]
    evidence = {"file": ("qualification.pdf", b"example qualification", "application/pdf")}
    upload = {"start_date": START_DATE, "crew_member_id": first_id}
    assert client.post(f"{SITE_PATH}/permits", headers=cxsp, data=upload, files=evidence).status_code == 403
    assert client.post(f"{SITE_PATH}/request", headers=admin, json=request).status_code == 200

    for member in members.values():
        member_id = member["id"]
        url = f"{SITE_PATH}/crew-qualifications/{member_id}"
        qualification = {"start_date": START_DATE, "work_end_date": END_DATE, "qualifications": "Verified role qualification",
                         "valid_through": END_DATE}
        assert client.post(url, headers=admin, json=qualification).status_code == 400
        uploaded = client.post(f"{SITE_PATH}/permits", headers=cxsp, data={"start_date": START_DATE, "crew_member_id": member_id},
                               files=evidence)
        assert uploaded.status_code == 200
        assert client.get(uploaded.json()["url"], headers=scoper).status_code == 403
        assert client.post(url, headers=cxsp, json=qualification).status_code == 403
        assert client.post(url, headers=admin, json={**qualification, "valid_through": START_DATE}).status_code == 400
        assert client.post(url, headers=admin, json={**qualification, "valid_from": END_DATE}).status_code == 400
        assert client.post(url, headers=admin, json=qualification).status_code == 200

    assert not client.get("/scheduling/sites", headers=admin).json()[0]["work_readiness_pending"]
    scoper_view = client.get("/scheduling/sites", headers=scoper).json()[0]
    assert not scoper_view["permits"] and all("qualification" not in member for member in scoper_view["crew"]["members"])

    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={**window, "work_end_date": NEW_DATE}).status_code == 200
    assert "Crew qualifications" in client.get("/scheduling/sites", headers=admin).json()[0]["work_readiness_pending"]
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json=window).status_code == 200

    replacement = [ROSTER[0], {"name": "Taylor Singh", "role": ROSTER[1]["role"]}]
    assert client.post(f"{SITE_PATH}/crew-plan", headers=cxsp, json={**CREW, "members": replacement, "finalized": True}).status_code == 200
    schedule = client.get("/scheduling/sites", headers=admin).json()[0]
    members = {member["name"]: member for member in schedule["crew"]["members"]}
    assert members["Alex Rivera"]["id"] == first_id and members["Alex Rivera"]["qualification"]
    assert "qualification" not in members["Taylor Singh"]
    assert "Crew qualifications" in schedule["work_readiness_pending"]
    assert schedule["qualification_request"] is None
    assert client.post(f"{SITE_PATH}/request", headers=admin, json=request).status_code == 200
    messages = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "CX_SP"})
    assert sum(item["ENTITY_ID"].startswith("QUALIFICATIONS:") for item in messages) == 2


def test_access_method_and_scope_changes_require_current_inputs(schedule_client):
    client, repository = schedule_client
    admin, scoper, cxsp = auth("ADMIN"), auth("SCOPER"), auth("CX_SP", PROVIDER)
    finalize_cxsp_scheduling(client)
    adjusted_crew = {**CREW, "access_method": "CLIMB_GIN_POLE", "finalized": True}
    assert client.post(f"{SITE_PATH}/crew-plan", headers=cxsp, json=adjusted_crew).status_code == 200
    schedule = client.get("/scheduling/sites", headers=admin).json()[0]
    assert schedule["handoff_version"] is None
    assert not next(item for item in schedule["requirements"] if item["key"] == "ACCESS_PERMITS")["complete"]
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={"start_date": START_DATE}).status_code == 400
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**DATES, "finalized": True}).status_code == 400
    dates_with_equipment = {**DATES, "crane_date": START_DATE, "finalized": True}
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json=dates_with_equipment).status_code == 200
    assert len(repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "ADMIN"})) == 2
    approve_current_submission(client)
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json={"start_date": START_DATE}).status_code == 200

    repository.update("CORE.SITE", {"LAST_RUN_ID": "revised-scope"}, {"SITE_ID": SITE_ID})
    schedule = client.get("/scheduling/sites", headers=admin).json()[0]
    assert not schedule["scheduling_intake"] and not schedule["handoff_version"] and not schedule["admin_decision"]
    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**dates_with_equipment, "scope_run_id": None}).status_code == 400
    assert client.post(f"{SITE_PATH}/ready", headers=scoper).status_code == 200
    messages = repository.select("WF.NOTIFICATION", {"SITE_ID": SITE_ID, "ROLE_CODE": "CX_SP"})
    assert sum(message["ENTITY_ID"].startswith("INTAKE:") for message in messages) == 6


def test_cxsp_can_share_documents_with_admin_before_a_request(schedule_client):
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
    for headers in (admin, cxsp):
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
    inbox = client.get("/workflow/inbox", headers=admin).json()
    assert {item["ENTITY_ID"] for item in inbox} == {
        f"CONVERSATION_DOCUMENT:{document['document_id']}" for document in (crew_document, other_document)
    }

    repository.update("CORE.SITE", {"CX_SP": "Other Provider"}, {"SITE_ID": SITE_ID})
    assert client.get(schedule_path, headers=other_provider).json()[0]["conversation_documents"] == []
    assert client.get(crew_document["url"], headers=other_provider).status_code == 404


def test_admin_and_assigned_cxsp_share_crew_information_conversation(schedule_client):
    client, repository = schedule_client
    admin, scoper, ehs, cxsp = auth("ADMIN"), auth("SCOPER"), auth("EHS"), auth("CX_SP", PROVIDER)
    assert client.post(f"{SITE_PATH}/crew-plan", headers=admin, json=CREW).status_code == 403
    assert client.post(f"{SITE_PATH}/plan", headers=admin, json=DATES).status_code == 403
    finalize_cxsp_scheduling(client, approve=False)
    schedule_path = "/scheduling/sites"
    submitted = client.get(schedule_path, headers=admin).json()[0]
    version = submitted["handoff_version"]
    assert version and submitted["submission_review"] is None
    review_url = f"{SITE_PATH}/submission-review"
    review = {"handoff_version": version, "decision": "APPROVED"}
    start = {"start_date": START_DATE}
    info = {"handoff_version": version, "message": "Confirm the assigned crew members for the first workday."}
    info_path = f"{SITE_PATH}/information-requests"

    assert client.post(review_url, headers=scoper, json=review).status_code == 403
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json=start).status_code == 400
    assert client.post(info_path, headers=admin, json=info).status_code == 400
    feedback = {**review, "decision": "CHANGES_REQUESTED", "note": "Please confirm the crew date."}
    assert client.post(review_url, headers=admin, json=feedback).status_code == 200
    assert client.get(schedule_path, headers=cxsp).json()[0]["submission_review"]["note"] == feedback["note"]
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json=start).status_code == 400

    assert client.post(review_url, headers=admin, json=review).status_code == 200
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json=start).status_code == 200
    assert client.post(info_path, headers=scoper, json=info).status_code == 403
    for recipient in ("SCOPER", "EHS", "AE_ENGINEER", "RF_ENGINEER"):
        assert client.post(info_path, headers=admin, json={**info, "to_role": recipient}).status_code == 400
    sent = client.post(info_path, headers=admin, json=info)
    assert sent.status_code == 200
    request_id = sent.json()["request_id"]
    recipient_notifications = repository.select("WF.NOTIFICATION", {"ENTITY_ID": request_id})
    assert len(recipient_notifications) == 1 and recipient_notifications[0]["ROLE_CODE"] == "CX_SP"
    assert any(item["ENTITY_ID"] == request_id for item in client.get("/workflow/inbox", headers=cxsp).json())
    reply_url = f"/scheduling/information-requests/{request_id}"
    other_provider = auth("CX_SP", "Other Provider")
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
    for headers in (admin, cxsp):
        conversation = client.get(schedule_path, headers=headers).json()[0]["information_requests"][0]
        assert [reply["message"] for reply in conversation["replies"]] == messages
        assert conversation["reply"]["message"] == messages[-1]
    assert client.get(reply_url, headers=cxsp).json()["reply"]["message"] == messages[-1]
    assert any(item["ENTITY_ID"].startswith(f"INFORMATION_REPLY:{request_id}:")
               for item in client.get("/workflow/inbox", headers=admin).json())

    assert client.post(f"{SITE_PATH}/plan", headers=cxsp, json={**DATES, "notes": "Updated availability.", "finalized": True}).status_code == 200
    schedule = client.get(schedule_path, headers=admin).json()[0]
    assert schedule["handoff_version"] != version and schedule["submission_review"] is None
    assert client.post(review_url, headers=admin, json=review).status_code == 400
    assert client.post(f"{SITE_PATH}/start-date", headers=admin, json=start).status_code == 400
