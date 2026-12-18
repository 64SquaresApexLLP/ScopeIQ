"""Workflow: available actions, generic transition (site scoping and any entity), history, role inbox."""
from fastapi import APIRouter, Depends

from api.deps import check_site_scope, current_user, my_notifications, repo, scoping_only, workflow
from api.schemas import TransitionIn
from scopeiq.common.context import current
from scopeiq.common.errors import ValidationError, WorkflowError
from scopeiq.db.repository import now_iso
from scopeiq.services import bom_revisions
from scopeiq.workflow.engine import ENTITY_TABLES, admin_review_is_read_only, require_review_write_access

router = APIRouter(prefix="/workflow", tags=["workflow"])

# The BOM revision follows these site actions. It is read-only during review and the Admin locks the approved revision.
# A change request or rework ends in the next revision (the pipeline creates it on the next run).
HANDSHAKE_ACTIONS = ("SUBMIT_REVIEW", "APPROVE_RF", "RETURN_TO_SCOPER", "SUBMIT_TO_SP", "AGREE", "REQUEST_CHANGES", "APPROVE_FBA")
# older sites only: a revision made before revisions followed the site is moved straight to the state these lead to
LEGACY_CATCH_UP = ("AGREE", "APPROVE_FBA")


def _follow_site(site_id: str, action: str, reason_code: str | None, comment: str | None) -> None:
    """Move the site's latest generated BOM revision to the state the workflow reference gives this action (never REV 0)."""
    wf, r = workflow(), repo()
    revs = [x for x in r.select("CORE.BOM_REVISION", {"SITE_ID": site_id}, order_by="REV_NO DESC") if x.get("KIND") != "TOOL_REV0"]
    rows = [t for t in wf.transitions if t["ENTITY_TYPE"] == "BOM_REVISION" and t["ACTION"] == action]
    if not revs or not rows:
        return
    rev = revs[0]
    if any(t["FROM_STATE"] == rev["STATUS"] for t in rows):
        wf.transition("BOM_REVISION", rev["BOM_REV_ID"], action, reason_code=reason_code, comment=comment)
    elif action in LEGACY_CATCH_UP and rev["STATUS"] != rows[0]["TO_STATE"] and not (wf.state_row("BOM_REVISION", rev["STATUS"]) or {}).get("IS_TERMINAL") == "Y":
        # an older revision that never followed the site: move it straight to the state this action leads to. A locked final revision is never touched.
        updates = {"STATUS": rows[0]["TO_STATE"]}
        if wf.is_locked("BOM_REVISION", updates["STATUS"]):
            updates.update(LOCKED=True, APPROVED_AT=now_iso(), APPROVED_BY=current().user_id)
        r.update("CORE.BOM_REVISION", updates, {"BOM_REV_ID": rev["BOM_REV_ID"]})


def _entity(entity: str) -> str:
    e = entity.upper()
    if e not in ENTITY_TABLES:
        raise ValidationError(f"Unknown entity {entity}", details={"allowed": list(ENTITY_TABLES)})
    return e


@router.get("/definition")
def definition(user: dict = Depends(current_user)):
    wf = workflow()
    return {"states": wf.states, "transitions": wf.transitions}


@router.get("/{entity}/{entity_id}/actions")
def actions(entity: str, entity_id: str, user: dict = Depends(current_user)):
    e = _entity(entity)
    table, id_col, st_col = ENTITY_TABLES[e]
    row = repo().get(table, **{id_col: entity_id})
    site_id = entity_id if e == "SITE_SCOPING" else row.get("SITE_ID")
    site = check_site_scope(user, site_id) if site_id else {}
    wf = workflow()
    state = row.get(st_col) or wf.initial_state(e)
    if e == "BOM_REVISION" and admin_review_is_read_only(user["role"], site.get("WORKFLOW_STATE")):
        return {"state": state, "actions": []}
    return {"state": state, "actions": wf.actions(e, state, user["role"])}


@router.post("/{entity}/{entity_id}/transition")
def transition(entity: str, entity_id: str, body: TransitionIn, user: dict = Depends(current_user)):
    e = _entity(entity)
    table, id_col, st_col = ENTITY_TABLES[e]
    row = repo().get(table, **{id_col: entity_id})
    site_id = entity_id if e == "SITE_SCOPING" else (row.get("SITE_ID") if row else None)
    site = check_site_scope(user, site_id) if site_id else {}
    if e in ("SITE_SCOPING", "BOM_REVISION"):
        require_review_write_access(user["role"], site.get("WORKFLOW_STATE"))
    wf = workflow()
    if e == "SITE_SCOPING" and body.action.upper() == "REQUEST_CHANGES":
        state = row.get(st_col) or wf.initial_state(e)
        if not any(item["action"] == "REQUEST_CHANGES" for item in wf.actions(e, state)):
            raise WorkflowError("BOM change requests are unavailable at this stage.")

    # the handshake and the final approval work on a BOM revision: it has to exist, and what goes to the provider is a fresh one
    if e == "SITE_SCOPING" and body.action.upper() in (*HANDSHAKE_ACTIONS, "SUBMIT_REVIEW"):
        r = repo()
        rev = bom_revisions.ensure(r, site_id, user["sub"])
        if body.action.upper() in ("SUBMIT_TO_SP", "AGREE", "APPROVE_RF", "APPROVE_FBA") and not rev:
            raise ValidationError(
                f"Cannot execute '{body.action}': No Bill of Materials (BOM) has been generated for site {site_id}. Please upload documents and run the pipeline first.",
                details={"site_id": site_id, "action": body.action})
        if body.action.upper() == "SUBMIT_TO_SP" and not (r.get("CORE.SITE", SITE_ID=site_id).get("CX_SP") or "").strip():
            raise ValidationError("Choose the service provider for this site before sending the BOM to them.", details={"site_id": site_id})
        if body.action.upper() == "SUBMIT_REVIEW" and rev and not bom_revisions.is_draft(rev):
            raise ValidationError(f"{rev['REV_LABEL']} has already been sent. Start the next revision (or run the pipeline again) before sending the BOM again.",
                                  details={"site_id": site_id, "revision": rev["REV_LABEL"], "status": rev["STATUS"]})
        if body.action.upper() == "SUBMIT_TO_SP" and rev and rev.get("STATUS") not in ("DRAFT", "IN_REVIEW"):
            raise ValidationError(f"{rev['REV_LABEL']} has already been sent. Start the next revision (or run the pipeline again) before sending the BOM again.",
                                  details={"site_id": site_id, "revision": rev["REV_LABEL"], "status": rev["STATUS"]})

    result = wf.transition(e, entity_id, body.action, reason_code=body.reason_code, comment=body.comment)

    # the BOM revision follows the site through the handshake and FBA
    if e == "SITE_SCOPING" and site_id and body.action.upper() in HANDSHAKE_ACTIONS:
        _follow_site(site_id, body.action.upper(), body.reason_code, body.comment)

    return result


@router.get("/{entity}/{entity_id}/history")
def history(entity: str, entity_id: str, user: dict = Depends(scoping_only)):
    e = _entity(entity)
    table, id_col, _ = ENTITY_TABLES[e]
    row = repo().get(table, **{id_col: entity_id})
    site_id = entity_id if e == "SITE_SCOPING" else (row.get("SITE_ID") if row else None)
    if site_id:
        check_site_scope(user, site_id)
    return workflow().history(e, entity_id)


@router.get("/inbox")
def inbox(unread_only: bool = True, limit: int = 100, site_id: str | None = None, user: dict = Depends(current_user)):
    notifications = my_notifications(user, unread_only)
    if site_id is not None:
        sid = site_id.strip().upper()
        notifications = [notice for notice in notifications if notice.get("SITE_ID") == sid]
    return notifications[:limit]


@router.post("/inbox/{notification_id}/read")
def mark_read(notification_id: str, user: dict = Depends(current_user)):
    repo().update("WF.NOTIFICATION", {"READ_AT": now_iso()}, {"NOTIFICATION_ID": notification_id})
    return {"notification_id": notification_id, "read": True}
