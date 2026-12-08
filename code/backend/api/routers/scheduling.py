"""Construction scheduling summary & persona request workflow (isolated from core pipeline)."""
from pathlib import Path
from typing import Literal
import uuid

from fastapi import APIRouter, Depends, File, UploadFile
from pydantic import BaseModel, Field, StrictBool

from api.deps import check_site_scope, current_user, ref as reference, repo, require, site_scope
from scopeiq.common.audit import AuditTrail
from scopeiq.common.errors import ValidationError
from scopeiq.config import get_settings
from scopeiq.db.repository import now_iso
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


class CrewPlanIn(BaseModel):
    access_method: Literal["CRANE", "CLIMB", "CLIMB_GIN_POLE", "MANLIFT", "STAIR_HOIST"] | None
    dedicated_spotter: StrictBool | None = None
    scope_run_id: str | None
    lift_plan_reference: str | None = Field(default=None, max_length=160)


def _crew_summary(site: dict, suggested_method: str, saved: dict | None) -> dict:
    run_id = site.get("LAST_RUN_ID")
    plan = saved if saved and saved.get("scope_run_id") == run_id and saved.get("cx_sp") == site.get("CX_SP") else {}
    confirmed_method = plan.get("access_method")
    spotter = plan.get("dedicated_spotter") if confirmed_method == "CRANE" else None
    roles = [
        {"name": "Site Supervisor", "count": 1},
        {"name": "Tower Technicians/Riggers", "count": 2},
        {"name": "Ground Technicians", "count": 2},
    ]
    core = sum(role["count"] for role in roles)
    crane_crew = None
    peak = None
    pending = None
    if (confirmed_method or suggested_method) == "CRANE":
        lift_roles = [{"name": "Crane operator", "count": 1}, {"name": "Signal persons", "count": 2}]
        crane_crew = core + sum(role["count"] for role in lift_roles)
        roles.extend(lift_roles)
        if spotter is not False:
            roles.append({"name": "Dedicated spotter", "count": 1 if spotter is True else None})

    if not confirmed_method:
        pending = "Confirm the access method to calculate the peak crew."
    elif confirmed_method == "CRANE":
        if spotter is None:
            pending = "Confirm whether the lift plan calls for a dedicated spotter."
        else:
            peak = crane_crew + int(spotter)
    elif confirmed_method == "CLIMB":
        peak = core
    else:
        pending = "Confirm a staffing template for this access method."

    return {"scope_run_id": run_id, "confirmed_access_method": confirmed_method, "dedicated_spotter": spotter,
            "lift_plan_reference": plan.get("lift_plan_reference"),
            "core_headcount": core, "crane_headcount_before_spotter": crane_crew, "peak_headcount": peak,
            "pending_reason": pending, "roles": roles}


def _compute_site_schedule(r, rf, site: dict, sent_requests: dict[str, dict], cxsp_plan: dict | None, permits: list[dict],
                           admin_decision: dict | None, crew_plan: dict | None = None) -> dict:
    sid = site["SITE_ID"]
    run_id = site.get("LAST_RUN_ID")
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
    cfm_count = sum(1 for b in bom if str(b.get("SUPPLY") or "").upper() == "CFM")
    gfm_count = sum(1 for b in bom if str(b.get("SUPPLY") or "").upper() == "GFM")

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
        {"key": "MATERIAL_MOS", "label": f"Material Availability & MOS Date ({cfm_count} CFM / {gfm_count} GFM items)", "responsible_role": "CX_SP",
         "responsible_label": ROLE_LABELS["CX_SP"], "description": "Confirm Contractor-Furnished (GFM) stock availability and expected Material On Site (MOS) / delivery dates before construction starts.",
         "requested": sent_requests.get("MATERIAL_MOS") or sent_requests.get("CFM_MOS") or sent_requests.get("GFM_READY")},
        {"key": "CREW_CAPACITY", "label": f"CX SP Crew Availability & Rigging Class {rigging_class} Certs", "responsible_role": "CX_SP",
         "responsible_label": ROLE_LABELS["CX_SP"], "description": "Confirm the access method, required roles and qualifications, and crew availability.",
         "requested": sent_requests.get("CREW_CAPACITY")},
        {"key": "ACCESS_PERMITS", "label": f"Equipment Booking ({planned_access_method})", "responsible_role": "CX_SP",
         "responsible_label": ROLE_LABELS["CX_SP"], "description": "Confirm equipment availability for the planned access method.",
         "requested": sent_requests.get("ACCESS_PERMITS")},
        {"key": "NTP_MOP", "label": "NTP, MOP Approval & Landlord / Tower Access Window", "responsible_role": "ADMIN",
         "responsible_label": ROLE_LABELS["ADMIN"], "description": "Confirm Notice to Proceed, Method of Procedure approval, and tower-owner access dates.",
         "requested": sent_requests.get("NTP_MOP")},
        {"key": "EHS_CLEARANCE", "label": "EH&S Clearance", "responsible_role": "ADMIN",
         "responsible_label": ROLE_LABELS["ADMIN"], "description": "Confirm EH&S clearance and safety mitigation before mobilisation.",
         "requested": sent_requests.get("EHS_CLEARANCE")},
    ]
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
        "permits": permits,
        "admin_decision": admin_decision,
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
    decision_by_site: dict[str, dict] = {}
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
        elif act == "PERMIT_UPLOAD" and after.get("url"):
            permits_by_site.setdefault(sid, []).append({**after, "uploaded_by": a.get("ACTOR_USER_ID"), "uploaded_at": a.get("EVENT_TS")})
        else:
            keys = after.get("keys") if isinstance(after.get("keys"), list) else ([after.get("key")] if after.get("key") else [])
            for key in keys:
                if key and key not in req_by_site.setdefault(sid, {}):
                    req_by_site[sid][key] = {
                        "by": a.get("ACTOR_USER_ID"),
                        "at": a.get("EVENT_TS"),
                        "to_role": after.get("to_role"),
                        "message": after.get("message"),
                    }
    return [_compute_site_schedule(r, rf, s, req_by_site.get(s["SITE_ID"], {}), plan_by_site.get(s["SITE_ID"]),
                                   permits_by_site.get(s["SITE_ID"], []), decision_by_site.get(s["SITE_ID"]), crew_by_site.get(s["SITE_ID"]))
            for s in sites]


@router.post("/sites/{site_id}/crew-plan")
def save_crew_plan(site_id: str, body: CrewPlanIn, user: dict = Depends(require("CX_SP", "ADMIN"))):
    sid = site_id.strip().upper()
    site = check_site_scope(user, sid)
    if body.scope_run_id != site.get("LAST_RUN_ID"):
        raise ValidationError("The site scope changed. Refresh Timeline before saving the crew plan.")
    payload = {**body.model_dump(), "cx_sp": site.get("CX_SP")}
    payload["lift_plan_reference"] = (body.lift_plan_reference or "").strip() or None
    if body.access_method != "CRANE":
        payload.update(dedicated_spotter=None, lift_plan_reference=None)
    elif "lift_plan_reference" not in body.model_fields_set:
        # Older Timeline tabs can still save the original crew inputs.
        history = repo().select("AUDIT.AUDIT_LOG", {"SITE_ID": sid, "ENTITY_TYPE": "SCHEDULING", "ACTION": "CREW_PLAN"},
                                order_by="EVENT_TS DESC", limit=1)
        previous = history[0].get("AFTER_VALUE") if history else None
        if (isinstance(previous, dict) and previous.get("access_method") == "CRANE"
                and previous.get("scope_run_id") == body.scope_run_id and previous.get("cx_sp") == payload["cx_sp"]):
            payload["lift_plan_reference"] = previous.get("lift_plan_reference")
    AuditTrail.record(entity_type="SCHEDULING", entity_id=f"{sid}:CREW", action="CREW_PLAN", after=payload,
                      site_id=sid, source="api")
    return {"status": "saved", "site_id": sid}


@router.post("/sites/{site_id}/start-date")
def set_admin_start_date(site_id: str, body: dict, user: dict = Depends(require("ADMIN"))):
    sid = site_id.strip().upper()
    repo().get("CORE.SITE", SITE_ID=sid)
    start_date = (body.get("start_date") or "").strip()
    if not start_date:
        raise ValidationError("Select a work start date")
    ehs_cleared = bool(body.get("ehs_cleared"))
    ntp_mop_approved = bool(body.get("ntp_mop_approved"))
    note = (body.get("note") or "").strip() or None
    ts = now_iso()
    payload = {
        "start_date": start_date,
        "ehs_cleared": ehs_cleared,
        "ntp_mop_approved": ntp_mop_approved,
        "note": note,
        "permits_requested": True,
    }
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:DECISION",
        action="ADMIN_DECISION",
        after=payload,
        site_id=sid,
        source="api",
    )
    msg = f"Work start date for {sid} set to {start_date}. Please upload Street / Hoist Permits for {start_date}." + (f" Note: {note}" if note else "")
    repo().insert("WF.NOTIFICATION", [
        {
            "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": "CX_SP", "USER_ID": None,
            "SITE_ID": sid, "ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": sid,
            "MESSAGE": msg, "READ_AT": None, "CREATED_AT": ts,
        },
        {
            "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": "SCOPER", "USER_ID": None,
            "SITE_ID": sid, "ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": sid,
            "MESSAGE": f"Admin set work start date for {sid} to {start_date} and requested Street / Hoist Permits from CX SP.",
            "READ_AT": None, "CREATED_AT": ts,
        },
    ])
    return {"status": "saved", "site_id": sid, **payload, "decided_at": ts}


@router.post("/sites/{site_id}/plan")
def save_cxsp_plan(site_id: str, body: dict, user: dict = Depends(require("CX_SP", "ADMIN"))):
    sid = site_id.strip().upper()
    check_site_scope(user, sid)
    repo().get("CORE.SITE", SITE_ID=sid)
    material_date = (body.get("material_date") or "").strip() or None
    crew_date = (body.get("crew_date") or "").strip() or None
    crane_date = (body.get("crane_date") or "").strip() or None
    mos_ready = bool(body.get("mos_ready"))
    notes = (body.get("notes") or "").strip() or None
    if not (material_date or crew_date or crane_date):
        raise ValidationError("Select at least one available date on the calendar")
    ts = now_iso()
    payload = {
        "mos_ready": mos_ready,
        "material_date": material_date,
        "crew_date": crew_date,
        "crane_date": crane_date,
        "notes": notes,
    }
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:PLAN",
        action="CXSP_PLAN",
        after=payload,
        site_id=sid,
        source="api",
    )
    msg = (
        f"Scheduling plan submitted for {sid}: MOS={'Yes' if mos_ready else 'No'}"
        + (f", Material={material_date}" if material_date else "")
        + (f", Crew={crew_date}" if crew_date else "")
        + (f", Crane={crane_date}" if crane_date else "")
    )
    repo().insert("WF.NOTIFICATION", [
        {
            "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": role_code, "USER_ID": None,
            "SITE_ID": sid, "ENTITY_TYPE": "SCHEDULING", "ENTITY_ID": sid,
            "MESSAGE": msg, "READ_AT": None, "CREATED_AT": ts,
        }
        for role_code in ("SCOPER", "ADMIN")
    ])
    return {"status": "saved", "site_id": sid, **payload, "submitted_at": ts}


@router.post("/sites/{site_id}/permits")
async def upload_permit(site_id: str, file: UploadFile = File(...), user: dict = Depends(require("CX_SP", "ADMIN"))):
    sid = site_id.strip().upper()
    check_site_scope(user, sid)
    repo().get("CORE.SITE", SITE_ID=sid)
    name = Path(file.filename or "permit.pdf").name
    data = await file.read()
    if not data:
        raise ValidationError("Uploaded permit file is empty")
    out_dir = get_settings().output_dir / "sites" / sid / "scheduling_permits"
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / name
    dest.write_bytes(data)
    rel_path = f"sites/{sid}/scheduling_permits/{name}"
    url = f"/files/{rel_path}"
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:PERMIT:{name}",
        action="PERMIT_UPLOAD",
        after={"name": name, "url": url, "size": len(data)},
        site_id=sid,
        source="api",
    )
    return {"name": name, "url": url, "size": len(data)}


@router.post("/sites/{site_id}/request")
def request_scheduling_info(site_id: str, body: dict, user: dict = Depends(require("ADMIN", "SCOPER"))):
    sid = site_id.strip().upper()
    check_site_scope(user, sid)
    repo().get("CORE.SITE", SITE_ID=sid)
    to_role = (body.get("to_role") or "").strip().upper()
    key = (body.get("key") or "SCHEDULING").strip().upper()
    keys = [str(k).strip().upper() for k in (body.get("keys") or [key]) if k]
    label = (body.get("label") or "Scheduling details").strip()
    note = (body.get("message") or "").strip()
    if to_role not in ALLOWED_ROLES:
        raise ValidationError(f"Unknown recipient role {to_role}")
    ts = now_iso()
    msg = f"Scheduling request for {sid} ({label})" + (f": {note}" if note else "")
    repo().insert("WF.NOTIFICATION", [{
        "NOTIFICATION_ID": uuid.uuid4().hex,
        "ROLE_CODE": to_role,
        "USER_ID": None,
        "SITE_ID": sid,
        "ENTITY_TYPE": "SCHEDULING",
        "ENTITY_ID": sid,
        "MESSAGE": msg,
        "READ_AT": None,
        "CREATED_AT": ts,
    }])
    AuditTrail.record(
        entity_type="SCHEDULING",
        entity_id=f"{sid}:{key}",
        action="SCHEDULE_REQUEST",
        after={"key": key, "keys": keys, "label": label, "to_role": to_role, "message": note or label},
        site_id=sid,
        source="api",
    )
    return {"status": "sent", "site_id": sid, "key": key, "to_role": to_role, "sent_at": ts}
