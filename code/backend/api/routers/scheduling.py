"""Construction scheduling summary & persona request workflow (isolated from core pipeline)."""
from collections import Counter
from datetime import date, timedelta
import json
from pathlib import Path, PureWindowsPath
from shutil import copyfileobj
from typing import Annotated, Literal
import uuid

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, StrictBool

from api.deps import check_site_scope, current_user, ref as reference, repo, require, site_scope
from scopeiq.common.audit import AuditTrail
from scopeiq.common.errors import DataAccessError, NotFound, PermissionDenied, ValidationError
from scopeiq.config import get_settings
from scopeiq.db.repository import Repository, now_iso
from scopeiq.services import bom_revisions

router = APIRouter(prefix="/scheduling", tags=["scheduling"])

ALLOWED_ROLES = {"ADMIN", "SCOPER", "CX_SP", "AE_ENGINEER", "EHS", "RF_ENGINEER"}
ROLE_LABELS = {
    "ADMIN": "Admin",
    "CX_SP": "CX Service Provider",
    "EHS": "EH&S Manager",
    "AE_ENGINEER": "A&E Engineer",
    "RF_ENGINEER": "RF Engineer",
    "SCOPER": "Scoper",
}
INTAKE_KEYS = ("MATERIAL_MOS", "CREW_CAPACITY", "ACCESS_PERMITS")
QUALIFICATION_KEY = "CREW_QUALIFICATIONS"
PERMIT_DOCUMENTS_KEY = "SITE_PERMIT_DOCUMENTS"
CRANE_CREW_ROLES = {"Crane operator", "Signal persons", "Spotter"}
DailyRate = Annotated[int, Field(strict=True, ge=0, le=99_999_999)]


class CrewMemberIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    role: str = Field(min_length=1, max_length=80)


class WorkDayIn(BaseModel):
    activity: str = Field(max_length=300)
    crane: StrictBool = False
    role_counts: dict[str, Annotated[int, Field(strict=True, ge=0)]] = Field(default_factory=dict)


class WorkPlanIn(BaseModel):
    days: list[WorkDayIn]
    role_rates_cents: dict[str, DailyRate] = Field(default_factory=dict)
    crane_rate_cents: DailyRate | None = None


class CrewPlanIn(BaseModel):
    access_method: Literal["CRANE", "CLIMB", "CLIMB_GIN_POLE", "MANLIFT", "STAIR_HOIST"] | None = None
    dedicated_spotter: StrictBool | None = None
    scope_run_id: str | None = None
    lift_plan_reference: str | None = Field(default=None, max_length=160)
    role_counts: dict[str, int] | None = None
    crew_count_change_reason: str | None = Field(default=None, max_length=500)
    members: list[CrewMemberIn] | None = Field(default=None, max_length=600)
    work_plan: WorkPlanIn | None = None
    finalized: StrictBool = False


class QualificationIn(BaseModel):
    start_date: date
    work_end_date: date
    qualifications: str = Field(min_length=1, max_length=400)
    valid_from: date | None = None
    valid_through: date | None = None
    non_expiring: StrictBool = False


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


def _saved_decision(r: Repository, site: dict) -> dict:
    decision = _latest_scheduling_record(r, site["SITE_ID"], "ADMIN_DECISION")
    return decision if _matches_scope(decision, site, allow_legacy=True) else {}


def _qualification_start_date(r: Repository, site: dict, expected_date: str | None) -> str:
    start_date = _saved_decision(r, site).get("start_date")
    if not start_date:
        raise ValidationError("Save a work start date before collecting crew qualifications.")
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


def _notify_once(r: Repository, site_id: str, key: str, role: str, message: str, *, entity_type: str = "SCHEDULING") -> None:
    notification_id = _version([site_id, key, role])
    where = {"NOTIFICATION_ID": notification_id}
    if r.select("WF.NOTIFICATION", where, limit=1):
        return
    try:
        r.insert("WF.NOTIFICATION", [{**where, "ROLE_CODE": role, "USER_ID": None, "SITE_ID": site_id,
                                      "ENTITY_TYPE": entity_type, "ENTITY_ID": key, "MESSAGE": message,
                                      "CREATED_AT": now_iso(), "READ_AT": None}])
    except DataAccessError:
        if not r.select("WF.NOTIFICATION", where, limit=1):
            raise


def _permit_directory(site_id: str) -> Path:
    return get_settings().path("paths.output_dir") / "sites" / site_id / "scheduling_permits"


def _conversation_document_directory(site_id: str) -> Path:
    return get_settings().path("paths.output_dir") / "sites" / site_id / "crew_conversation_documents"


def _handoff_version(plan: dict, crew: dict) -> str | None:
    if (plan.get("finalized") and crew.get("finalized") and crew.get("members")
            and plan.get("equipment_method") == crew.get("access_method") and plan.get("version") and crew.get("version")):
        return _version([plan["version"], crew["version"]])
    return None


def _current_handoff(r: Repository, site: dict) -> tuple[dict, dict, str | None]:
    sid = site["SITE_ID"]
    ready = _latest_scheduling_record(r, sid, "SCHEDULING_READY")
    plan = _latest_scheduling_record(r, sid, "CXSP_PLAN")
    crew = _latest_scheduling_record(r, sid, "CREW_PLAN")
    version = _handoff_version(plan, crew) if all(_matches_scope(item, site) for item in (ready, plan, crew)) else None
    return plan, crew, version


def _submission_review(site: dict, version: str | None, review: dict | None, decision: dict | None) -> dict | None:
    if not version:
        return None
    if review and review.get("handoff_version") == version and _matches_scope(review, site):
        return review
    # Existing schedules already confirmed this exact submission when Admin saved the work dates.
    if decision and decision.get("handoff_version") == version and _matches_scope(decision, site, allow_legacy=True):
        return {"decision": "APPROVED", "handoff_version": version, "reviewed_at": decision.get("decided_at")}
    return None


def _notify_handoff(r: Repository, site: dict) -> None:
    sid = site["SITE_ID"]
    plan, crew, version = _current_handoff(r, site)
    if not version:
        return
    counts = Counter(member["role"] for member in crew["members"])
    roster = ", ".join(f"{count} {role}" for role, count in counts.items())
    dates = f"Material/MOS: {plan['material_date']}; crew: {plan['crew_date']}"
    if plan.get("crane_date"):
        dates += f"; equipment: {plan['crane_date']}"
    work_plan = crew.get("work_plan")
    work_summary = f" Work plan: {len(work_plan['days'])} working day(s)." if work_plan else ""
    _notify_once(r, sid, f"HANDOFF:{version}", "ADMIN",
                 f"Final CX SP scheduling details for {sid}. {dates}. Roster: {roster}.{work_summary} Review and approve the submission in Timeline.")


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

    return {"scope_run_id": site.get("LAST_RUN_ID"), "confirmed_access_method": confirmed_method, "dedicated_spotter": spotter,
            "lift_plan_reference": plan.get("lift_plan_reference"), "finalized": finalized,
            "members": plan.get("members") or [], "version": plan.get("version"),
            "crew_count_change": plan.get("crew_count_change"), "work_plan": work_plan,
            "planned_work_days": len(work_plan["days"]) if finalized and work_plan else None,
            "core_headcount": core, "crane_headcount_before_spotter": crane_crew, "peak_headcount": peak,
            "pending_reason": pending, "roles": roles}


def _compute_site_schedule(r, rf, site: dict, sent_requests: dict[str, dict], cxsp_plan: dict | None, permits: list[dict],
                           admin_decision: dict | None, crew_plan: dict | None = None,
                           cxsp_replies: list[dict] | None = None,
                           intake: dict | None = None, qualifications: list[dict] | None = None,
                           review: dict | None = None) -> dict:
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
    crew = _crew_summary(site, access_method, crew_plan)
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
    if intake:
        for req in requirements:
            previous_request = req.get("requested") or {}
            if req["key"] in INTAKE_KEYS and (previous_request.get("at") or "") < intake["requested_at"]:
                req["requested"] = {"at": intake["requested_at"], "by": intake["requested_by"], "to_role": "CX_SP"}
    crew_record = crew_plan if _matches_scope(crew_plan or {}, site) else None
    handoff_version = _handoff_version(cxsp_plan or {}, crew_record or {}) if intake else None
    submission_review = _submission_review(site, handoff_version, review, admin_decision)
    start_date = (admin_decision or {}).get("start_date")
    work_end_date = (admin_decision or {}).get("work_end_date")
    availability = cxsp_plan or {}
    equipment_method = availability.get("equipment_method")
    completed = {
        "MATERIAL_MOS": bool(availability.get("material_date")),
        "CREW_CAPACITY": bool(availability.get("crew_date") and crew["finalized"] and crew["members"]),
        "ACCESS_PERMITS": (
            "CLIMB" in (crew["confirmed_access_method"], equipment_method) if planned_access_method == "CLIMB"
            else bool(availability.get("crane_date") and equipment_method in (None, planned_access_method))
        ),
    }
    for requirement in requirements:
        requirement["complete"] = completed[requirement["key"]]
    reviews_by_member = {}
    if start_date and work_end_date and crew["finalized"]:
        for review in qualifications or []:
            if review["start_date"] == start_date and review["work_end_date"] == work_end_date:
                reviews_by_member.setdefault(review["crew_member_id"], review)
        for member in crew["members"]:
            review = reviews_by_member.get(member["id"])
            evidence_ids = {permit["document_id"] for permit in permits if permit.get("crew_member_id") == member["id"]
                            and permit.get("start_date") == start_date}
            if review and set(review["document_ids"]) == evidence_ids:
                member["qualification"] = review
    qualifications_complete = crew["finalized"] and bool(crew["members"]) and all(
        member.get("qualification") for member in crew["members"]
    )
    qualification_request = sent_requests.get(QUALIFICATION_KEY)
    if (not start_date or (qualification_request or {}).get("start_date") != start_date
            or (qualification_request or {}).get("crew_version") != crew.get("version")):
        qualification_request = None
    readiness = {
        "Start date and work end date": bool(start_date and work_end_date),
        "Final CX SP dates and roster": bool(handoff_version),
        "CX SP submission approved": (submission_review or {}).get("decision") == "APPROVED",
        "Current schedule confirmed by Admin": bool(handoff_version and (admin_decision or {}).get("handoff_version") == handoff_version),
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
        "cxsp_plan": cxsp_plan,
        "scheduling_intake": intake,
        "handoff_version": handoff_version,
        "submission_review": submission_review,
        "qualification_request": qualification_request,
        "work_readiness_pending": [label for label, complete in readiness.items() if not complete],
        "permits": permits,
        "admin_decision": admin_decision,
        "cxsp_replies": cxsp_replies or [],
    }


@router.get("/sites")
def list_schedules(user: dict = Depends(require("ADMIN", "SCOPER", "CX_SP"))):
    r = repo()
    rf = reference()
    scope = site_scope(user)
    sites = r.select("CORE.SITE", scope or None, order_by="SITE_ID")
    audits = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING"}, order_by="EVENT_TS DESC")
    req_by_site: dict[str, dict[str, dict]] = {}
    plan_by_site: dict[str, dict] = {}
    crew_by_site: dict[str, dict] = {}
    permits_by_site: dict[str, list[dict]] = {}
    intake_by_site: dict[str, dict] = {}
    qualifications_by_site: dict[str, list[dict]] = {}
    submission_reviews: dict[str, dict] = {}
    information_by_site: dict[str, dict[str, dict]] = {}
    information_replies: dict[str, list[dict]] = {}
    conversation_documents: dict[str, list[dict]] = {}
    read_conversations = user["role"] in ("ADMIN", "CX_SP")
    decision_by_site: dict[str, dict] = {}
    replies_by_site: dict[str, list[dict]] = {}
    for a in audits:
        sid = a.get("SITE_ID")
        act = a.get("ACTION")
        after = a.get("AFTER_VALUE") if isinstance(a.get("AFTER_VALUE"), dict) else {}
        if not sid:
            continue
        if act == "CXSP_PLAN" and sid not in plan_by_site:
            plan_by_site[sid] = {**after, "submitted_by": a.get("ACTOR_USER_ID"), "submitted_at": a.get("EVENT_TS")}
        elif act == "CREW_PLAN":
            crew_by_site.setdefault(sid, after)
        elif act == "ADMIN_DECISION" and sid not in decision_by_site:
            decision_by_site[sid] = {**after, "decided_by": a.get("ACTOR_USER_ID"), "decided_at": a.get("EVENT_TS")}
        elif act == "SCHEDULING_READY":
            intake_by_site.setdefault(sid, {**after, "requested_by": a.get("ACTOR_USER_ID"), "requested_at": a.get("EVENT_TS")})
        elif act == "CREW_QUALIFICATION" and after.get("crew_member_id"):
            qualifications_by_site.setdefault(sid, []).append({**after, "verified_by": a.get("ACTOR_USER_ID"), "verified_at": a.get("EVENT_TS")})
        elif act == "SUBMISSION_REVIEW":
            submission_reviews.setdefault(sid, {**after, "reviewed_at": a.get("EVENT_TS")})
        elif act == "INFORMATION_REQUEST" and read_conversations:
            information_by_site.setdefault(sid, {}).setdefault(a["ENTITY_ID"], {**after, "id": a["ENTITY_ID"], "requested_at": a.get("EVENT_TS")})
        elif act == "INFORMATION_REPLY" and read_conversations:
            information_replies.setdefault(a["ENTITY_ID"], []).append({**after, "id": a["AUDIT_ID"], "replied_at": a.get("EVENT_TS")})
        elif act == "CONVERSATION_DOCUMENT_UPLOAD" and read_conversations:
            conversation_documents.setdefault(sid, []).append({**after, "uploaded_at": a.get("EVENT_TS")})
        elif act == "PERMIT_UPLOAD" and after.get("url") and after.get("crew_member_id"):
            public_fields = {key: value for key, value in after.items() if key != "storage_key"}
            permits_by_site.setdefault(sid, []).append({**public_fields, "uploaded_by": a.get("ACTOR_USER_ID"), "uploaded_at": a.get("EVENT_TS")})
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
                        **{key: after[key] for key in ("scope_run_id", "cx_sp") if key in after},
                    }
    schedules = [_compute_site_schedule(r, rf, s, req_by_site.get(s["SITE_ID"], {}), plan_by_site.get(s["SITE_ID"]),
                                        permits_by_site.get(s["SITE_ID"], []), decision_by_site.get(s["SITE_ID"]), crew_by_site.get(s["SITE_ID"]),
                                        replies_by_site.get(s["SITE_ID"], []),
                                        intake_by_site.get(s["SITE_ID"]), qualifications_by_site.get(s["SITE_ID"], []),
                                        submission_reviews.get(s["SITE_ID"]))
                 for s in sites]
    if read_conversations:
        for site, schedule in zip(sites, schedules, strict=True):
            conversations = []
            for request in information_by_site.get(site["SITE_ID"], {}).values():
                if not _matches_scope(request, site) or (user["role"] != "ADMIN" and request["to_role"] != "CX_SP"):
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
    elif user["role"] == "CX_SP":
        for schedule in schedules:
            schedule["permits"] = [
                document for document in schedule["permits"] if document.get("cx_sp") == schedule.get("cx_sp")
            ]
    return schedules


def ensure_scheduling_intake(r: Repository, site: dict) -> None:
    sid = site["SITE_ID"]
    if not site.get("CX_SP"):
        raise ValidationError("Assign a CX service provider before starting scheduling.")
    if _matches_scope(_latest_scheduling_record(r, sid, "SCHEDULING_READY"), site):
        return
    scope = _scope_fields(site)
    key = _version([sid, scope])
    crew = _latest_scheduling_record(r, sid, "CREW_PLAN")
    schedule = _compute_site_schedule(r, reference(), site, {}, None, [], None, crew)
    for item in schedule["requirements"]:
        if item["key"] in INTAKE_KEYS:
            _notify_once(r, sid, f"INTAKE:{key}:{item['key']}", "CX_SP",
                         f"Scheduling request for {sid}: {item['label']}. {item['description']}")
    if not _matches_scope(_latest_scheduling_record(r, sid, "SCHEDULING_READY"), site):
        AuditTrail.record(entity_type="SCHEDULING", entity_id=f"{sid}:READY:{key}", action="SCHEDULING_READY",
                          after=scope, site_id=sid, source="api")


@router.post("/sites/{site_id}/ready")
def initialize_scheduling_intake(site_id: str, user: dict = Depends(require("SCOPER", "ADMIN", "CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    ensure_scheduling_intake(r, site)
    _notify_handoff(r, site)
    return {"status": "ready", "site_id": site["SITE_ID"]}


def _price_work_plan(plan: WorkPlanIn, counts: dict[str, int], *, uses_crane: bool, finalized: bool) -> dict:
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
        for role, count in daily_counts.items():
            person_days[role] += count
        crane_days += int(day.crane)
        days.append({**day.model_dump(), "activity": day.activity.strip(), "staffing": daily_counts})
    complete = (
        bool(days) and all(day["activity"] for day in days)
        and active.keys() == plan.role_rates_cents.keys()
        and (not uses_crane or (crane_days > 0 and plan.crane_rate_cents is not None))
    )
    if finalized and not complete:
        raise ValidationError("Enter each day's work, a rate for every crew role, and the crane days and rate when applicable.")
    costs = None
    if complete:
        roles = [
            {"role": role, "person_days": quantity, "rate_cents": plan.role_rates_cents[role],
             "cost_cents": quantity * plan.role_rates_cents[role]}
            for role, quantity in person_days.items()
        ]
        crew_total = sum(role["cost_cents"] for role in roles)
        crane_total = crane_days * (plan.crane_rate_cents or 0)
        costs = {"roles": roles, "crew_cents": crew_total, "crane_days": crane_days,
                 "crane_cents": crane_total, "total_cents": crew_total + crane_total}
    return {**plan.model_dump(), "days": days, "costs": costs}


@router.post("/sites/{site_id}/crew-plan")
def save_crew_plan(site_id: str, body: CrewPlanIn, user: dict = Depends(require("CX_SP", "ADMIN"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    if body.scope_run_id != site.get("LAST_RUN_ID"):
        raise ValidationError("The site scope changed. Refresh Timeline before saving the crew plan.")
    if user["role"] != "CX_SP":
        raise PermissionDenied("CX SP manages the assigned crew. Admin reviews the final submission.")
    r = repo()
    previous = _latest_scheduling_record(r, sid, "CREW_PLAN")
    if not _matches_scope(previous, site):
        previous = {}
    clean_counts: dict[str, int] = {}
    if body.role_counts:
        for k, v in body.role_counts.items():
            if v < 0 or v > 100:
                raise ValidationError(f"Invalid crew count for {k}")
            clean_counts[str(k)] = int(v)
    payload = {**body.model_dump(exclude={"members", "crew_count_change_reason", "work_plan"}), **_scope_fields(site),
               "role_counts": (clean_counts or None) if "role_counts" in body.model_fields_set else previous.get("role_counts")}
    payload["lift_plan_reference"] = (body.lift_plan_reference or "").strip() or None
    if body.access_method is not None and body.access_method != "CRANE":
        payload.update(dedicated_spotter=None, lift_plan_reference=None)
    elif "lift_plan_reference" not in body.model_fields_set:
        # Older Timeline tabs can still save the original crew inputs.
        if previous.get("access_method") == "CRANE":
            payload["lift_plan_reference"] = previous.get("lift_plan_reference")
    schedule = _compute_site_schedule(r, reference(), site, {}, None, [], None, previous)
    previous_counts = {role["name"]: role["count"] or 0 for role in schedule["crew"]["roles"]}
    next_roles = _crew_summary(site, schedule["access_method"], payload)["roles"]
    next_counts = {role["name"]: role["count"] or 0 for role in next_roles}
    changes = [
        {"role": role, "before": previous_counts.get(role, 0), "after": next_counts.get(role, 0)}
        for role in dict.fromkeys([*previous_counts, *next_counts])
        if previous_counts.get(role, 0) != next_counts.get(role, 0)
    ]
    reason = (body.crew_count_change_reason or "").strip()
    if changes and user["role"] == "CX_SP" and not reason:
        raise ValidationError("Enter a reason for the crew count changes before saving.")
    if changes:
        payload["crew_count_change"] = {"reason": reason or None, "changes": changes}
    elif previous.get("crew_count_change"):
        payload["crew_count_change"] = previous["crew_count_change"]
    members = previous.get("members") or []
    if body.members is not None:
        existing = {(item["role"], item["name"].casefold()): item["id"] for item in members}
        members = []
        names = set()
        for entry in body.members:
            name = " ".join(entry.name.split())
            role = entry.role.strip()
            if not name or not role or name.casefold() in names:
                raise ValidationError("Enter a distinct name and an assigned role for each crew member.")
            names.add(name.casefold())
            member_key = (role, name.casefold())
            member_id = existing.get(member_key) or _version([sid, _scope_fields(site), previous.get("version"), member_key])
            members.append({"name": name, "role": role, "id": member_id})
    members.sort(key=lambda member: (member["role"], member["name"].casefold()))
    payload["members"] = members
    if body.finalized:
        if not body.access_method or (body.access_method == "CRANE" and body.dedicated_spotter is None):
            raise ValidationError("Confirm the access method and any crane spotter requirement before finalizing the roster.")
        expected = {role: count for role, count in next_counts.items() if count}
        if not members or Counter(member["role"] for member in members) != expected:
            raise ValidationError("Enter a crew member for every planned position before finalizing the roster.")
    work_plan = body.work_plan
    if work_plan is None and previous.get("work_plan"):
        work_plan = WorkPlanIn.model_validate(previous["work_plan"])
    if work_plan is not None:
        payload["work_plan"] = _price_work_plan(work_plan, next_counts, finalized=body.finalized,
                                               uses_crane=(body.access_method or schedule["access_method"]) == "CRANE")
    elif body.finalized:
        raise ValidationError("Enter the day-by-day work plan and rates before finalizing the crew.")
    payload["version"] = _version(payload)
    if payload != previous:
        AuditTrail.record(entity_type="SCHEDULING", entity_id=f"{sid}:CREW", action="CREW_PLAN", after=payload,
                          site_id=sid, source="api")
    saved = _latest_scheduling_record(r, sid, "CREW_PLAN")
    if saved != payload:
        raise DataAccessError("The saved crew and work plan could not be verified. Refresh Timeline before retrying.")
    if body.finalized:
        ensure_scheduling_intake(r, site)
    _notify_handoff(r, site)
    return {"status": "saved", "site_id": sid, "work_plan": saved.get("work_plan")}


@router.post("/sites/{site_id}/submission-review")
def review_submission(site_id: str, body: SubmissionReviewIn, user: dict = Depends(require("ADMIN"))):
    """Approve or return the current finalized CX SP submission."""
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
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
                     f"Admin requested scheduling changes for {sid}. {note}")
    return payload


@router.post("/sites/{site_id}/start-date")
def set_admin_start_date(site_id: str, body: dict, user: dict = Depends(require("ADMIN"))):
    sid = site_id.strip().upper()
    r = repo()
    site = check_site_scope(user, sid)
    start_date = _date_input(body.get("start_date"), "work start date")
    if not start_date:
        raise ValidationError("Enter a valid work start date (YYYY-MM-DD).")
    work_end = _date_input(body.get("work_end_date"), "work end date")
    if work_end and work_end < start_date:
        raise ValidationError("The work end date must be on or after the work start date.")
    previous = _saved_decision(r, site)
    plan, crew, handoff = _current_handoff(r, site)
    if not handoff and start_date != previous.get("start_date"):
        raise ValidationError("Wait for CX SP to finalize both the availability dates and the crew roster before setting the work start date.")
    review = _submission_review(site, handoff, _latest_scheduling_record(r, sid, "SUBMISSION_REVIEW"), previous)
    if handoff and (review or {}).get("decision") != "APPROVED":
        raise ValidationError("Approve the current CX SP submission before confirming the work dates.")
    if previous.get("start_date") != start_date:
        previous = {}
    if "work_end_date" not in body:
        work_end = previous.get("work_end_date")
    if handoff:
        days = (crew.get("work_plan") or {}).get("days", [])
        equipment_day = start_date
        if days:
            start = date.fromisoformat(start_date)
            if start.weekday() >= 5:
                raise ValidationError("Choose a Monday through Friday work start date.")

            def workday(index: int) -> str:
                weekends = (start.weekday() + index) // 5
                try:
                    return (start + timedelta(days=index + 2 * weekends)).isoformat()
                except OverflowError as exc:
                    raise ValidationError("The work plan extends beyond the supported date range.") from exc

            planned_end = workday(len(days) - 1)
            if "work_end_date" in body and work_end and work_end < planned_end:
                raise ValidationError(f"The work end date must allow for all planned workdays, through {planned_end}.")
            work_end = max(work_end or planned_end, planned_end)
            first_crane = next((index for index, day in enumerate(days) if day["crane"]), 0)
            equipment_day = workday(first_crane)
        if any(start_date < plan[key] for key in ("material_date", "crew_date") if plan.get(key)):
            raise ValidationError("The work start date cannot be earlier than the finalized CX SP availability dates.")
        if plan.get("crane_date") and equipment_day < plan["crane_date"]:
            raise ValidationError(f"Equipment must be available by its first planned workday ({equipment_day}).")
    note = (body.get("note") or "").strip() or None
    ts = now_iso()
    payload = {
        **_scope_fields(site),
        "start_date": start_date,
        "work_end_date": work_end,
        "handoff_version": handoff or previous.get("handoff_version"),
        "note": note,
    }
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:DECISION",
        action="ADMIN_DECISION",
        after=payload,
        site_id=sid,
        source="api",
    )
    msg = f"Work start date for {sid} set to {start_date}." + (f" Note: {note}" if note else "")
    r.insert("WF.NOTIFICATION", [
        {
            "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": role, "USER_ID": None,
            "SITE_ID": sid, "ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": sid,
            "MESSAGE": msg, "READ_AT": None, "CREATED_AT": ts,
        }
        for role in ("CX_SP", "SCOPER")
    ])
    return {"status": "saved", "site_id": sid, **payload, "decided_at": ts}


@router.post("/sites/{site_id}/plan")
def save_cxsp_plan(site_id: str, body: dict, user: dict = Depends(require("CX_SP", "ADMIN"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    if user["role"] != "CX_SP":
        raise PermissionDenied("CX SP submits availability. Admin reviews the final submission.")
    r = repo()
    crew = _latest_scheduling_record(r, sid, "CREW_PLAN")
    if "scope_run_id" in body and body["scope_run_id"] != site.get("LAST_RUN_ID"):
        raise ValidationError("The site scope changed. Refresh Timeline before submitting availability.")
    schedule = _compute_site_schedule(r, reference(), site, {}, None, [], None, crew)
    method = schedule["crew"]["confirmed_access_method"] or schedule["access_method"]
    material_date = _date_input(body.get("material_date"), "material availability date")
    crew_date = _date_input(body.get("crew_date"), "crew availability date")
    crane_date = _date_input(body.get("crane_date"), "equipment availability date") if method != "CLIMB" else None
    mos_ready = bool(body.get("mos_ready"))
    notes = (body.get("notes") or "").strip() or None
    finalized = body.get("finalized") is True
    if finalized and (not material_date or not crew_date or (method != "CLIMB" and not crane_date)):
        raise ValidationError("Enter the final material, crew, and applicable equipment availability dates.")
    ts = now_iso()
    payload = {
        **_scope_fields(site),
        "finalized": finalized,
        "equipment_method": method,
        "mos_ready": mos_ready,
        "material_date": material_date,
        "crew_date": crew_date,
        "crane_date": crane_date,
        "notes": notes,
    }
    payload["version"] = _version(payload)
    if payload != _latest_scheduling_record(r, sid, "CXSP_PLAN"):
        AuditTrail.record(entity_type="SCHEDULING", entity_id=f"{sid}:PLAN", action="CXSP_PLAN", after=payload,
                          site_id=sid, source="api")
    if finalized:
        ensure_scheduling_intake(r, site)
    _notify_handoff(r, site)
    return {"status": "saved", "site_id": sid, **payload, "submitted_at": ts}


@router.post("/sites/{site_id}/permits")
async def upload_permit(site_id: str, file: UploadFile = File(...),
                        crew_member_id: uuid.UUID = Form(...),
                        document_name: str | None = Form(None, max_length=160),
                        start_date: str | None = Form(None),
                        user: dict = Depends(require("CX_SP", "ADMIN"))):
    """Upload crew qualification evidence. CX SP needs a matching Admin request."""
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    r = repo()
    saved_date = _qualification_start_date(r, site, start_date)
    crew = _finalized_roster(r, site, crew_member_id.hex)
    if user["role"] == "CX_SP":
        request = _latest_request(r, sid, QUALIFICATION_KEY)
        if request.get("start_date") != saved_date or request.get("crew_version") != crew.get("version"):
            raise PermissionDenied("Admin must request crew qualification documents first.")
    filename = PureWindowsPath(file.filename or "document").name or "document"
    name = filename if document_name is None else document_name.strip()
    if not name:
        raise ValidationError("Enter a document name.")
    data = await file.read()
    if not data:
        raise ValidationError("Uploaded document is empty.")
    document_id = uuid.uuid4().hex
    storage_key = f"{uuid.uuid4().hex}.bin"
    out_dir = _permit_directory(sid)
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / storage_key
    payload = {**_scope_fields(site), "name": name, "filename": filename, "document_id": document_id, "start_date": saved_date,
               "crew_member_id": crew_member_id.hex,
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


@router.get("/sites/{site_id}/permits/{document_id}")
def download_permit(site_id: str, document_id: uuid.UUID, user: dict = Depends(require("ADMIN", "SCOPER", "CX_SP"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    event = next((entry for entry in _scheduling_events(repo(), sid, "PERMIT_UPLOAD")
                  if entry["ENTITY_ID"] == f"{sid}:PERMIT:{document_id.hex}"), None)
    document = (event.get("AFTER_VALUE") or {}) if event else {}
    if not document.get("storage_key"):
        raise NotFound("Permit or approval document not found.")
    if (document.get("crew_member_id") and user["role"] != "ADMIN"
            and (user["role"] != "CX_SP" or document.get("cx_sp") != site.get("CX_SP"))):
        raise PermissionDenied("Crew qualification evidence is available to Admin and the assigned CX SP.")
    if user["role"] == "CX_SP" and not document.get("crew_member_id"):
        r = repo()
        start_date = _saved_decision(r, site).get("start_date")
        if (not start_date or document.get("start_date") != start_date
                or not _matches_scope(document, site, allow_legacy=True) or not _permit_documents_requested(r, site, start_date)):
            raise PermissionDenied("Admin must request site permit documents for the current work start date.")
    path = _permit_directory(sid) / document["storage_key"]
    if not path.is_file():
        raise NotFound("Permit or approval document not found.")
    return FileResponse(path, filename=document["filename"], media_type="application/octet-stream")


def _finalized_roster(r: Repository, site: dict, member_id: str | None = None) -> dict:
    crew = _latest_scheduling_record(r, site["SITE_ID"], "CREW_PLAN")
    if not (_matches_scope(crew, site) and crew.get("finalized") and crew.get("members")):
        raise ValidationError("Finalize the CX SP crew roster before collecting crew qualifications.")
    if member_id and not any(member["id"] == member_id for member in crew["members"]):
        raise ValidationError("The crew roster changed. Refresh Timeline before reviewing qualifications.")
    return crew


def _latest_request(r: Repository, site_id: str, key: str) -> dict:
    for event in _scheduling_events(r, site_id, "SCHEDULE_REQUEST"):
        request = event.get("AFTER_VALUE") or {}
        if key in (request.get("keys") or []):
            return request
    return {}


def _permit_documents_requested(r: Repository, site: dict, start_date: str) -> bool:
    request = _latest_request(r, site["SITE_ID"], PERMIT_DOCUMENTS_KEY)
    return _matches_scope(request, site) and request.get("start_date") == start_date


@router.post("/sites/{site_id}/crew-qualifications/{member_id}")
def verify_crew_qualification(site_id: str, member_id: uuid.UUID, body: QualificationIn, user: dict = Depends(require("ADMIN"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    r = repo()
    _finalized_roster(r, site, member_id.hex)
    decision = _saved_decision(r, site)
    start_date = body.start_date.isoformat()
    work_end_date = body.work_end_date.isoformat()
    if decision.get("start_date") != start_date or decision.get("work_end_date") != work_end_date:
        raise ValidationError("Save and confirm the current work dates before verifying crew qualifications.")
    title = body.qualifications.strip()
    if not title:
        raise ValidationError("Enter the qualifications verified for this crew member's role.")
    if body.valid_from and body.valid_from > body.start_date:
        raise ValidationError("The qualifications must be valid by the work start date.")
    if not body.non_expiring and (not body.valid_through or body.valid_through < body.work_end_date):
        raise ValidationError("The qualifications must remain valid through the work end date.")
    evidence = [entry["AFTER_VALUE"]["document_id"] for entry in _scheduling_events(r, sid, "PERMIT_UPLOAD")
                if (entry.get("AFTER_VALUE") or {}).get("crew_member_id") == member_id.hex
                and entry["AFTER_VALUE"].get("start_date") == start_date]
    if not evidence:
        raise ValidationError("Upload qualification evidence for this crew member before verifying.")
    payload = {**body.model_dump(mode="json"), "qualifications": title, "crew_member_id": member_id.hex, "document_ids": evidence}
    if body.non_expiring:
        payload["valid_through"] = None
    AuditTrail.record(entity_type="SCHEDULING", entity_id=f"{sid}:QUALIFICATION:{member_id.hex}", action="CREW_QUALIFICATION",
                      after=payload, site_id=sid, source="api")
    return payload


@router.post("/sites/{site_id}/request")
def request_scheduling_info(site_id: str, body: dict, user: dict = Depends(require("ADMIN", "SCOPER"))):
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
    if QUALIFICATION_KEY in keys:
        if user["role"] != "ADMIN" or to_role != "CX_SP" or keys != [QUALIFICATION_KEY]:
            raise PermissionDenied("Only Admin can request crew qualification documents from CX SP.")
        start_date = _qualification_start_date(r, site, body.get("start_date"))
        crew = _finalized_roster(r, site)
        crew_version = crew["version"]
        label = "Crew qualification documents"
        note = note or "Upload qualification evidence for the assigned crew in Timeline."
    ts = now_iso()
    site_label = f"{sid} for {start_date}" if start_date else sid
    msg = f"Scheduling request for {site_label} ({label})" + (f": {note}" if note else "")
    if crew_version:
        _notify_once(r, sid, f"QUALIFICATIONS:{start_date}:{crew_version}", to_role, msg)
    else:
        r.insert("WF.NOTIFICATION", [{
            "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": to_role, "USER_ID": None, "SITE_ID": sid,
            "ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": sid, "MESSAGE": msg, "READ_AT": None, "CREATED_AT": ts,
        }])
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:{key}",
        action="SCHEDULE_REQUEST",
        after={**_scope_fields(site), "key": key, "keys": keys, "label": label, "to_role": to_role, "message": note or label,
               "start_date": start_date, "crew_version": crew_version},
        site_id=sid,
        source="api",
    )
    return {"status": "sent", "site_id": sid, "key": key, "to_role": to_role, "sent_at": ts}


@router.post("/sites/{site_id}/conversation-documents")
def upload_conversation_document(site_id: str, file: UploadFile = File(...),
                                 document_name: str | None = Form(None, max_length=160),
                                 user: dict = Depends(require("CX_SP"))):
    if user["role"] != "CX_SP":
        raise PermissionDenied("Only the assigned CX SP can upload crew conversation documents.")
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    filename = PureWindowsPath(file.filename or "").name
    name = document_name.strip() if document_name is not None else filename
    if not filename or not name:
        raise ValidationError("Choose a named document.")
    if not file.size:
        raise ValidationError("Uploaded document is empty.")
    max_mb = int(get_settings().get("sharepoint.max_upload_mb", 400))
    if file.size > max_mb * 1024 * 1024:
        raise ValidationError(f"Upload a document no larger than {max_mb} MB.")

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
    _notify_once(repo(), sid, f"CONVERSATION_DOCUMENT:{document_id}", "ADMIN",
                 f"CX SP shared a document in the crew conversation for {sid}: {name}")
    return {"document_id": document_id, "name": name, "url": url, "uploaded_at": event["EVENT_TS"]}


@router.get("/sites/{site_id}/conversation-documents/{document_id}")
def download_conversation_document(site_id: str, document_id: uuid.UUID, user: dict = Depends(require("ADMIN", "CX_SP"))):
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


@router.post("/sites/{site_id}/information-requests")
def send_information_request(site_id: str, body: InformationRequestIn, user: dict = Depends(require("ADMIN"))):
    site = check_site_scope(user, site_id.strip().upper())
    sid = site["SITE_ID"]
    r = repo()
    _, _, version = _current_handoff(r, site)
    review = _submission_review(site, version, _latest_scheduling_record(r, sid, "SUBMISSION_REVIEW"), _saved_decision(r, site))
    if body.handoff_version != version or (review or {}).get("decision") != "APPROVED":
        raise ValidationError("Approve the current CX SP submission before sending a follow-up request.")
    message = body.message.strip()
    if not message:
        raise ValidationError("Describe the information the recipient should provide.")
    payload = {**_scope_fields(site), "handoff_version": version, "to_role": body.to_role, "message": message}
    request_id = _version([sid, payload])
    where = {"ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": request_id, "ACTION": "INFORMATION_REQUEST"}
    if not r.select("AUDIT.AUDIT_LOG", where, limit=1):
        AuditTrail.record(entity_type="SCHEDULING", entity_id=request_id, action="INFORMATION_REQUEST", after=payload,
                          site_id=sid, source="api")
    _notify_once(r, sid, request_id, body.to_role, f"Admin requested information for {sid}. {message}",
                 entity_type="SCHEDULING_INFORMATION")
    return {"status": "sent", "request_id": request_id}


def _get_information_request(r: Repository, request_id: str, user: dict) -> tuple[dict, dict]:
    events = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": request_id, "ACTION": "INFORMATION_REQUEST"}, limit=1)
    if not events:
        raise NotFound("Scheduling information request not found.")
    event = events[0]
    request = event["AFTER_VALUE"]
    if user["role"] not in ("ADMIN", request["to_role"]):
        raise PermissionDenied("This request belongs to a different persona.")
    site = check_site_scope(user, event["SITE_ID"])
    if not _matches_scope(request, site):
        raise ValidationError("The site scope changed after this request was sent.")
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
    _notify_once(r, sid, f"INFORMATION_REPLY:{request_id.hex}:{_version(payload)}", "ADMIN",
                 f"{ROLE_LABELS[user['role']]} replied to the scheduling request for {sid}. {message}")
    return {"status": "sent"}


@router.post("/sites/{site_id}/reply")
def reply_to_admin(site_id: str, body: dict, user: dict = Depends(require("CX_SP", "ADMIN"))):
    sid = site_id.strip().upper()
    check_site_scope(user, sid)
    repo().get("CORE.SITE", SITE_ID=sid)
    key = (body.get("key") or "GENERAL").strip().upper()
    label = (body.get("label") or key).strip()
    message = (body.get("message") or "").strip()
    if not message:
        raise ValidationError("Enter a reply message for Admin.")
    ts = now_iso()
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:REPLY:{key}",
        action="CXSP_REPLY",
        after={"key": key, "label": label, "message": message},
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
        for role_code in ("ADMIN", "SCOPER")
    ])
    return {"status": "sent", "site_id": sid, "key": key, "label": label, "message": message, "replied_at": ts}
