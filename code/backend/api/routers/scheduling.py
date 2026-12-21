"""Construction scheduling summary & persona request workflow (isolated from core pipeline)."""
from collections import Counter
from datetime import date, timedelta
from functools import wraps
import json
from math import ceil
from pathlib import Path, PureWindowsPath
from shutil import copyfileobj
from threading import RLock
from typing import Annotated, Literal
import uuid

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StrictBool, ValidationError as ModelValidationError

from api.deps import check_site_scope, current_user, ref as reference, repo, require, site_scope
from scopeiq.common.audit import AuditTrail
from scopeiq.common.errors import Conflict, DataAccessError, NotFound, PermissionDenied, ValidationError
from scopeiq.config import get_settings
from scopeiq.db.repository import Repository, now_iso
from scopeiq.services import bom_revisions, crew_directory, site_weather, weather_risk

router = APIRouter(prefix="/scheduling", tags=["scheduling"])

ALLOWED_ROLES = {"ADMIN", "SCOPER", "CX_SP", "AE_ENGINEER", "EHS", "RF_ENGINEER", "PROJECT_MANAGER"}
ROLE_LABELS = {
    "ADMIN": "Admin",
    "CX_SP": "CX Service Provider",
    "EHS": "EH&S Manager",
    "AE_ENGINEER": "A&E Engineer",
    "RF_ENGINEER": "RF Engineer",
    "SCOPER": "Scoper",
    "PROJECT_MANAGER": "Project Manager",
}
INTAKE_KEYS = ("MATERIAL_MOS", "CREW_CAPACITY", "ACCESS_PERMITS")
QUALIFICATION_KEY = "CREW_QUALIFICATIONS"
CERTIFICATES_SENT = "CREW_CERTIFICATES_SENT"
DAILY_HOURS_ENTITY_TYPE = "SCHEDULING_DAILY_HOURS"
WEATHER_HOLD_APPROVED = "WEATHER_HOLD_APPROVED"
PERMIT_DOCUMENTS_KEY = "SITE_PERMIT_DOCUMENTS"
CRANE_CREW_ROLES = {"Crane operator", "Signal persons", "Spotter"}
REGULAR_WORKDAY_HOURS = 8
OVERTIME_RATE_MULTIPLIER = 1.5
DailyRate = Annotated[int, Field(strict=True, ge=0, le=99_999_999)]
CrewCount = Annotated[int, Field(strict=True, ge=0, le=100)]
PlannedWorkdayHours = Annotated[float, Field(strict=True, ge=1, le=24, multiple_of=0.25)]
AccessMethod = Literal["CRANE", "CLIMB", "CLIMB_GIN_POLE", "MANLIFT", "STAIR_HOIST"]
ConversationParticipant = Literal["PROJECT_MANAGER", "SCOPER", "CX_SP"]
HANDOFF_ACTIONS = {"SCHEDULING_READY", "RATE_OFFER", "RATE_CHANGE_REQUEST", "RATE_CHANGE_DECLINED",
                   "RATE_ACCEPTED", "CREW_SUBMITTED", "CREW_RETURNED"}
PROVIDER_RATE_ACTIONS = ("RATE_OFFER", "RATE_CHANGE_DECLINED", "RATE_ACCEPTED", "CREW_RETURNED")
WORK_DATE_ACTIONS = {"WORK_DATES_PROPOSED", "WORK_DATES_CHANGES_REQUESTED", "WORK_DATES_APPROVED"}
_handoff_lock = RLock()


def _require_role(*roles: str):
    async def authorized(user: dict = Depends(current_user)) -> dict:
        if user["role"] not in roles:
            raise PermissionDenied("This scheduling action belongs to a different persona.")
        return user

    return authorized


def _serialize_handoff(handler):
    @wraps(handler)
    def locked(*args, **kwargs):
        with _handoff_lock:
            return handler(*args, **kwargs)
    return locked


class CrewMemberIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    role: str = Field(min_length=1, max_length=80)
    qualifications: str = Field(default="", max_length=400)
    directory_member_id: str | None = Field(default=None, max_length=40)
    directory_certificate_ids: list[uuid.UUID] | None = Field(default=None, max_length=50)


class WorkPhaseIn(BaseModel):
    activity: str = Field(max_length=300)
    start_time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end_time: str = Field(pattern=r"^(?:(?:[01][0-9]|2[0-3]):[0-5][0-9]|24:00)$")
    crew_indices: list[Annotated[int, Field(strict=True, ge=0)]] = Field(
        min_length=1, max_length=600, description="Zero-based positions in the submitted roster for this work plan."
    )


class WorkDayIn(BaseModel):
    activity: str = Field(max_length=300)
    crane: StrictBool = False
    role_counts: dict[str, Annotated[int, Field(strict=True, ge=0)]] = Field(default_factory=dict)
    phases: list[WorkPhaseIn] = Field(default_factory=list, max_length=50)


class WorkPlanIn(BaseModel):
    days: list[WorkDayIn] = Field(max_length=366)
    role_rates_cents: dict[str, DailyRate] = Field(default_factory=dict)
    crane_rate_cents: DailyRate | None = None
    planned_workday_hours: PlannedWorkdayHours | None = None


class CrewPlanIn(BaseModel):
    roster_version: str
    crew_version: str | None = None
    work_plan: WorkPlanIn
    finalized: StrictBool = False
    approval: Literal["CREW", "BUDGET", "BOTH"] | None = None


class VerifiedWindLimit(BaseModel):
    sustained_mph: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)
    gust_mph: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)
    source: str = Field(min_length=1, max_length=250)


class WeatherWindLimitsIn(BaseModel):
    crew_version: str
    revision: str | None = None
    limit: VerifiedWindLimit | None


class ScopeHandoffIn(BaseModel):
    estimated_work_days: Annotated[int, Field(strict=True, ge=1, le=366)] | None = None
    phase_days: dict[int, Annotated[int, Field(strict=True, ge=0, le=366)]] | None = None


class CrewPayTerms(BaseModel):
    workday_hours: Literal[8]
    overtime_premium_percent: Literal[50]


class RateOfferIn(BaseModel):
    revision: str
    access_method: AccessMethod | None = None
    role_counts: dict[str, CrewCount]
    role_rates_cents: dict[str, DailyRate]
    crane_rate_cents: DailyRate | None = None
    work_days: list[WorkDayIn] | None = Field(default=None, max_length=366)
    planned_workday_hours: PlannedWorkdayHours | None = None
    crew_pay_terms: CrewPayTerms | None = None
    note: str = Field(default="", max_length=500)


class RateChangeIn(BaseModel):
    revision: str
    role_rates_cents: dict[str, DailyRate]
    reason: str = Field(min_length=1, max_length=500)
    crane_rate_cents: DailyRate | None = None
    crew_change_requested: StrictBool = False


class HandoffReasonIn(BaseModel):
    revision: str
    reason: str = Field(min_length=1, max_length=500)


class RateAcceptanceIn(BaseModel):
    offer_id: str


class OfferedBudgetApprovalIn(BaseModel):
    offer_id: str


class CrewSubmissionIn(BaseModel):
    revision: str
    members: list[CrewMemberIn] = Field(min_length=1, max_length=600)


class CrewSubmissionWithDocumentsIn(CrewSubmissionIn):
    file_member_indexes: list[Annotated[int, Field(strict=True, ge=0)]] = Field(min_length=1)


class WorkDateProposalIn(BaseModel):
    handoff_version: str
    start_date: date
    work_end_date: date | None = None
    note: str | None = Field(default=None, max_length=500)


class WorkDateReviewIn(BaseModel):
    proposal_id: str
    decision: Literal["APPROVED", "CHANGES_REQUESTED"]
    note: str | None = Field(default=None, max_length=500)


class ProjectMessageIn(BaseModel):
    message: str = Field(min_length=1, max_length=1000)
    to_role: ConversationParticipant | Literal["ADMIN"] | None = None
    reply_to_message_id: str | None = None


class QualificationIn(BaseModel):
    start_date: date | None = None
    work_end_date: date | None = None
    crew_version: str | None = None
    document_ids: list[uuid.UUID] | None = None
    qualifications: str = Field(min_length=1, max_length=400)
    valid_from: date | None = None
    valid_through: date | None = None
    non_expiring: StrictBool = False


class CertificateSubmissionIn(BaseModel):
    crew_version: str


class CertificateChangeIn(BaseModel):
    crew_version: str
    document_id: uuid.UUID
    action: Literal["CORRECT_CERTIFICATE", "REPLACE_MEMBER"]
    reason: str = Field(min_length=1, max_length=400)


class SubmissionReviewIn(BaseModel):
    handoff_version: str
    decision: Literal["APPROVED", "CHANGES_REQUESTED"]
    note: str | None = Field(default=None, max_length=500)


class InformationRequestIn(BaseModel):
    handoff_version: str
    to_role: Literal["CX_SP"] = "CX_SP"
    message: str = Field(min_length=1, max_length=500)


class InformationReplyIn(BaseModel):
    message: str = Field(min_length=1, max_length=1000)


def _scheduling_events(r: Repository, site_id: str, action: str, *, limit: int | None = None) -> list[dict]:
    return r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "SITE_ID": site_id, "ACTION": action},
                    order_by="EVENT_TS DESC", limit=limit)


def _latest_scheduling_record(r: Repository, site_id: str, action: str) -> dict:
    events = _scheduling_events(r, site_id, action, limit=1)
    return (events[0].get("AFTER_VALUE") or {}) if events else {}


def _scope_fields(site: dict) -> dict:
    return {"scope_run_id": site.get("LAST_RUN_ID"), "cx_sp": site.get("CX_SP")}


def _matches_scope(record: dict, site: dict, *, allow_legacy: bool = False) -> bool:
    return bool(record) and ((allow_legacy and "scope_run_id" not in record) or all(
        record.get(key) == value for key, value in _scope_fields(site).items()
    ))


def _handoff_events(r: Repository, sid: str) -> list[dict]:
    return r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "SITE_ID": sid},
                    order_by="EVENT_TS DESC")


def _offer_messages(events: list[dict]) -> list[dict]:
    messages = []
    pending_request_id = None
    for event in reversed(events):
        action = event["ACTION"]
        data = event["AFTER_VALUE"]
        reply_to_id = None
        if action == "RATE_CHANGE_REQUEST":
            message = data.get("reason")
            pending_request_id = event["AUDIT_ID"]
        elif action in ("RATE_CHANGE_DECLINED", "RATE_OFFER"):
            reply_to_id = pending_request_id
            pending_request_id = None
            message = data.get("reason") if action == "RATE_CHANGE_DECLINED" else data.get("note")
            if action == "RATE_OFFER" and reply_to_id and not message:
                message = "Sent a revised offer."
        else:
            continue
        if message:
            messages.append({"id": event["AUDIT_ID"], "action": action, "role": event["ACTOR_ROLE"],
                             "at": event["EVENT_TS"], "message": message, "reply_to_id": reply_to_id})
    return messages


def _crew_handoff(site: dict, events: list[dict]) -> dict:
    current = [event for event in events if event["ACTION"] in HANDOFF_ACTIONS
               and _matches_scope(event.get("AFTER_VALUE") or {}, site)]
    if not current:
        return {}
    scope = next((event for event in current if event["ACTION"] == "SCHEDULING_READY"), None)
    if not scope or "package" not in scope["AFTER_VALUE"]:
        return {}
    scope_id = scope["AUDIT_ID"]
    package = scope["AFTER_VALUE"]["package"]
    current = [event for event in current if event is scope or event["AFTER_VALUE"].get("scope_id") == scope_id]
    offers = [event for event in current if event["ACTION"] == "RATE_OFFER"]
    offer = offers[0] if offers else None
    rates_accepted = offer is not None and any(
        event["ACTION"] in ("RATE_ACCEPTED", "CREW_SUBMITTED") and event["AFTER_VALUE"].get("offer_id") == offer["AUDIT_ID"]
        for event in current
    )
    latest = current[0]
    roster = None
    if latest["ACTION"] == "CREW_SUBMITTED":
        roster = {**latest["AFTER_VALUE"], "submitted_at": latest["EVENT_TS"], "submitted_by": latest["ACTOR_USER_ID"]}
    return {"scope_id": scope_id, "revision": latest["AUDIT_ID"], "action": latest["ACTION"],
            "scope": {key: package[key] for key in ("tasks", "estimated_work_days", "access_method", "roles", "crane_roles")
                      if key in package},
            "offer": {**offer["AFTER_VALUE"], "id": offer["AUDIT_ID"], "is_revised": len(offers) > 1} if offer else None,
             "rates_accepted": rates_accepted,
            "rate_request": latest["AFTER_VALUE"] if latest["ACTION"] == "RATE_CHANGE_REQUEST" else None,
            "offer_messages": _offer_messages(current), "roster": roster}


def _active_crew_plan(crew: dict, handoff: dict) -> dict:
    if handoff and (not handoff["roster"] or crew.get("roster_version") != handoff["revision"]):
        return {}
    return crew


def _approved_budget(crew: dict, handoff: dict) -> dict | None:
    offer = handoff.get("offer")
    if not crew.get("budget_approved") or not offer or crew.get("offer_id") != offer["id"]:
        return None
    plan = crew["work_plan"]
    return {**plan, "days": [{key: value for key, value in day.items() if key != "phases"} for day in plan["days"]]}


def _active_provider_plan(plan: dict, handoff: dict) -> dict:
    if not handoff:
        return plan
    offer = handoff["offer"]
    if not offer or plan.get("offer_id") != offer["id"]:
        return {}
    if plan.get("roster_version") and (not handoff["roster"] or plan["roster_version"] != handoff["revision"]):
        return {}
    return plan


def _record_handoff(site: dict, action: str, payload: dict) -> dict:
    sid = site["SITE_ID"]
    event = AuditTrail.record(entity_type="SCHEDULING", entity_id=sid, action=action,
                              after={**_scope_fields(site), **payload}, site_id=sid, source="api")
    if not event:
        raise DataAccessError("The scheduling event could not be saved.")
    return event


def _public_handoff_event(event: dict) -> dict:
    data = event["AFTER_VALUE"] or {}
    fields = ("role_counts", "role_rates_cents", "crane_rate_cents", "note", "reason", "crew_change_requested",
              "members", "availability", "message", "start_date", "work_end_date", "review_note")
    if event["ACTION"] == "CXSP_PLAN":
        data = {**data, "availability": {key: data.get(key) for key in ("crew_date", "crane_date", "material_date", "mos_ready", "notes")}}
    work_plan = data.get("work_plan") or {}
    cost = (work_plan.get("costs") or {}).get("total_cents")
    return {"id": event["AUDIT_ID"], "action": event["ACTION"], "at": event["EVENT_TS"],
            "by": event["ACTOR_USER_ID"], "role": event["ACTOR_ROLE"],
            **{key: data[key] for key in fields if key in data},
            "budget_cents": cost if event["ACTION"] == "CREW_PLAN" else None,
            "estimated_budget_cents": cost if event["ACTION"] == "RATE_OFFER" else None,
            "planned_work_days": len(work_plan["days"]) if work_plan else None}


def _project_messages(events: list[dict], site: dict, role: str) -> list[dict]:
    messages = []
    for event in reversed(events):
        if event["ACTION"] != "PROJECT_MESSAGE":
            continue
        data = event["AFTER_VALUE"] or {}
        # Messages created before the recipient picker belong to the PM thread.
        participant = data.get("participant_role", "PROJECT_MANAGER")
        if role not in ("ADMIN", participant):
            continue
        if participant == "CX_SP" and data.get("cx_sp") != site.get("CX_SP"):
            continue
        messages.append({**_public_handoff_event(event), "participant_role": participant})
    if role != "ADMIN" and not any(message["role"] == "ADMIN" for message in messages):
        return []
    return messages


def _pending_admin_message(messages: list[dict]) -> str | None:
    return messages[-1]["id"] if messages and messages[-1]["role"] == "ADMIN" else None


def _require_handoff_revision(site: dict, revision: str, *actions: str) -> dict:
    handoff = _crew_handoff(site, _handoff_events(repo(), site["SITE_ID"]))
    if handoff.get("revision") != revision or handoff.get("action") not in actions:
        raise ValidationError("The crew handoff changed or this action is unavailable. Refresh Timeline and try again.")
    return handoff


def _next_workday(day: date) -> date:
    try:
        day += timedelta(days=1)
        while day.weekday() >= 5:
            day += timedelta(days=1)
    except OverflowError as exc:
        raise ValidationError("The work plan extends beyond the supported date range.") from exc
    return day


def _weather_hold_approvals(r: Repository, site_id: str | None = None) -> list[dict]:
    filters = {"ENTITY_TYPE": DAILY_HOURS_ENTITY_TYPE, "ACTION": WEATHER_HOLD_APPROVED}
    if site_id is not None:
        filters["SITE_ID"] = site_id
    return r.select("AUDIT.AUDIT_LOG", filters, order_by="EVENT_TS ASC")


def _apply_weather_holds(decision: dict, approvals: list[dict]) -> dict:
    version = decision.get("handoff_version")
    if not version or not decision.get("work_end_date") or not approvals:
        return decision
    end = date.fromisoformat(decision["work_end_date"])
    history = {}
    for approval in approvals:
        report = approval["AFTER_VALUE"]
        day = report["work_date"]
        if report["schedule_version"] != version or day in history:
            continue
        revised_end = _next_workday(end)
        history[day] = {
            "work_date": day, "note": report["weather_hold_note"],
            "previous_end_date": end.isoformat(), "work_end_date": revised_end.isoformat(),
            "approved_at": approval["EVENT_TS"], "approved_by": approval["ACTOR_USER_ID"],
        }
        end = revised_end
    if not history:
        return decision
    return {**decision, "work_end_date": end.isoformat(), "weather_hold_history": list(reversed(history.values()))}


def _saved_decision(r: Repository, site: dict) -> dict:
    sid = site["SITE_ID"]
    entries = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "SITE_ID": sid,
                                         "ACTION": ["ADMIN_DECISION", "WORK_DATES_APPROVED"]},
                       order_by="EVENT_TS DESC", limit=1)
    decision = (entries[0].get("AFTER_VALUE") or {}) if entries else {}
    if not _matches_scope(decision, site, allow_legacy=True):
        return {}
    if _crew_handoff(site, _handoff_events(r, sid)):
        version = _current_handoff(r, site)[2]
        if not version or decision.get("handoff_version") != version:
            return {}
    return _apply_weather_holds(decision, _weather_hold_approvals(r, sid)) if decision.get("handoff_version") else decision


def _qualification_start_date(r: Repository, site: dict, expected_date: str | None) -> str | None:
    start_date = _saved_decision(r, site).get("start_date")
    if expected_date is not None and expected_date != start_date:
        raise ValidationError("The work start date changed. Refresh Timeline before submitting crew qualifications.")
    return start_date


def _date_input(value: str | None, label: str) -> str | None:
    if not value or not str(value).strip():
        return None
    try:
        return date.fromisoformat(str(value).strip()).isoformat()
    except ValueError:
        raise ValidationError(f"Enter a valid {label} (YYYY-MM-DD).") from None


def _version(value) -> str:
    return uuid.uuid5(uuid.NAMESPACE_URL, json.dumps(value, sort_keys=True, ensure_ascii=False)).hex


def _notify_once(r: Repository, site_id: str, key: str, role: str | None, message: str, *,
                 entity_type: str = "SCHEDULING", user_id: str | None = None) -> None:
    notification_id = _version([site_id, key, user_id or role])
    where = {"NOTIFICATION_ID": notification_id}
    if r.select("WF.NOTIFICATION", where, limit=1):
        return
    try:
        r.insert("WF.NOTIFICATION", [{**where, "ROLE_CODE": role, "USER_ID": user_id, "SITE_ID": site_id,
                                      "ENTITY_TYPE": entity_type, "ENTITY_ID": key, "MESSAGE": message,
                                      "CREATED_AT": now_iso(), "READ_AT": None}])
    except DataAccessError:
        if not r.select("WF.NOTIFICATION", where, limit=1):
            raise


def _permit_directory(site_id: str) -> Path:
    return get_settings().path("paths.output_dir") / "sites" / site_id / "scheduling_permits"


def _conversation_document_directory(site_id: str) -> Path:
    return get_settings().path("paths.output_dir") / "sites" / site_id / "crew_conversation_documents"


def _crew_roster_document_directory(site_id: str) -> Path:
    return get_settings().path("paths.output_dir") / "sites" / site_id / "crew_roster_documents"


def _validate_scheduling_document_size(file: UploadFile) -> None:
    if not file.size:
        raise ValidationError("Uploaded document is empty.")
    max_mb = int(get_settings().get("sharepoint.max_upload_mb", 400))
    if file.size > max_mb * 1024 * 1024:
        raise ValidationError(f"Upload a document no larger than {max_mb} MB.")


def _handoff_version(plan: dict, crew: dict) -> str | None:
    if (plan.get("finalized") and crew.get("finalized") and crew.get("members")
            and plan.get("equipment_method") == crew.get("access_method") and plan.get("version") and crew.get("version")):
        return _version([plan["version"], crew["version"]])
    return None


def _current_handoff(r: Repository, site: dict) -> tuple[dict, dict, str | None]:
    sid = site["SITE_ID"]
    ready = _latest_scheduling_record(r, sid, "SCHEDULING_READY")
    handoff = _crew_handoff(site, _handoff_events(r, sid))
    plan = _active_provider_plan(_latest_scheduling_record(r, sid, "CXSP_PLAN"), handoff)
    crew = _active_crew_plan(_latest_scheduling_record(r, sid, "CREW_PLAN"), handoff)
    version = _handoff_version(plan, crew) if all(_matches_scope(item, site) for item in (ready, plan, crew)) else None
    return plan, crew, version


def _submission_review(site: dict, version: str | None, review: dict | None, decision: dict | None,
                       crew: dict | None = None) -> dict | None:
    if not version:
        return None
    if review and review.get("handoff_version") == version and _matches_scope(review, site):
        return review
    if (crew or {}).get("roster_version"):
        return {"decision": "APPROVED", "handoff_version": version}
    # Existing schedules already confirmed this exact submission when Admin saved the work dates.
    if decision and decision.get("handoff_version") == version and _matches_scope(decision, site, allow_legacy=True):
        return {"decision": "APPROVED", "handoff_version": version, "reviewed_at": decision.get("decided_at")}
    return None


def _notify_handoff(r: Repository, site: dict) -> None:
    sid = site["SITE_ID"]
    plan, crew, _ = _current_handoff(r, site)
    if not crew.get("finalized"):
        return
    counts = Counter(member["role"] for member in crew["members"])
    roster = ", ".join(f"{count} {role}" for role, count in counts.items())
    work_plan = crew.get("work_plan")
    work_summary = f" Work plan: {len(work_plan['days'])} working day(s)." if work_plan else ""
    next_step = "" if plan.get("finalized") else " Send availability to the Scoper from Timeline."
    _notify_once(r, sid, f"HANDOFF:{crew['version']}", "CX_SP",
                 f"Project Manager finalized the crew and budget for {sid}. Roster: {roster}.{work_summary}{next_step}")
    _notify_once(r, sid, f"VERIFY_CREW:{crew['version']}", "PROJECT_MANAGER",
                 f"The crew for {sid} is finalized. Review crew qualifications and request any missing evidence in Timeline.")


def _crew_evidence_ids(member: dict, permits: list[dict], review: dict | None = None) -> set[str]:
    uploads = [permit for permit in permits if permit.get("crew_member_id") == member["id"]]
    if review and "scope_run_id" not in review:
        # Older reviews covered only uploads for their saved start date.
        return {upload["document_id"] for upload in uploads
                if upload.get("start_date") == review.get("start_date") or upload.get("crew_version")}
    return {document["document_id"] for document in (*member.get("documents", []), *uploads)}


def _qualification_covers_window(review: dict, start_date: str | None, work_end_date: str | None) -> bool:
    valid_from = review.get("valid_from")
    valid_through = review.get("valid_through")
    return (not start_date or not valid_from or valid_from <= start_date) and (
        review.get("non_expiring") or bool(valid_through and valid_through >= (work_end_date or date.today().isoformat()))
    )


def _requested_qualification_members(request: dict, crew: dict, site: dict) -> set[str]:
    if not _matches_scope(request, site) or request.get("crew_version") != crew.get("version"):
        return set()
    assigned = {member["id"] for member in crew["members"]}
    # Requests created before member selection covered the entire roster.
    return assigned.intersection(request.get("crew_member_ids", assigned))


def _certificate_sent_dates(batches: list[dict], site: dict) -> dict[str, str]:
    sent_dates = {}
    for batch in batches:
        if _matches_scope(batch, site):
            for document_id in batch["document_ids"]:
                sent_dates.setdefault(document_id, batch["sent_at"])
    return sent_dates


def _certificate_batches(r: Repository, site: dict) -> list[dict]:
    return [{**event["AFTER_VALUE"], "sent_at": event["EVENT_TS"], "id": event["AUDIT_ID"]}
            for event in _scheduling_events(r, site["SITE_ID"], CERTIFICATES_SENT)]


def _certificate_requests(requests: list[dict], crew: dict, site: dict) -> list[dict]:
    return [request for request in requests if request.get("certificate_change") and _matches_scope(request, site)
            and request["certificate_change"].get("crew_version") == crew.get("version")]


def _read_certificate_requests(r: Repository, site: dict, crew: dict) -> list[dict]:
    requests = [{**event["AFTER_VALUE"], "requested_at": event["EVENT_TS"], "id": event["ENTITY_ID"]}
                for event in _scheduling_events(r, site["SITE_ID"], "INFORMATION_REQUEST")]
    return _certificate_requests(requests, crew, site)


def _certificate_feedback(requests: list[dict], member_id: str, permits: list[dict]) -> dict | None:
    member_requests = [request for request in requests if request["certificate_change"]["crew_member_id"] == member_id]
    if not member_requests:
        return None
    latest = member_requests[0]
    returned_ids = sorted({request["certificate_change"]["document_id"] for request in member_requests})
    if latest["certificate_change"]["action"] == "REPLACE_MEMBER":
        status = "REPLACEMENT_PROPOSED" if latest.get("replies") else "REPLACEMENT_REQUESTED"
    else:
        resubmitted = any(permit["crew_member_id"] == member_id and permit["document_id"] not in returned_ids
                          and (permit.get("sent_at") or "") > latest["requested_at"] for permit in permits)
        status = "RESUBMITTED" if resubmitted else "CORRECTION_REQUESTED"
    return {**latest, "status": status, "returned_document_ids": returned_ids}


def _certificate_upload_members(r: Repository, site: dict, crew: dict) -> set[str]:
    requested = _requested_qualification_members(_latest_request(r, site["SITE_ID"], QUALIFICATION_KEY), crew, site)
    actions = {}
    for request in _read_certificate_requests(r, site, crew):
        change = request["certificate_change"]
        actions.setdefault(change["crew_member_id"], change["action"])
    requested.update(member_id for member_id, action in actions.items() if action == "CORRECT_CERTIFICATE")
    requested.difference_update(member_id for member_id, action in actions.items() if action == "REPLACE_MEMBER")
    return requested


def _shared_certificate_uploads(r: Repository, site: dict) -> list[dict]:
    sent_dates = _certificate_sent_dates(_certificate_batches(r, site), site)
    uploads = [event["AFTER_VALUE"] for event in _scheduling_events(r, site["SITE_ID"], "PERMIT_UPLOAD")]
    return [{**document, "sent_at": sent_dates[document["document_id"]]} for document in uploads
            if _matches_scope(document, site) and document.get("document_id") in sent_dates]


def _work_dates_ready(plan: dict, crew: dict, version: str | None, review: dict | None) -> bool:
    return bool(version and plan.get("mos_ready") is True and plan.get("material_date") and plan.get("crew_date")
                and (plan.get("equipment_method") in (None, "CLIMB") or plan.get("crane_date"))
                and (not crew.get("roster_version") or plan.get("roster_version") == crew["roster_version"])
                and (review or {}).get("decision") == "APPROVED")


def _work_date_review(events: list[dict], site: dict, version: str | None) -> dict | None:
    if not version:
        return None
    statuses = {"WORK_DATES_PROPOSED": "PENDING", "WORK_DATES_CHANGES_REQUESTED": "CHANGES_REQUESTED",
                "WORK_DATES_APPROVED": "APPROVED"}
    for event in events:
        state = statuses.get(event["ACTION"])
        data = event.get("AFTER_VALUE") or {}
        if state and data.get("handoff_version") == version and _matches_scope(data, site):
            return {**data, "id": data.get("proposal_id") or event["AUDIT_ID"], "status": state,
                    "updated_at": event["EVENT_TS"]}
    return None


def _phase_peak(phases: list[dict]) -> int:
    events = []
    for phase in phases:
        for member in phase["crew_indices"]:
            events.append((phase["start_time"], 1, member))
            events.append((phase["end_time"], -1, member))

    active: Counter[int] = Counter()
    peak = 0
    # Release a crew member before assignments starting at the same time.
    for _, change, member in sorted(events):
        active[member] += change
        if not active[member]:
            del active[member]
        peak = max(peak, len(active))
    return peak


def _crew_summary(site: dict, suggested_method: str, saved: dict | None) -> dict:
    plan = saved if saved and _matches_scope(saved, site) else {}
    confirmed_method = plan.get("access_method")
    effective_method = confirmed_method or suggested_method
    spotter = plan.get("dedicated_spotter") if effective_method == "CRANE" else None
    raw_counts = plan.get("role_counts") if isinstance(plan.get("role_counts"), dict) else {}
    finalized = bool(plan.get("finalized"))
    work_plan = plan.get("work_plan")

    def _cnt(role_name: str, default: int) -> int:
        val = raw_counts.get(role_name)
        return max(0, int(val)) if isinstance(val, (int, float)) else default

    roles: list[dict] = [
        {"name": "Site Supervisor", "count": _cnt("Site Supervisor", 1), "status": None},
        {"name": "Tower Technicians/Riggers", "count": _cnt("Tower Technicians/Riggers", 2), "status": None},
        {"name": "Ground Technicians", "count": _cnt("Ground Technicians", 2), "status": None},
    ]
    core = sum(role["count"] for role in roles)
    crane_crew = None
    peak = None
    pending = None
    if effective_method == "CRANE":
        lift_roles = [
            {"name": "Crane operator", "count": _cnt("Crane operator", 1), "status": None},
            {"name": "Signal persons", "count": _cnt("Signal persons", 2), "status": None},
        ]
        crane_crew = core + sum(role["count"] for role in lift_roles)
        roles.extend(lift_roles)
        if spotter is None:
            roles.append({"name": "Spotter", "count": None, "status": "Pending"})
        elif spotter is False:
            roles.append({"name": "Spotter", "count": 0, "status": "Not required"})
        else:
            spotter_cnt = max(1, _cnt("Spotter", 1))
            roles.append({"name": "Spotter", "count": spotter_cnt, "status": None})

    total_headcount = sum((role["count"] or 0) for role in roles)
    if finalized:
        peak = total_headcount
    elif not confirmed_method:
        pending = "Confirm the access method to calculate the peak crew."
    elif confirmed_method == "CRANE":
        if spotter is None:
            pending = "Confirm whether the lift plan calls for a dedicated spotter."
        else:
            peak = total_headcount
    elif confirmed_method == "CLIMB":
        peak = core
    else:
        pending = "Confirm a staffing template for this access method."

    days = (work_plan or {}).get("days") or []
    if peak is not None and days and all("staffing" in day for day in days):
        peak = max(_phase_peak(day["phases"]) if day.get("phases") else sum(day["staffing"].values())
                   for day in days)

    return {"scope_run_id": site.get("LAST_RUN_ID"), "confirmed_access_method": confirmed_method, "dedicated_spotter": spotter,
            "lift_plan_reference": plan.get("lift_plan_reference"), "finalized": finalized,
            "crew_approved": finalized or bool(plan.get("crew_approved")),
            "members": plan.get("members") or [], "version": plan.get("version"),
            "crew_count_change": plan.get("crew_count_change"), "work_plan": work_plan,
            "planned_work_days": len(work_plan["days"]) if finalized and work_plan else None,
            "core_headcount": core, "crane_headcount_before_spotter": crane_crew, "peak_headcount": peak,
            "pending_reason": pending, "roles": roles}


def _compute_site_schedule(r, rf, site: dict, sent_requests: dict[str, dict], cxsp_plan: dict | None, permits: list[dict],
                           admin_decision: dict | None, crew_plan: dict | None = None,
                           cxsp_replies: list[dict] | None = None,
                           intake: dict | None = None, qualifications: list[dict] | None = None,
                           review: dict | None = None, offer: dict | None = None,
                           certificate_requests: list[dict] | None = None, *, show_availability: bool = True) -> dict:
    sid = site["SITE_ID"]
    run_id = site.get("LAST_RUN_ID")
    sent_requests = {key: request for key, request in sent_requests.items() if _matches_scope(request, site, allow_legacy=True)}
    structure = str(site.get("STRUCTURE_TYPE") or "")
    height = float(site.get("HEIGHT_FT") or 0)

    design = r.select("CORE.DESIGN_ITEM", {"SITE_ID": sid})
    bom = r.select("CORE.BOM_OUTPUT_LINE", {"SITE_ID": sid})
    analyses = r.select("CORE.ANALYSIS_RESULT", {"SITE_ID": sid})
    trunks = r.select("CORE.TRUNK_MEASURE", {"SITE_ID": sid})

    # Latest run slices when available
    if run_id:
        run_design = [x for x in design if x.get("RUN_ID") == run_id]
        if run_design:
            design = run_design
        run_analyses = [x for x in analyses if x.get("RUN_ID") == run_id]
        if run_analyses:
            analyses = run_analyses
        trunks = [x for x in trunks if x.get("RUN_ID") == run_id]

    new_dev = [d for d in design if str(d.get("ACTION") or "").lower() == "install" and d.get("KIND") in ("passive", "air", "radio")]
    rem_dev = [d for d in design if str(d.get("ACTION") or "").lower() == "remove"]
    has_aau = any(d.get("KIND") == "air" for d in new_dev)
    weight_per_dev = rf.cycle_param("default_device_weight_lb", 60)
    est_load_lb = len(new_dev) * weight_per_dev

    # Match site requirement rule
    matched_rule = None
    for rule in sorted(rf.rows("site_requirement_rules"), key=lambda x: int(x["PRIORITY"])):
        if rule["RULE_ID"] == "REQ-SA-FAIL":
            continue
        if rule["STRUCTURE_TYPE"] not in ("*", structure):
            continue
        if not (float(rule["MIN_HEIGHT_FT"]) <= height <= float(rule["MAX_HEIGHT_FT"])):
            continue
        if est_load_lb < float(rule.get("MIN_NEW_LOAD_LB") or 0):
            continue
        if rule.get("REQUIRES_AAU") == "Y" and not has_aau:
            continue
        if rule.get("REQUIRES_AAU") == "N" and has_aau:
            continue
        matched_rule = rule
        break

    sa = next((a for a in analyses if a.get("KIND") == "SA"), None)
    sa_fail = bool(sa and (sa.get("RESULT") == "FAIL" or (sa.get("CAPACITY_PCT") or 0) > 100))

    access_method = (matched_rule or {}).get("ACCESS_METHOD") or "CLIMB"
    proposed_crew = ({**_scope_fields(site), "access_method": offer["access_method"], "role_counts": offer["role_counts"],
                      "dedicated_spotter": bool(offer["role_counts"].get("Spotter"))} if offer else None)
    crew = _crew_summary(site, access_method, crew_plan or proposed_crew)
    planned_access_method = crew["confirmed_access_method"] or access_method
    rigging_class = (matched_rule or {}).get("RIGGING_CLASS") or "II"
    ehs_alert = (matched_rule or {}).get("EHS_ALERT") or ("Structure fails SA - structural mod required before loading" if sa_fail else None)

    trunk_count = max((int(t.get("TRUNK_COUNT") or 0) for t in trunks), default=0)
    schedule_rev, schedule_bom = bom_revisions.current(r, sid)
    if run_id and (schedule_rev or {}).get("RUN_ID") != run_id:
        schedule_bom = [b for b in schedule_bom if b.get("RUN_ID") == run_id]
    frames_sleds = sum(float(b.get("DESIGN_QTY") or 0) for b in schedule_bom if b.get("CATALOG_KEY") in ("FRAME", "SLED"))
    mrk = sum(float(b.get("DESIGN_QTY") or 0) for b in schedule_bom if b.get("CATALOG_KEY") == "MRK")

    fba_ready = site.get("WORKFLOW_STATE") == "FBA_APPROVED"

    tasks = [
        {"phase": 1, "title": "Pre-mobilisation & Rigging Plan (ANSI/TIA-322)", "owner": "CX_SP",
         "detail": f"Rigging Class {rigging_class}" + (" · Structural hold" if sa_fail else "")},
        {"phase": 2, "title": f"Site Mobilisation & Access ({planned_access_method})", "owner": "CX_SP",
         "detail": "Confirm equipment and crew availability."},
        {"phase": 3, "title": "Equipment Installs, Removals & Mount/Trunk Work", "owner": "CX_SP",
         "detail": f"{len(new_dev)} install(s), {len(rem_dev)} removal(s), {trunk_count} trunk(s), {frames_sleds:g} frame/sled, {mrk:g} MRK kit(s)"},
        {"phase": 4, "title": "Commissioning, Integration & Closeout", "owner": "CX_SP",
         "detail": "Confirm testing and closeout staffing."},
    ]

    # Keep the response fields used by older Timeline tabs.
    breakdown = dict.fromkeys(("base_days", "install_removal_days", "crane_days", "integration_days",
                               "weather_days", "weather_pct", "sa_hold_days"))
    phase_days = (None,) * len(tasks)
    cycle_days = crane_days = manlift_days = None
    duration_pending_reason = None
    if not schedule_bom or not any(not run_id or d.get("RUN_ID") == run_id for d in design):
        duration_pending_reason = "Generate the site design and BOM to estimate phase durations."
    else:
        p = rf.cycle_param
        rule = matched_rule or {}
        same_access = planned_access_method == access_method
        crane_days = 0
        manlift_days = 0
        if planned_access_method == "CRANE":
            crane_days = float(rule["CRANE_DAYS"] or 0) if same_access else None
        if planned_access_method == "MANLIFT":
            manlift_days = float(rule["MANLIFT_DAYS"] or 0) if same_access else None
        crane_duration = crane_days * p("crane_day") if crane_days is not None else None
        # The setup allowance covers both preparation and mobilisation.
        base_days = p("base_days")
        prep_days = round(base_days / 2, 2)
        mobilisation_days = None
        if crane_duration is not None and manlift_days is not None:
            mobilisation_days = round(base_days - prep_days + crane_duration + manlift_days, 2)
        else:
            duration_pending_reason = "A reference duration is needed for the selected access equipment."
        work_days = round(p("per_major_install") * len(new_dev) + p("per_major_removal") * len(rem_dev)
                          + p("per_trunk") * trunk_count + p("per_frame_or_sled") * frames_sleds
                          + p("per_mrk") * mrk, 2)
        integration_days = round(p("integration_days"), 2)
        phase_days = (prep_days, mobilisation_days, work_days, integration_days)
        weather_pct = p("weather_contingency_pct")
        hold_days = round(p("sa_fail_hold_days"), 2) if sa_fail else 0
        weather_days = None
        if mobilisation_days is not None:
            working_days = prep_days + mobilisation_days + work_days + integration_days
            weather_days = round(working_days * weather_pct / 100, 2)
            cycle_days = round(working_days + weather_days + hold_days, 2)
        breakdown.update(base_days=base_days, install_removal_days=work_days, crane_days=crane_duration,
                         integration_days=integration_days, weather_days=weather_days, weather_pct=weather_pct,
                         sa_hold_days=hold_days)

    requirements = [
        {"key": "MATERIAL_MOS", "label": "Material Availability & MOS Date", "responsible_role": "CX_SP",
         "responsible_label": ROLE_LABELS["CX_SP"], "description": "Confirm stock availability and expected Material On Site (MOS) / delivery dates before construction starts.",
         "requested": sent_requests.get("MATERIAL_MOS") or sent_requests.get("CFM_MOS") or sent_requests.get("GFM_READY")},
        {"key": "CREW_CAPACITY", "label": "CX SP Crew Availability & Crew Details", "responsible_role": "CX_SP",
         "responsible_label": ROLE_LABELS["CX_SP"],
         "description": f"Confirm crew availability and submit the roster for the planned Rigging Class {rigging_class} work.",
         "requested": sent_requests.get("CREW_CAPACITY")},
        {"key": "ACCESS_PERMITS", "label": f"Equipment Booking ({planned_access_method})", "responsible_role": "CX_SP",
         "responsible_label": ROLE_LABELS["CX_SP"],
         "description": "Confirm equipment availability for the planned access method, or confirm that no booking is needed for a climb.",
         "requested": sent_requests.get("ACCESS_PERMITS")},
    ]
    cxsp_plan = cxsp_plan if _matches_scope(cxsp_plan or {}, site, allow_legacy=True) else None
    admin_decision = admin_decision if _matches_scope(admin_decision or {}, site, allow_legacy=True) else None
    intake = intake if _matches_scope(intake or {}, site) else None
    if intake and "package" not in intake:
        for req in requirements:
            previous_request = req.get("requested") or {}
            if req["key"] in INTAKE_KEYS and (previous_request.get("at") or "") < intake["requested_at"]:
                req["requested"] = {"at": intake["requested_at"], "by": intake["requested_by"], "to_role": "CX_SP"}
    crew_record = crew_plan if _matches_scope(crew_plan or {}, site) else None
    handoff_version = _handoff_version(cxsp_plan or {}, crew_record or {}) if intake else None
    submission_review = _submission_review(site, handoff_version, review, admin_decision, crew_record)
    start_date = (admin_decision or {}).get("start_date")
    work_end_date = (admin_decision or {}).get("work_end_date")
    availability = cxsp_plan if show_availability and cxsp_plan and cxsp_plan.get("finalized") else {}
    equipment_method = availability.get("equipment_method")
    completed = {
        "MATERIAL_MOS": bool(availability.get("material_date") and availability.get("mos_ready")),
        "CREW_CAPACITY": bool(availability.get("crew_date") and crew["finalized"] and crew["members"]),
        "ACCESS_PERMITS": (
            "CLIMB" in (crew["confirmed_access_method"], equipment_method) if planned_access_method == "CLIMB"
            else bool(availability.get("crane_date") and equipment_method in (None, planned_access_method))
        ),
    }
    for requirement in requirements:
        requirement["complete"] = completed[requirement["key"]]
    permits = [permit for permit in permits if _matches_scope(permit, site)]
    if crew["finalized"]:
        reviews_by_member = {}
        for review in qualifications or []:
            if _matches_scope(review, site, allow_legacy=True):
                reviews_by_member.setdefault(review["crew_member_id"], review)
        for member in crew["members"]:
            feedback = _certificate_feedback(certificate_requests or [], member["id"], permits)
            returned = set()
            if feedback:
                member["certificate_feedback"] = feedback
                returned = set(feedback["returned_document_ids"])
                if feedback["status"] != "RESUBMITTED":
                    continue
            review = reviews_by_member.get(member["id"])
            if review and set(review["document_ids"]) == _crew_evidence_ids(member, permits, review) - returned:
                if _qualification_covers_window(review, start_date, work_end_date):
                    member["qualification"] = review
                elif start_date:
                    member["qualification_window_mismatch"] = True
    qualifications_complete = crew["finalized"] and bool(crew["members"]) and all(
        member.get("qualification") for member in crew["members"]
    )
    qualification_request = sent_requests.get(QUALIFICATION_KEY) or {}
    requested_members = _requested_qualification_members(qualification_request, crew, site) if crew["finalized"] else set()
    qualification_request = {**qualification_request, "crew_member_ids": sorted(requested_members)} if requested_members else None
    readiness = {
        "Start date and work end date": bool(start_date and work_end_date),
        "Final crew, work plan and budget": bool(handoff_version),
        "CX SP submission approved": (submission_review or {}).get("decision") == "APPROVED",
        "Current schedule confirmed": bool(handoff_version and (admin_decision or {}).get("handoff_version") == handoff_version),
        "Crew qualifications": qualifications_complete,
        "Final BOM approval": fba_ready,
        "Structural hold resolved": not sa_fail,
    }
    return {
        "site_id": sid,
        "site_name": site.get("SITE_NAME"),
        "market": site.get("MARKET"),
        "structure_type": structure or "-",
        "height_ft": height,
        "cx_sp": site.get("CX_SP"),
        "workflow_state": site.get("WORKFLOW_STATE"),
        "fba_ready": fba_ready,
        "has_bom": len(bom) > 0,
        "bom_lines_count": len(bom),
        "design_items_count": len(design),
        "new_devices": len(new_dev),
        "removed_devices": len(rem_dev),
        "estimated_load_lb": est_load_lb,
        "access_method": access_method,
        "crew": crew,
        "rigging_class": rigging_class,
        "sa_fail": sa_fail,
        "ehs_alert": ehs_alert,
        "rule_id": (matched_rule or {}).get("RULE_ID"),
        "rule_description": (matched_rule or {}).get("DESCRIPTION"),
        "cycle_days": cycle_days,
        "crane_days": crane_days,
        "manlift_days": manlift_days,
        "duration_breakdown": breakdown,
        "duration_pending_reason": duration_pending_reason,
        "tasks": [{**task, "duration_days": days} for task, days in zip(tasks, phase_days, strict=True)],
        "requirements": requirements,
        "cxsp_plan": cxsp_plan if show_availability else None,
        "scheduling_intake": intake,
        "handoff_version": handoff_version,
        "submission_review": submission_review,
        "qualification_request": qualification_request,
        "work_readiness_pending": [label for label, complete in readiness.items() if not complete],
        "permits": permits,
        "admin_decision": admin_decision,
        "cxsp_replies": cxsp_replies or [],
    }


def _planning_scope(schedule: dict, phase_days: dict[int, int] | None = None) -> dict:
    overrides = phase_days or {}
    pending_phases = {task["phase"] for task in schedule["tasks"] if task["duration_days"] is None}
    if overrides.keys() - pending_phases:
        raise Conflict("Phase durations changed. Refresh Timeline before sending the schedule.")
    tasks = [{"phase": task["phase"], "title": task["title"], "detail": task["detail"],
              "duration_days": overrides.get(task["phase"]) if task["duration_days"] is None else ceil(task["duration_days"])}
             for task in schedule["tasks"]]
    estimated_days = sum(task["duration_days"] for task in tasks) if all(
        task["duration_days"] is not None for task in tasks
    ) else None
    return {"roles": schedule["crew"]["roles"], "tasks": tasks, "estimated_work_days": estimated_days or None,
            "access_method": schedule["access_method"]}


@router.get("/sites")
def list_schedules(user: dict = Depends(require("ADMIN", "SCOPER", "CX_SP", "PROJECT_MANAGER"))):
    r = repo()
    rf = reference()
    scope = site_scope(user)
    sites = r.select("CORE.SITE", scope or None, order_by="SITE_ID")
    audits = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING"}, order_by="EVENT_TS DESC")
    req_by_site: dict[str, dict[str, dict]] = {}
    plan_by_site: dict[str, dict] = {}
    crew_by_site: dict[str, dict] = {}
    permits_by_site: dict[str, list[dict]] = {}
    certificate_batches_by_site: dict[str, list[dict]] = {}
    intake_by_site: dict[str, dict] = {}
    qualifications_by_site: dict[str, list[dict]] = {}
    submission_reviews: dict[str, dict] = {}
    information_by_site: dict[str, dict[str, dict]] = {}
    information_replies: dict[str, list[dict]] = {}
    conversation_documents: dict[str, list[dict]] = {}
    read_conversations = user["role"] in ("ADMIN", "CX_SP", "PROJECT_MANAGER")
    handoff_events: dict[str, list[dict]] = {}
    decision_by_site: dict[str, dict] = {}
    weather_approvals_by_site: dict[str, list[dict]] = {}
    for approval in _weather_hold_approvals(r):
        weather_approvals_by_site.setdefault(approval["SITE_ID"], []).append(approval)
    replies_by_site: dict[str, list[dict]] = {}
    for a in audits:
        sid = a.get("SITE_ID")
        act = a.get("ACTION")
        after = a.get("AFTER_VALUE") if isinstance(a.get("AFTER_VALUE"), dict) else {}
        if not sid:
            continue
        if (act in HANDOFF_ACTIONS or act in WORK_DATE_ACTIONS or act == "PROJECT_MESSAGE"
                or (act == "CREW_PLAN" and after.get("finalized"))
                or (act == "CXSP_PLAN" and after.get("finalized") and after.get("roster_version"))):
            handoff_events.setdefault(sid, []).append(a)
        if act == "CXSP_PLAN" and sid not in plan_by_site:
            plan_by_site[sid] = {**after, "submitted_by": a.get("ACTOR_USER_ID"), "submitted_at": a.get("EVENT_TS")}
        elif act == "CREW_PLAN":
            crew_by_site.setdefault(sid, after)
        elif act in ("ADMIN_DECISION", "WORK_DATES_APPROVED") and sid not in decision_by_site:
            decision_by_site[sid] = {**after, "decided_by": a.get("ACTOR_USER_ID"), "decided_at": a.get("EVENT_TS")}
        elif act == "SCHEDULING_READY":
            intake_by_site.setdefault(sid, {**after, "requested_by": a.get("ACTOR_USER_ID"), "requested_at": a.get("EVENT_TS")})
        elif act == "CREW_QUALIFICATION" and after.get("crew_member_id"):
            qualifications_by_site.setdefault(sid, []).append({**after, "verified_by": a.get("ACTOR_USER_ID"), "verified_at": a.get("EVENT_TS")})
        elif act == "SUBMISSION_REVIEW":
            submission_reviews.setdefault(sid, {**after, "reviewed_at": a.get("EVENT_TS")})
        elif act == "INFORMATION_REQUEST" and (read_conversations or after.get("certificate_change")):
            information_by_site.setdefault(sid, {}).setdefault(a["ENTITY_ID"], {**after, "id": a["ENTITY_ID"], "requested_at": a.get("EVENT_TS")})
        elif act == "INFORMATION_REPLY" and read_conversations:
            information_replies.setdefault(a["ENTITY_ID"], []).append({**after, "id": a["AUDIT_ID"], "replied_at": a.get("EVENT_TS")})
        elif act == "CONVERSATION_DOCUMENT_UPLOAD" and read_conversations:
            conversation_documents.setdefault(sid, []).append({**after, "uploaded_at": a.get("EVENT_TS")})
        elif act == "PERMIT_UPLOAD" and after.get("url") and after.get("crew_member_id"):
            public_fields = {key: value for key, value in after.items() if key != "storage_key"}
            permits_by_site.setdefault(sid, []).append({**public_fields, "uploaded_by": a.get("ACTOR_USER_ID"), "uploaded_at": a.get("EVENT_TS")})
        elif act == CERTIFICATES_SENT:
            certificate_batches_by_site.setdefault(sid, []).append({**after, "sent_at": a.get("EVENT_TS")})
        elif act == "CXSP_REPLY":
            replies_by_site.setdefault(sid, []).append({**after, "replied_by": a.get("ACTOR_USER_ID"), "replied_at": a.get("EVENT_TS")})
        elif act == "SCHEDULE_REQUEST":
            keys = after.get("keys") if isinstance(after.get("keys"), list) else ([after.get("key")] if after.get("key") else [])
            for key in keys:
                if key and key not in req_by_site.setdefault(sid, {}):
                    req_by_site[sid][key] = {
                        "by": a.get("ACTOR_USER_ID"),
                        "at": a.get("EVENT_TS"),
                        "to_role": after.get("to_role"),
                        "message": after.get("message"),
                        "start_date": after.get("start_date"),
                        "crew_version": after.get("crew_version"),
                        **{key: after[key] for key in ("scope_run_id", "cx_sp", "crew_member_ids", "requested_member_ids")
                           if key in after},
                    }
    schedules = []
    role = user["role"]
    for site in sites:
        sid = site["SITE_ID"]
        events = handoff_events.get(sid, [])
        handoff = _crew_handoff(site, events)
        crew_record = crew_by_site.get(sid, {})
        crew = _active_crew_plan(crew_record, handoff)
        plan = _active_provider_plan(plan_by_site.get(sid, {}), handoff) or None
        if role == "SCOPER" and plan and not plan.get("finalized"):
            plan = None
        decision = decision_by_site.get(sid)
        show_availability = True
        if handoff:
            version = _handoff_version(plan or {}, crew)
            if not version or (decision or {}).get("handoff_version") != version:
                decision = None
            if role == "PROJECT_MANAGER":
                show_availability = _work_date_review(events, site, version) is not None
        if decision and sid in weather_approvals_by_site:
            decision = _apply_weather_holds(decision, weather_approvals_by_site[sid])
        certificate_batches = certificate_batches_by_site.get(sid, [])
        sent_dates = _certificate_sent_dates(certificate_batches, site)
        permits = [{**permit, "sent_at": sent_dates.get(permit["document_id"])}
                   for permit in permits_by_site.get(sid, []) if _matches_scope(permit, site)]
        shared_permits = [permit for permit in permits if permit["sent_at"] is not None]
        certificate_requests = _certificate_requests(list(information_by_site.get(sid, {}).values()), crew, site)
        certificate_requests = [{**request, "replies": list(reversed(information_replies.get(request["id"], [])))}
                                for request in certificate_requests]
        schedule = _compute_site_schedule(r, rf, site, req_by_site.get(sid, {}), plan,
                                          shared_permits, decision, crew,
                                          replies_by_site.get(sid, []), intake_by_site.get(sid),
                                          qualifications_by_site.get(sid, []), submission_reviews.get(sid), handoff.get("offer"),
                                          certificate_requests, show_availability=show_availability)
        qualification_request = schedule["qualification_request"]
        if qualification_request:
            current_batch_documents = _certificate_sent_dates(
                [batch for batch in certificate_batches if batch.get("crew_version") == crew.get("version")], site,
            )
            received = {permit["crew_member_id"] for permit in shared_permits if permit["document_id"] in current_batch_documents}
            qualification_request["received_member_ids"] = sorted(received.intersection(qualification_request["crew_member_ids"]))
        version = schedule["handoff_version"]
        schedule["work_dates_ready"] = show_availability and _work_dates_ready(plan or {}, crew, version, schedule["submission_review"])
        date_review = _work_date_review(events, site, version)
        if (date_review or {}).get("status") == "APPROVED" and (decision or {}).get("weather_hold_history"):
            date_review["work_end_date"] = decision["work_end_date"]
        if role == "CX_SP":
            schedule["permits"] = permits
        schedule["work_date_review"] = date_review if role != "CX_SP" or (date_review or {}).get("status") == "APPROVED" else None
        if role == "SCOPER":
            schedule["crew_handoff"] = {"scope": handoff.get("scope"),
                                        "scope_preview": _planning_scope(schedule) if not handoff else None}
        else:
            approved_budget = _approved_budget(crew_record, handoff)
            if role == "CX_SP":
                handoff = {**handoff, "scope": None} if handoff.get("offer") else {}
            history = []
            if role == "ADMIN":
                history = [_public_handoff_event(event) for event in reversed(events)
                           if event["ACTION"] != "PROJECT_MESSAGE"]
            schedule["crew_handoff"] = {**handoff, "history": history, "approved_budget": approved_budget}
        messages = _project_messages(events, site, role)
        schedule["crew_handoff"]["messages"] = messages
        schedule["crew_handoff"]["reply_to_message_id"] = _pending_admin_message(messages) if role != "ADMIN" else None
        schedules.append(schedule)
    if read_conversations:
        for site, schedule in zip(sites, schedules, strict=True):
            conversations = []
            for request in information_by_site.get(site["SITE_ID"], {}).values():
                if (request.get("certificate_change") or not _matches_scope(request, site)
                        or (user["role"] == "CX_SP" and request["to_role"] != "CX_SP")):
                    continue
                replies = list(reversed(information_replies.get(request["id"], [])))
                conversations.append({**request, "reply": replies[-1] if replies else None, "replies": replies})
            schedule["information_requests"] = conversations
            schedule["conversation_documents"] = [
                {key: document[key] for key in ("document_id", "name", "url", "uploaded_at")}
                for document in conversation_documents.get(site["SITE_ID"], []) if _matches_scope(document, site)
            ]
    if user["role"] == "SCOPER":
        for schedule in schedules:
            schedule["permits"] = []
            schedule["crew"].pop("work_plan", None)
            for member in schedule["crew"]["members"]:
                member.pop("qualification", None)
                member.pop("qualification_window_mismatch", None)
                member.pop("certificate_feedback", None)
                member.pop("qualifications", None)
                member.pop("documents", None)
    elif user["role"] == "CX_SP":
        for schedule in schedules:
            if schedule["scheduling_intake"]:
                schedule["scheduling_intake"].pop("package", None)
            if not schedule["crew"]["finalized"]:
                schedule["crew"].pop("work_plan", None)
            schedule["cxsp_replies"] = [reply for reply in schedule["cxsp_replies"]
                                        if reply.get("cx_sp") == schedule["cx_sp"]]
            schedule["permits"] = [
                document for document in schedule["permits"] if document.get("cx_sp") == schedule.get("cx_sp")
            ]
    return schedules


def _weather_wind_limits(r: Repository, site: dict, crew: dict) -> tuple[dict, str | None]:
    if not crew.get("finalized") or not crew.get("version"):
        return {}, None
    rows = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "SITE_ID": site["SITE_ID"],
                                       "ACTION": "WEATHER_WIND_LIMITS"}, order_by="EVENT_TS DESC", limit=1)
    if not rows:
        return {}, None
    record = rows[0]["AFTER_VALUE"] or {}
    if not _matches_scope(record, site) or record.get("crew_version") != crew["version"]:
        return {}, None
    return record.get("limits") or {}, rows[0]["AUDIT_ID"]


@router.get("/sites/{site_id}/weather")
async def get_site_weather(site_id: str, user: dict = Depends(_require_role("ADMIN", "SCOPER", "CX_SP", "PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    weather = await site_weather.for_site(site)
    r = repo()
    _, crew, _ = _current_handoff(r, site)
    crew = crew if crew.get("finalized") and _matches_scope(crew, site) else {}
    if not weather["available"] and not crew:
        return weather
    limits, revision = _weather_wind_limits(r, site, crew)
    decision = _saved_decision(r, site) if crew else {}
    return {**weather, "review": {
        "days": weather_risk.assess(weather, decision, crew, limits),
        "crew_version": crew.get("version"), "limits_revision": revision,
        "activities": weather_risk.wind_activities(crew), "limits": limits,
    }}


@router.post("/sites/{site_id}/weather/wind-limits/{activity}")
@_serialize_handoff
def save_weather_wind_limit(site_id: str, activity: Literal["climb", "crane"], body: WeatherWindLimitsIn,
                            user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    _, crew, _ = _current_handoff(r, site)
    if (not crew.get("finalized") or not _matches_scope(crew, site)
            or crew.get("version") != body.crew_version or activity not in weather_risk.wind_activities(crew)):
        raise Conflict("The active work plan changed. Reload Timeline before recording a limit.")
    limits, revision = _weather_wind_limits(r, site, crew)
    limit = None
    if body.limit:
        source = body.limit.source.strip()
        if not source or (body.limit.sustained_mph is None and body.limit.gust_mph is None):
            raise ValidationError("Enter an approved wind limit and its equipment manual or safety plan reference.")
        limit = {**body.limit.model_dump(), "source": source}
    if limits.get(activity) == limit:
        return {"revision": revision}
    if body.revision != revision:
        raise Conflict("The verified wind limits changed. Reload Timeline before saving.")
    updated = {**limits}
    if limit is None:
        updated.pop(activity, None)
    else:
        updated[activity] = limit
    event = _record_handoff(site, "WEATHER_WIND_LIMITS", {"crew_version": body.crew_version, "limits": updated})
    return {"revision": event["AUDIT_ID"]}


@router.get("/sites/{site_id}/weather/history")
async def get_site_weather_history(site_id: str, work_date: date,
                                   user: dict = Depends(_require_role("ADMIN", "SCOPER", "CX_SP", "PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    return await site_weather.history_for_site(site, work_date)


@router.post("/sites/{site_id}/ready")
@_serialize_handoff
def initialize_scheduling_intake(site_id: str, body: ScopeHandoffIn, user: dict = Depends(_require_role("SCOPER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    if not site.get("CX_SP"):
        raise ValidationError("Assign a CX service provider before starting scheduling.")
    if not _crew_handoff(site, _handoff_events(r, sid)):
        schedule = _compute_site_schedule(r, reference(), site, {}, None, [], None)
        planning = _planning_scope(schedule, body.phase_days)
        work_days = planning["estimated_work_days"]
        if body.phase_days is None:
            work_days = body.estimated_work_days or work_days
        elif work_days is not None and body.estimated_work_days is not None and body.estimated_work_days != work_days:
            raise Conflict("The total working days changed. Refresh Timeline before sending the schedule.")
        if not work_days or work_days > 366:
            raise ValidationError("Enter the phase durations with a total of 1 to 366 working days before sending the schedule.")
        package = {**planning, "estimated_work_days": work_days, "crane_roles": _crew_summary(site, "CRANE", None)["roles"]}
        _record_handoff(site, "SCHEDULING_READY", {"package": package})
    handoff = _crew_handoff(site, _handoff_events(r, sid))
    _notify_once(r, sid, f"PM_SCOPE:{handoff['scope_id']}", "PROJECT_MANAGER",
                 f"Scoper sent the construction schedule phases and estimated working days for {sid}. "
                 "Prepare the work plan and estimated price in Timeline.")
    return {"status": "ready", "site_id": sid}


@router.post("/sites/{site_id}/rate-offer")
@_serialize_handoff
def send_rate_offer(site_id: str, body: RateOfferIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    handoff = _require_handoff_revision(site, body.revision, "SCHEDULING_READY", "RATE_OFFER", "RATE_CHANGE_REQUEST",
                                        "RATE_CHANGE_DECLINED", "RATE_ACCEPTED", "CREW_RETURNED")
    package = handoff["scope"]
    method = body.access_method or package["access_method"]
    uses_crane = method == "CRANE"
    role_template = _crew_summary(site, method, None)["roles"]
    allowed_roles = {item["name"] for item in role_template}
    counts = {role: count for role, count in body.role_counts.items() if count}
    if not counts or counts.keys() - allowed_roles or counts.keys() != body.role_rates_cents.keys():
        raise ValidationError("Enter a headcount and daily rate for every requested crew role.")
    if uses_crane != (body.crane_rate_cents is not None):
        raise ValidationError("Enter a daily crane rate when the site uses crane access.")
    if body.planned_workday_hours not in (None, REGULAR_WORKDAY_HOURS):
        raise ValidationError("Crew rate offers use an 8-hour workday. Report overtime in Daily Crew Hours.")
    work_plan = None
    if body.work_days is not None:
        draft = WorkPlanIn(days=body.work_days, role_rates_cents=body.role_rates_cents, crane_rate_cents=body.crane_rate_cents,
                           planned_workday_hours=REGULAR_WORKDAY_HOURS)
        work_plan = _price_work_plan(draft, counts, uses_crane=uses_crane, finalized=True)
    elif package.get("estimated_work_days") or body.planned_workday_hours is not None:
        raise ValidationError("Complete the day-by-day work plan and estimated price before sending the offer.")
    pay_terms = body.crew_pay_terms or CrewPayTerms(workday_hours=REGULAR_WORKDAY_HOURS, overtime_premium_percent=50)
    offer = _record_handoff(site, "RATE_OFFER", {
        **body.model_dump(exclude={"revision", "work_days", "planned_workday_hours", "crew_pay_terms"}),
        "role_counts": {role: counts.get(role, 0) for role in sorted(allowed_roles)},
        "scope_id": handoff["scope_id"], "access_method": method, "note": body.note.strip(),
        "work_plan": work_plan, "crew_pay_terms": pay_terms.model_dump(),
    })
    _notify_once(repo(), sid, f"RATE_OFFER:{offer['AUDIT_ID']}", "CX_SP",
                 f"Project Manager sent a crew rate offer for {sid}. Review the rates in Timeline.")
    return {"status": "sent"}


@router.post("/sites/{site_id}/accept-rates")
@_serialize_handoff
def accept_rates(site_id: str, body: RateAcceptanceIn, user: dict = Depends(_require_role("CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    handoff = _crew_handoff(site, _handoff_events(r, sid))
    offer = handoff.get("offer")
    if not offer or offer["id"] != body.offer_id or handoff["action"] not in PROVIDER_RATE_ACTIONS:
        raise ValidationError("The crew rate offer changed or is unavailable. Refresh Timeline and try again.")
    if not handoff["rates_accepted"]:
        _record_handoff(site, "RATE_ACCEPTED", {"scope_id": handoff["scope_id"], "offer_id": offer["id"]})
    _notify_once(r, sid, f"RATE_ACCEPTED:{offer['id']}", "PROJECT_MANAGER",
                 f"CX SP accepted the rates for {sid}. The crew roster is pending.")
    return {"status": "accepted"}


@router.post("/sites/{site_id}/rate-change")
@_serialize_handoff
def request_rate_change(site_id: str, body: RateChangeIn, user: dict = Depends(_require_role("CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    handoff = _require_handoff_revision(site, body.revision, *PROVIDER_RATE_ACTIONS)
    offer = handoff["offer"]
    reason = body.reason.strip()
    proposed = body.role_rates_cents
    crane_rate = body.crane_rate_cents
    if crane_rate is not None and offer["access_method"] != "CRANE":
        raise ValidationError("A crane rental rate requires a crane offer.")
    crane_changed = crane_rate is not None and crane_rate != offer.get("crane_rate_cents")
    crew_only = proposed == offer["role_rates_cents"] and not crane_changed
    if (not reason or proposed.keys() != offer["role_rates_cents"].keys()
            or (crew_only and not body.crew_change_requested)):
        raise ValidationError("Describe the requested changes before sending.")
    proposal = {
        "scope_id": handoff["scope_id"], "offer_id": offer["id"], "reason": reason, "role_rates_cents": proposed,
    }
    if crane_rate is not None:
        proposal["crane_rate_cents"] = crane_rate
    if crew_only:
        proposal["crew_change_requested"] = True
    event = _record_handoff(site, "RATE_CHANGE_REQUEST", proposal)
    _notify_once(repo(), sid, f"RATE_CHANGE:{event['AUDIT_ID']}", "PROJECT_MANAGER",
                 f"CX SP requested changes for {sid}. Read their message in Timeline.")
    return {"status": "sent"}


@router.post("/sites/{site_id}/decline-rate-change")
@_serialize_handoff
def decline_rate_change(site_id: str, body: HandoffReasonIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    handoff = _require_handoff_revision(site, body.revision, "RATE_CHANGE_REQUEST")
    return _handoff_feedback(site, handoff, "RATE_CHANGE_DECLINED", body.reason,
                             "Project Manager declined the requested changes. Read their reply in Timeline.")


@router.post("/sites/{site_id}/return-crew")
@_serialize_handoff
def return_crew(site_id: str, body: HandoffReasonIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    handoff = _require_handoff_revision(site, body.revision, "CREW_SUBMITTED")
    return _handoff_feedback(site, handoff, "CREW_RETURNED", body.reason,
                             "Project Manager requested changes to the crew roster. Review the feedback in Timeline.")


def _handoff_feedback(site: dict, handoff: dict, action: str, reason: str, message: str) -> dict:
    reason = reason.strip()
    if not reason:
        raise ValidationError("Enter a reason.")
    event = _record_handoff(site, action, {"scope_id": handoff["scope_id"], "reason": reason})
    _notify_once(repo(), site["SITE_ID"], event["AUDIT_ID"], "CX_SP", f"{site['SITE_ID']}: {message}")
    return {"status": "sent"}


@router.post("/sites/{site_id}/submit-crew")
@_serialize_handoff
def submit_crew(site_id: str, body: CrewSubmissionIn, user: dict = Depends(_require_role("CX_SP"))):
    return _submit_crew(site_id, body, user)


@router.post("/sites/{site_id}/submit-crew-with-documents")
@_serialize_handoff
def submit_crew_with_documents(site_id: str, roster: str = Form(...), files: list[UploadFile] = File(...),
                               user: dict = Depends(_require_role("CX_SP"))):
    try:
        body = CrewSubmissionWithDocumentsIn.model_validate_json(roster)
    except ModelValidationError as exc:
        raise ValidationError("Enter valid crew details and document assignments.") from exc
    if len(files) != len(body.file_member_indexes) or any(index >= len(body.members) for index in body.file_member_indexes):
        raise ValidationError("Assign every document to a crew member in this roster.")
    return _submit_crew(site_id, body, user, list(zip(body.file_member_indexes, files, strict=True)))


def _submit_crew(site_id: str, body: CrewSubmissionIn, user: dict, documents: list[tuple[int, UploadFile]] | None = None):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    handoff = _require_handoff_revision(site, body.revision, *PROVIDER_RATE_ACTIONS)
    if not handoff["rates_accepted"]:
        raise ValidationError("Accept the crew rates before submitting the roster.")
    offer = handoff["offer"]
    members = [_submitted_crew_member(sid, entry, user) for entry in body.members]
    names = Counter(member["name"].casefold() for member in members)
    directory_ids = [member["directory_member_id"] for member in members if member.get("directory_member_id")]
    if ("" in names or len(set(directory_ids)) != len(directory_ids)
            or any(names[member["name"].casefold()] > 1 for member in members if not member.get("directory_member_id"))
            or Counter(member["role"] for member in members) != Counter(offer["role_counts"])):
        raise ValidationError("Enter a distinct crew member for every position in the PM's offer.")
    created_files: list[Path] = []
    try:
        for index, file in documents or ():
            filename = PureWindowsPath(file.filename or "").name
            if not filename:
                raise ValidationError("Choose a named crew document.")
            _validate_scheduling_document_size(file)
            document_id = uuid.uuid4().hex
            directory = _crew_roster_document_directory(sid)
            directory.mkdir(parents=True, exist_ok=True)
            destination = directory / document_id
            with destination.open("xb") as output:
                created_files.append(destination)
                copyfileobj(file.file, output)
            members[index].setdefault("documents", []).append({
                "document_id": document_id, "name": filename, "url": f"/scheduling/sites/{sid}/crew-roster-documents/{document_id}",
            })
        event = _record_handoff(site, "CREW_SUBMITTED", {"scope_id": handoff["scope_id"], "offer_id": offer["id"],
                                                       "members": members})
    except Exception:
        for path in created_files:
            path.unlink(missing_ok=True)
        raise
    _notify_once(repo(), sid, f"CREW_SUBMITTED:{event['AUDIT_ID']}", "PROJECT_MANAGER",
                 f"CX SP submitted the crew for {sid}. Review the work plan and approve the crew in Timeline.")
    return {"status": "sent"}


def _submitted_crew_member(site_id: str, entry: CrewMemberIn, user: dict) -> dict:
    member = {"name": " ".join(entry.name.split()), "role": entry.role.strip(), "qualifications": entry.qualifications.strip()}
    if not entry.directory_member_id:
        if entry.directory_certificate_ids:
            raise ValidationError("Select a directory member before attaching saved certificates.")
        return member
    provider = crew_directory.provider_for(user)
    repository = repo()
    saved = crew_directory.member_for(repository, provider, entry.directory_member_id)
    if not saved["ACTIVE"] or member["role"] not in saved["ROLES"]:
        raise ValidationError("Select an active crew member with the work role required for this slot.")
    member.update(name=saved["NAME"], directory_member_id=saved["CREW_ID"])
    certificate_scope = {"PROVIDER": provider, "CREW_ID": saved["CREW_ID"]}
    if entry.directory_certificate_ids is None:
        certificates = repository.select(crew_directory.CERTIFICATES, certificate_scope, order_by="CREATED_AT DESC, CERTIFICATE_ID")
    else:
        certificates = [repository.get(crew_directory.CERTIFICATES, CERTIFICATE_ID=identifier.hex, **certificate_scope)
                        for identifier in dict.fromkeys(entry.directory_certificate_ids)]
    for certificate in certificates:
        certificate_id = certificate["CERTIFICATE_ID"]
        crew_directory.certificate_file(certificate_id)
        attachment_id = uuid.uuid4().hex
        member.setdefault("documents", []).append({
            "document_id": attachment_id, "name": certificate["NAME"], "filename": certificate["FILENAME"],
            "expires_on": certificate["EXPIRES_ON"].isoformat() if isinstance(certificate["EXPIRES_ON"], date) else certificate["EXPIRES_ON"],
            "non_expiring": certificate["NON_EXPIRING"],
            "directory_certificate_id": certificate_id, "url": f"/scheduling/sites/{site_id}/crew-roster-documents/{attachment_id}",
        })
    return member


@router.get("/sites/{site_id}/crew-roster-documents/{document_id}")
def download_crew_roster_document(site_id: str, document_id: uuid.UUID, inline: bool = False,
                                  user: dict = Depends(require("ADMIN", "PROJECT_MANAGER", "CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    for event in _scheduling_events(repo(), sid, "CREW_SUBMITTED"):
        roster = event.get("AFTER_VALUE") or {}
        if not _matches_scope(roster, site):
            continue
        for member in roster.get("members", []):
            for document in member.get("documents", []):
                if document["document_id"] == document_id.hex:
                    if certificate_id := document.get("directory_certificate_id"):
                        return _certificate_file(crew_directory.certificate_file(certificate_id), document["filename"], inline)
                    path = _crew_roster_document_directory(sid) / document_id.hex
                    if not path.is_file():
                        raise NotFound("Crew roster document not found.")
                    return _certificate_file(path, document["name"], inline)
    raise NotFound("Crew roster document not found.")


@router.post("/sites/{site_id}/project-messages")
@_serialize_handoff
def post_project_message(site_id: str, body: ProjectMessageIn,
                         user: dict = Depends(_require_role("ADMIN", "PROJECT_MANAGER", "SCOPER", "CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    role = user["role"]
    recipient = body.to_role or ("PROJECT_MANAGER" if role == "ADMIN" else "ADMIN")
    if (role == "ADMIN") == (recipient == "ADMIN"):
        raise PermissionDenied("Timeline conversations are between Admin and one scheduling persona.")
    participant = recipient if role == "ADMIN" else role
    if participant == "CX_SP" and not site.get("CX_SP"):
        raise ValidationError("Assign a CX service provider before opening its conversation.")
    message = body.message.strip()
    if not message:
        raise ValidationError("Enter a message.")
    r = repo()
    sid = site["SITE_ID"]
    payload = {"message": message, "participant_role": participant}
    if role != "ADMIN":
        messages = _project_messages(_handoff_events(r, sid), site, role)
        pending = _pending_admin_message(messages)
        if not pending:
            raise Conflict("Wait for a new message from Admin before replying.")
        if body.reply_to_message_id is not None and body.reply_to_message_id != pending:
            raise Conflict("Admin sent a newer message. Refresh the conversation before replying.")
        payload["reply_to_message_id"] = pending
    event = _record_handoff(site, "PROJECT_MESSAGE", payload)
    key = f"{participant}:{event['AUDIT_ID']}"
    notice = f"{ROLE_LABELS[role]} sent a message about {sid} in Timeline."
    if recipient == "CX_SP":
        accounts = r.select("CORE.USER_LOGIN", {"ROLE_CODE": "CX_SP", "ORGANISATION": site["CX_SP"], "ACTIVE": True})
        for account in accounts:
            _notify_once(r, sid, key, None, notice, entity_type="SCHEDULING_CONVERSATION", user_id=account["USERNAME"])
    else:
        _notify_once(r, sid, key, recipient, notice, entity_type="SCHEDULING_CONVERSATION")
    return {"status": "sent"}


def _validate_phase_staffing(day: WorkDayIn, number: int, staffing: dict[str, int],
                             members: list[dict]) -> None:
    assigned = set()
    for phase in day.phases:
        if not phase.activity.strip() or phase.start_time >= phase.end_time:
            raise ValidationError(f"Day {number}: enter an activity and an end time after the start time for each phase.")
        if any(index >= len(members) for index in phase.crew_indices):
            raise ValidationError(f"Day {number}: select crew members from the submitted roster.")
        assigned.update(phase.crew_indices)
    assigned_roles = Counter(members[index]["role"] for index in assigned)
    if any(count > staffing.get(role, 0) for role, count in assigned_roles.items()):
        raise ValidationError(f"Day {number}: phase assignments exceed the crew available for that day.")


def _price_work_plan(plan: WorkPlanIn, counts: dict[str, int], *, uses_crane: bool, finalized: bool,
                     members: list[dict] | None = None) -> dict:
    active = {role: count for role, count in counts.items() if count}
    if plan.role_rates_cents.keys() - active.keys():
        raise ValidationError("Enter rates only for roles on the assigned crew.")
    if not uses_crane and (plan.crane_rate_cents is not None or any(day.crane for day in plan.days)):
        raise ValidationError("Crane charges and workdays require crane access.")
    person_days = dict.fromkeys(active, 0)
    crane_days = 0
    days = []
    for number, day in enumerate(plan.days, 1):
        available = {role: count for role, count in active.items() if day.crane or role not in CRANE_CREW_ROLES}
        for role, count in day.role_counts.items():
            if role not in available or count > available[role]:
                raise ValidationError(f"Day {number} staffing for {role} exceeds the crew assigned for that day.")
        daily_counts = {**available, **day.role_counts}
        if day.phases:
            if members is None:
                raise ValidationError("Assign phase staffing after the provider submits the roster.")
            _validate_phase_staffing(day, number, daily_counts, members)
        for role, count in daily_counts.items():
            person_days[role] += count
        crane_days += int(day.crane)
        day_data = day.model_dump(exclude=set() if day.phases else {"phases"})
        days.append({**day_data, "activity": day.activity.strip(), "staffing": daily_counts})
    complete = (
        bool(days) and all(day["activity"] for day in days)
        and active.keys() == plan.role_rates_cents.keys()
        and (not uses_crane or (crane_days > 0 and plan.crane_rate_cents is not None))
    )
    if finalized and not complete:
        raise ValidationError("Enter each day's work, a rate for every crew role, and the crane days and rate when applicable.")
    planned_hours = plan.planned_workday_hours or REGULAR_WORKDAY_HOURS
    costs = None
    if complete:
        overtime_hours = max(0, planned_hours - REGULAR_WORKDAY_HOURS)
        roles = []
        for role, quantity in person_days.items():
            rate = plan.role_rates_cents[role]
            # Round overtime to the nearest cent per crew member per workday.
            overtime_per_day = int(rate * overtime_hours * OVERTIME_RATE_MULTIPLIER / REGULAR_WORKDAY_HOURS + 0.5)
            overtime_cents = quantity * overtime_per_day
            roles.append({"role": role, "person_days": quantity, "rate_cents": rate, "overtime_cents": overtime_cents,
                          "cost_cents": quantity * rate + overtime_cents})
        crew_total = sum(role["cost_cents"] for role in roles)
        crane_total = crane_days * (plan.crane_rate_cents or 0)
        costs = {"roles": roles, "crew_cents": crew_total, "crane_days": crane_days,
                 "crane_cents": crane_total, "total_cents": crew_total + crane_total}
    return {**plan.model_dump(), "planned_workday_hours": planned_hours, "days": days, "costs": costs}


def _budget_pricing(plan: dict) -> tuple:
    return (plan["role_rates_cents"], plan["crane_rate_cents"], plan["planned_workday_hours"],
            [(day["crane"], day["staffing"]) for day in plan["days"]])


@router.post("/sites/{site_id}/approve-offered-budget")
@_serialize_handoff
def approve_offered_budget(site_id: str, body: OfferedBudgetApprovalIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    handoff = _crew_handoff(site, _handoff_events(r, sid))
    offer = handoff.get("offer")
    if not offer or offer["id"] != body.offer_id:
        raise ValidationError("The rate offer changed. Refresh Timeline before approving the budget.")
    if not handoff["rates_accepted"] or handoff["rate_request"]:
        raise ValidationError("CX SP must accept the current rate offer before you can approve the budget.")
    if _approved_budget(_latest_scheduling_record(r, sid, "CREW_PLAN"), handoff) is not None:
        return {"status": "approved"}
    if handoff["roster"]:
        raise ValidationError("Review the submitted crew's work plan before approving its budget.")
    estimate = offer.get("work_plan") or {}
    if not estimate.get("days"):
        raise ValidationError("Complete the rate offer's estimate before approving its budget.")
    try:
        draft = WorkPlanIn.model_validate({**estimate, "role_rates_cents": offer["role_rates_cents"],
                                           "crane_rate_cents": offer["crane_rate_cents"]})
    except ModelValidationError as exc:
        raise ValidationError("Revise the rate offer before approving its budget.") from exc
    work_plan = _price_work_plan(draft, offer["role_counts"], uses_crane=offer["access_method"] == "CRANE", finalized=True)
    if estimate.get("costs") and work_plan["costs"]["total_cents"] != estimate["costs"]["total_cents"]:
        raise ValidationError("Revise the rate offer before approving its budget.")
    _record_handoff(site, "CREW_PLAN", {"scope_id": handoff["scope_id"], "offer_id": offer["id"],
                                      "budget_approved": True, "work_plan": work_plan})
    return {"status": "approved"}


@router.post("/sites/{site_id}/crew-plan")
@_serialize_handoff
def save_crew_plan(site_id: str, body: CrewPlanIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    handoff = _require_handoff_revision(site, body.roster_version, "CREW_SUBMITTED")
    previous_record = _latest_scheduling_record(r, sid, "CREW_PLAN")
    previous = _active_crew_plan(previous_record, handoff)
    approved_budget = _approved_budget(previous_record, handoff)
    if previous.get("version") != body.crew_version:
        raise ValidationError("The work plan changed. Refresh Timeline before saving.")
    if previous.get("finalized"):
        raise ValidationError("Return the crew for revision before replacing a finalized work plan.")
    offer = handoff["offer"]
    counts = offer["role_counts"]
    method = offer["access_method"]
    rates = offer["role_rates_cents"]
    crane_rate = offer["crane_rate_cents"]
    plan = body.work_plan
    if plan.role_rates_cents != rates or plan.crane_rate_cents != crane_rate:
        raise ValidationError("Use the crew rates that CX SP accepted for this offer.")
    if plan.planned_workday_hours is None:
        previous_plan = previous.get("work_plan") or approved_budget or offer.get("work_plan") or {}
        plan = plan.model_copy(update={"planned_workday_hours": previous_plan.get("planned_workday_hours")})
    members = [{**member, "id": _version([sid, handoff["scope_id"], member["role"],
                                        member.get("directory_member_id") or member["name"].casefold()])}
               for member in handoff["roster"]["members"]]
    crew_approved = bool(previous.get("crew_approved")) or body.approval in ("CREW", "BOTH")
    budget_approved = approved_budget is not None or body.approval in ("BUDGET", "BOTH")
    work_plan = _price_work_plan(plan, counts, uses_crane=method == "CRANE",
                                 finalized=body.finalized or budget_approved, members=members)
    if approved_budget is not None and _budget_pricing(work_plan) != _budget_pricing(approved_budget):
        raise ValidationError("Revise the rate offer to change approved hours, staffing or crane days.")
    crew = {
        **_scope_fields(site), "scope_id": handoff["scope_id"], "offer_id": offer["id"],
        "roster_version": body.roster_version, "access_method": method, "role_counts": counts,
        "dedicated_spotter": bool(counts.get("Spotter")) if method == "CRANE" else None,
        "members": members, "crew_approved": crew_approved, "budget_approved": budget_approved,
        "finalized": body.finalized or (crew_approved and budget_approved), "work_plan": work_plan,
    }
    crew["version"] = _version(crew)
    if crew != previous:
        _record_handoff(site, "CREW_PLAN", crew)
    _notify_handoff(r, site)
    return {"status": "saved", "site_id": sid, "work_plan": crew["work_plan"]}


@router.post("/sites/{site_id}/submission-review")
def review_submission(site_id: str, body: SubmissionReviewIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    """Review finalized submissions created before rate offers were introduced."""
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    if _crew_handoff(site, _handoff_events(r, sid)):
        raise ValidationError("Use the crew handoff to review this roster and work plan.")
    _, _, version = _current_handoff(r, site)
    if not version or body.handoff_version != version:
        raise ValidationError("The CX SP submission changed. Refresh Timeline before reviewing it.")
    note = (body.note or "").strip()
    if body.decision == "CHANGES_REQUESTED" and not note:
        raise ValidationError("Describe what CX SP should update before resubmitting.")
    payload = {**_scope_fields(site), "handoff_version": version, "decision": body.decision, "note": note or None}
    if payload != _latest_scheduling_record(r, sid, "SUBMISSION_REVIEW"):
        AuditTrail.record(entity_type="SCHEDULING", entity_id=sid, action="SUBMISSION_REVIEW", after=payload,
                          site_id=sid, source="api")
    if body.decision == "CHANGES_REQUESTED":
        _notify_once(r, sid, f"SUBMISSION_CHANGES:{_version(payload)}", "CX_SP",
                     f"Project Manager requested scheduling changes for {sid}. {note}")
    return payload


def _validate_work_window(body: WorkDateProposalIn, plan: dict, crew: dict) -> str:
    start = body.start_date
    work_end = body.work_end_date
    if work_end and work_end < start:
        raise ValidationError("The work end date must be on or after the work start date.")
    if start.weekday() >= 5:
        raise ValidationError("Choose a Monday through Friday work start date.")
    days = (crew.get("work_plan") or {}).get("days") or []
    if any(start.isoformat() < plan[key] for key in ("material_date", "crew_date")):
        raise ValidationError("The work start date cannot be earlier than the confirmed material and crew availability.")

    def workday(index: int) -> date:
        weekends = (start.weekday() + index) // 5
        try:
            return start + timedelta(days=index + 2 * weekends)
        except OverflowError as exc:
            raise ValidationError("The work plan extends beyond the supported date range.") from exc

    planned_end = workday(max(0, len(days) - 1))
    if work_end and work_end < planned_end:
        raise ValidationError(f"The work end date must allow for all planned workdays, through {planned_end:%d-%m-%Y}.")
    first_equipment_day = workday(next((index for index, day in enumerate(days) if day["crane"]), 0))
    if plan.get("equipment_method") != "CLIMB" and plan.get("crane_date") and first_equipment_day.isoformat() < plan["crane_date"]:
        raise ValidationError(f"Equipment must be available by its first planned workday ({first_equipment_day:%d-%m-%Y}).")
    return (work_end or planned_end).isoformat()


@router.post("/sites/{site_id}/start-date")
@_serialize_handoff
def propose_work_start_date(site_id: str, body: WorkDateProposalIn, user: dict = Depends(_require_role("SCOPER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    plan, crew, version = _current_handoff(r, site)
    if body.handoff_version != version:
        raise ValidationError("The crew or availability changed. Refresh Timeline before submitting work dates.")
    review = _submission_review(site, version, _latest_scheduling_record(r, sid, "SUBMISSION_REVIEW"),
                                _saved_decision(r, site), crew)
    if not _work_dates_ready(plan, crew, version, review):
        raise ValidationError("Wait for CX SP to confirm materials on site and availability, and for the work plan to be finalized.")
    payload = {"scope_id": crew.get("scope_id"), "handoff_version": version, "start_date": body.start_date.isoformat(),
               "work_end_date": _validate_work_window(body, plan, crew), "note": (body.note or "").strip() or None}
    current = _work_date_review(_handoff_events(r, sid), site, version)
    if (current or {}).get("status") == "PENDING":
        if any(current.get(key) != value for key, value in payload.items()):
            raise Conflict("Project Manager is already reviewing a proposed work date.")
        proposal_id = current["id"]
    else:
        event = _record_handoff(site, "WORK_DATES_PROPOSED", payload)
        proposal_id = event["AUDIT_ID"]
    _notify_once(r, sid, f"WORK_DATES_PROPOSED:{proposal_id}", "PROJECT_MANAGER",
                 f"Scoper forwarded the CX SP scheduling plan for {sid} with a proposed start date of {payload['start_date']}. "
                 "Review it in Timeline.")
    return {"status": "pending_review", "proposal_id": proposal_id, **payload}


@router.post("/sites/{site_id}/work-date-review")
@_serialize_handoff
def review_work_dates(site_id: str, body: WorkDateReviewIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    plan, crew, version = _current_handoff(r, site)
    current = _work_date_review(_handoff_events(r, sid), site, version)
    if not current or current["id"] != body.proposal_id:
        raise Conflict("The work date proposal changed. Refresh Timeline before reviewing it.")
    review = _submission_review(site, version, _latest_scheduling_record(r, sid, "SUBMISSION_REVIEW"),
                                _saved_decision(r, site), crew)
    if not _work_dates_ready(plan, crew, version, review):
        raise Conflict("The current work plan or availability is awaiting confirmation.")
    review_note = (body.note or "").strip() or None
    approved = body.decision == "APPROVED"
    if not approved and not review_note:
        raise ValidationError("Enter a reason so the Scoper knows which dates to revise.")
    if current["status"] == "PENDING":
        action = "WORK_DATES_APPROVED" if approved else "WORK_DATES_CHANGES_REQUESTED"
        payload = {key: current[key] for key in ("scope_id", "handoff_version", "start_date", "work_end_date", "note")}
        _record_handoff(site, action, {**payload, "proposal_id": body.proposal_id, "review_note": review_note})
    elif current["status"] != body.decision or current.get("review_note") != review_note:
        raise Conflict("This work date proposal has already been reviewed.")
    if approved:
        for recipient in ("ADMIN", "SCOPER", "CX_SP"):
            _notify_once(r, sid, f"WORK_DATES_APPROVED:{body.proposal_id}", recipient,
                         f"Project Manager approved the work dates for {sid}: {current['start_date']} to {current['work_end_date']}.")
    else:
        _notify_once(r, sid, f"WORK_DATES_CHANGES_REQUESTED:{body.proposal_id}", "SCOPER",
                     f"Project Manager requested revised work dates for {sid}. {review_note}")
    return {"status": body.decision, "proposal_id": body.proposal_id, "start_date": current["start_date"],
            "work_end_date": current["work_end_date"]}


@router.post("/sites/{site_id}/plan")
@_serialize_handoff
def save_cxsp_plan(site_id: str, body: dict, user: dict = Depends(_require_role("CX_SP"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    r = repo()
    finalized = body.get("finalized") is True
    allowed_actions = ("CREW_SUBMITTED",) if finalized else (*PROVIDER_RATE_ACTIONS, "CREW_SUBMITTED")
    handoff = _require_handoff_revision(site, body.get("revision"), *allowed_actions)
    if not handoff["rates_accepted"]:
        raise ValidationError("Accept the crew rates before saving availability.")
    if finalized:
        crew = _active_crew_plan(_latest_scheduling_record(r, sid, "CREW_PLAN"), handoff)
        if not crew.get("finalized"):
            raise Conflict("Wait for the Project Manager to approve the crew and budget before sending availability to the Scoper.")
    offer = handoff["offer"]
    method = offer["access_method"]
    material_date = _date_input(body.get("material_date"), "material availability date")
    crew_date = _date_input(body.get("crew_date"), "crew availability date")
    crane_date = _date_input(body.get("crane_date"), "equipment availability date")
    mos_ready = body.get("mos_ready") is True
    notes = (body.get("notes") or "").strip() or None
    if finalized and not isinstance(body.get("mos_ready"), bool):
        raise ValidationError("Choose On site or Pending delivery before sending availability to the Scoper.")
    if finalized and (not material_date or not crew_date or (method != "CLIMB" and not crane_date)):
        raise ValidationError("Enter the material on-site or expected delivery date, crew availability and any required equipment availability.")
    if finalized and mos_ready and date.fromisoformat(material_date) > date.today():
        raise ValidationError("The actual material arrival date must be today or earlier.")
    previous = _latest_scheduling_record(r, sid, "CXSP_PLAN")
    current = _active_provider_plan(previous, handoff)
    payload = {
        **_scope_fields(site),
        "scope_id": handoff["scope_id"],
        "offer_id": offer["id"],
        "roster_version": handoff["revision"] if handoff["roster"] else None,
        "finalized": finalized,
        "equipment_method": method,
        "mos_ready": mos_ready,
        "material_date": material_date,
        "crew_date": crew_date,
        "crane_date": crane_date,
        "notes": notes,
    }
    if payload == {key: value for key, value in previous.items() if key != "version"}:
        payload = previous
    else:
        if _saved_decision(r, site).get("start_date"):
            raise Conflict("Availability is locked after the Project Manager approves the work start date.")
        if current.get("finalized") and current.get("roster_version") and not finalized:
            raise Conflict("Send updated availability to the Scoper to revise what was already submitted.")
        payload["version"] = _version([previous.get("version"), payload])
        _record_handoff(site, "CXSP_PLAN", payload)
    if finalized:
        material_update = "Materials are on site." if mos_ready else "Material delivery is pending."
        _notify_once(r, sid, f"AVAILABILITY:{payload['version']}", "SCOPER",
                     f"CX SP sent the scheduling plan for {sid}. {material_update} Review the dates in Timeline.")
    return {"status": "sent" if finalized else "saved", "site_id": sid, **payload}


@router.post("/sites/{site_id}/permits")
@_serialize_handoff
def upload_permit(site_id: str, file: UploadFile = File(...),
                  crew_member_id: uuid.UUID = Form(...),
                  document_name: str | None = Form(None, max_length=160),
                  start_date: str | None = Form(None),
                  crew_version: str | None = Form(None),
                  user: dict = Depends(_require_role("CX_SP"))):
    """Upload crew qualification evidence for a member requested by the Project Manager."""
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    r = repo()
    crew = _finalized_roster(r, site, crew_member_id.hex, version=crew_version)
    saved_date = _qualification_start_date(r, site, start_date)
    if crew_member_id.hex not in _certificate_upload_members(r, site, crew):
        raise PermissionDenied("Project Manager must request certificates for this crew member before you can upload them.")
    filename = PureWindowsPath(file.filename or "document").name or "document"
    name = filename if document_name is None else document_name.strip()
    if not name:
        raise ValidationError("Enter a document name.")
    data = file.file.read()
    if not data:
        raise ValidationError("Uploaded document is empty.")
    document_id = uuid.uuid4().hex
    storage_key = f"{uuid.uuid4().hex}.bin"
    out_dir = _permit_directory(sid)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / storage_key
    payload = {**_scope_fields(site), "name": name, "filename": filename, "document_id": document_id, "start_date": saved_date,
               "crew_member_id": crew_member_id.hex, "crew_version": crew["version"],
               "url": f"/scheduling/sites/{sid}/permits/{document_id}", "size": len(data)}
    try:
        dest.write_bytes(data)
        AuditTrail.record(
            entity_type="SCHEDULING", entity_id=f"{sid}:PERMIT:{document_id}", action="PERMIT_UPLOAD",
            after={**payload, "storage_key": storage_key}, site_id=sid, source="api",
        )
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return payload


@router.post("/sites/{site_id}/send-certificates")
@_serialize_handoff
def send_crew_certificates(site_id: str, body: CertificateSubmissionIn, user: dict = Depends(_require_role("CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    crew = _finalized_roster(r, site, version=body.crew_version)
    requested = _certificate_upload_members(r, site, crew)
    if not requested:
        raise PermissionDenied("Project Manager must request certificates before you can send them.")
    batches = _certificate_batches(r, site)
    sent_dates = _certificate_sent_dates(batches, site)
    uploads = [event["AFTER_VALUE"] for event in _scheduling_events(r, sid, "PERMIT_UPLOAD")]
    document_ids = sorted({document["document_id"] for document in uploads
                           if _matches_scope(document, site) and document.get("crew_member_id") in requested
                           and document["document_id"] not in sent_dates})
    if document_ids:
        data = {"crew_version": crew["version"], "document_ids": document_ids}
        event = _record_handoff(site, CERTIFICATES_SENT, data)
        batch = {**data, "id": event["AUDIT_ID"], "sent_at": event["EVENT_TS"]}
    else:
        batch = next((item for item in batches if _matches_scope(item, site) and item["crew_version"] == crew["version"]), None)
        if not batch:
            raise ValidationError("Upload at least one requested certificate before sending.")
    count = len(batch["document_ids"])
    _notify_once(r, sid, f"CERTIFICATES_SENT:{batch['id']}", "PROJECT_MANAGER",
                 f"CX SP sent {count} crew certificate{'s' if count != 1 else ''} for {sid}. Review them in Timeline.")
    return {"status": "sent", "sent_at": batch["sent_at"], "document_ids": batch["document_ids"]}


def _certificate_file(path: Path, filename: str, inline: bool) -> FileResponse:
    safe_types = {".pdf": "application/pdf", ".txt": "text/plain", ".png": "image/png",
                  ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
    media_type = safe_types.get(Path(filename).suffix.lower()) if inline else None
    return FileResponse(path, filename=filename, media_type=media_type or "application/octet-stream",
                        content_disposition_type="inline" if media_type else "attachment",
                        headers={"X-Content-Type-Options": "nosniff", "Cache-Control": "private, no-store"})


@router.get("/sites/{site_id}/permits/{document_id}")
def download_permit(site_id: str, document_id: uuid.UUID, inline: bool = False,
                    user: dict = Depends(require("ADMIN", "SCOPER", "CX_SP", "PROJECT_MANAGER"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    event = next((entry for entry in _scheduling_events(repo(), sid, "PERMIT_UPLOAD")
                  if entry["ENTITY_ID"] == f"{sid}:PERMIT:{document_id.hex}"), None)
    document = (event.get("AFTER_VALUE") or {}) if event else {}
    if not document.get("storage_key"):
        raise NotFound("Permit or approval document not found.")
    if (document.get("crew_member_id") and user["role"] not in ("ADMIN", "PROJECT_MANAGER")
            and (user["role"] != "CX_SP" or document.get("cx_sp") != site.get("CX_SP"))):
        raise PermissionDenied("Crew qualification evidence is available to the project team and assigned CX SP.")
    if user["role"] in ("ADMIN", "PROJECT_MANAGER") and document.get("crew_member_id"):
        sent_dates = _certificate_sent_dates(_certificate_batches(repo(), site), site)
        if document_id.hex not in sent_dates:
            raise PermissionDenied("CX SP must send this certificate before it can be reviewed.")
    if user["role"] == "CX_SP" and not document.get("crew_member_id"):
        r = repo()
        start_date = _saved_decision(r, site).get("start_date")
        if (not start_date or document.get("start_date") != start_date
                or not _matches_scope(document, site, allow_legacy=True) or not _permit_documents_requested(r, site, start_date)):
            raise PermissionDenied("Admin must request site permit documents for the current work start date.")
    path = _permit_directory(sid) / document["storage_key"]
    if not path.is_file():
        raise NotFound("Permit or approval document not found.")
    return _certificate_file(path, document["filename"], inline and bool(document.get("crew_member_id")))


def _finalized_roster(r: Repository, site: dict, member_id: str | None = None, *, version: str | None = None) -> dict:
    sid = site["SITE_ID"]
    crew = _active_crew_plan(_latest_scheduling_record(r, sid, "CREW_PLAN"),
                             _crew_handoff(site, _handoff_events(r, sid)))
    if not (_matches_scope(crew, site) and crew.get("finalized") and crew.get("members")):
        raise ValidationError("Finalize the CX SP crew roster before collecting crew qualifications.")
    if (version is not None and crew.get("version") != version) or (
        member_id and not any(member["id"] == member_id for member in crew["members"])
    ):
        raise ValidationError("The crew roster changed. Refresh Timeline before reviewing qualifications.")
    return crew


def _latest_request(r: Repository, site_id: str, key: str) -> dict:
    for event in _scheduling_events(r, site_id, "SCHEDULE_REQUEST"):
        request = event.get("AFTER_VALUE") or {}
        if key in (request.get("keys") or []):
            return request
    return {}


def _qualification_request_selection(body: dict, crew: dict) -> list[dict]:
    if "crew_member_ids" not in body:
        return crew["members"]
    ids = body["crew_member_ids"]
    if not isinstance(ids, list) or not ids or not all(isinstance(member_id, str) for member_id in ids):
        raise ValidationError("Select at least one crew member for the certificate request.")
    try:
        selected = {uuid.UUID(member_id).hex for member_id in ids}
    except ValueError as exc:
        raise ValidationError("Select crew members from the current finalized roster.") from exc
    members = [member for member in crew["members"] if member["id"] in selected]
    if len(members) != len(selected):
        raise ValidationError("Select crew members from the current finalized roster.")
    return members


def _notify_qualification_request(r: Repository, sid: str, crew: dict, members: list[dict], note: str) -> None:
    recipients = "all crew members" if len(members) == len(crew["members"]) else (
        ", ".join(member["name"] for member in members) if len(members) <= 3 else f"{len(members)} crew members"
    )
    request_version = _version([sorted(member["id"] for member in members), note])
    _notify_once(r, sid, f"QUALIFICATIONS:{crew['version']}:{request_version}", "CX_SP",
                 f"Project Manager requested certificates for {recipients} at {sid}. {note}")


def _permit_documents_requested(r: Repository, site: dict, start_date: str) -> bool:
    request = _latest_request(r, site["SITE_ID"], PERMIT_DOCUMENTS_KEY)
    return _matches_scope(request, site) and request.get("start_date") == start_date


@router.post("/sites/{site_id}/crew-qualifications/{member_id}/request-changes")
@_serialize_handoff
def request_certificate_changes(site_id: str, member_id: uuid.UUID, body: CertificateChangeIn,
                                user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    crew = _finalized_roster(r, site, member_id.hex, version=body.crew_version)
    member = next(member for member in crew["members"] if member["id"] == member_id.hex)
    if body.document_id.hex not in _crew_evidence_ids(member, _shared_certificate_uploads(r, site)):
        raise ValidationError("Select a certificate received for this crew member.")
    reason = body.reason.strip()
    if not reason:
        raise ValidationError("Enter a reason for the change request.")
    action = "Upload a corrected certificate for" if body.action == "CORRECT_CERTIFICATE" else "Propose a replacement for"
    message = f"{action} {member['name']} ({member['role']}). {reason}"
    payload = {**_scope_fields(site), "to_role": "CX_SP", "message": message,
               "certificate_change": {"crew_version": crew["version"], "crew_member_id": member_id.hex,
                                      "document_id": body.document_id.hex, "action": body.action}}
    request_id = _record_information_request(r, sid, payload)
    _notify_once(r, sid, f"CERTIFICATE_CHANGES:{request_id}", "CX_SP", message)
    return {"status": "sent", "request_id": request_id}


@router.post("/sites/{site_id}/crew-qualifications/{member_id}")
@_serialize_handoff
def verify_crew_qualification(site_id: str, member_id: uuid.UUID, body: QualificationIn,
                              user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    r = repo()
    crew = _finalized_roster(r, site, member_id.hex, version=body.crew_version)
    member = next(member for member in crew["members"] if member["id"] == member_id.hex)
    decision = _saved_decision(r, site)
    start_date = decision.get("start_date")
    work_end_date = decision.get("work_end_date")
    if (body.start_date and start_date != body.start_date.isoformat()) or (
        body.work_end_date and work_end_date != body.work_end_date.isoformat()
    ):
        raise ValidationError("The work dates changed. Refresh Timeline before verifying crew qualifications.")
    title = body.qualifications.strip()
    if not title:
        raise ValidationError("Enter the qualifications verified for this crew member's role.")
    if body.valid_from and start_date and body.valid_from.isoformat() > start_date:
        raise ValidationError("The qualifications must be valid by the work start date.")
    if not body.non_expiring:
        if not body.valid_through:
            raise ValidationError("Enter when the qualifications expire or mark them as non-expiring.")
        if body.valid_from and body.valid_through < body.valid_from:
            raise ValidationError("The qualification expiry date must be on or after its valid-from date.")
        if work_end_date and body.valid_through.isoformat() < work_end_date:
            raise ValidationError("The qualifications must remain valid through the work end date.")
        if not work_end_date and body.valid_through < date.today():
            raise ValidationError("The crew member's qualifications have expired.")
    permits = _shared_certificate_uploads(r, site)
    feedback = _certificate_feedback(_read_certificate_requests(r, site, crew), member_id.hex, permits)
    if feedback and feedback["status"] != "RESUBMITTED":
        raise ValidationError("Resolve the PM's change request before verifying this crew member.")
    returned = set(feedback["returned_document_ids"]) if feedback else set()
    evidence = sorted(_crew_evidence_ids(member, permits) - returned)
    if not evidence:
        raise ValidationError("Upload qualification evidence for this crew member before verifying.")
    if body.document_ids is not None and {document_id.hex for document_id in body.document_ids} != set(evidence):
        raise Conflict("The certificates changed. Refresh Timeline and review them before verifying.")
    payload = {**body.model_dump(mode="json", exclude={"crew_version", "document_ids"}), **_scope_fields(site),
               "start_date": start_date, "work_end_date": work_end_date, "qualifications": title,
               "crew_member_id": member_id.hex, "document_ids": evidence}
    if body.non_expiring:
        payload["valid_through"] = None
    AuditTrail.record(entity_type="SCHEDULING", entity_id=f"{sid}:QUALIFICATION:{member_id.hex}", action="CREW_QUALIFICATION",
                      after=payload, site_id=sid, source="api")
    return payload


@router.post("/sites/{site_id}/request")
@_serialize_handoff
def request_scheduling_info(site_id: str, body: dict, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    r = repo()
    to_role = (body.get("to_role") or "").strip().upper()
    key = (body.get("key") or "SCHEDULING").strip().upper()
    keys = [str(k).strip().upper() for k in (body.get("keys") or [key]) if k]
    label = (body.get("label") or "Scheduling details").strip()
    note = (body.get("message") or "").strip()
    if to_role not in ALLOWED_ROLES:
        raise ValidationError(f"Unknown recipient role {to_role}")
    if {key, *keys}.intersection({"SITE_PERMITS", "NTP_MOP", PERMIT_DOCUMENTS_KEY}):
        raise ValidationError("Site permit and approval requests are no longer part of scheduling.")
    if "EHS_CLEARANCE" in {key, *keys}:
        raise ValidationError("EH&S clearance is outside the scheduling workflow.")
    if to_role == "CX_SP" and any(item in INTAKE_KEYS for item in keys):
        if not _matches_scope(_latest_scheduling_record(r, sid, "SCHEDULING_READY"), site):
            raise ValidationError("Mark the site ready for scheduling before sending a CX SP reminder.")
        plan = _latest_scheduling_record(r, sid, "CREW_PLAN")
        requirements = _compute_site_schedule(r, reference(), site, {}, None, [], None, plan)["requirements"]
        label = "; ".join(item["label"] for item in requirements if item["key"] in keys and item["key"] in INTAKE_KEYS)
    start_date = None
    crew_version = None
    selection = {}
    if QUALIFICATION_KEY in keys:
        if to_role != "CX_SP" or keys != [QUALIFICATION_KEY]:
            raise PermissionDenied("Crew qualification requests must be addressed to CX SP.")
        crew = _finalized_roster(r, site, version=body.get("crew_version"))
        start_date = _qualification_start_date(r, site, body.get("start_date"))
        crew_version = crew["version"]
        label = "Crew qualification documents"
        if len(note) > 500:
            raise ValidationError("Keep the certificate request message to 500 characters.")
        note = note or "Upload certificates for the requested crew members in Timeline."
        members = _qualification_request_selection(body, crew)
        previous_request = _latest_request(r, sid, QUALIFICATION_KEY)
        previous = _requested_qualification_members(previous_request, crew, site)
        if previous:
            last_ids = set(previous_request.get("requested_member_ids") or [])
            if last_ids.intersection(member["id"] for member in members):
                latest_members = [member for member in crew["members"] if member["id"] in last_ids]
                _notify_qualification_request(r, sid, crew, latest_members, previous_request["message"])
        members = [member for member in members if member["id"] not in previous]
        if not members:
            return {"status": "already_requested", "site_id": sid, "key": key, "to_role": to_role}
        received = _shared_certificate_uploads(r, site)
        members = [member for member in members if not _crew_evidence_ids(member, received)]
        if not members:
            return {"status": "already_received", "site_id": sid, "key": key, "to_role": to_role}
        member_ids = [member["id"] for member in members]
        selection = {"crew_member_ids": sorted(previous.union(member_ids)), "requested_member_ids": member_ids}
    ts = now_iso()
    site_label = f"{sid} for {start_date}" if start_date else sid
    msg = f"Scheduling request for {site_label} ({label})" + (f": {note}" if note else "")
    if not crew_version:
        r.insert("WF.NOTIFICATION", [{
            "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": to_role, "USER_ID": None, "SITE_ID": sid,
            "ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": sid, "MESSAGE": msg, "READ_AT": None, "CREATED_AT": ts,
        }])
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:{key}",
        action="SCHEDULE_REQUEST",
        after={**_scope_fields(site), "key": key, "keys": keys, "label": label, "to_role": to_role, "message": note or label,
               "start_date": start_date, "crew_version": crew_version, **selection},
        site_id=sid,
        source="api",
    )
    if crew_version:
        _notify_qualification_request(r, sid, crew, members, note)
    result = {"status": "sent", "site_id": sid, "key": key, "to_role": to_role, "sent_at": ts}
    if crew_version:
        result["requested_member_ids"] = member_ids
    return result


@router.post("/sites/{site_id}/conversation-documents")
def upload_conversation_document(site_id: str, file: UploadFile = File(...),
                                 document_name: str | None = Form(None, max_length=160),
                                 user: dict = Depends(_require_role("CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    filename = PureWindowsPath(file.filename or "").name
    name = document_name.strip() if document_name is not None else filename
    if not filename or not name:
        raise ValidationError("Choose a named document.")
    _validate_scheduling_document_size(file)

    document_id = uuid.uuid4().hex
    url = f"/scheduling/sites/{sid}/conversation-documents/{document_id}"
    payload = {**_scope_fields(site), "document_id": document_id, "name": name, "filename": filename,
               "url": url, "size": file.size}
    directory = _conversation_document_directory(sid)
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / document_id
    output = destination.open("xb")
    try:
        with output:
            copyfileobj(file.file, output)
        event = AuditTrail.record(entity_type="SCHEDULING", entity_id=document_id, action="CONVERSATION_DOCUMENT_UPLOAD",
                                  after=payload, site_id=sid, source="api")
        if not event:
            raise DataAccessError("The document could not be saved to the crew conversation.")
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    _notify_once(repo(), sid, f"CONVERSATION_DOCUMENT:{document_id}", "PROJECT_MANAGER",
                 f"CX SP shared a document in the crew conversation for {sid}: {name}")
    return {"document_id": document_id, "name": name, "url": url, "uploaded_at": event["EVENT_TS"]}


@router.get("/sites/{site_id}/conversation-documents/{document_id}")
def download_conversation_document(site_id: str, document_id: uuid.UUID,
                                   user: dict = Depends(require("ADMIN", "CX_SP", "PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    events = repo().select("AUDIT.AUDIT_LOG", {
        "ENTITY_TYPE": "SCHEDULING", "SITE_ID": sid, "ENTITY_ID": document_id.hex, "ACTION": "CONVERSATION_DOCUMENT_UPLOAD",
    }, limit=1)
    document = events[0].get("AFTER_VALUE") if events else None
    if not document or not _matches_scope(document, site):
        raise NotFound("Crew conversation document not found.")
    path = _conversation_document_directory(sid) / document_id.hex
    if not path.is_file():
        raise NotFound("Crew conversation document not found.")
    return FileResponse(path, filename=document["filename"], media_type="application/octet-stream")


def _record_information_request(r: Repository, sid: str, payload: dict) -> str:
    request_id = _version([sid, payload])
    where = {"ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": request_id, "ACTION": "INFORMATION_REQUEST"}
    if not r.select("AUDIT.AUDIT_LOG", where, limit=1):
        AuditTrail.record(entity_type="SCHEDULING", entity_id=request_id, action="INFORMATION_REQUEST", after=payload,
                          site_id=sid, source="api")
    return request_id


@router.post("/sites/{site_id}/information-requests")
def send_information_request(site_id: str, body: InformationRequestIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    _, crew, version = _current_handoff(r, site)
    review = _submission_review(site, version, _latest_scheduling_record(r, sid, "SUBMISSION_REVIEW"), _saved_decision(r, site), crew)
    if body.handoff_version != version or (review or {}).get("decision") != "APPROVED":
        raise ValidationError("Approve the current CX SP submission before sending a follow-up request.")
    message = body.message.strip()
    if not message:
        raise ValidationError("Describe the information the recipient should provide.")
    payload = {**_scope_fields(site), "handoff_version": version, "to_role": body.to_role, "message": message}
    request_id = _record_information_request(r, sid, payload)
    _notify_once(r, sid, request_id, body.to_role, f"Project Manager requested information for {sid}. {message}",
                 entity_type="SCHEDULING_INFORMATION")
    return {"status": "sent", "request_id": request_id}


def _get_information_request(r: Repository, request_id: str, user: dict) -> tuple[dict, dict]:
    events = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": request_id, "ACTION": "INFORMATION_REQUEST"}, limit=1)
    if not events:
        raise NotFound("Scheduling information request not found.")
    event = events[0]
    request = event["AFTER_VALUE"]
    if user["role"] not in ("ADMIN", "PROJECT_MANAGER", request["to_role"]):
        raise PermissionDenied("This request belongs to a different persona.")
    site = check_site_scope(user, event["SITE_ID"])
    if not _matches_scope(request, site):
        raise ValidationError("The site scope changed after this request was sent.")
    if change := request.get("certificate_change"):
        _finalized_roster(r, site, change["crew_member_id"], version=change["crew_version"])
    return event, request


@router.get("/information-requests/{request_id}")
def read_information_request(request_id: uuid.UUID, user: dict = Depends(current_user)):
    r = repo()
    event, request = _get_information_request(r, request_id.hex, user)
    replies = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": request_id.hex, "ACTION": "INFORMATION_REPLY"},
                       order_by="EVENT_TS DESC", limit=1)
    reply = replies[0] if replies else None
    return {"site_id": event["SITE_ID"], "message": request["message"], "to_role": request["to_role"],
            "requested_at": event["EVENT_TS"], "reply": {**reply["AFTER_VALUE"], "replied_at": reply["EVENT_TS"]} if reply else None}


@router.post("/information-requests/{request_id}/reply")
def reply_to_information_request(request_id: uuid.UUID, body: InformationReplyIn, user: dict = Depends(current_user)):
    r = repo()
    event, request = _get_information_request(r, request_id.hex, user)
    if request["to_role"] != user["role"]:
        raise PermissionDenied("Only the requested persona can reply.")
    message = body.message.strip()
    if not message:
        raise ValidationError("Enter the requested information before replying.")
    sid = event["SITE_ID"]
    payload = {"message": message, "replied_by": user["sub"]}
    replies = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": request_id.hex, "ACTION": "INFORMATION_REPLY"},
                       order_by="EVENT_TS DESC", limit=1)
    if not replies or replies[0]["AFTER_VALUE"] != payload:
        AuditTrail.record(entity_type="SCHEDULING", entity_id=request_id.hex, action="INFORMATION_REPLY", after=payload,
                          site_id=sid, source="api")
    notice_type = "CERTIFICATE_REPLY" if request.get("certificate_change") else "INFORMATION_REPLY"
    _notify_once(r, sid, f"{notice_type}:{request_id.hex}:{_version(payload)}", "PROJECT_MANAGER",
                 f"{ROLE_LABELS[user['role']]} replied to the scheduling request for {sid}. {message}")
    return {"status": "sent"}


@router.post("/sites/{site_id}/reply")
def reply_to_project_manager(site_id: str, body: dict, user: dict = Depends(_require_role("CX_SP"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    key = (body.get("key") or "GENERAL").strip().upper()
    if key in (*INTAKE_KEYS, "CFM_MOS", "GFM_READY"):
        raise ValidationError("Use Availability for Scoper to submit material, crew and equipment details.")
    label = (body.get("label") or key).strip()
    message = (body.get("message") or "").strip()
    if not message:
        raise ValidationError("Enter a reply message for the Project Manager.")
    ts = now_iso()
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:REPLY:{key}",
        action="CXSP_REPLY",
        after={**_scope_fields(site), "key": key, "label": label, "message": message},
        site_id=sid,
        source="api",
    )
    repo().insert("WF.NOTIFICATION", [
        {
            "NOTIFICATION_ID": uuid.uuid4().hex,
            "ROLE_CODE": role_code,
            "USER_ID": None,
            "SITE_ID": sid,
            "ENTITY_TYPE": "SCHEDULING",
            "ENTITY_ID": sid,
            "MESSAGE": f"CX SP reply for {sid} ({label}): {message}",
            "READ_AT": None,
            "CREATED_AT": ts,
        }
        for role_code in ("PROJECT_MANAGER",)
    ])
    return {"status": "sent", "site_id": sid, "key": key, "label": label, "message": message, "replied_at": ts}
