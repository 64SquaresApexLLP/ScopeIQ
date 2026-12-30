"""API smoke tests over the real pipeline output: login per persona, scoping, workflow guards, BOM immutability."""
import pytest
from fastapi.testclient import TestClient

pytestmark = pytest.mark.needs_data


@pytest.fixture(scope="module")
def api_results(ref):
    """A separate database for the API tests, so their edits and transitions never touch the answer-key checks."""
    from scopeiq.common.context import bind
    from scopeiq.db.repository import SqliteRepository, get_repository, set_repository
    from scopeiq.services.pipeline import PipelineService
    from scopeiq.services.seed import load_reference_tables
    previous = get_repository()
    r = SqliteRepository(":memory:")
    r.init_schema()
    load_reference_tables(r)
    set_repository(r)
    svc = PipelineService(r, ref)
    with bind(user_id="system", role="SYSTEM"):
        yield {sid: svc.run_site(sid) for sid in svc.site_ids() if any((svc.sites_dir / sid / "drone" / "video").glob("*"))}   # a site without its orbit video stops at ingest
    set_repository(previous)


@pytest.fixture(scope="module")
def client(api_results):
    from api.main import app
    with TestClient(app) as c:
        yield c


@pytest.fixture(scope="module", autouse=True)
def no_issued_drawings_left_behind():
    """INCORPORATE issues a revised CD into <output>/uploads, where the next pipeline run would read it as the site's
    current drawing. These tests share the output folder with the acceptance tests, so remove it afterwards."""
    yield
    import shutil
    from scopeiq.config import get_settings
    shutil.rmtree(get_settings().path("paths.upload_dir"), ignore_errors=True)


TEST_PASSWORD = "test-password-1"
ADMIN_TEST_PASSWORD = "admin-test-password-1"
SP_COMPANIES = {"sp_prairie": "Prairie Tower Services (synthetic)", "sp_brazos": "Brazos Wireless Construction (synthetic)",
                "sp_redline": "Redline Constructors (synthetic)"}      # the companies the sample sites are assigned to; each login is created for one
PASSWORD_USERS = {"scoper": "SCOPER", "ae": "AE_ENGINEER", "sp_": "CX_SP", "rf_": "RF_ENGINEER"}


def login(client, user_id):
    """Demo accounts sign in directly. The admin signs in with the one admin login (created here the way
    scripts/create_admin.py does); SCOPER and AE_ENGINEER sign in with a username + password the admin creates first."""
    role = next((r for prefix, r in PASSWORD_USERS.items() if user_id.startswith(prefix)), None)
    if user_id == "admin":
        from scopeiq.db.repository import get_repository
        from scopeiq.services.admin_account import create_admin, get_admin
        if not get_admin(get_repository()):
            create_admin(get_repository(), ADMIN_TEST_PASSWORD)
        r = client.post("/auth/login", json={"username": "admin", "password": ADMIN_TEST_PASSWORD})
    elif role:
        admin = login(client, "admin")
        body = {"username": user_id, "display_name": user_id, "password": TEST_PASSWORD, "role": role}
        if role == "CX_SP":                 # a service-provider login is created for a company
            body["service_provider"] = SP_COMPANIES[user_id]
        client.post("/admin/logins", json=body, headers=admin)
        r = client.post("/auth/login", json={"username": user_id, "password": TEST_PASSWORD})
    else:
        r = client.post("/auth/login", json={"user_id": user_id, "password": "demo"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def test_health_and_auth(client):
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/sites").status_code == 401
    assert client.get("/sites").json()["error"]["code"] == "SIQ-AUTH-401"
    users = client.get("/auth/users").json()
    assert {u["role"] for u in users} >= {"SCOPER", "REVIEWER", "CX_SP", "ERICSSON", "ADMIN"}
    assert {u["role"] for u in users if u["password_required"]} == {"SCOPER", "AE_ENGINEER", "CX_SP", "ADMIN"}


def test_one_admin_signs_in_with_password(client):
    from scopeiq.common.errors import Conflict
    from scopeiq.db.repository import get_repository
    from scopeiq.services.admin_account import create_admin
    admin = login(client, "admin")
    # the demo shortcut no longer works for the admin, and a wrong password is refused
    assert client.post("/auth/login", json={"user_id": "admin", "password": "demo"}).status_code == 401
    assert client.post("/auth/login", json={"username": "admin", "password": "wrong-password"}).status_code == 401
    # only one admin: a second one cannot be created from the app or the script, and the admin cannot be disabled
    assert client.post("/admin/logins", json={"username": "boss", "display_name": "Boss", "password": "s3cret-pass-1", "role": "ADMIN"},
                       headers=admin).status_code == 400
    with pytest.raises(Conflict):
        create_admin(get_repository(), "another-long-password")
    assert client.patch("/admin/logins/admin", json={"active": False}, headers=admin).status_code == 400
    assert sum(1 for x in client.get("/admin/logins", headers=admin).json() if x["ROLE_CODE"] == "ADMIN") == 1
    # --reset sets a new password on the same admin
    create_admin(get_repository(), "new-admin-password", reset=True)
    assert client.post("/auth/login", json={"username": "admin", "password": ADMIN_TEST_PASSWORD}).status_code == 401
    assert client.post("/auth/login", json={"username": "admin", "password": "new-admin-password"}).status_code == 200
    create_admin(get_repository(), ADMIN_TEST_PASSWORD, reset=True)      # put the test password back for the other tests


def test_scoper_signs_in_with_admin_created_password(client):
    admin = login(client, "admin")
    new = {"username": "Asha.Rao", "display_name": "Asha Rao", "password": "s3cret-pass"}
    # only the admin creates logins, the password has a minimum length, usernames are unique
    assert client.post("/admin/logins", json=new, headers=login(client, "reviewer1")).status_code == 403
    assert client.post("/admin/logins", json={**new, "password": "short"}, headers=admin).status_code == 400
    created = client.post("/admin/logins", json=new, headers=admin)
    assert created.status_code == 200 and created.json()["USERNAME"] == "asha.rao" and "PASSWORD_HASH" not in created.json()
    assert client.post("/admin/logins", json=new, headers=admin).status_code == 409
    assert all("PASSWORD_HASH" not in x for x in client.get("/admin/logins", headers=admin).json())

    # the demo shortcut no longer works for SCOPER; right password works, wrong password and unknown user do not
    assert client.post("/auth/login", json={"user_id": "scoper1", "password": "demo"}).status_code == 401
    ok = client.post("/auth/login", json={"username": "asha.rao", "password": "s3cret-pass"})
    assert ok.status_code == 200 and ok.json()["user"]["role"] == "SCOPER" and ok.json()["user"]["name"] == "Asha Rao"
    assert client.post("/auth/login", json={"username": "asha.rao", "password": "wrong-pass"}).status_code == 401
    assert client.post("/auth/login", json={"username": "nobody", "password": "s3cret-pass"}).status_code == 401
    h = {"Authorization": f"Bearer {ok.json()['token']}"}
    assert client.get("/sites", headers=h).status_code == 200

    # a disabled login can no longer sign in; a new password replaces the old one
    assert client.patch("/admin/logins/asha.rao", json={"active": False}, headers=admin).json()["ACTIVE"] is False
    assert client.post("/auth/login", json={"username": "asha.rao", "password": "s3cret-pass"}).status_code == 401
    client.patch("/admin/logins/asha.rao", json={"active": True, "password": "n3w-password"}, headers=admin)
    assert client.post("/auth/login", json={"username": "asha.rao", "password": "s3cret-pass"}).status_code == 401
    assert client.post("/auth/login", json={"username": "asha.rao", "password": "n3w-password"}).status_code == 200


def test_ae_engineer_signs_in_with_admin_created_password(client):
    admin = login(client, "admin")
    new = {"username": "meridian.ae", "display_name": "Meridian A&E", "password": "ae-pass-123", "role": "AE_ENGINEER"}
    assert client.post("/admin/logins", json=new, headers=admin).json()["ROLE_CODE"] == "AE_ENGINEER"
    # the demo shortcut no longer works for AE_ENGINEER; the created login does, and carries the A&E role
    assert client.post("/auth/login", json={"user_id": "ae1", "password": "demo"}).status_code == 401
    ok = client.post("/auth/login", json={"username": "meridian.ae", "password": "ae-pass-123"})
    assert ok.status_code == 200 and ok.json()["user"]["role"] == "AE_ENGINEER" and ok.json()["user"]["name"] == "Meridian A&E"
    assert client.post("/auth/login", json={"username": "meridian.ae", "password": "wrong-pass"}).status_code == 401
    # roles that do not sign in with a password cannot be given one
    assert client.post("/admin/logins", json={**new, "username": "eric", "role": "ERICSSON"}, headers=admin).status_code == 400
    # a login only works on its own role card: the A&E login is refused on the Scoper card and the other way round
    assert client.post("/auth/login", json={"username": "meridian.ae", "password": "ae-pass-123", "role": "AE_ENGINEER"}).status_code == 200
    assert client.post("/auth/login", json={"username": "meridian.ae", "password": "ae-pass-123", "role": "SCOPER"}).status_code == 401
    client.post("/admin/logins", json={"username": "card.scoper", "display_name": "Card Scoper", "password": "scoper-pass-1"}, headers=admin)
    assert client.post("/auth/login", json={"username": "card.scoper", "password": "scoper-pass-1", "role": "AE_ENGINEER"}).status_code == 401


@pytest.mark.later_stages
def test_sites_and_detail(client, api_results):
    h = login(client, "scoper1")
    sites = client.get("/sites", headers=h).json()
    assert {s["SITE_ID"] for s in sites} == set(api_results)
    sid = sorted(api_results)[0]
    d = client.get(f"/sites/{sid}", headers=h).json()
    assert d["site"]["SITE_ID"] == sid and d["delta"] and d["documents"]
    assert client.get("/sites/dashboard", headers=h).json()["discrepancies"]["total"] > 0
    est = client.get(f"/sites/{sid}/estimate", headers=h).json()
    assert est["estimate"]["TOTAL_USD"] > 0


def test_cx_sp_sees_only_own_sites(client):
    h = login(client, "sp_prairie")
    sites = client.get("/sites", headers=h).json()
    assert sites and all(s["CX_SP"].startswith("Prairie") for s in sites)


def test_discrepancy_workflow(client):
    h = login(client, "scoper1")
    d = next(x for x in client.get("/discrepancies?status=OPEN", headers=h).json() if "DISMISS" in x["ACTIONS"])
    # dismiss needs a reason and a comment
    r = client.post(f"/discrepancies/{d['DISC_ID']}/transition", json={"action": "DISMISS"}, headers=h)
    assert r.status_code == 400 and "reason" in r.json()["error"]["message"]
    r = client.post(f"/discrepancies/{d['DISC_ID']}/transition", json={"action": "CONFIRM"}, headers=h)
    assert r.status_code == 200 and r.json()["to_state"] == "CONFIRMED"
    # a CX SP cannot act on discrepancies
    assert client.post(f"/discrepancies/{d['DISC_ID']}/transition", json={"action": "RAISE_RFI"},
                       headers=login(client, "sp_prairie")).status_code == 403
    client.post(f"/discrepancies/{d['DISC_ID']}/comments", json={"text": "checked against photos"}, headers=h)
    full = client.get(f"/discrepancies/{d['DISC_ID']}", headers=h).json()
    assert full["HISTORY"][-1]["TO_STATE"] == "CONFIRMED" and full["COMMENTS"]
    audit = client.get(f"/audit?entity_id={d['DISC_ID']}", headers=login(client, "reviewer1")).json()
    assert any(a["ACTION"] == "TRANSITION" for a in audit)


@pytest.mark.later_stages
def test_bom_edit_then_lock(client, api_results):
    h, rv = login(client, "scoper1"), login(client, "reviewer1")
    sid = sorted(api_results)[0]
    revs = client.get(f"/bom/sites/{sid}/revisions", headers=h).json()
    rev0 = next(r for r in revs if r["KIND"] == "TOOL_REV0")
    rev1 = next(r for r in revs if r["KIND"] == "GENERATED")
    line = client.get(f"/bom/revisions/{rev1['BOM_REV_ID']}/lines", headers=h).json()[0]
    # REV 0 (the tool export) is locked
    l0 = client.get(f"/bom/revisions/{rev0['BOM_REV_ID']}/lines", headers=h).json()[0]
    assert client.patch(f"/bom/lines/{l0['LINE_ID']}", json={"spare_qty": 1, "reason_code": "RC-FIELD-COND"}, headers=h).status_code == 409
    r = client.patch(f"/bom/lines/{line['LINE_ID']}", json={"spare_qty": 1, "reason_code": "RC-FIELD-COND", "comment": "spare"}, headers=h)
    assert r.status_code == 200 and r.json()["SPARE_QTY"] == 1
    assert client.post(f"/bom/revisions/{rev1['BOM_REV_ID']}/transition", json={"action": "SUBMIT_REVIEW"}, headers=h).status_code == 200
    assert client.post(f"/bom/revisions/{rev1['BOM_REV_ID']}/transition", json={"action": "APPROVE"}, headers=rv).status_code == 200
    r = client.patch(f"/bom/lines/{line['LINE_ID']}", json={"spare_qty": 2, "reason_code": "RC-FIELD-COND"}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "SIQ-LOCK-409"
    x = client.get(f"/bom/revisions/{rev1['BOM_REV_ID']}/export", headers=h)
    assert x.status_code == 200 and x.content[:2] == b"PK"


@pytest.mark.later_stages
def test_files_and_reference(client, api_results):
    h = login(client, "scoper1")
    red = client.get("/redlines", headers=h).json()
    pdf = next(x["PDF_URL"] for x in red if x["PDF_URL"])
    assert client.get(pdf).content[:4] == b"%PDF"
    assert len(client.get("/reference/material_catalog", headers=h).json()) > 10
    assert client.get("/logs/errors", headers=h).status_code == 403
    assert client.get("/workflow/inbox", headers=login(client, "reviewer1")).status_code == 200


def test_upload_validation(client, api_results):
    h = login(client, "admin")
    sid = sorted(api_results)[0]
    r = client.post(f"/sites/{sid}/documents/upload", data={"doc_type": "CD"}, files={"file": ("notes.txt", b"x")}, headers=h)
    assert r.status_code == 400


# ------------------------------------------------------------------------------------ pipeline progress and implement changes
import time


def wait_done(client, h, run_id, timeout=420):
    """Poll a run the way the app does until it is no longer RUNNING."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        run = client.get(f"/pipeline/runs/{run_id}", headers=h).json()
        if run["STATUS"] != "RUNNING":
            return run
        time.sleep(1)
    raise AssertionError(f"run {run_id} still RUNNING after {timeout}s")


def test_every_step_is_recorded_and_readable(client, api_results):
    h = login(client, "scoper1")
    sid = sorted(api_results)[0]
    run = client.get(f"/pipeline/sites/{sid}/latest", headers=h).json()
    steps = run["STEPS"]
    from scopeiq.services.pipeline import STEP_DEFS
    assert [s["key"] for s in steps] == [k for k, _ in STEP_DEFS]
    assert all(s["status"] == "DONE" and s["message"] and s["duration_ms"] is not None for s in steps)
    for s in steps:
        r = client.get(f"/pipeline/runs/{run['RUN_ID']}/steps/{s['key']}", headers=h)
        assert r.status_code == 200, (s["key"], r.text)
    assert client.get(f"/pipeline/runs/{run['RUN_ID']}/steps/NOPE", headers=h).status_code == 404
    recon = client.get(f"/pipeline/runs/{run['RUN_ID']}/steps/RECONCILE", headers=h).json()["discrepancies"]
    assert recon and {d["SITE_ID"] for d in recon} == {sid} and len(recon) == run["SUMMARY"]["discrepancies"]


def test_progress_is_scoped_to_the_service_provider(client, api_results):
    sp = login(client, "sp_prairie")
    own = {s["SITE_ID"] for s in client.get("/sites", headers=sp).json()}
    other = next(s for s in api_results if s not in own)
    assert client.get(f"/pipeline/sites/{other}/latest", headers=sp).status_code == 403
    run_id = client.get(f"/pipeline/sites/{other}/latest", headers=login(client, "scoper1")).json()["RUN_ID"]
    assert client.get(f"/pipeline/runs/{run_id}", headers=sp).status_code == 403
    assert client.post(f"/pipeline/sites/{other}/start", headers=sp).status_code == 403


def test_background_run_reports_progress(client):
    h = login(client, "scoper1")
    url = "/pipeline/sites/TXAD0405/start"
    response = client.post(url, headers=h)
    assert response.status_code == 200, response.text
    started = response.json()
    assert started["status"] == "RUNNING" and started["run_id"].startswith("RUN-")
    first = client.get(f"/pipeline/runs/{started['run_id']}", headers=h).json()
    assert first["STATUS"] in ("RUNNING", "SUCCEEDED", "SUCCEEDED_WITH_WARNINGS") and len(first["STEPS"]) == len(__import__("scopeiq.services.pipeline", fromlist=["STEP_DEFS"]).STEP_DEFS)
    again = client.post(url, headers=h).json()          # one run per site at a time
    assert again["run_id"] == started["run_id"] or not again["already_running"]
    done = wait_done(client, h, started["run_id"])
    assert done["STATUS"].startswith("SUCCEEDED") and all(s["status"] == "DONE" for s in done["STEPS"])


@pytest.mark.later_stages
def test_implement_only_approved_redlines(client):
    h, rv, ae = login(client, "scoper1"), login(client, "reviewer1"), login(client, "ae1")
    site = "TXCA0977"                                              # DXF drawing: a cable-route redline and a mount-reinforcement redline
    red = [r for r in client.get(f"/redlines?site_id={site}", headers=h).json() if r["DOC_TYPE"] == "CD"]
    assert len(red) >= 2 and all(r["STATUS"] == "DRAFT" for r in red)
    # nothing approved: the job runs but writes no drawing, and says so
    job = client.post(f"/pipeline/sites/{site}/apply", headers=rv).json()
    run = wait_done(client, rv, job["run_id"])
    assert run["STATUS"] == "SUCCEEDED_WITH_WARNINGS" and not (run["SUMMARY"] or {}).get("files")
    assert client.get(f"/pipeline/sites/{site}/revision", headers=h).json()["revision"] is None
    # INCORPORATE needs the revised drawing first
    first = red[0]["REDLINE_ID"]
    for a, who in (("APPROVE", rv), ("SEND", rv), ("ACKNOWLEDGE", ae)):
        assert client.post(f"/redlines/{first}/transition", json={"action": a}, headers=who).status_code == 200, a
    r = client.post(f"/redlines/{first}/transition", json={"action": "INCORPORATE", "reason_code": "RC-AE-REVISED"}, headers=ae)
    assert r.status_code == 400 and "Implement" in r.json()["error"]["message"]
    # approve one of the two redlines and implement
    job = client.post(f"/pipeline/sites/{site}/apply", headers=rv).json()
    run = wait_done(client, rv, job["run_id"])
    assert run["STATUS"] == "SUCCEEDED", run["WARNINGS"]
    assert [s["status"] for s in run["STEPS"]] == ["DONE", "DONE", "DONE"]
    changes = run["SUMMARY"]["changes"]
    applied = {c["redline_id"]: c["applied"] for c in changes}
    assert applied[first] is True and sum(applied.values()) == 1                      # the unapproved redline is listed, not applied
    assert any("approve it" in c["detail"] for c in changes if not c["applied"])
    rev = client.get(f"/pipeline/sites/{site}/revision", headers=h).json()["revision"]
    assert rev and rev["RUN_ID"] == run["RUN_ID"]
    pdf = client.get(f"/pipeline/runs/{run['RUN_ID']}/file/revised_cd_pdf", headers=h)
    assert pdf.status_code == 200 and pdf.content[:4] == b"%PDF"
    assert client.get(f"/pipeline/runs/{run['RUN_ID']}/file/nope", headers=h).status_code == 404
    # incorporating issues the drawing as the site's next CD revision (once, however many redlines are incorporated)
    r = client.post(f"/redlines/{first}/transition", json={"action": "INCORPORATE", "reason_code": "RC-AE-REVISED"}, headers=ae)
    assert r.status_code == 200, r.text
    assert any(u["FILE_NAME"] == f"{site}_CD_REV2.dxf" for u in client.get(f"/sites/{site}/documents", headers=h).json()["uploads"])


def test_redlines_and_rfis_are_shown_only_while_the_latest_run_succeeded(client, api_results):
    """They are results of a pipeline run: a site that is running, failed, or never ran shows none."""
    from api.deps import repo
    h = login(client, "admin")
    sid = next(s for s in api_results if client.get(f"/redlines?site_id={s}", headers=h).json() and client.get(f"/rfis?site_id={s}", headers=h).json())
    run = {"RUN_ID": "RUN-TEST-FAILED", "SITE_ID": sid, "STARTED_AT": "2999-01-01T00:00:00+00:00", "STATUS": "FAILED", "STEPS": [], "REFERENCE_VERSIONS": {}}
    repo().insert("CORE.PIPELINE_RUN", [run])
    try:
        assert client.get(f"/redlines?site_id={sid}", headers=h).json() == []
        assert client.get(f"/rfis?site_id={sid}", headers=h).json() == []
        repo().update("CORE.PIPELINE_RUN", {"STATUS": "RUNNING"}, {"RUN_ID": "RUN-TEST-FAILED"})
        assert client.get(f"/redlines?site_id={sid}", headers=h).json() == []
    finally:
        repo().delete_where("CORE.PIPELINE_RUN", {"RUN_ID": "RUN-TEST-FAILED"})
    assert client.get(f"/redlines?site_id={sid}", headers=h).json()


