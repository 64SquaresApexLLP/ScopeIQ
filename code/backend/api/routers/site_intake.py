"""Role-based document intake before a site has been selected or created."""
from __future__ import annotations

import shutil
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, UploadFile
from pydantic import BaseModel, ValidationError as ModelError

from api.deps import check_site_scope, repo, require
from api.routers.sharepoint import SiteIn, create_site, sync_site_documents_to_db
from scopeiq.common.audit import AuditTrail
from scopeiq.common.context import bind
from scopeiq.common.errors import Conflict, DataAccessError, NotFound, PermissionDenied, ValidationError
from scopeiq.common.logging import get_logger
from scopeiq.db.repository import now_iso
from scopeiq.extract.registry import parse_revision
from scopeiq.integrations.sharepoint import get_store, validate_site_id
from scopeiq.services.document_handoff import notify_ae_site_created, notify_scoper_if_ready
from scopeiq.services.intake_files import file_package, stage_files
from scopeiq.services.intake_queue import IntakeQueue

router = APIRouter(prefix="/site-intake", tags=["site intake"])
log = get_logger(__name__)
IntakeKind = Literal["RFDS", "CD", "MA_SA", "DRONE"]
ROLE_KINDS = {"RF_ENGINEER": {"RFDS"}, "AE_ENGINEER": {"CD", "MA_SA"}, "SCOPER": {"DRONE"}}
intake_user = require(*ROLE_KINDS)


class ReviewIn(BaseModel):
    site_id: str | None = None
    site_fields: dict[str, str | float | None] | None = None


def _check_kind(user: dict, kind: str) -> None:
    if user["role"] != "ADMIN" and kind not in ROLE_KINDS[user["role"]]:
        raise PermissionDenied("Your role cannot submit or review this upload type.")


def _state(item: dict, status: str, message: str, *, review: str | None = None, errors: dict | None = None) -> None:
    item.update(status=status, message=message, review=review, field_errors=errors or {}, updated_at=now_iso())


def _view(item: dict) -> dict:
    public = {key: value for key, value in item.items() if key not in {"files", "owner_role", "revision", "confirmed_site"}}
    return {**public, "files": [f["name"] for f in item["files"]]}


def _select_site(item: dict, review: ReviewIn | None) -> str | None:
    content, names = item["document_ids"], item["filename_ids"]
    trusted = content[0] if len(content) == 1 else None
    confirmed = validate_site_id(review.site_id) if review and review.site_id is not None else item["confirmed_site"]
    if len(content) > 1 or len(names) > 1 or (item["kind"] == "DRONE" and trusted and names and names != content):
        _state(item, "NEEDS_REVIEW", "This upload references multiple sites. Correct the source files and upload them again.", review="REUPLOAD")
        return None
    if confirmed:
        if (trusted and trusted != confirmed) or (not trusted and names and names != [confirmed]):
            raise ValidationError("The confirmed site must match the site ID in the document or its filename. Correct the file if that ID is wrong.")
        item["confirmed_site"] = confirmed
        return confirmed
    if not trusted:
        _state(item, "NEEDS_REVIEW", "Confirm the site ID. ScopeIQ did not find a clear site ID inside the upload.", review="CONFIRM_SITE")
        return None
    if names and names != content:
        _state(item, "NEEDS_REVIEW", "The filename and document disagree. Confirm the document’s ID to file it with a corrected name.", review="CONFIRM_SITE")
        return None
    return trusted


def _site_input(item: dict, review: ReviewIn | None) -> SiteIn | None:
    updates = review.site_fields if review and review.site_fields else {}
    allowed = SiteIn.model_fields.keys() - {"site_id", "stream"}
    if updates.keys() - allowed:
        raise ValidationError("The review includes an unsupported site field.")
    item["site_fields"].update({k: v.strip() if isinstance(v, str) else v for k, v in updates.items()})
    try:
        return SiteIn.model_validate({**item["site_fields"], "site_id": item["site_id"]})
    except ModelError as exc:
        fields = {str(error["loc"][0]): error["msg"] for error in exc.errors()}
        _state(item, "NEEDS_REVIEW", "Complete the required site details from the RFDS.", review="SITE_FIELDS", errors=fields)
        return None


def _advance(item: dict, staging, user: dict, review: ReviewIn | None) -> None:
    site_id = _select_site(item, review)
    if site_id is None:
        return
    item["site_id"] = site_id
    with bind(site_id=site_id):
        existing = repo().select("CORE.SITE", {"SITE_ID": site_id}, limit=1)
        if existing:
            check_site_scope(user, site_id)
        elif item["kind"] == "RFDS":
            body = _site_input(item, review)
            if body is None:
                return
            try:
                create_site(body, user=user)
                item["created_site"] = True
            except (Conflict, DataAccessError):
                if not repo().select("CORE.SITE", {"SITE_ID": site_id}, limit=1):
                    raise
                check_site_scope(user, site_id)
        else:
            _state(item, "WAITING_FOR_SITE", f"Files are held until site {site_id} is created.")
            return
        try:
            filed = file_package(item, staging, get_store())
        except Conflict as exc:
            _state(item, "NEEDS_REVIEW", exc.message, review="REUPLOAD")
            return
        r = repo()
        registered = sync_site_documents_to_db(site_id, r)
        hashes = {row["file_hash"] for row in registered}
        if any(file["sha256"] not in hashes for file in filed):
            raise RuntimeError("One or more filed documents could not be registered")
        if item["created_site"]:
            notify_ae_site_created(r, site_id)
        notify_scoper_if_ready(r, site_id, registered)
        item["filed_files"] = [{"name": f["name"], "folder": f["folder"], "already_stored": f["already_stored"]} for f in filed]
        AuditTrail.record(entity_type="SITE_INTAKE", entity_id=item["id"], action="FILE", site_id=site_id, source="api",
                          after={"kind": item["kind"], "uploaded_by": item["owner_id"], "files": item["filed_files"]})
        _state(item, "FILED", f"Site {site_id} created and RFDS filed." if item["created_site"] else f"Filed under site {site_id}.")


def _process(queue: IntakeQueue, intake_id: str, user: dict | None, review: ReviewIn | None = None) -> dict:
    staging = queue.staging(intake_id)
    with queue.database(write=True) as db:
        item = queue.get(db, intake_id)
        if item is None or (user and user["role"] != "ADMIN" and user["sub"] != item["owner_id"]):
            raise NotFound("Site intake upload not found.")
        if user:
            _check_kind(user, item["kind"])
        if item["status"] in {"FILED", "DISCARDED"} or (user is None and item["status"] != "WAITING_FOR_SITE"):
            return item
        actor = user or {"sub": item["owner_id"], "role": item["owner_role"]}
        if review and item["review"] == "REUPLOAD":
            raise ValidationError("This submission needs corrected files. Upload them as a new submission.")
        if review and review.site_fields and item["kind"] != "RFDS":
            raise ValidationError("Site details can be entered only for an RFDS submission.")
        with bind(user_id=actor["sub"], role=actor["role"]):
            try:
                _advance(item, staging, actor, review)
            except (ValidationError, PermissionDenied):
                raise
            except Exception:
                log.exception("Site intake %s could not finish filing", intake_id)
                _state(item, "RETRY", "ScopeIQ could not finish filing. Your files are saved here. Retry this upload.")
        queue.save(db, item)
    if item["status"] == "FILED":
        shutil.rmtree(staging, ignore_errors=True)
    return item


def retry_waiting_for_site(site_id: str) -> None:
    """Run after RFDS or manual creation. Intake failures do not interrupt site creation."""
    try:
        queue = IntakeQueue()
        for intake_id in queue.waiting(site_id):
            try:
                _process(queue, intake_id, None)
            except Exception:
                log.exception("Could not retry queued intake %s", intake_id)
    except Exception:
        log.exception("Could not read the intake queue for %s", site_id)


@router.get("")
def recent_intakes(background: BackgroundTasks, user: dict = Depends(intake_user)):
    queue = IntakeQueue()
    items = queue.recent(None if user["role"] == "ADMIN" else user["sub"])
    waiting = {item["site_id"] for item in items if item["status"] == "WAITING_FOR_SITE"}
    if waiting:
        for site in repo().select("CORE.SITE", {"SITE_ID": sorted(waiting)}):
            background.add_task(retry_waiting_for_site, site["SITE_ID"])
    return [_view(item) for item in items]


@router.post("")
def submit_intake(background: BackgroundTasks, kind: IntakeKind = Form(...), files: list[UploadFile] = File(...),
                  user: dict = Depends(intake_user)):
    _check_kind(user, kind)
    queue = IntakeQueue()
    intake_id = uuid4().hex
    staging = queue.staging(intake_id)
    try:
        entries, document_ids, filename_ids, fields = stage_files(staging, kind, files)
        revision, _ = parse_revision(f"file_{fields.pop('revision', '')}.pdf")
        now = now_iso()
        item = dict(id=intake_id, owner_id=user["sub"], owner_role=user["role"], kind=kind, files=entries,
                    document_ids=document_ids, filename_ids=filename_ids, revision=revision, site_fields=fields,
                    site_id=None, confirmed_site=None, created_site=False, status="RETRY", review=None,
                    message="Files received. Retry to finish filing.", field_errors={}, created_at=now, updated_at=now, filed_files=[])
        with queue.database(write=True) as db:
            queue.save(db, item)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    item = _process(queue, intake_id, user)
    if item["created_site"]:
        background.add_task(retry_waiting_for_site, item["site_id"])
    return _view(item)


@router.post("/{intake_id}/resolve")
def resolve_intake(intake_id: UUID, review: ReviewIn, background: BackgroundTasks, user: dict = Depends(intake_user)):
    item = _process(IntakeQueue(), intake_id.hex, user, review)
    if item["created_site"]:
        background.add_task(retry_waiting_for_site, item["site_id"])
    return _view(item)


@router.delete("/{intake_id}")
def discard_intake(intake_id: UUID, user: dict = Depends(intake_user)):
    queue = IntakeQueue()
    with queue.database(write=True) as db:
        item = queue.get(db, intake_id.hex)
        if item is None or (user["role"] != "ADMIN" and user["sub"] != item["owner_id"]):
            raise NotFound("Site intake upload not found.")
        _check_kind(user, item["kind"])
        if item["status"] == "FILED":
            raise Conflict("This submission is already filed. Manage its documents from the site.")
        _state(item, "DISCARDED", "Removed from the intake queue.")
        queue.save(db, item)
    shutil.rmtree(queue.staging(intake_id.hex), ignore_errors=True)
    return _view(item)
