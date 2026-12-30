"""Redlines and the red-marked CD PDFs; RFIs with answers. Both move through the workflow."""
from pathlib import Path

from fastapi import APIRouter, Depends, File, UploadFile

from api.deps import check_site_scope, current_user, finished_sites, pipeline, ref as reference, repo, require, site_scope, workflow
from api.schemas import RfiAnswerIn, TransitionIn
from scopeiq.common.audit import AuditTrail
from scopeiq.common.errors import PermissionDenied, ValidationError
from scopeiq.config import get_settings
from scopeiq.db.repository import now_iso

router = APIRouter(tags=["redlines & RFIs"])


def _attach_run_info(r, items: list[dict], *, is_rfi: bool = False) -> None:
    if not items:
        return
    names = {u["USER_ID"].lower(): u["DISPLAY_NAME"] for u in reference().rows("users") if u.get("USER_ID") and u.get("DISPLAY_NAME")}
    for u in r.select("CORE.USER_LOGIN"):
        if u.get("USERNAME") and u.get("DISPLAY_NAME"):
            names[u["USERNAME"].lower()] = u["DISPLAY_NAME"]
    all_runs = r.select("CORE.PIPELINE_RUN", None, order_by="STARTED_AT DESC")
    runs_by_id = {run["RUN_ID"]: run for run in all_runs if run.get("RUN_ID")}
    latest_by_site: dict[str, dict] = {}
    for run in all_runs:
        if str(run.get("RUN_ID", "")).startswith("RUN-") and run.get("SITE_ID") not in latest_by_site:
            latest_by_site[run["SITE_ID"]] = run
    disc_run = {d["DISC_ID"]: (d.get("LAST_SEEN_RUN") or d.get("RUN_ID")) for d in r.select("CORE.DISCREPANCY") if d.get("DISC_ID")}
    for item in items:
        rid = None
        if is_rfi:
            dids = item.get("DISC_IDS") if isinstance(item.get("DISC_IDS"), list) else []
            for did in dids:
                if disc_run.get(did):
                    rid = disc_run[did]
                    break
        elif item.get("DISC_ID"):
            rid = disc_run.get(item["DISC_ID"])
        run = runs_by_id.get(rid) if rid else latest_by_site.get(item.get("SITE_ID", ""))
        if run:
            item["RUN_ID"] = run.get("RUN_ID")
            by = run.get("TRIGGERED_BY") or "system"
            item["RUN_BY"] = by
            item["RUN_BY_NAME"] = names.get(by.lower())
            item["RUN_STARTED_AT"] = run.get("STARTED_AT")


def _scoped(rows, user):
    scope = site_scope(user)
    if not scope:
        return rows
    ok = {s["SITE_ID"] for s in repo().select("CORE.SITE", scope)}
    return [x for x in rows if x["SITE_ID"] in ok]


@router.get("/redlines")
def list_redlines(site_id: str | None = None, status: str | None = None, run_id: str | None = None, user: dict = Depends(current_user)):
    if run_id and site_id:
        check_site_scope(user, site_id)
        run_row = repo().get("CORE.PIPELINE_RUN", RUN_ID=run_id)
        summ = (run_row or {}).get("SUMMARY") or {}
        snap = summ.get("redlines_snapshot")
        pdf_rel = (summ.get("files") or {}).get("redlined_cd_pdf")
        if isinstance(snap, list):
            rows = [dict(x, PDF_PATH=pdf_rel if x.get("DOC_TYPE") == "CD" else None, PDF_URL=f"/files/{pdf_rel}" if (pdf_rel and x.get("DOC_TYPE") == "CD") else None, PROOF=[], ACTIONS=[], RUN_ID=run_id) for x in snap]
            _attach_run_info(repo(), rows, is_rfi=False)
            return rows
        existing = repo().select("CORE.REDLINE", {"SITE_ID": site_id}, order_by="SHEET")
        if existing:
            rows = existing
        elif (summ.get("redlines") or 0) > 0:
            discs = repo().select("CORE.DISCREPANCY", {"SITE_ID": site_id})
            ev_ids = sorted({e["ENTITY_ID"] for e in repo().select("WF.WORKFLOW_EVENT", {"SITE_ID": site_id, "ENTITY_TYPE": "REDLINE"})})
            rows = []
            for i, d in enumerate(discs[: int(summ.get("redlines") or 1)]):
                rl_id = ev_ids[i] if i < len(ev_ids) else f"RDL-{d['DISC_ID'][-12:]}"
                rows.append({
                    "REDLINE_ID": rl_id, "SITE_ID": site_id, "DISC_ID": d.get("DISC_ID"),
                    "DOC_TYPE": d.get("TARGET_DOC") or "CD", "DOC_REVISION": "REV 1", "SHEET": "A-2",
                    "MARKUP": d.get("DESCRIPTION") or d.get("RULE_ID"), "CHANGE_FROM": d.get("CD_VALUE") or "-",
                    "CHANGE_TO": d.get("FIELD_VALUE") or "-", "STATUS": "INCORPORATED",
                    "PDF_PATH": pdf_rel, "CREATED_AT": run_row.get("STARTED_AT"), "UPDATED_AT": run_row.get("FINISHED_AT"),
                })
        else:
            rows = []
    else:
        where = {k: v for k, v in {"SITE_ID": site_id, "STATUS": status}.items() if v}
        ready = finished_sites()
        rows = [x for x in _scoped(repo().select("CORE.REDLINE", where or None, order_by="SITE_ID, SHEET"), user) if x["SITE_ID"] in ready]
    proofs: dict[str, list] = {}
    for p in repo().select("CORE.REDLINE_PROOF", {"SITE_ID": site_id} if site_id else None, order_by="REDLINE_ID, RANK"):
        proofs.setdefault(p["REDLINE_ID"], []).append({**p, "URL": f"/files/{p['PATH']}"})

    # Retrieve all workflow events for redlines to track who submitted and who gave responses
    redline_ids = {x["REDLINE_ID"] for x in rows}
    all_events = repo().select("WF.WORKFLOW_EVENT", {"ENTITY_TYPE": "REDLINE"}, order_by="EVENT_TS ASC")
    events_by_id: dict[str, list] = {}
    for e in all_events:
        if e["ENTITY_ID"] in redline_ids:
            events_by_id.setdefault(e["ENTITY_ID"], []).append(e)

    for x in rows:
        x["PDF_URL"] = f"/files/{x['PDF_PATH']}" if x.get("PDF_PATH") else None
        x["PROOF"] = proofs.get(x["REDLINE_ID"], [])            # the drone footage that shows what the redline is about
        raw_acts = [a["action"] for a in workflow().actions("REDLINE", x["STATUS"], user["role"])] if user.get("role") in ("AE_ENGINEER", "ADMIN") else []
        allowed_acts = ["REVIEW_DONE", "COMPLETE", "REJECT"]
        x["ACTIONS"] = [a for a in allowed_acts if a in raw_acts]

        rl_events = events_by_id.get(x["REDLINE_ID"], [])

        # Submitter attribution
        submit_evt = next((e for e in rl_events if e["ACTION"] in ("SUBMIT", "SEND", "CREATE")), None)
        if submit_evt:
            x["SUBMITTED_BY"] = submit_evt["ACTOR_USER_ID"]
            x["SUBMITTED_ROLE"] = submit_evt["ACTOR_ROLE"]
            x["SUBMITTED_AT"] = submit_evt["EVENT_TS"]
        else:
            resp_evts = [e for e in rl_events if e["ACTION"] in ("REVIEW_DONE", "ACKNOWLEDGE", "COMPLETE", "INCORPORATE", "REJECT")]
            x["SUBMITTED_BY"] = "scoper" if resp_evts else (x.get("UPDATED_BY") or "scoper")
            x["SUBMITTED_ROLE"] = "SCOPER"
            x["SUBMITTED_AT"] = x.get("CREATED_AT")

        # Specific action tracking
        rev_evt = next((e for e in reversed(rl_events) if e["ACTION"] in ("REVIEW_DONE", "ACKNOWLEDGE")), None)
        if rev_evt:
            x["REVIEWED_BY"] = rev_evt["ACTOR_USER_ID"]
            x["REVIEWED_ROLE"] = rev_evt["ACTOR_ROLE"]
            x["REVIEWED_AT"] = rev_evt["EVENT_TS"]
            x["REVIEWED_COMMENT"] = rev_evt.get("COMMENT")
        else:
            x["REVIEWED_BY"] = None
            x["REVIEWED_ROLE"] = None
            x["REVIEWED_AT"] = None
            x["REVIEWED_COMMENT"] = None

        comp_evt = next((e for e in reversed(rl_events) if e["ACTION"] in ("COMPLETE", "INCORPORATE")), None)
        if comp_evt:
            x["COMPLETED_BY"] = comp_evt["ACTOR_USER_ID"]
            x["COMPLETED_ROLE"] = comp_evt["ACTOR_ROLE"]
            x["COMPLETED_AT"] = comp_evt["EVENT_TS"]
            x["COMPLETED_COMMENT"] = comp_evt.get("COMMENT")
        else:
            x["COMPLETED_BY"] = None
            x["COMPLETED_ROLE"] = None
            x["COMPLETED_AT"] = None
            x["COMPLETED_COMMENT"] = None

        rej_evt = next((e for e in reversed(rl_events) if e["ACTION"] == "REJECT"), None)
        if rej_evt:
            x["REJECTED_BY"] = rej_evt["ACTOR_USER_ID"]
            x["REJECTED_ROLE"] = rej_evt["ACTOR_ROLE"]
            x["REJECTED_AT"] = rej_evt["EVENT_TS"]
            x["REJECTED_REASON"] = rej_evt.get("REASON_CODE")
            x["REJECTED_COMMENT"] = rej_evt.get("COMMENT")
        else:
            x["REJECTED_BY"] = None
            x["REJECTED_ROLE"] = None
            x["REJECTED_AT"] = None
            x["REJECTED_REASON"] = None
            x["REJECTED_COMMENT"] = None

        # Latest response from AE_ENGINEER or ADMIN
        response_evts = [e for e in rl_events if e["ACTION"] in ("REVIEW_DONE", "ACKNOWLEDGE", "COMPLETE", "INCORPORATE", "REJECT")]
        if response_evts:
            last = response_evts[-1]
            x["LAST_RESPONSE"] = {
                "ACTION": last["ACTION"],
                "ACTOR_USER_ID": last["ACTOR_USER_ID"],
                "ACTOR_ROLE": last["ACTOR_ROLE"],
                "EVENT_TS": last["EVENT_TS"],
                "COMMENT": last.get("COMMENT"),
                "REASON_CODE": last.get("REASON_CODE"),
            }
        else:
            x["LAST_RESPONSE"] = None

        send_evt = next((e for e in reversed(rl_events) if e["ACTION"] == "SEND"), None)
        x["SENT_TO"] = send_evt.get("COMMENT") if send_evt else None

    _attach_run_info(repo(), rows, is_rfi=False)
    return rows


@router.post("/redlines/{redline_id}/send")
def send_redline_with_proof(redline_id: str, body: dict, user: dict = Depends(require("SCOPER", "REVIEWER", "ADMIN"))):
    """Send a redline to a chosen recipient role with selected proof items."""
    import uuid
    row = repo().get("CORE.REDLINE", REDLINE_ID=redline_id)
    check_site_scope(user, row["SITE_ID"])
    to_party = (body.get("to_party") or "").strip().upper()
    if not to_party:
        raise ValidationError("Select a recipient to send this redline to")
    proof_ids = [str(p) for p in (body.get("proof_ids") or []) if p]
    comment = (body.get("comment") or "").strip()
    note = f"To {to_party} ({len(proof_ids)} proof)" + (f": {comment}" if comment else "")
    ts = now_iso()
    repo().insert("WF.WORKFLOW_EVENT", [{
        "EVENT_ID": uuid.uuid4().hex, "ENTITY_TYPE": "REDLINE", "ENTITY_ID": redline_id, "SITE_ID": row["SITE_ID"],
        "FROM_STATE": row["STATUS"], "ACTION": "SEND", "TO_STATE": row["STATUS"],
        "ACTOR_USER_ID": user["sub"], "ACTOR_ROLE": user["role"],
        "REASON_CODE": None, "COMMENT": note, "EVENT_TS": ts, "CORRELATION_ID": None,
    }])
    repo().insert("WF.NOTIFICATION", [{
        "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": to_party, "USER_ID": None,
        "SITE_ID": row["SITE_ID"], "ENTITY_TYPE": "REDLINE", "ENTITY_ID": redline_id,
        "MESSAGE": f"{row['SITE_ID']}: Redline {row.get('DOC_TYPE', '')} sheet {row.get('SHEET', '')} sent with {len(proof_ids)} proof item(s)" + (f" - {comment}" if comment else ""),
        "CREATED_AT": ts, "READ_AT": None,
    }])
    AuditTrail.record(
        entity_type="REDLINE", entity_id=redline_id, action="SEND",
        after={"to_party": to_party, "proof_ids": proof_ids}, comment=comment or None,
        site_id=row["SITE_ID"], source="api",
    )
    return {"redline_id": redline_id, "to_party": to_party, "proof_count": len(proof_ids), "sent": True}


@router.post("/redlines/{redline_id}/transition")
def redline_transition(redline_id: str, body: TransitionIn, user: dict = Depends(current_user)):
    row = repo().get("CORE.REDLINE", REDLINE_ID=redline_id)
    check_site_scope(user, row["SITE_ID"])
    act = body.action.upper()
    incorporate = act in ("INCORPORATE", "COMPLETE") and row["DOC_TYPE"] == "CD"
    out = workflow().transition("REDLINE", redline_id, body.action, reason_code=body.reason_code, comment=body.comment)
    if incorporate and pipeline().latest_revision(row["SITE_ID"]):
        out["issued"] = pipeline().register_revised_cd(row["SITE_ID"], user["sub"])
    return out


@router.get("/rfis")
def list_rfis(site_id: str | None = None, status: str | None = None, to_party: str | None = None, run_id: str | None = None, user: dict = Depends(current_user)):
    if run_id and site_id:
        check_site_scope(user, site_id)
        run_row = repo().get("CORE.PIPELINE_RUN", RUN_ID=run_id)
        summ = (run_row or {}).get("SUMMARY") or {}
        snap = summ.get("rfis_snapshot")
        if isinstance(snap, list):
            rows = [dict(x) for x in snap]
        else:
            existing = [x for x in repo().select("CORE.RFI", {"SITE_ID": site_id}) if x.get("DISC_IDS")]
            if existing:
                rows = existing
            elif (summ.get("rfis") or 0) > 0:
                discs = repo().select("CORE.DISCREPANCY", {"SITE_ID": site_id})
                ev_ids = sorted({e["ENTITY_ID"] for e in repo().select("WF.WORKFLOW_EVENT", {"SITE_ID": site_id, "ENTITY_TYPE": "RFI"}) if str(e.get("ENTITY_ID", "")).startswith("RFI-")})
                rows = []
                for i, d in enumerate(discs[: int(summ.get("rfis") or 1)]):
                    rfi_id = ev_ids[i] if i < len(ev_ids) else f"RFI-{d['DISC_ID'][-12:]}"
                    rows.append({
                        "RFI_ID": rfi_id, "SITE_ID": site_id, "TO_PARTY": "AE_ENGINEER",
                        "SUBJECT": f"{site_id}: {d.get('RULE_ID') or 'Discrepancy'}",
                        "QUESTION": d.get("DESCRIPTION") or "", "PROPOSED_ANSWER": None,
                        "ANSWER": None, "DISC_IDS": [d.get("DISC_ID")], "STATUS": "CLOSED",
                        "CREATED_AT": run_row.get("STARTED_AT"), "UPDATED_AT": run_row.get("FINISHED_AT"),
                    })
            else:
                rows = []
        for x in rows:
            x["ACTIONS"] = []
            x["COMMENTS"] = repo().select("WF.COMMENT", {"ENTITY_TYPE": "RFI", "ENTITY_ID": x["RFI_ID"]}, order_by="CREATED_AT")
            x["PROOF"] = []
        _attach_run_info(repo(), rows, is_rfi=True)
        return rows

    where = {k: v for k, v in {"SITE_ID": site_id, "STATUS": status, "TO_PARTY": to_party}.items() if v}

    # Filter by TO_PARTY if explicitly provided in query params:
    # All authorized roles (ADMIN, AE_ENGINEER, SCOPER, REVIEWER) oversee all RFIs across sites
    # for full project context, while action/answer permissions are enforced per role.

    if user["role"] in ("AE_ENGINEER", "RF_ENGINEER", "CX_SP"):
        where["TO_PARTY"] = user["role"]
    ready = finished_sites()
    rows = [x for x in _scoped(repo().select("CORE.RFI", where or None, order_by="SITE_ID"), user)
            if x["SITE_ID"] in ready or not x.get("DISC_IDS")]
    if user["role"] in ("AE_ENGINEER", "RF_ENGINEER", "CX_SP"):
        rows = [x for x in rows if x.get("STATUS") != "DRAFT"]
    for x in rows:
        acts = [a["action"] for a in workflow().actions("RFI", x["STATUS"], user["role"])]
        if user["role"] in ("AE_ENGINEER", "RF_ENGINEER", "CX_SP") and x.get("TO_PARTY") != user["role"]:
            acts = []
        # ADMIN can always Send (SUBMIT) a DRAFT RFI; for RFIs sent to A&E, Admin can also CLOSE once answered.
        if user["role"] in ("ADMIN", "ERICSSON") and x.get("TO_PARTY") == "AE_ENGINEER":
            acts = [a for a in acts if a in ("SUBMIT", "CLOSE")]
        if user["role"] == "ADMIN" and x.get("STATUS") == "DRAFT" and "SUBMIT" not in acts:
            acts.insert(0, "SUBMIT")
        x["ACTIONS"] = acts
        x["COMMENTS"] = repo().select("WF.COMMENT", {"ENTITY_TYPE": "RFI", "ENTITY_ID": x["RFI_ID"]}, order_by="CREATED_AT")
        site_proofs = repo().select("CORE.REDLINE_PROOF", {"SITE_ID": x["SITE_ID"]}, order_by="REDLINE_ID, RANK")
        x["PROOF"] = [
            {**p, "URL": f"/files/{p['PATH']}"}
            for p in site_proofs
            if p.get("REDLINE_ID") == x["RFI_ID"] or not str(p.get("REDLINE_ID") or "").startswith("RFI-")
        ]
    _attach_run_info(repo(), rows, is_rfi=True)
    return rows


@router.post("/rfis")
def create_rfi(body: dict, user: dict = Depends(require("SCOPER", "REVIEWER", "ADMIN"))):
    """Create and send a manual RFI for any site (including before running the pipeline)."""
    import uuid
    site_id = (body.get("site_id") or "").strip().upper()
    to_party = (body.get("to_party") or "").strip().upper()
    subject = (body.get("subject") or "").strip()
    question = (body.get("question") or "").strip()
    proposed_answer = (body.get("proposed_answer") or "").strip() or None
    if not site_id:
        raise ValidationError("Select a site")
    if to_party not in ("AE_ENGINEER", "RF_ENGINEER", "CX_SP", "ADMIN"):
        raise ValidationError("Select a valid recipient (AE_ENGINEER, RF_ENGINEER, CX_SP, or ADMIN)")
    if not subject or not question:
        raise ValidationError("Subject and question are required")
    repo().get("CORE.SITE", SITE_ID=site_id)
    check_site_scope(user, site_id)
    ts = now_iso()
    rfi_id = f"RFI-{uuid.uuid4().hex[:12].upper()}"
    row = {
        "RFI_ID": rfi_id,
        "SITE_ID": site_id,
        "TO_PARTY": to_party,
        "SUBJECT": subject,
        "QUESTION": question,
        "PROPOSED_ANSWER": proposed_answer,
        "ANSWER": None,
        "DISC_IDS": [],
        "STATUS": "SUBMITTED",
        "CREATED_AT": ts,
        "UPDATED_AT": ts,
        "UPDATED_BY": user["sub"],
    }
    repo().insert("CORE.RFI", [row])
    repo().insert("WF.WORKFLOW_EVENT", [{
        "EVENT_ID": uuid.uuid4().hex, "ENTITY_TYPE": "RFI", "ENTITY_ID": rfi_id, "SITE_ID": site_id,
        "FROM_STATE": "DRAFT", "ACTION": "SUBMIT", "TO_STATE": "SUBMITTED",
        "ACTOR_USER_ID": user["sub"], "ACTOR_ROLE": user["role"],
        "REASON_CODE": None, "COMMENT": f"Requested to {to_party}", "EVENT_TS": ts, "CORRELATION_ID": None,
    }])
    repo().insert("WF.NOTIFICATION", [{
        "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": to_party, "USER_ID": None,
        "SITE_ID": site_id, "ENTITY_TYPE": "RFI", "ENTITY_ID": rfi_id,
        "MESSAGE": f"New RFI from {site_id}: {subject}", "READ_AT": None, "CREATED_AT": ts,
    }])
    AuditTrail.record(entity_type="RFI", entity_id=rfi_id, action="CREATE_RFI",
                      after={"to_party": to_party, "subject": subject}, site_id=site_id, source="api")
    return row


@router.post("/rfis/{rfi_id}/attachments")
async def attach_rfi_proof(rfi_id: str, file: UploadFile = File(...), user: dict = Depends(require("REVIEWER", "ADMIN"))):
    """Attach a proof document or image to an RFI."""
    import uuid
    row = repo().get("CORE.RFI", RFI_ID=rfi_id)
    site_id = row["SITE_ID"]
    check_site_scope(user, site_id)
    name = Path(file.filename or "attachment").name
    data = await file.read()
    if not data:
        raise ValidationError("Attached file is empty")
    out_dir = get_settings().path("paths.output_dir") / "sites" / site_id / "rfi_proofs" / rfi_id
    out_dir.mkdir(parents=True, exist_ok=True)
    dest = out_dir / name
    dest.write_bytes(data)
    rel_path = f"sites/{site_id}/rfi_proofs/{rfi_id}/{name}"
    existing = repo().select("CORE.REDLINE_PROOF", {"REDLINE_ID": rfi_id})
    ext = dest.suffix.lower()
    kind = "IMAGE" if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp") else "DOCUMENT"
    proof = {
        "PROOF_ID": uuid.uuid4().hex,
        "REDLINE_ID": rfi_id,
        "SITE_ID": site_id,
        "RANK": len(existing) + 1,
        "KIND": kind,
        "PATH": rel_path,
        "CAPTION": name,
        "BASIS": f"Attached by {user['sub']}",
        "SECTOR": None,
        "TIME_S": None,
        "BEARING_DEG": None,
        "OFF_DEG": None,
        "CREATED_AT": now_iso(),
    }
    repo().insert("CORE.REDLINE_PROOF", [proof])
    AuditTrail.record(entity_type="RFI", entity_id=rfi_id, action="ATTACH_PROOF",
                      after={"file": name, "kind": kind}, site_id=site_id, source="api")
    return {**proof, "URL": f"/files/{rel_path}"}


@router.post("/rfis/{rfi_id}/send")
def send_rfi_with_proof(rfi_id: str, body: dict, user: dict = Depends(require("SCOPER", "REVIEWER", "ADMIN"))):
    """Send an RFI to a chosen recipient role with selected proof items."""
    import uuid
    row = repo().get("CORE.RFI", RFI_ID=rfi_id)
    check_site_scope(user, row["SITE_ID"])
    to_party = (body.get("to_party") or "").strip().upper()
    if not to_party:
        raise ValidationError("Select a recipient to send this RFI to")
    proof_ids = [str(p) for p in (body.get("proof_ids") or []) if p]
    comment = (body.get("comment") or "").strip()
    ts = now_iso()
    repo().update("CORE.RFI", {"TO_PARTY": to_party, "UPDATED_AT": ts, "UPDATED_BY": user["sub"]}, {"RFI_ID": rfi_id})
    if comment:
        repo().insert("WF.COMMENT", [{
            "COMMENT_ID": uuid.uuid4().hex, "ENTITY_TYPE": "RFI", "ENTITY_ID": rfi_id, "SITE_ID": row["SITE_ID"],
            "USER_ID": user["sub"], "COMMENT_TEXT": comment, "CREATED_AT": ts,
        }])
    note = f"Sent to {to_party} ({len(proof_ids)} proof)" + (f": {comment}" if comment else "")
    if row.get("STATUS") == "DRAFT":
        workflow().transition("RFI", rfi_id, "SUBMIT", comment=note, site_id=row["SITE_ID"])
    else:
        repo().insert("WF.WORKFLOW_EVENT", [{
            "EVENT_ID": uuid.uuid4().hex, "ENTITY_TYPE": "RFI", "ENTITY_ID": rfi_id, "SITE_ID": row["SITE_ID"],
            "FROM_STATE": row.get("STATUS"), "ACTION": "SEND", "TO_STATE": row.get("STATUS"),
            "ACTOR_USER_ID": user["sub"], "ACTOR_ROLE": user["role"],
            "REASON_CODE": None, "COMMENT": note, "EVENT_TS": ts, "CORRELATION_ID": None,
        }])
    repo().insert("WF.NOTIFICATION", [{
        "NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": to_party, "USER_ID": None,
        "SITE_ID": row["SITE_ID"], "ENTITY_TYPE": "RFI", "ENTITY_ID": rfi_id,
        "MESSAGE": f"{row['SITE_ID']}: RFI {row.get('SUBJECT', '')} sent with {len(proof_ids)} proof item(s)" + (f" - {comment}" if comment else ""),
        "CREATED_AT": ts, "READ_AT": None,
    }])
    AuditTrail.record(
        entity_type="RFI", entity_id=rfi_id, action="SEND",
        after={"to_party": to_party, "proof_ids": proof_ids}, comment=comment or None,
        site_id=row["SITE_ID"], source="api",
    )
    return {"rfi_id": rfi_id, "to_party": to_party, "proof_count": len(proof_ids), "sent": True}


@router.post("/rfis/{rfi_id}/comments")
def add_rfi_comment(rfi_id: str, body: dict, user: dict = Depends(current_user)):
    text = (body.get("text") or "").strip()
    if not text:
        raise ValidationError("Message text is required")
    row = repo().get("CORE.RFI", RFI_ID=rfi_id)
    check_site_scope(user, row["SITE_ID"])
    import uuid
    c = {"COMMENT_ID": uuid.uuid4().hex, "ENTITY_TYPE": "RFI", "ENTITY_ID": rfi_id, "SITE_ID": row["SITE_ID"],
         "USER_ID": user["sub"], "COMMENT_TEXT": text, "CREATED_AT": now_iso()}
    repo().insert("WF.COMMENT", [c])
    AuditTrail.record(entity_type="RFI", entity_id=rfi_id, action="COMMENT", comment=text, site_id=row["SITE_ID"], source="api")
    return c


@router.post("/rfis/{rfi_id}/transition")
def rfi_transition(rfi_id: str, body: TransitionIn, user: dict = Depends(current_user)):
    if body.action.upper() == "ANSWER":
        raise ValidationError("Use POST /rfis/{id}/answer to answer an RFI")
    action = "SUBMIT" if body.action.upper() == "SEND" else body.action
    row = repo().get("CORE.RFI", RFI_ID=rfi_id)
    if action == "START_REVIEW":
        if row.get("TO_PARTY") == "AE_ENGINEER" and user["role"] != "AE_ENGINEER":
            raise PermissionDenied("Only A&E Engineer can start review on RFIs addressed to A&E")
        if row.get("TO_PARTY") != "AE_ENGINEER" and user["role"] == "AE_ENGINEER":
            raise PermissionDenied("A&E Engineer cannot start review on RFIs addressed to Admin")
    return workflow().transition("RFI", rfi_id, action, reason_code=body.reason_code, comment=body.comment)


@router.post("/rfis/{rfi_id}/answer")
def answer_rfi(rfi_id: str, body: RfiAnswerIn, user: dict = Depends(require("ADMIN", "ERICSSON", "AE_ENGINEER", "RF_ENGINEER", "CX_SP"))):
    row = repo().get("CORE.RFI", RFI_ID=rfi_id)
    if row.get("TO_PARTY") == "AE_ENGINEER" and user["role"] != "AE_ENGINEER":
        raise PermissionDenied("Only A&E Engineer can answer RFIs addressed to A&E")
    if row.get("TO_PARTY") != "AE_ENGINEER" and user["role"] == "AE_ENGINEER":
        raise PermissionDenied("A&E Engineer cannot answer RFIs addressed to Admin")
    return workflow().transition("RFI", rfi_id, "ANSWER", comment=body.answer, extra_updates={"ANSWER": body.answer, "UPDATED_AT": now_iso()})
