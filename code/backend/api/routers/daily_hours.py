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
    OVERTIME_RATE_MULTIPLIER,
    REGULAR_WORKDAY_HOURS,
    _current_handoff,
    _notify_once,
    _require_role,
    _saved_decision,
    _serialize_handoff,
)
from scopeiq.common.audit import AuditTrail
from scopeiq.common.errors import Conflict, DataAccessError, ValidationError
from scopeiq.db.repository import Repository

router = APIRouter(prefix="/scheduling/sites/{site_id}/daily-hours", tags=["scheduling"])
ENTITY_TYPE = "SCHEDULING_DAILY_HOURS"
REGULAR_MINUTES = REGULAR_WORKDAY_HOURS * 60


class CrewHoursIn(BaseModel):
    member_id: UUID
    worked_minutes: Annotated[int, Field(strict=True, ge=0, le=1440)]
    note: str = Field(default="", max_length=300)


class DailyHoursSubmission(BaseModel):
    schedule_version: str
    revision: str | None = None
    entries: list[CrewHoursIn] = Field(min_length=1, max_length=600)


class DailyHoursReview(BaseModel):
    schedule_version: str
    revision: str
    decision: Literal["APPROVED", "CHANGES_REQUESTED"]
    note: str = Field(default="", max_length=400)


@dataclass(frozen=True)
class ApprovedSchedule:
    site_id: str
    version: str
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
    return ApprovedSchedule(site["SITE_ID"], version, date.fromisoformat(decision["start_date"]),
                            date.fromisoformat(decision["work_end_date"]), crew["members"], crew.get("role_counts", {}), plan)


def _reports(r: Repository, schedule: ApprovedSchedule) -> dict[str, dict]:
    rows = r.select("AUDIT.AUDIT_LOG", {"SITE_ID": schedule.site_id, "ENTITY_TYPE": ENTITY_TYPE}, order_by="EVENT_TS DESC")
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


def _planned_labor_by_day(schedule: ApprovedSchedule) -> dict[str, int]:
    plan = schedule.work_plan
    rates = plan["role_rates_cents"]
    overtime_hours = max(0, (plan.get("planned_workday_hours") or REGULAR_WORKDAY_HOURS) - REGULAR_WORKDAY_HOURS)
    planned_rates = {role: rate + int(rate * overtime_hours * OVERTIME_RATE_MULTIPLIER / REGULAR_WORKDAY_HOURS + 0.5)
                     for role, rate in rates.items()}
    result = {}
    day = schedule.start
    for workday in plan["days"]:
        while day.weekday() >= 5:
            day += timedelta(days=1)
        staffing = workday.get("staffing")
        if staffing is None:
            staffing = {role: count for role, count in schedule.role_counts.items()
                        if role in rates and (workday.get("crane") or role not in CRANE_CREW_ROLES)}
            staffing.update(workday.get("role_counts", {}))
        result[day.isoformat()] = sum(count * planned_rates[role] for role, count in staffing.items() if role in rates)
        day += timedelta(days=1)
    return result


def _budget(schedule: ApprovedSchedule, reports: dict[str, dict]) -> dict:
    planned = _planned_labor_by_day(schedule)
    approved = {day: report["labor_cents"] for day, report in reports.items() if report["status"] == "APPROVED"}
    total = schedule.work_plan["costs"]["total_cents"]
    return {
        "original_cents": total,
        "approved_labor_cents": sum(approved.values()),
        "pending_labor_cents": sum(report["labor_cents"] for report in reports.values() if report["status"] == "SUBMITTED"),
        "forecast_cents": total + sum(cost - planned.get(day, 0) for day, cost in approved.items()),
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
    pending = sorted(day for day, report in reports.items() if report["status"] == "SUBMITTED")
    manager = user["role"] in ("PROJECT_MANAGER", "ADMIN")
    selected = work_date
    if selected is None:
        selected = date.fromisoformat(pending[0]) if manager and pending else latest
    selected = max(schedule.start, min(selected, latest))
    work_day = selected.isoformat()
    return {
        "available": True, "schedule_version": schedule.version, "start_date": schedule.start.isoformat(),
        "latest_date": latest.isoformat(), "work_date": work_day, "can_enter": _eligible_day(schedule, selected, today),
        "planned_hours": schedule.work_plan.get("planned_workday_hours") or REGULAR_WORKDAY_HOURS,
        "members": [{"id": member["id"], "name": member["name"], "role": member["role"]} for member in schedule.members],
        "report": reports.get(work_day), "pending_dates": pending if manager else [],
        "budget": _budget(schedule, reports) if manager else None,
    }


@router.post("/{work_date}/submit")
@_serialize_handoff
def submit_daily_hours(site_id: str, work_date: date, body: DailyHoursSubmission, user: dict = Depends(_require_role("CX_SP"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    schedule = _check_revision(_approved_schedule(r, site), body.schedule_version, work_date)
    day = work_date.isoformat()
    current = _reports(r, schedule).get(day) or {}
    entries = {entry.member_id.hex: entry for entry in body.entries}
    if len(entries) != len(body.entries) or entries.keys() != {member["id"] for member in schedule.members}:
        raise ValidationError("Enter hours or mark did not work for every member of the finalized crew, once each.")
    rates = schedule.work_plan["role_rates_cents"]
    priced = [_price_entry(member, rates[member["role"]], entries[member["id"]]) for member in schedule.members]
    if (current.get("status") == "SUBMITTED" and current.get("previous_revision") == body.revision
            and current["entries"] == priced and current["submitted_by"] == user["sub"]):
        report = current
    else:
        if current.get("revision") != body.revision or current.get("status") not in (None, "CHANGES_REQUESTED"):
            raise Conflict("These daily hours are already submitted or have changed. Refresh Timeline.")
        report = _save_report(schedule, "DAILY_HOURS_SUBMITTED", {
            "schedule_version": schedule.version, "work_date": day, "status": "SUBMITTED", "previous_revision": body.revision,
            "entries": priced, "labor_cents": sum(entry["cost_cents"] for entry in priced), "submitted_by": user["sub"],
        })
    _notify_once(r, schedule.site_id, f"DAILY_HOURS:{report['revision']}", "PROJECT_MANAGER",
                 f"CX SP submitted crew hours for {schedule.site_id} on {work_date:%d-%m-%Y}. Review them in Timeline.")
    return report


@router.post("/{work_date}/review")
@_serialize_handoff
def review_daily_hours(site_id: str, work_date: date, body: DailyHoursReview,
                       user: dict = Depends(_require_role("PROJECT_MANAGER"))):
    site = check_site_scope(user, site_id.strip().upper())
    r = repo()
    schedule = _check_revision(_approved_schedule(r, site), body.schedule_version, work_date)
    current = _reports(r, schedule).get(work_date.isoformat()) or {}
    note = body.note.strip()
    if body.decision == "CHANGES_REQUESTED" and not note:
        raise ValidationError("Enter a reason so CX SP knows which hours to correct.")
    if (current.get("status") == body.decision and current.get("previous_revision") == body.revision
            and current.get("review_note") == note and current.get("reviewed_by") == user["sub"]):
        report = current
    else:
        if current.get("revision") != body.revision or current.get("status") != "SUBMITTED":
            raise Conflict("These daily hours have already been reviewed or changed. Refresh Timeline.")
        report = _save_report(schedule, f"DAILY_HOURS_{body.decision}", {
            **{key: value for key, value in current.items() if key not in ("revision", "updated_at")},
            "status": body.decision, "previous_revision": body.revision, "review_note": note, "reviewed_by": user["sub"],
        })
    message = "approved" if body.decision == "APPROVED" else "requested changes to"
    _notify_once(r, schedule.site_id, f"DAILY_HOURS:{report['revision']}", "CX_SP",
                 f"The Project Manager {message} the crew hours for {schedule.site_id} on {work_date:%d-%m-%Y}.")
    return report
