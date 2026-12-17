"""Crew directory management for the signed-in provider."""

from collections import defaultdict
from datetime import date
from pathlib import PureWindowsPath
from shutil import copyfileobj
from uuid import UUID, NAMESPACE_URL, uuid4, uuid5

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel, Field

from api.deps import check_site_scope, current_user, repo
from api.routers import scheduling
from scopeiq.common.errors import NotFound, ValidationError
from scopeiq.db.repository import now_iso
from scopeiq.services import crew_directory as directory

router = APIRouter(prefix="/crew-directory", tags=["crew directory"])


class MemberIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    roles: list[str] = Field(min_length=1, max_length=len(directory.ROLES))
    active: bool = True


class ImportIn(BaseModel):
    site_id: str = Field(min_length=1, max_length=80)
    document_id: UUID
    expires_on: date | None = None
    non_expiring: bool = False


class CertificateExpiryIn(BaseModel):
    expires_on: date | None
    non_expiring: bool


def _owner(user: dict = Depends(current_user)) -> str:
    return directory.provider_for(user)


def _certificate(row: dict) -> dict:
    return {"id": row["CERTIFICATE_ID"], "name": row["NAME"], "expires_on": row["EXPIRES_ON"],
            "non_expiring": row["NON_EXPIRING"], "url": f"/crew-directory/certificates/{row['CERTIFICATE_ID']}"}


def _member(row: dict, certificates: list[dict]) -> dict:
    return {"id": row["CREW_ID"], "name": row["NAME"], "roles": row["ROLES"], "active": row["ACTIVE"],
            "certificates": certificates}


def _values(body: MemberIn) -> dict:
    name = " ".join(body.name.split())
    roles = set(body.roles)
    if not name or roles.difference(directory.ROLES):
        raise ValidationError("Enter a name and choose the crew member's work roles.")
    return {"NAME": name, "ROLES": [role for role in directory.ROLES if role in roles], "ACTIVE": body.active}


@router.get("")
def list_members(provider: str = Depends(_owner)):
    repository = repo()
    certificates = defaultdict(list)
    for row in repository.select(directory.CERTIFICATES, {"PROVIDER": provider}, order_by="CREATED_AT DESC"):
        certificates[row["CREW_ID"]].append(_certificate(row))
    members = repository.select(directory.MEMBERS, {"PROVIDER": provider}, order_by="NAME, CREW_ID")
    return {"roles": directory.ROLES, "members": [_member(row, certificates[row["CREW_ID"]]) for row in members]}


@router.post("", status_code=201)
def add_member(body: MemberIn, provider: str = Depends(_owner)):
    row = {**_values(body), "PROVIDER": provider, "CREW_ID": f"CREW-{uuid4().hex[:12].upper()}"}
    repo().insert(directory.MEMBERS, [row])
    return _member(row, [])


@router.patch("/members/{crew_id}")
def update_member(crew_id: str, body: MemberIn, provider: str = Depends(_owner)):
    repository = repo()
    directory.member_for(repository, provider, crew_id)
    repository.update(directory.MEMBERS, _values(body), {"PROVIDER": provider, "CREW_ID": crew_id})
    return {"id": crew_id}


def _expiry_values(expires_on: date | None, non_expiring: bool) -> dict:
    if expires_on and non_expiring:
        raise ValidationError("Choose an expiry date or mark the certificate as non-expiring.")
    return {"EXPIRES_ON": expires_on.isoformat() if expires_on else None, "NON_EXPIRING": non_expiring}


def _save_certificate(provider, crew_id, stream, filename, name, expires_on, non_expiring, certificate_id):
    repository = repo()
    directory.member_for(repository, provider, crew_id)
    expiry_values = _expiry_values(expires_on, non_expiring)
    if not filename or not name.strip():
        raise ValidationError("Enter a certificate name and choose a named file.")
    existing = repository.select(directory.CERTIFICATES, {"CERTIFICATE_ID": certificate_id, "PROVIDER": provider})
    if existing:
        return _certificate(existing[0])
    row = {"CERTIFICATE_ID": certificate_id, "PROVIDER": provider, "CREW_ID": crew_id, "NAME": name.strip(),
           "FILENAME": filename, **expiry_values, "CREATED_AT": now_iso()}
    path = directory.certificate_path(certificate_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as output:
        try:
            copyfileobj(stream, output)
            output.flush()
            repository.insert(directory.CERTIFICATES, [row])
        except Exception:
            output.close()
            path.unlink(missing_ok=True)
            raise
    return _certificate(row)


@router.post("/members/{crew_id}/certificates", status_code=201)
def upload_certificate(crew_id: str, file: UploadFile = File(...), name: str = Form(..., max_length=160),
                       expires_on: date | None = Form(None), non_expiring: bool = Form(False),
                       provider: str = Depends(_owner)):
    scheduling._validate_scheduling_document_size(file)
    filename = PureWindowsPath(file.filename or "").name
    return _save_certificate(provider, crew_id, file.file, filename, name, expires_on, non_expiring, uuid4().hex)


@router.get("/certificates/{certificate_id}")
def download_certificate(certificate_id: UUID, inline: bool = False, provider: str = Depends(_owner)):
    row = repo().get(directory.CERTIFICATES, CERTIFICATE_ID=certificate_id.hex, PROVIDER=provider)
    return scheduling._certificate_file(directory.certificate_file(certificate_id.hex), row["FILENAME"], inline)


@router.patch("/certificates/{certificate_id}/expiry")
def update_certificate_expiry(certificate_id: UUID, body: CertificateExpiryIn, provider: str = Depends(_owner)):
    repository = repo()
    scope = {"CERTIFICATE_ID": certificate_id.hex, "PROVIDER": provider}
    row = repository.get(directory.CERTIFICATES, **scope)
    values = _expiry_values(body.expires_on, body.non_expiring)
    repository.update(directory.CERTIFICATES, values, scope)
    return _certificate(row | values)


def _site_sources(user: dict, site_id: str) -> list[dict]:
    directory.provider_for(user)
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    repository = repo()
    handoff = scheduling._crew_handoff(site, scheduling._handoff_events(repository, sid))
    crew = scheduling._active_crew_plan(scheduling._latest_scheduling_record(repository, sid, "CREW_PLAN"), handoff)
    members = crew.get("members") if crew.get("finalized") else (handoff.get("roster") or {}).get("members")
    uploads = defaultdict(list)
    for document in scheduling._shared_certificate_uploads(repository, site):
        uploads[document["crew_member_id"]].append({**document, "source": "certificate"})
    return [{"name": member["name"], "role": member["role"], "documents": [
        *({**document, "source": "roster"} for document in member.get("documents", [])),
        *uploads.get(member.get("id"), []),
    ]} for member in members or []]


@router.get("/source-sites/{site_id}")
def source_site(site_id: str, user: dict = Depends(current_user)):
    return [{**member, "documents": [{"id": doc["document_id"], "name": doc["name"]} for doc in member["documents"]]}
            for member in _site_sources(user, site_id)]


@router.post("/members/{crew_id}/import-certificate", status_code=201)
@scheduling._serialize_handoff
def import_certificate(crew_id: str, body: ImportIn, user: dict = Depends(current_user)):
    provider = directory.provider_for(user)
    sid = body.site_id.strip().upper()
    sources = _site_sources(user, sid)
    document = next((doc for member in sources for doc in member["documents"] if doc["document_id"] == body.document_id.hex), None)
    if document is None:
        raise NotFound("Submitted crew certificate not found on this site.")
    if document["source"] == "roster":
        response = scheduling.download_crew_roster_document(sid, body.document_id, user=user)
    else:
        response = scheduling.download_permit(sid, body.document_id, user=user)
    certificate_id = uuid5(NAMESPACE_URL, f"scopeiq:{crew_id}:{sid}:{body.document_id}:{body.expires_on}:{body.non_expiring}").hex
    with open(response.path, "rb") as stream:
        return _save_certificate(provider, crew_id, stream, response.filename, document["name"], body.expires_on,
                                 body.non_expiring, certificate_id)
