"""Integration tests for the upload-first workflow and the existing site records it uses."""
from io import BytesIO, StringIO

import ezdxf
import openpyxl
import pytest
from fastapi.testclient import TestClient
from reportlab.pdfgen import canvas

from api.deps import issue_token
from api.main import create_app
from scopeiq.config import reset_settings_cache
from scopeiq.db import repository
from scopeiq.integrations import sharepoint


@pytest.fixture
def intake(tmp_path, monkeypatch):
    db = repository.SqliteRepository(tmp_path / "test.db")
    db.init_schema()
    store = sharepoint.LocalSharePoint(tmp_path / "library", "Sites")
    with monkeypatch.context() as settings:
        settings.setattr(repository, "_repo", db)
        settings.setattr(sharepoint, "_store", store)
        settings.setenv("SCOPEIQ__PATHS__SITES_DIR", str(tmp_path / "sites"))
        settings.setenv("SCOPEIQ__PATHS__UPLOAD_DIR", str(tmp_path / "uploads"))
        settings.setenv("SCOPEIQ__INTAKE__DIRECTORY", str(tmp_path / "intake"))
        settings.setenv("SCOPEIQ__ENGINE__OCR_ENABLED", "false")
        reset_settings_cache()
        with TestClient(create_app()) as client:
            yield client, db, tmp_path, store
    reset_settings_cache()
    db.close()


def _headers(role, name=None):
    name = name or role.lower()
    token = issue_token({"USER_ID": name, "DISPLAY_NAME": name, "ROLE_CODE": role})
    return {"Authorization": f"Bearer {token}"}


def _pdf(*lines):
    output = BytesIO()
    pdf = canvas.Canvas(output)
    for index, line in enumerate(lines):
        pdf.drawString(60, 800 - index * 25, line)
    pdf.save()
    return output.getvalue()


def _rfds(site_id, *, height=150):
    book = openpyxl.Workbook()
    info = book.active
    info.title = "Site Info"
    for row in [("Site ID", site_id), ("Site Name", "New Tower"), ("Structure Height (ft)", height),
                ("City", "Dallas"), ("State", "TX"), ("Latitude", 32.83), ("Longitude", -96.75),
                ("Structure Type", "Monopole"), ("RFDS Revision", "R3")]:
        info.append(row)
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def _submit(client, role, kind, *files):
    response = client.post("/site-intake", headers=_headers(role), data={"kind": kind},
                           files=[("files", (name, data)) for name, data in files])
    assert response.status_code == 200, response.text
    return response.json()


def _resolve(client, role, item, **body):
    return client.post(f"/site-intake/{item['id']}/resolve", json=body, headers=_headers(role))


def _create_manually(client, site_id):
    body = dict(site_id=site_id, site_name="Manual Tower", city="Dallas", state="TX", structure_type="Monopole",
                height_ft=145, latitude=32.83, longitude=-96.75)
    response = client.post("/admin/sites", headers=_headers("ADMIN"), json=body)
    assert response.status_code == 200, response.text


def _inbox(client, role, site_id):
    response = client.get("/workflow/inbox", headers=_headers(role), params={"site_id": site_id, "unread_only": False})
    assert response.status_code == 200, response.text
    return response.json()


def test_rfds_creates_site_and_releases_earlier_cd(intake):
    client, db, staging, store = intake
    sid = "TXZZ1001"
    cd = _submit(client, "AE_ENGINEER", "CD", ("drawing.pdf", _pdf(f"Site ID: {sid}")))
    assert (cd["status"], cd["site_id"]) == ("WAITING_FOR_SITE", sid)
    assert not db.select("CORE.SITE", {"SITE_ID": sid})
    xlsx = _rfds(sid)
    new = _submit(client, "RF_ENGINEER", "RFDS", ("rf-design.xlsx", xlsx))
    assert new["created_site"] and new["status"] == "FILED"
    assert new["filed_files"][0]["name"].endswith("_R3.xlsx")
    notices = _inbox(client, "AE_ENGINEER", sid)
    assert [(n["ENTITY_TYPE"], n["SITE_ID"]) for n in notices] == [("RFDS_SITE_CREATED", sid)]
    assert sid in notices[0]["MESSAGE"] and "SA and MA" in notices[0]["MESSAGE"]
    assert _inbox(client, "SCOPER", sid) == []
    saved = client.get("/site-intake", headers=_headers("AE_ENGINEER")).json()
    assert saved[0]["id"] == cd["id"] and saved[0]["status"] == "FILED"
    assert {d["DOC_TYPE"] for d in db.select("CORE.DOCUMENT", {"SITE_ID": sid})} == {"RFDS", "CD"}
    duplicate = _submit(client, "RF_ENGINEER", "RFDS", ("rf-design.xlsx", xlsx))
    assert duplicate["status"] == "FILED" and not duplicate["created_site"]
    assert duplicate["filed_files"][0]["already_stored"]
    assert len(_inbox(client, "AE_ENGINEER", sid)) == 1
    assert len(store.list_files(sid)) == 2
    assert not (staging / "intake" / new["id"]).exists()


def test_rfds_missing_details_requires_review(intake):
    client, db, _, _ = intake
    sid = "TXZZ1002"
    upload = _submit(client, "RF_ENGINEER", "RFDS", ("rfds.xlsx", _rfds(sid, height=None)))
    assert upload["review"] == "SITE_FIELDS" and "height_ft" in upload["field_errors"]
    assert not db.select("CORE.SITE", {"SITE_ID": sid})
    assert _resolve(client, "RF_ENGINEER", upload, site_id=sid, site_fields={"height_ft": "0"}).json()["review"] == "SITE_FIELDS"
    result = _resolve(client, "RF_ENGINEER", upload, site_id=sid, site_fields={"height_ft": "185"}).json()
    assert result["status"] == "FILED"
    assert db.get("CORE.SITE", SITE_ID=sid)["HEIGHT_FT"] == 185


def test_manual_site_releases_sa_ma_and_drone_package(intake):
    client, db, _, store = intake
    sid = "TXZZ1003"
    ma = _submit(client, "AE_ENGINEER", "MA_SA", ("MA_R1.pdf", _pdf(f"Mount Analysis Summary - {sid} New Tower")))
    sa = _submit(client, "AE_ENGINEER", "MA_SA", ("SA_R1.pdf", _pdf(f"Structural Analysis Summary - {sid} New Tower")))
    survey = _submit(client, "ADMIN", "DRONE", ("metadata.json", f'{{"site_id":"{sid}"}}'.encode()),
                     ("survey.csv", b"height_ft\n145\n"), ("orbit.mp4", b"sample video"))
    assert all(item["status"] == "WAITING_FOR_SITE" for item in (ma, sa, survey))
    _create_manually(client, sid)
    assert {f["folder"] for f in store.list_files(sid)} == {"ma_sa", "drone", "drone/video"}
    assert len(db.select("CORE.DOCUMENT", {"SITE_ID": sid})) == 5
    next_rfds = _submit(client, "RF_ENGINEER", "RFDS", ("rfds.xlsx", _rfds(sid)))
    assert next_rfds["status"] == "FILED" and not next_rfds["created_site"]
    assert db.get("CORE.SITE", SITE_ID=sid)["SITE_NAME"] == "Manual Tower"
    assert _inbox(client, "AE_ENGINEER", sid) == []
    assert _inbox(client, "SCOPER", sid) == []
    _submit(client, "AE_ENGINEER", "CD", ("drawing.pdf", _pdf(f"Site ID: {sid}")))
    assert [n["ENTITY_TYPE"] for n in _inbox(client, "SCOPER", sid)] == ["SITE_READY_FOR_SCOPING"]


def test_scoping_notice_requires_both_analyses_but_no_drone_or_bom(intake):
    client, db, _, _ = intake
    sid = "TXZZ1007"
    _submit(client, "RF_ENGINEER", "RFDS", ("rfds.xlsx", _rfds(sid)))
    _submit(client, "AE_ENGINEER", "CD", (f"{sid}_CD_REV2.pdf", _pdf(f"Site ID: {sid}", "Old drawing")))
    _submit(client, "AE_ENGINEER", "CD", (f"{sid}_CD_REV4.pdf", _pdf(f"Site ID: {sid}", "Current drawing")))
    _submit(client, "AE_ENGINEER", "MA_SA", ("MA_R3.pdf", _pdf(f"Mount Analysis Summary - {sid} New Tower")))
    assert _inbox(client, "SCOPER", sid) == []
    response = client.post(f"/sites/{sid}/documents/upload", headers=_headers("AE_ENGINEER"), data={"doc_type": "MA_SA"},
                           files={"file": (f"{sid}_SA_R1.pdf", _pdf(f"Structural Analysis Summary - {sid} New Tower"))})
    assert response.status_code == 200, response.text
    notices = _inbox(client, "SCOPER", sid)
    assert len(notices) == 1 and notices[0]["ENTITY_TYPE"] == "SITE_READY_FOR_SCOPING"
    assert "CD REV 4" in notices[0]["MESSAGE"] and "CD REV 2" not in notices[0]["MESSAGE"]
    assert all(revision in notices[0]["MESSAGE"] for revision in ("RFDS R3", "SA R1", "MA R3"))
    assert "BOM" not in notices[0]["MESSAGE"]
    assert not db.select("CORE.DOCUMENT", {"SITE_ID": sid, "DOC_TYPE": "BOM_REV0"})
    assert client.post(f"/workflow/inbox/{notices[0]['NOTIFICATION_ID']}/read", headers=_headers("SCOPER")).status_code == 200
    _submit(client, "ADMIN", "DRONE", ("capture_metadata.json", f'{{"site_id":"{sid}"}}'.encode()), ("orbit.mp4", b"sample video"))
    assert len(_inbox(client, "SCOPER", sid)) == 1
    assert _inbox(client, "SCOPER", sid)[0]["READ_AT"]


@pytest.mark.parametrize("combined_report", [False, True])
def test_pipeline_start_requires_rfds_cd_sa_and_ma(intake, combined_report):
    from api.deps import pipeline

    client, db, _, _ = intake
    sid = "TXZZ1010"
    headers = _headers("SCOPER")
    _create_manually(client, sid)

    def assert_blocked(endpoint, missing):
        response = client.post(f"/pipeline/sites/{sid}/{endpoint}", headers=headers)
        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "SIQ-DAT-422"
        assert error["details"]["missing"] == missing
        assert not db.select("CORE.PIPELINE_RUN", {"SITE_ID": sid})

    ma, sa = "mount analysis (MA)", "structural analysis (SA)"
    assert_blocked("start", ["RFDS", "CD drawing", ma, sa])
    _submit(client, "RF_ENGINEER", "RFDS", ("rfds.xlsx", _rfds(sid)))
    assert_blocked("run", ["CD drawing", ma, sa])
    _submit(client, "AE_ENGINEER", "CD", ("CD_REV1.pdf", _pdf(f"Site ID: {sid}")))
    sa_title = f"Structural Analysis Summary - {sid} New Tower"
    ma_title = f"Mount Analysis Summary - {sid} New Tower"
    if combined_report:
        output = BytesIO()
        pdf = canvas.Canvas(output)
        for title in (sa_title, ma_title):
            pdf.drawString(60, 800, title)
            pdf.showPage()
        pdf.save()
        _submit(client, "AE_ENGINEER", "MA_SA", ("MA_SA_R1.pdf", output.getvalue()))
    else:
        _submit(client, "AE_ENGINEER", "MA_SA", ("SA_R1.pdf", _pdf(sa_title)))
        assert_blocked("start", [ma])
        _submit(client, "AE_ENGINEER", "MA_SA", ("MA_R2.pdf", _pdf(ma_title)))

    assert {d["DOC_TYPE"] for d in db.select("CORE.DOCUMENT", {"SITE_ID": sid})} == {"RFDS", "CD", "MA_SA"}
    run_id = pipeline().begin_run(sid)
    assert db.get("CORE.PIPELINE_RUN", RUN_ID=run_id)["STATUS"] == "RUNNING"


def test_sharepoint_upload_can_complete_the_scoping_handoff(intake):
    client, _, _, _ = intake
    sid = "TXZZ1008"
    _create_manually(client, sid)
    _submit(client, "RF_ENGINEER", "RFDS", ("rfds.xlsx", _rfds(sid)))
    _submit(client, "ADMIN", "DRONE", ("capture_metadata.json", f'{{"site_id":"{sid}"}}'.encode()),
            ("site.laz", b"sample point cloud"), ("orbit.mp4", b"survey video"))
    _submit(client, "AE_ENGINEER", "MA_SA", ("MA_R1.pdf", _pdf(f"Mount Analysis Summary - {sid}")))
    _submit(client, "AE_ENGINEER", "MA_SA", ("SA_R2.pdf", _pdf(f"Structural Analysis Summary - {sid}")))
    path = f"/sharepoint/sites/{sid}/upload"
    assert _inbox(client, "SCOPER", sid) == []
    response = client.post(path, headers=_headers("AE_ENGINEER"), files={"file": (f"{sid}_CD_REV1.pdf", _pdf(f"Site ID: {sid}"))})
    assert response.status_code == 200, response.text
    notices = _inbox(client, "SCOPER", sid)
    assert [n["ENTITY_TYPE"] for n in notices] == ["SITE_READY_FOR_SCOPING"]
    assert "Drone point cloud" in notices[0]["MESSAGE"]
    assert _inbox(client, "AE_ENGINEER", sid) == []


def test_conflicting_drawing_ids_and_dxf_title_block(intake):
    client, db, _, store = intake
    sid = "TXZZ1004"
    _create_manually(client, sid)
    submission = _submit(client, "AE_ENGINEER", "CD", ("TXZZ1111_CD_REV3.dxf", _dxf(sid, "Drawing")))
    assert submission["review"] == "CONFIRM_SITE" and not store.list_files(sid)
    assert _resolve(client, "AE_ENGINEER", submission, site_id="TXZZ1111").status_code == 400
    response = _resolve(client, "AE_ENGINEER", submission, site_id=sid)
    assert response.json()["status"] == "FILED"
    assert db.get("CORE.DOCUMENT", SITE_ID=sid)["FILE_NAME"] == "TXZZ1004_CD_REV3.dxf"
    replacement = _submit(client, "AE_ENGINEER", "CD", ("TXZZ1004_CD_REV3.dxf", _dxf(sid, "Modified")))
    assert replacement["review"] == "REUPLOAD"
    assert len(store.list_files(sid)) == 1


def _dxf(site_id, subtitle):
    doc = ezdxf.new()
    doc.modelspace().add_text(f"Site ID: {site_id}")
    doc.modelspace().add_text(subtitle)
    text = StringIO()
    doc.write(text)
    return text.getvalue().encode()


def test_review_permissions_and_mixed_drone_sites(intake):
    client, db, _, store = intake
    sid = "TXZZ1005"
    _create_manually(client, sid)
    response = client.post("/site-intake", headers=_headers("AE_ENGINEER"), data={"kind": "RFDS"},
                           files={"files": ("rfds.xlsx", _rfds(sid))})
    assert response.status_code == 403
    survey = _submit(client, "ADMIN", "DRONE", ("survey.json", f'{{"site_id":"{sid}"}}'.encode()),
                     ("TXZZ1111_orbit.mp4", b"video"))
    assert survey["review"] == "REUPLOAD" and not store.list_files(sid)
    doc = _submit(client, "AE_ENGINEER", "CD", ("untitled.pdf", _pdf("Drawing without a site ID")))
    assert doc["review"] == "CONFIRM_SITE"
    assert client.get("/site-intake", headers=_headers("RF_ENGINEER")).json() == []
    assert _resolve(client, "RF_ENGINEER", doc, site_id=sid).status_code == 404
    assert _resolve(client, "ADMIN", doc, site_id=sid).json()["status"] == "FILED"
    assert db.get("CORE.DOCUMENT", SITE_ID=sid)["DOC_TYPE"] == "CD"


def test_scoper_can_review_site_documents_and_raise_rfis_without_uploading_files(intake):
    client, _, _, _ = intake
    sid = "TXZZ1009"
    _create_manually(client, sid)
    drawing = _pdf(f"Site ID: {sid}")
    _submit(client, "AE_ENGINEER", "CD", (f"{sid}_CD_REV1.pdf", drawing))
    scoper = _headers("SCOPER")
    documents = f"/sites/{sid}/documents"
    result = client.get(documents, headers=scoper)
    assert result.status_code == 200
    assert result.json()["upload_types"] == []
    doc_id = result.json()["documents"][0]["DOC_ID"]
    assert client.get(f"/documents/{doc_id}/download", headers=scoper).content == drawing

    assert client.get("/site-intake", headers=scoper).status_code == 403
    assert client.post("/site-intake", headers=scoper, data={"kind": "DRONE"},
                       files={"files": ("orbit.mp4", b"survey")}).status_code == 403
    for path in (f"{documents}/upload", f"{documents}/check-content"):
        assert client.post(path, headers=scoper, data={"doc_type": "CD"},
                           files={"file": (f"{sid}_CD_REV2.pdf", drawing)}).status_code == 403

    rfi = client.post("/rfis", headers=scoper, json={"site_id": sid, "to_party": "AE_ENGINEER",
                                                    "subject": "Confirm drawing note", "question": "Please verify the drawing note."})
    assert rfi.status_code == 200, rfi.text
    attachment_path = f"/rfis/{rfi.json()['RFI_ID']}/attachments"
    assert client.post(attachment_path, headers=scoper, files={"file": ("proof.pdf", drawing)}).status_code == 403
    assert client.post(attachment_path, headers=_headers("ADMIN"), files={"file": ("proof.pdf", drawing)}).status_code == 200


def test_partial_survey_can_resume_without_overwriting_files(intake, monkeypatch):
    client, db, _, store = intake
    sid = "TXZZ1006"
    _create_manually(client, sid)
    original = store.upload

    def interrupted(site_id, name, data, doc_type):
        if doc_type == "DRONE_VIDEO":
            raise OSError("Simulate interrupted upload")
        return original(site_id, name, data, doc_type)

    with monkeypatch.context() as failure:
        failure.setattr(store, "upload", interrupted)
        survey = _submit(client, "ADMIN", "DRONE", ("metadata.json", f'{{"site_id":"{sid}"}}'.encode()),
                         ("orbit.mp4", b"sample video"))
    assert survey["status"] == "RETRY"
    assert len(store.list_files(sid)) == 1
    attached = _resolve(client, "ADMIN", survey).json()
    assert attached["status"] == "FILED" and attached["filed_files"][0]["already_stored"]
    assert {d["DOC_TYPE"] for d in db.select("CORE.DOCUMENT", {"SITE_ID": sid})} == {"DRONE_META", "DRONE_VIDEO"}
