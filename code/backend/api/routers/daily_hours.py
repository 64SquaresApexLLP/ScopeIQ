"""Daily crew reports for a finalized construction schedule."""
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from api.deps import check_site_scope, repo
from api.routers.scheduling import (
    CRANE_CREW_ROLES,
    DAILY_HOURS_ENTITY_TYPE as ENTITY_TYPE,
    OVERTIME_RATE_MULTIPLIER,
    REGULAR_WORKDAY_HOURS,
    WEATHER_HOLD_APPROVED,
    _current_handoff,
    _next_workday,
    _notify_once,
    _require_role,
    _saved_decision,
    _serialize_handoff,
    _version,
)
from scopeiq.common.audit import AuditTrail
from scopeiq.common.errors import Conflict, DataAccessError, ValidationError
from scopeiq.db.repository import Repository, now_iso

router = APIRouter(prefix="/scheduling/sites/{site_id}/daily-hours", tags=["scheduling"])
REGULAR_MINUTES = REGULAR_WORKDAY_HOURS * 60
CLOSEOUT_ENTITY_TYPE = "SCHEDULING_BUDGET_CLOSEOUT"
MAX_CENTS = 99_999_999_999_999
Money = Annotated[int, Field(strict=True, ge=0, le=MAX_CENTS)]
SignedMoney = Annotated[int, Field(strict=True, ge=-MAX_CENTS, le=MAX_CENTS)]
Reference = Annotated[str, Field(min_length=1, max_length=120)]


class CrewHoursIn(BaseModel):
    member_id: UUID
    worked_minutes: Annotated[int, Field(strict=True, ge=0, le=1440)]
    note: str = Field(default="", max_length=300)


class DailyHoursSubmission(BaseModel):
    schedule_version: str
    revision: str | None = None
    entries: list[CrewHoursIn] = Field(max_length=600)
    weather_hold_note: str | None = Field(default=None, max_length=400)


class DailyHoursReview(BaseModel):
    schedule_version: str
    revision: str
    decision: Literal["APPROVED", "CHANGES_REQUESTED"]
    note: str = Field(default="", max_length=400)


class FinalBudgetIn(BaseModel):
    schedule_version: str
    report_version: str
    crane_cents: Money | None = None
    adjustment_cents: SignedMoney = 0
    adjustment_note: str = Field(default="", max_length=400)


class InvoiceIn(BaseModel):
    schedule_version: str
    revision: str
    reference: Reference
    invoice_date: date
    amount_cents: Money


class PaymentIn(BaseModel):
    schedule_version: str
    revision: str
    reference: Reference
    payment_date: date
    amount_cents: Annotated[int, Field(strict=True, gt=0, le=MAX_CENTS)]


@dataclass(frozen=True)
class ApprovedSchedule:
    site_id: str
    version: str
    provider: str | None
    offer_id: str | None
    crew_version: str | None
    start: date
    end: date
    members: list[dict]
    role_counts: dict[str, int]
    work_plan: dict


def _approved_schedule(r: Repository, site: dict) -> ApprovedSchedule | None:
    if site.get("WORKFLOW_STATE") != "FBA_APPROVED":
        return None
    _, crew, version = _current_handoff(r, site)
    if not version:
        return None
    decision = _saved_decision(r, site)
    plan = crew.get("work_plan") or {}
    if not (decision.get("start_date") and decision.get("work_end_date") and plan.get("costs")):
        return None
    return ApprovedSchedule(site["SITE_ID"], version, site.get("CX_SP"), crew.get("offer_id"), crew.get("version"),
                            date.fromisoformat(decision["start_date"]), date.fromisoformat(decision["work_end_date"]),
                            crew["members"], crew.get("role_counts", {}), plan)


def _reports(r: Repository, schedule: ApprovedSchedule) -> dict[str, dict]:
    rows = r.select("AUDIT.AUDIT_LOG", {"SITE_ID": schedule.site_id, "ENTITY_TYPE": ENTITY_TYPE},
                    order_by="EVENT_TS DESC")
    reports = {}
    for row in rows:
        data = row["AFTER_VALUE"]
        if data["schedule_version"] == schedule.version:
            reports.setdefault(data["work_date"], {**data, "revision": row["AUDIT_ID"], "updated_at": row["EVENT_TS"]})
    return reports


def _eligible_day(schedule: ApprovedSchedule, work_date: date, today: date) -> bool:
    return schedule.start <= work_date <= min(schedule.end, today)


def _check_revision(schedule: ApprovedSchedule | None, version: str, work_date: date) -> ApprovedSchedule:
    if schedule is None or schedule.version != version:
        raise Conflict("The approved schedule changed. Refresh Timeline before submitting daily hours.")
    if not _eligible_day(schedule, work_date, date.today()):
        raise ValidationError("Choose an elapsed work date within the approved work window.")
    return schedule


def _labor_cost(regular: int, overtime: int) -> dict:
    return {"regular_cents": regular, "overtime_cents": overtime, "labor_cents": regular + overtime}


def _reported_labor(report: dict) -> dict:
    overtime = sum(entry["overtime_cents"] for entry in report["entries"])
    return _labor_cost(report["labor_cents"] - overtime, overtime)


def _planned_labor_by_day(schedule: ApprovedSchedule, hold_dates: set[str]) -> dict[str, dict]:
    plan = schedule.work_plan
    rates = plan["role_rates_cents"]
    overtime_hours = max(0, (plan.get("planned_workday_hours") or REGULAR_WORKDAY_HOURS) - REGULAR_WORKDAY_HOURS)
    overtime_rates = {role: int(rate * overtime_hours * OVERTIME_RATE_MULTIPLIER / REGULAR_WORKDAY_HOURS + 0.5)
                      for role, rate in rates.items()}
    result = {}
    day = schedule.start
    for workday in plan["days"]:
        while day.weekday() >= 5 or day.isoformat() in hold_dates:
            day += timedelta(days=1)
        staffing = workday.get("staffing")
        if staffing is None:
            staffing = {role: count for role, count in schedule.role_counts.items()
                        if role in rates and (workday.get("crane") or role not in CRANE_CREW_ROLES)}
            staffing.update(workday.get("role_counts", {}))
        regular = sum(count * rates.get(role, 0) for role, count in staffing.items())
        overtime = sum(count * overtime_rates.get(role, 0) for role, count in staffing.items())
        result[day.isoformat()] = {**_labor_cost(regular, overtime), "crane_scheduled": bool(workday.get("crane"))}
        day += timedelta(days=1)
    return result


def _workday_plan(schedule: ApprovedSchedule, reports: dict[str, dict]) -> dict[str, dict]:
    hold_dates = {day for day, report in reports.items()
                  if report["status"] == "APPROVED" and report.get("weather_hold_note")}
    return _planned_labor_by_day(schedule, hold_dates)


def _unscheduled_crane_members(schedule: ApprovedSchedule, day_plan: dict) -> set[str]:
    if day_plan.get("crane_scheduled"):
        return set()
    return {member["id"] for member in schedule.members if member["role"] in CRANE_CREW_ROLES}


def _has_unscheduled_hours(entries: list[dict], member_ids: set[str]) -> bool:
    return any(entry["member_id"] in member_ids and entry["worked_minutes"] > 0 for entry in entries)


def _budget(schedule: ApprovedSchedule, reports: dict[str, dict], planned: dict[str, dict]) -> dict:
    approved = {day: report["labor_cents"] for day, report in reports.items() if report["status"] == "APPROVED"}
    total = schedule.work_plan["costs"]["total_cents"]
    return {
        "original_cents": total,
        "approved_labor_cents": sum(approved.values()),
        "pending_labor_cents": sum(report["labor_cents"] for report in reports.values() if report["status"] == "SUBMITTED"),
        "forecast_cents": total + sum(cost - planned.get(day, {}).get("labor_cents", 0) for day, cost in approved.items()),
    }


def _closeout_id(schedule: ApprovedSchedule) -> str:
    return f"{schedule.site_id}:{schedule.version}"


def _closeout(r: Repository, schedule: ApprovedSchedule) -> dict | None:
    rows = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": CLOSEOUT_ENTITY_TYPE, "ENTITY_ID": _closeout_id(schedule)},
                    order_by="EVENT_TS DESC", limit=1)
    if rows:
        return {**rows[0]["AFTER_VALUE"], "revision": rows[0]["AUDIT_ID"]}
    return None


def _save_closeout(schedule: ApprovedSchedule, action: str, closeout: dict) -> dict:
    payload = {key: value for key, value in closeout.items() if key != "revision"}
    event = AuditTrail.record(entity_type=CLOSEOUT_ENTITY_TYPE, entity_id=_closeout_id(schedule),
                              action=action, after=payload, site_id=schedule.site_id, source="api")
    if not event:
        raise DataAccessError("The budget closeout could not be saved.")
    return {**payload, "revision": event["AUDIT_ID"]}


def _closeout_view(closeout: dict) -> dict:
    paid = sum(item["amount_cents"] for item in closeout["payments"])
    outstanding = closeout["final_cents"] - paid
    if not closeout["final_cents"]:
        status = "NO_PAYMENT_DUE"
    elif not closeout["invoice"]:
        status = "AWAITING_INVOICE"
    else:
        status = "INVOICED" if outstanding else "PAID"
    return {**closeout, "status": status, "paid_cents": paid, "outstanding_cents": outstanding}


def _budget_approved_at(r: Repository, schedule: ApprovedSchedule) -> str | None:
    rows = r.select("AUDIT.AUDIT_LOG", {"ENTITY_TYPE": "SCHEDULING", "SITE_ID": schedule.site_id, "ACTION": "CREW_PLAN"},
                    order_by="EVENT_TS ASC")
    for row in rows:
        crew = row.get("AFTER_VALUE") or {}
        approved_offer = schedule.offer_id and crew.get("offer_id") == schedule.offer_id and crew.get("budget_approved")
        finalized_plan = crew.get("version") == schedule.crew_version and crew.get("finalized")
        if approved_offer or finalized_plan:
            return row["EVENT_TS"]
    return None


def _report_version(schedule: ApprovedSchedule, reports: dict[str, dict]) -> str:
    return _version([schedule.start.isoformat(), schedule.end.isoformat(),
                     [(day, report["revision"]) for day, report in sorted(reports.items())]])


def _unapproved_dates(planned: dict[str, dict], reports: dict[str, dict]) -> list[str]:
    required = planned.keys() | reports.keys()
    return sorted(day for day in required if reports.get(day, {}).get("status") != "APPROVED")


def _budget_details(r: Repository, schedule: ApprovedSchedule, reports: dict[str, dict], planned: dict[str, dict]) -> dict:
    costs = schedule.work_plan["costs"]
    original_overtime = sum(day["overtime_cents"] for day in planned.values())
    original_crane = costs.get("crane_cents", 0)
    return {
        "original_regular_cents": costs["total_cents"] - original_crane - original_overtime,
        "original_overtime_cents": original_overtime, "original_crane_cents": original_crane,
        "has_planned_crane": bool(costs.get("crane_days") or original_crane),
        "approved_at": _budget_approved_at(r, schedule),
        "approved_overtime_cents": sum(_reported_labor(report)["overtime_cents"] for report in reports.values()
                                        if report["status"] == "APPROVED"),
        "pending_overtime_cents": sum(_reported_labor(report)["overtime_cents"] for report in reports.values()
                                       if report["status"] == "SUBMITTED"),
        "report_version": _report_version(schedule, reports), "unapproved_dates": _unapproved_dates(planned, reports),
    }


def _save_report(schedule: ApprovedSchedule, action: str, report: dict) -> dict:
    event = AuditTrail.record(entity_type=ENTITY_TYPE, entity_id=f"{schedule.site_id}:{report['work_date']}",
                              action=action, after=report, site_id=schedule.site_id, source="api")
    if not event:
        raise DataAccessError("The daily crew report could not be saved.")
    return {**report, "revision": event["AUDIT_ID"], "updated_at": event["EVENT_TS"]}


def _price_entry(member: dict, rate: int, entry: CrewHoursIn) -> dict:
    regular = min(entry.worked_minutes, REGULAR_MINUTES)
    overtime = entry.worked_minutes - regular
    regular_cents = int(rate * regular / REGULAR_MINUTES + 0.5)
    overtime_cents = int(rate * overtime * OVERTIME_RATE_MULTIPLIER / REGULAR_MINUTES + 0.5)
    return {
        "member_id": member["id"], "name": member["name"], "role": member["role"], "rate_cents": rate,
        "worked_minutes": entry.worked_minutes, "regular_minutes": regular, "overtime_minutes": overtime,
        "regular_cents": regular_cents, "overtime_cents": overtime_cents, "cost_cents": regular_cents + overtime_cents,
        "note": entry.note.strip(),
    }


def _can_edit_submission(report: dict, user: dict) -> bool:
    return (user["role"] == "CX_SP" and report.get("status") == "SUBMITTED"
            and report.get("submitted_by") == user["sub"])


@router.get("")
@_serialize_handoff
def get_daily_hours(site_id: str, work_date: date | None = None,
                    user: dict = Depends(_require_role("PROJECT_MANAGER", "CX_SP", "ADMIN"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    schedule = _approved_schedule(r, site)
    if schedule is None:
        return {"available": False}
    today = date.today()
    latest = min(today, schedule.end)
    reports = _reports(r, schedule)
    planned = _workday_plan(schedule, reports)
    closeout = _closeout(r, schedule)
    pending = sorted(day for day, report in reports.items() if report["status"] == "SUBMITTED")
    manager = user["role"] in ("PROJECT_MANAGER", "ADMIN")
    selected = work_date
    if selected is None:
        selected = date.fromisoformat(pending[0]) if manager and pending else latest
    selected = max(schedule.start, min(selected, latest))
    work_day = selected.isoformat()
    report = reports.get(work_day)
    planned_day = planned.get(work_day, _labor_cost(0, 0))
    unscheduled = _unscheduled_crane_members(schedule, planned_day)
    can_enter = _eligible_day(schedule, selected, today)
    return {
        "available": True, "schedule_version": schedule.version, "start_date": schedule.start.isoformat(),
        "end_date": schedule.end.isoformat(), "window_ended": today >= schedule.end,
        "latest_date": latest.isoformat(), "work_date": work_day, "can_enter": can_enter,
        "can_edit_submission": closeout is None and can_enter and _can_edit_submission(report or {}, user),
        "can_mark_weather_hold": can_enter and selected.weekday() < 5,
        "planned_hours": schedule.work_plan.get("planned_workday_hours") or REGULAR_WORKDAY_HOURS,
        "unscheduled_crane_member_ids": sorted(unscheduled),
        "crane_hours_outside_plan": bool(report and _has_unscheduled_hours(report["entries"], unscheduled)),
        "members": [{"id": member["id"], "name": member["name"], "role": member["role"]} for member in schedule.members],
        "report": report, "pending_dates": pending if manager else [],
        "changes_requested_dates": sorted(day for day, report in reports.items()
                                          if report["status"] == "CHANGES_REQUESTED") if user["role"] == "CX_SP" else [],
        "payee": schedule.provider,
        "day_cost": {"planned": planned_day,
                     "reported": _reported_labor(report) if report else None},
        "budget": _budget(schedule, reports, planned) if manager else None,
        "budget_details": _budget_details(r, schedule, reports, planned) if manager else None,
        "closeout": _closeout_view(closeout) if closeout else None,
    }


@router.post("/{work_date}/submit")
@_serialize_handoff
def submit_daily_hours(site_id: str, work_date: date, body: DailyHoursSubmission, user: dict = Depends(_require_role("CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    schedule = _check_revision(_approved_schedule(r, site), body.schedule_version, work_date)
    day = work_date.isoformat()
    reports = _reports(r, schedule)
    current = reports.get(day) or {}
    editing_submission = _can_edit_submission(current, user)
    can_submit = editing_submission or current.get("status") in (None, "CHANGES_REQUESTED")
    hold_note = body.weather_hold_note.strip() if body.weather_hold_note is not None else None
    if hold_note is not None:
        if work_date.weekday() >= 5 or body.entries or not hold_note:
            raise ValidationError("Choose a workday and add a note for a full-day weather hold.")
        priced = []
    else:
        entries = {entry.member_id.hex: entry for entry in body.entries}
        if len(entries) != len(body.entries) or entries.keys() != {member["id"] for member in schedule.members}:
            raise ValidationError("Enter hours or mark did not work for every member of the finalized crew, once each.")
        rates = schedule.work_plan["role_rates_cents"]
        priced = [_price_entry(member, rates[member["role"]], entries[member["id"]]) for member in schedule.members]
    if (current.get("status") == "SUBMITTED" and current.get("previous_revision") == body.revision
            and current.get("weather_hold_note") == hold_note
            and current["entries"] == priced and current["submitted_by"] == user["sub"]):
        report = current
    else:
        if _closeout(r, schedule):
            raise Conflict("Daily hours are closed because the budget has been finalized.")
        if current.get("revision") != body.revision or not can_submit:
            raise Conflict("These daily hours cannot be edited or have changed. Refresh Timeline.")
        if priced:
            day_plan = _workday_plan(schedule, reports).get(day, {})
            if _has_unscheduled_hours(priced, _unscheduled_crane_members(schedule, day_plan)):
                raise ValidationError("Crane crew hours can only be entered on dates with crane work in the approved plan.")
        if any(entry["overtime_minutes"] and not entry["note"] for entry in priced):
            raise ValidationError("Enter an overtime reason for each crew member with overtime hours.")
        action = "DAILY_HOURS_RESUBMITTED" if editing_submission else "DAILY_HOURS_SUBMITTED"
        report = _save_report(schedule, action, {
            "schedule_version": schedule.version, "work_date": day, "status": "SUBMITTED", "previous_revision": body.revision,
            "entries": priced, "labor_cents": sum(entry["cost_cents"] for entry in priced), "submitted_by": user["sub"],
            **({"weather_hold_note": hold_note} if hold_note else {}),
        })
    subject = "a weather hold" if hold_note else "crew hours"
    review = "Review it" if hold_note else "Review them"
    _notify_once(r, schedule.site_id, f"DAILY_HOURS:{report['revision']}", "PROJECT_MANAGER",
                 f"CX SP submitted {subject} for {schedule.site_id} on {work_date:%d-%m-%Y}. {review} in Timeline.")
    return report


@router.post("/{work_date}/review")
@_serialize_handoff
def review_daily_hours(site_id: str, work_date: date, body: DailyHoursReview,
                       user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    schedule = _check_revision(_approved_schedule(r, site), body.schedule_version, work_date)
    reports = _reports(r, schedule)
    day = work_date.isoformat()
    current = reports.get(day) or {}
    weather_hold = bool(current.get("weather_hold_note"))
    note = body.note.strip()
    if body.decision == "CHANGES_REQUESTED" and not note:
        subject = "what" if weather_hold else "which hours"
        raise ValidationError(f"Enter a reason so CX SP knows {subject} to correct.")
    if (current.get("status") == body.decision and current.get("previous_revision") == body.revision
            and current.get("review_note") == note and current.get("reviewed_by") == user["sub"]):
        report = current
    else:
        if _closeout(r, schedule):
            raise Conflict("Daily hours are closed because the budget has been finalized.")
        if current.get("revision") != body.revision or current.get("status") != "SUBMITTED":
            raise Conflict("These daily hours have already been reviewed or changed. Refresh Timeline.")
        if body.decision == "APPROVED" and not weather_hold:
            day_plan = _workday_plan(schedule, reports).get(day, {})
            if _has_unscheduled_hours(current["entries"], _unscheduled_crane_members(schedule, day_plan)):
                raise ValidationError("Crane work was not scheduled for this date. Request changes to the crane crew hours before approving.")
        action = f"DAILY_HOURS_{body.decision}"
        if weather_hold and body.decision == "APPROVED":
            _next_workday(schedule.end)
            action = WEATHER_HOLD_APPROVED
        report = _save_report(schedule, action, {
            **{key: value for key, value in current.items() if key not in ("revision", "updated_at")},
            "status": body.decision, "previous_revision": body.revision, "review_note": note, "reviewed_by": user["sub"],
        })
    message = "approved" if body.decision == "APPROVED" else "requested changes to"
    subject = "weather hold" if weather_hold else "crew hours"
    _notify_once(r, schedule.site_id, f"DAILY_HOURS:{report['revision']}", "CX_SP",
                 f"The Project Manager {message} the {subject} for {schedule.site_id} on {work_date:%d-%m-%Y}.")
    return report


def _billing_schedule(r: Repository, site: dict, version: str) -> ApprovedSchedule:
    schedule = _approved_schedule(r, site)
    if schedule is None or schedule.version != version:
        raise Conflict("The approved schedule changed. Refresh Timeline before updating the budget.")
    return schedule


def _require_closeout(r: Repository, schedule: ApprovedSchedule) -> dict:
    closeout = _closeout(r, schedule)
    if closeout is None:
        raise Conflict("Finalize the budget before recording an invoice or payment.")
    return closeout


@router.post("/budget/finalize")
@_serialize_handoff
def finalize_budget(site_id: str, body: FinalBudgetIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    schedule = _billing_schedule(r, site, body.schedule_version)
    costs = schedule.work_plan["costs"]
    note = body.adjustment_note.strip()
    crane = body.crane_cents or 0
    current = _closeout(r, schedule)
    if current:
        if (current["report_version"], current["crane_cents"], current["adjustment_cents"], current["adjustment_note"]) == (
                body.report_version, crane, body.adjustment_cents, note):
            return _closeout_view(current)
        raise Conflict("The budget has already been finalized.")
    if not schedule.provider:
        raise ValidationError("Assign a CX SP to the site before finalizing the budget.")
    reports = _reports(r, schedule)
    if _report_version(schedule, reports) != body.report_version:
        raise Conflict("The work dates or daily reports changed. Refresh Timeline before finalizing.")
    if date.today() < schedule.end:
        raise ValidationError("Finalize the budget once the approved work window has ended.")
    planned = _workday_plan(schedule, reports)
    missing = _unapproved_dates(planned, reports)
    if missing:
        raise ValidationError(f"Approve every required daily report before finalizing. Next date: {missing[0]}.")
    if (costs.get("crane_days") or costs.get("crane_cents")) and body.crane_cents is None:
        raise ValidationError("Confirm the actual crane rental amount, including zero if nothing was charged.")
    if body.adjustment_cents and not note:
        raise ValidationError("Explain the other cost adjustment before finalizing.")
    days = [{"work_date": day, "report_revision": report["revision"], **_reported_labor(report)}
            for day, report in sorted(reports.items())]
    regular = sum(day["regular_cents"] for day in days)
    overtime = sum(day["overtime_cents"] for day in days)
    final = regular + overtime + crane + body.adjustment_cents
    if final < 0:
        raise ValidationError("The final approved cost cannot be negative.")
    original = costs["total_cents"]
    original_crane = costs.get("crane_cents", 0)
    saved = _save_closeout(schedule, "FINAL_BUDGET_APPROVED", {
        "schedule_version": schedule.version, "report_version": body.report_version, "payee": schedule.provider,
        "finalized_at": now_iso(), "finalized_by": user["sub"], "work_start_date": schedule.start.isoformat(),
        "work_end_date": schedule.end.isoformat(), "original_cents": original,
        "regular_cents": regular, "overtime_cents": overtime, "crane_cents": crane,
        "labor_variance_cents": regular + overtime - (original - original_crane),
        "crane_variance_cents": crane - original_crane, "adjustment_cents": body.adjustment_cents,
        "adjustment_note": note, "final_cents": final, "variance_cents": final - original,
        "days": days, "invoice": None, "payments": [],
    })
    return _closeout_view(saved)


@router.post("/budget/invoice")
@_serialize_handoff
def record_invoice(site_id: str, body: InvoiceIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    schedule = _billing_schedule(r, site, body.schedule_version)
    current = _require_closeout(r, schedule)
    reference = body.reference.strip()
    if not reference or body.invoice_date > date.today():
        raise ValidationError("Enter an invoice reference and an invoice date that is not in the future.")
    details = {"reference": reference, "invoice_date": body.invoice_date.isoformat(), "amount_cents": body.amount_cents}
    invoice = current["invoice"]
    if invoice:
        if all(invoice[key] == value for key, value in details.items()):
            return _closeout_view(current)
        raise Conflict("A CX SP invoice is already recorded for this budget.")
    if current["revision"] != body.revision:
        raise Conflict("The final budget changed. Refresh Timeline before recording the invoice.")
    if not current["final_cents"] or body.amount_cents != current["final_cents"]:
        raise ValidationError("The invoice amount must match the final approved cost, and a payment must be due.")
    saved = _save_closeout(schedule, "CX_SP_INVOICE_RECORDED", {
        **current, "invoice": {**details, "recorded_by": user["sub"], "recorded_at": now_iso()},
    })
    return _closeout_view(saved)


@router.post("/budget/payment")
@_serialize_handoff
def record_payment(site_id: str, body: PaymentIn, user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    schedule = _billing_schedule(r, site, body.schedule_version)
    current = _require_closeout(r, schedule)
    invoice = current["invoice"]
    if not invoice:
        raise Conflict("Record the CX SP invoice before recording a payment.")
    reference = body.reference.strip()
    if not reference or not (date.fromisoformat(invoice["invoice_date"]) <= body.payment_date <= date.today()):
        raise ValidationError("Enter a payment reference and a date between the invoice date and today.")
    payment_date = body.payment_date.isoformat()
    for payment in current["payments"]:
        if payment["reference"].casefold() == reference.casefold():
            if payment["amount_cents"] == body.amount_cents and payment["payment_date"] == payment_date:
                return _closeout_view(current)
            raise Conflict("That payment reference is already recorded for this invoice.")
    if current["revision"] != body.revision:
        raise Conflict("The invoice balance changed. Refresh Timeline before recording the payment.")
    if body.amount_cents > _closeout_view(current)["outstanding_cents"]:
        raise ValidationError("The payment amount cannot exceed the outstanding CX SP invoice balance.")
    payment = {"reference": reference, "payment_date": payment_date, "amount_cents": body.amount_cents,
               "recorded_by": user["sub"], "recorded_at": now_iso()}
    saved = _save_closeout(schedule, "CX_SP_PAYMENT_RECORDED", {**current, "payments": [*current["payments"], payment]})
    return _closeout_view(saved)
