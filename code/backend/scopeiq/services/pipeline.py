"""Pipeline orchestration and persistence (guide section 7, steps 1-6; 7-9 are the workflow).

run_site():  Ingest -> Extract -> Reconcile -> Delta -> Generate (AS_DRAWN + FINAL) -> REV 0 check ->
             Estimate -> draft redlines/RFIs -> persist -> files -> advance SITE_SCOPING workflow.

Re-running a site is safe: discrepancy, redline, RFI and EHS ids are stable, so human decisions (status,
reason, assignee) survive; a generated BOM revision still in DRAFT is refreshed in place, while an approved
or locked one is never touched and the run creates the next revision instead.
"""
from __future__ import annotations

import contextvars
import dataclasses
import json
import shutil
import threading
import uuid
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path

from scopeiq.common.audit import AuditTrail
from scopeiq.common.context import bind, current
from scopeiq.common.errors import AppError, ErrorRecorder, NotFound, ValidationError, WorkflowError
from scopeiq.common.ids import stable_id
from scopeiq.common.logging import get_logger, log_call
from scopeiq.config import get_settings
from scopeiq.db.repository import Repository, now_iso
from scopeiq.domain import BomLine, Discrepancy, Redline, SiteFacts
from scopeiq.engine import bom as bom_engine
from scopeiq.engine.comparisons import build_comparisons
from scopeiq.engine.design import AS_DRAWN, FINAL, build_model, compute_delta
from scopeiq.engine.drivers import build_drivers, estimate, site_requirements
from scopeiq.engine.facts import build_site_facts, require_documents
from scopeiq.engine.reconcile import reconcile
from scopeiq.engine.proof import Proof, attach_proofs, read_stills, remove_proofs
from scopeiq.bom.design_stage import design_items, read_design_documents
from scopeiq.bom.engine import generate as generate_bom_lines
from scopeiq.bom.export import write_bom_workbook
from scopeiq.bom.rulebook import Rulebook, load_rulebook
from scopeiq.engine.redlines import decide, draft_redlines_and_rfis
from scopeiq.engine.revisions import build_rev1, validate_rev0
from scopeiq.extract.registry import register_site_folder
from scopeiq.extract.sitetracker import SiteTracker
from scopeiq.outputs.cd_revision import write_revised_cd
from scopeiq.outputs.exports import write_bom_xlsx, write_site_package
from scopeiq.outputs.redline_markup import remove_redlined_cd, render_sheet_previews, write_redlined_cd
from scopeiq.reference.loader import ReferenceData
from scopeiq.services import bom_revisions
from scopeiq.workflow.engine import WorkflowEngine

log = get_logger("pipeline")

ALL_STEP_DEFS = [("INGEST", "Ingest documents"), ("EXTRACT", "Extract values"), ("RECONCILE", "Reconcile sources"),
                 ("REDLINES", "Redlines and RFIs"), ("DESIGN", "Extract RFDS and MA/SA"), ("BOM", "Generate BOM"), ("DELTA", "Design delta"), ("GENERATE", "Generate BOM"), ("ESTIMATE", "Estimate"),
                 ("PERSIST", "Save results"), ("FILES", "Write files")]
LAST_STAGE = "BOM"                # the run ends here for now; the later stages stay in the code and come back by changing this
STEP_DEFS = ALL_STEP_DEFS[:[k for k, _ in ALL_STEP_DEFS].index(LAST_STAGE) + 1]


def stage_on(key: str) -> bool:
    return key in dict(STEP_DEFS)


APPLY_PREFIX = "CDREV-"             # run ids of 'implement changes' jobs (pipeline runs start with RUN-)
APPLY_STEP_DEFS = [("LOAD", "Load drawing and redlines"), ("APPLY", "Apply approved redlines"), ("FILES", "Write revised drawing")]
_ACTIVE: dict[str, str] = {}          # site -> run id of the background job in progress (one at a time per site)
_ACTIVE_LOCK = threading.Lock()


def _disc_from_row(d: dict) -> Discrepancy:
    unwrap = lambda v: v.get("v") if isinstance(v, dict) and set(v) == {"v"} else v  # noqa: E731 - EXPECTED / FOUND are stored as {"v": value}
    return Discrepancy(d["DISC_ID"], d["SITE_ID"], d["RULE_ID"], d["FAMILY"] or "", d["SEVERITY"] or "", d["OUTCOME"] or "", d["TITLE"] or "",
                       d["DESCRIPTION"] or "", sector=d.get("SECTOR"), position=d.get("POSITION"), expected=unwrap(d.get("EXPECTED")),
                       found=unwrap(d.get("FOUND")), governing=d.get("GOVERNING") or "", sources=d.get("SOURCES") or [],
                       target_doc=d.get("TARGET_DOC") or "", target_sheet=d.get("TARGET_SHEET") or "", bom_impact=d.get("BOM_IMPACT") or "",
                       status=d.get("STATUS") or "OPEN", confidence=d.get("CONFIDENCE") or 1.0)


def _doc_path(f: SiteFacts, d, sites_dir: Path) -> Path:
    return Path(f.site["doc_paths"].get(d.doc_id) or sites_dir / f.site_id / Path(*Path(d.rel_path).parts[2:]))


def _count(values) -> dict:
    out: dict = {}
    for v in values:
        out[v] = out.get(v, 0) + 1
    return out


class RunProgress:
    """Per-step progress of one run, written to CORE.PIPELINE_RUN.STEPS after every change so the app can poll it.
    Each step: key, label, status (PENDING | RUNNING | DONE | FAILED), started_at, finished_at, duration_ms, message, counts."""

    def __init__(self, repo: Repository, run_id: str, defs: list[tuple[str, str]] | None = None):
        self.repo, self.run_id, self.steps = repo, run_id, RunProgress.initial(defs)

    @staticmethod
    def initial(defs: list[tuple[str, str]] | None = None) -> list[dict]:
        return [{"key": k, "label": label, "status": "PENDING", "started_at": None, "finished_at": None, "duration_ms": None,
                 "message": "", "counts": {}} for k, label in (defs or STEP_DEFS)]

    def _flush(self) -> None:
        self.repo.update("CORE.PIPELINE_RUN", {"STEPS": self.steps}, {"RUN_ID": self.run_id})

    def _get(self, key: str) -> dict:
        return next(s for s in self.steps if s["key"] == key)

    def start(self, key: str) -> None:
        s = self._get(key)
        s.update(status="RUNNING", started_at=now_iso())
        self._flush()

    def finish(self, key: str, message: str = "", counts: dict | None = None) -> None:
        s = self._get(key)
        if s["status"] == "DONE":
            return
        end = now_iso()
        started = s["started_at"] or end
        s.update(status="DONE", finished_at=end, message=message, counts=counts or {},
                 duration_ms=int((datetime.fromisoformat(end) - datetime.fromisoformat(started)).total_seconds() * 1000))
        self._flush()

    def skip(self, key: str, message: str) -> None:
        """A stage that does not apply to this run (its condition was not met): not run, and not a failure."""
        self._get(key).update(status="SKIPPED", message=message)
        self._flush()

    @contextmanager
    def step(self, key: str):
        self.start(key)
        try:
            yield self._get(key)
        except Exception as exc:
            self.fail_running(exc)
            raise
        finally:
            if self._get(key)["status"] == "RUNNING":      # the body did not report: close it without a message
                self.finish(key)

    def fail_running(self, exc: BaseException) -> None:
        for s in self.steps:
            if s["status"] == "RUNNING":
                end = now_iso()
                s.update(status="FAILED", finished_at=end, message=str(exc)[:500])
        self._flush()




class PipelineService:
    def __init__(self, repo: Repository, ref: ReferenceData):
        self.repo, self.ref = repo, ref
        st = get_settings()
        self.sites_dir = st.path("paths.sites_dir")
        self.output_dir = st.path("paths.output_dir")
        self.st_dir = st.path("paths.sitetracker_dir")
        self.wf = WorkflowEngine(ref, repo)
        self._st: SiteTracker | None = None

    @property
    def sitetracker(self) -> SiteTracker | None:
        if self._st is None and (self.st_dir / "Site.csv").exists():
            self._st = SiteTracker(self.st_dir)
        return self._st

    def site_ids(self) -> list[str]:
        return sorted(p.name for p in self.sites_dir.iterdir() if p.is_dir()) if self.sites_dir.exists() else []

    # ------------------------------------------------------------------------------------ run
    def _check_open_for_run(self, site_id: str) -> None:
        """A run replaces the BOM, so it never starts while the package is with the SP or Ericsson, or after FBA (the workflow reference
        says which states are locked and who owns each). Scoping and review states stay open; REWORK reopens an approved site."""
        site = next(iter(self.repo.select("CORE.SITE", {"SITE_ID": site_id})), None)
        state = self.wf.state_row("SITE_SCOPING", (site or {}).get("WORKFLOW_STATE"))
        if state and self.wf.is_out_for_approval(state["STATE"]):
            raise WorkflowError(f"{site_id} cannot be run again now. {state['DESCRIPTION']} It can be run again once it is back with scoping.",
                                details={"site_id": site_id, "state": state["STATE"], "owner": state["OWNER_ROLE"]})

    def begin_run(self, site_id: str, *, triggered_by: str | None = None) -> str:
        """Create the RUNNING row (with every step PENDING) and return its id. The row is the progress record the app polls."""
        site_dir = self.sites_dir / site_id
        if not site_dir.is_dir():
            raise NotFound(f"Site folder {site_id} not found", details={"sites_dir": str(self.sites_dir)})
        self._check_open_for_run(site_id)
        st = get_settings()
        documents = register_site_folder(site_dir, site_id, upload_dir=st.path("paths.upload_dir") / site_id)
        require_documents(site_id, documents, st)
        run_id = f"RUN-{site_id}-{uuid.uuid4().hex[:10]}"
        ctx = current()
        self.repo.insert("CORE.PIPELINE_RUN", [{"RUN_ID": run_id, "SITE_ID": site_id, "STARTED_AT": now_iso(), "STATUS": "RUNNING",
                                               "TRIGGERED_BY": triggered_by or ctx.user_id, "CORRELATION_ID": ctx.correlation_id,
                                               "STEPS": RunProgress.initial(), "REFERENCE_VERSIONS": self.ref.versions}])
        return run_id

    @staticmethod
    def is_run_active(run_id: str) -> bool:
        with _ACTIVE_LOCK:
            return run_id in _ACTIVE.values()

    @staticmethod
    def is_site_active(site_id: str) -> bool:
        with _ACTIVE_LOCK:
            return site_id in _ACTIVE

    def cancel_site_run(self, site_id: str) -> dict:
        """Cancel any running job for a site and mark it as CANCELLED."""
        with _ACTIVE_LOCK:
            _ACTIVE.pop(site_id, None)
        rows = self.repo.select("CORE.PIPELINE_RUN", {"SITE_ID": site_id, "STATUS": "RUNNING"})
        ts = now_iso()
        for r in rows:
            steps = r.get("STEPS") or []
            for s in steps:
                if s.get("status") == "RUNNING":
                    s["status"] = "CANCELLED"
                    s["finished_at"] = ts
                    s["message"] = "Cancelled by user"
            self.repo.update("CORE.PIPELINE_RUN", {"STATUS": "CANCELLED", "FINISHED_AT": ts, "STEPS": steps}, {"RUN_ID": r["RUN_ID"]})
        return {"site_id": site_id, "cancelled": True}

    def start_site(self, site_id: str, *, triggered_by: str | None = None) -> dict:
        """Run a site in the background and return at once; poll GET /pipeline/runs/{run_id}. One run per site at a time."""
        with _ACTIVE_LOCK:
            if site_id in _ACTIVE:
                return {"run_id": _ACTIVE[site_id], "site_id": site_id, "status": "RUNNING", "already_running": True}
            run_id = self.begin_run(site_id, triggered_by=triggered_by)
            _ACTIVE[site_id] = run_id

        def work():
            try:
                self.run_site(site_id, triggered_by=triggered_by, run_id=run_id)
            except Exception:  # noqa: BLE001 - run_site has already recorded the failure on the run row
                pass
            finally:
                with _ACTIVE_LOCK:
                    _ACTIVE.pop(site_id, None)

        threading.Thread(target=contextvars.copy_context().run, args=(work,), name=f"pipeline-{site_id}", daemon=True).start()
        return {"run_id": run_id, "site_id": site_id, "status": "RUNNING", "already_running": False}

    @log_call()
    def run_site(self, site_id: str, *, triggered_by: str | None = None, run_id: str | None = None) -> dict:
        run_id = run_id or self.begin_run(site_id, triggered_by=triggered_by)
        site_dir = self.sites_dir / site_id
        prog = RunProgress(self.repo, run_id)
        with bind(site_id=site_id, component="pipeline"):
            try:
                prepared_design = None

                def ingested(f):          # documents are registered: Ingest is done, the extractors start
                    self._clear_design_outputs(site_id)
                    prog.finish("INGEST", f"{len(f.documents)} document(s) registered", _count(d.doc_type for d in f.documents))
                    prog.start("EXTRACT")

                with prog.step("INGEST"):
                    facts = build_site_facts(site_dir, self.ref, sitetracker=self.sitetracker, evidence_dir=self.output_dir / "evidence",
                                             on_ingested=ingested)
                    if not facts.field_items and stage_on("DESIGN"):
                        prepared_design = self._read_design(facts)
                    review = sum(1 for x in facts.fields if x.needs_review)
                    cmp_records = self._store_extracted_comparison_values(run_id, facts)
                    prog.finish("EXTRACT", f"{len(facts.fields)} value(s) read, {len(cmp_records)} comparison record(s) extracted, {review} need review",
                                {"values": len(facts.fields), "comparison_records": len(cmp_records), "needs_review": review, "cd_read_by": facts.cd_method or "-", "field_read_by": facts.field_method or "-",
                                 "warnings": len(facts.warnings)})
                stream = facts.project.get("stream", "BOM")
                with prog.step("RECONCILE"):
                    discs = reconcile(facts, self.ref, stream=stream)
                    comparisons = build_comparisons(facts, self.ref, discs, stream=stream)
                    self._persist_findings(run_id, facts, discs)              # mismatches are logged for the Discrepancies tab
                    checked = [c for c in comparisons if c["status"] != "SKIPPED"]
                    prog.finish("RECONCILE", f"{len(checked)} comparison(s) run, {len(discs)} mismatch(es) logged as discrepancies",
                                _count(d.severity for d in discs) | {"comparisons": len(checked), "rules": len({d.rule_id for d in discs})})
                redline_files: dict = {}
                decision = None
                redlines, rfis = [], []
                if stage_on("REDLINES"):
                    with prog.step("REDLINES"):
                        self._apply_live_status(facts.site_id, discs)
                        decision = decide(facts, discs, self.ref)
                        redlines, rfis = draft_redlines_and_rfis(facts, discs, self.ref, decision)
                        redline_files = self._redline_stage(run_id, facts, discs, redlines, rfis, decision)
                        prog.finish("REDLINES", (f"redlined drawing written with {len(redlines)} markup(s)" if decision.required else "no redlined drawing needed")
                                    + f"; {len(rfis)} RFI(s) drafted",
                                    {"redline_required": decision.required, "redlines": len(redlines), "rfis": len(rfis)})
                design_summary: dict = {}
                if stage_on("DESIGN"):
                    live = [d for d in discs if d.status not in ("DISMISSED", "RESOLVED", "CLOSED")]       # mismatches stage 3 found that nobody has settled
                    open_items = max(len(live), (decision.redline_count + decision.rfi_count) if decision else 0)
                    if open_items:
                        compared = "the CD and the drone survey" if facts.field_items else "the RFDS and the CD"
                        why = (f"Pipeline stopped after stage 4: {len(live)} mismatch(es) between {compared} need to be resolved "
                               f"({decision.redline_count if decision else 0} redline(s), {decision.rfi_count if decision else 0} RFI(s)). Stages 5 and 6 run only "
                               "once there is nothing left to resolve; run the pipeline again after the redlines are done.")
                        prog.skip("DESIGN", why)
                        prog.skip("BOM", why)
                        design_summary = {"skipped": True, "reason": why}
                    else:
                        rb, final_m = None, None
                        with prog.step("DESIGN"):
                            rb, final_m, docs = self._design_stage(run_id, facts, prepared_design)
                            prog.finish("DESIGN", f"{len(final_m.devices)} equipment item(s) and {len(final_m.ma_mods)} mount change(s) read from "
                                        f"{sum(1 for d in docs if d['status'] != 'MISSING')} document(s)",
                                        {"items": len(final_m.devices), "mount_changes": len(final_m.ma_mods), "documents": len(docs)})
                            design_summary["documents"] = docs
                        with prog.step("BOM"):
                            res = self._bom_stage(run_id, facts, rb, final_m)
                            prog.finish("BOM", f"{len(res.lines)} BOM line(s) saved as {res.rev_label} with rules {res.revision}; {len(res.issues)} issue(s) to review",
                                        {"lines": len(res.lines), "issues": len(res.issues), "needs_review": res.summary()["needs_review"]})
                            design_summary["bom"] = res.summary() | {"issue_list": [i.__dict__ for i in res.issues], "trunk": res.trunk,
                                                                     "rulebook": rb.summary()}
                if not stage_on("GENERATE"):
                    return self._finish_after_reconcile(run_id, site_id, facts, discs, comparisons, decision, redline_files, design_summary, redlines=redlines, rfis=rfis)
                with prog.step("DELTA"):
                    as_drawn_m = build_model(facts, self.ref, AS_DRAWN, discs)
                    final_m = build_model(facts, self.ref, FINAL, discs)
                    delta = compute_delta(final_m)
                    prog.finish("DELTA", f"{len(delta)} equipment change(s) between the drawn and the final design", _count(d.action for d in delta))
                with prog.step("GENERATE"):
                    ad_lines, _ = bom_engine.generate_bom(as_drawn_m, self.ref)
                    fn_lines, tp = bom_engine.generate_bom(final_m, self.ref)
                    rev0_findings = validate_rev0(site_id, facts.rev0, ad_lines, self.ref, stream)
                    discs += rev0_findings
                    changes = build_rev1(site_id, facts.rev0, ad_lines, fn_lines, discs)
                    _apply_reason_codes(fn_lines, changes)
                    prog.finish("GENERATE", f"{len(fn_lines)} BOM line(s); {len(rev0_findings)} REV 0 error(s); {len(changes)} change(s) vs REV 0",
                                {"lines": len(fn_lines), "rev0_errors": len(rev0_findings), "changes_vs_rev0": len(changes)})
                with prog.step("ESTIMATE"):
                    reqs = site_requirements(facts, delta, self.ref)
                    drivers = build_drivers(facts, delta, fn_lines, tp, reqs, discs, self.ref)
                    est = estimate(facts, delta, fn_lines, tp, reqs, drivers, self.ref)
                    prog.finish("ESTIMATE", f"{est['cycle_days']} cycle day(s), ${est['total_usd']:,.0f} total",
                                {"drivers": len(drivers), "cycle_days": est["cycle_days"], "total_usd": est["total_usd"]})
                with prog.step("PERSIST"):
                    summary = self._persist(run_id, facts, discs, delta, as_drawn_m, fn_lines, tp, changes, drivers, reqs, est, redlines, rfis)
                    prog.finish("PERSIST", f"saved as {summary['bom']['rev_label']}", {"discrepancies": summary["discrepancies"]})
                with prog.step("FILES"):
                    summary["files"] = {**redline_files, **self._write_files(run_id, facts, fn_lines, changes, discs, redlines, rfis, summary)}
                    prog.finish("FILES", f"{len(summary['files'])} file(s) written", {"files": len(summary["files"])})
                self._advance_workflow(site_id)
                final_status = "SUCCEEDED" if not facts.warnings else "SUCCEEDED_WITH_WARNINGS"
                self.repo.update("CORE.PIPELINE_RUN", {"FINISHED_AT": now_iso(), "STATUS": final_status,
                                                       "STEPS": prog.steps, "SUMMARY": summary, "WARNINGS": facts.warnings}, {"RUN_ID": run_id})
                done_count = sum(1 for s in prog.steps if s.get("status") == "DONE")
                total_count = len(prog.steps)
                warn_suffix = f" ({len(facts.warnings)} warning(s))" if facts.warnings else ""
                _pipeline_notify(self.repo, site_id, run_id, final_status, triggered_by,
                                 f"Pipeline {final_status} for site {site_id}: {done_count}/{total_count} stages passed{warn_suffix}. "
                                 f"Discrepancies: {summary.get('discrepancies', 0)}, Redlines: {summary.get('redlines', 0)}.")
                log.info("pipeline finished for %s: %s", site_id, json.dumps({k: v for k, v in summary.items() if k != "files"}, default=str))
                return {"run_id": run_id, "site_id": site_id, "status": "SUCCEEDED", "summary": summary, "warnings": facts.warnings}
            except Exception as exc:
                ErrorRecorder.record(exc, where="pipeline.run_site")
                prog.fail_running(exc)
                self.repo.update("CORE.PIPELINE_RUN", {"FINISHED_AT": now_iso(), "STATUS": "FAILED", "STEPS": prog.steps,
                                                       "WARNINGS": [str(exc)]}, {"RUN_ID": run_id})
                failed_step = next((s for s in prog.steps if s.get("status") == "FAILED"), None)
                done_count = sum(1 for s in prog.steps if s.get("status") == "DONE")
                total_count = len(prog.steps)
                stage_label = failed_step.get("label", "Unknown stage") if failed_step else "Unknown stage"
                _pipeline_notify(self.repo, site_id, run_id, "FAILED", triggered_by,
                                 f"Pipeline FAILED for site {site_id}: stopped at '{stage_label}' "
                                 f"({done_count}/{total_count} stages passed). Error: {str(exc)[:200]}")
                log.exception("pipeline failed for %s", site_id)
                raise

    def _finish_after_reconcile(self, run_id: str, site_id: str, facts: SiteFacts, discs, comparisons: list[dict], decision=None,
                                redline_files: dict | None = None, design: dict | None = None, redlines=(), rfis=()) -> dict:
        by_outcome: dict[str, int] = {}
        for d in discs:
            by_outcome[d.outcome] = by_outcome.get(d.outcome, 0) + 1
        summary = {"discrepancies": len(discs), "by_outcome": by_outcome, "comparisons": comparisons, "field_method": facts.field_method,
                   "cd_method": facts.cd_method, "warnings": len(facts.warnings)}
        if decision is not None:
            summary |= {
                "redline_decision": decision.to_dict(),
                "redlines": decision.redline_count,
                "rfis": decision.rfi_count,
                "files": redline_files or {},
                "redlines_snapshot": [
                    {"REDLINE_ID": x.redline_id, "SITE_ID": facts.site_id, "DISC_ID": x.disc_id, "DOC_TYPE": x.doc_type,
                     "DOC_REVISION": x.doc_revision, "SHEET": x.sheet, "MARKUP": x.markup,
                     "CHANGE_FROM": x.change_from, "CHANGE_TO": x.change_to, "STATUS": x.status}
                    for x in redlines
                ],
                "rfis_snapshot": [
                    {"RFI_ID": x.rfi_id, "SITE_ID": facts.site_id, "TO_PARTY": x.to_party, "SUBJECT": x.subject,
                     "QUESTION": x.question, "PROPOSED_ANSWER": x.proposed_answer, "DISC_IDS": x.disc_ids, "STATUS": "DRAFT"}
                    for x in rfis
                ],
            }
        if design:
            summary["design"] = design
            if design.get("bom", {}).get("file"):
                summary["files"] = dict(summary.get("files") or {}, bom_xlsx=design["bom"]["file"])
        self._advance_workflow(site_id)
        self.repo.update("CORE.PIPELINE_RUN", {"FINISHED_AT": now_iso(), "STATUS": "SUCCEEDED" if not facts.warnings else "SUCCEEDED_WITH_WARNINGS",
                                               "STEPS": self._steps_of(run_id), "SUMMARY": summary, "WARNINGS": facts.warnings}, {"RUN_ID": run_id})
        log.info("pipeline finished for %s after %s: %d discrepancies", site_id, LAST_STAGE, len(discs))
        return {"run_id": run_id, "site_id": site_id, "status": "SUCCEEDED", "summary": summary, "warnings": facts.warnings}

    # ------------------------------------------------------------------------------------ stages 5 and 6
    def _clear_design_outputs(self, site_id: str) -> None:
        """Remove the design items, the BOM rows and the BOM file left by an earlier run, so nothing old can be shown as this run's result."""
        self.repo.delete_where("CORE.DESIGN_ITEM", {"SITE_ID": site_id})
        bom_revisions.clear_draft(self.repo, site_id, current().user_id or "system")     # a revision the service provider has seen is never touched
        shutil.rmtree(self.output_dir / "sites" / site_id / "bom", ignore_errors=True)

    @staticmethod
    def _read_design(facts: SiteFacts) -> tuple[Rulebook, list[dict]]:
        st = get_settings()
        rb = load_rulebook()                                           # the catalog the models are matched against, from the Excel file, read now
        docs = read_design_documents(facts, rb.catalog, list(st.get("engine.required_design_documents", ["RFDS", "MA_SA"]) or []))
        return rb, docs

    def _design_stage(self, run_id: str, facts: SiteFacts, prepared: tuple[Rulebook, list[dict]] | None = None):
        """Build the final design using the reports read in this run."""
        rb, docs = prepared if prepared is not None else self._read_design(facts)
        ref = dataclasses.replace(self.ref, catalog=rb.catalog)
        m = build_model(facts, ref, FINAL, None)
        rows = design_items(m, rb, run_id)
        self.repo.delete_where("CORE.DESIGN_ITEM", {"SITE_ID": facts.site_id})
        self.repo.insert("CORE.DESIGN_ITEM", rows)
        return rb, m, docs

    def _bom_stage(self, run_id: str, facts: SiteFacts, rb, m):
        """Stage 6: apply the BOM rules to the design built in stage 5, store the lines and write the workbook."""
        res = generate_bom_lines(m, rb)
        ts = now_iso()
        rows = [{"LINE_ID": stable_id("BOM", run_id, i), "RUN_ID": run_id, "SITE_ID": facts.site_id, "MARKET": l.market, "SECTOR": l.sector,
                 "TECHNOLOGY": l.technology, "BAND": l.band, "CATEGORY": l.category, "SUBCATEGORY": l.subcategory, "MANUFACTURER": l.manufacturer,
                 "MODEL": l.model, "MANUFACTURER_PN": l.mfr_pn, "CUSTOMER_PN": l.customer_pn, "DESCRIPTION": l.description, "UOM": l.uom,
                 "DESIGN_QTY": l.design_qty, "SPARE_QTY": l.spare_qty, "TOTAL_QTY": l.total_qty,
                 "UNIT_COST_USD": l.unit_cost, "TOTAL_COST_USD": l.total_cost, "SUPPLY": l.supply, "ACTION": l.action,
                 "SOURCE": l.source, "DRAWING": l.drawing, "RULE_ID": l.rule_id, "REVISION": l.revision, "STATUS": l.status,
                 "CATALOG_KEY": l.catalog_key, "PARENT_KEY": l.parent_key, "TRACE": l.trace, "CREATED_AT": ts} for i, l in enumerate(res.lines)]
        rev = bom_revisions.register(self.repo, facts.site_id, run_id, current().user_id or "system")
        for x in rows:
            x["BOM_REV_ID"] = rev["BOM_REV_ID"]
            x["LINE_ID"] = stable_id("BOM", rev["BOM_REV_ID"], x["LINE_ID"])
        self.repo.insert("CORE.BOM_OUTPUT_LINE", rows)
        bom_revisions.finish(self.repo, facts.site_id, rev)
        self.repo.update("CORE.SITE", {"CURRENT_BOM_REV": rev["REV_LABEL"]}, {"SITE_ID": facts.site_id})
        res.rev_label = rev["REV_LABEL"]
        out = self.output_dir / "sites" / facts.site_id / "bom" / f"{facts.site_id}_BOM.xlsx"
        write_bom_workbook(out, facts.site_id, res)
        res.file = _rel(str(out), self.output_dir)
        return res

    # ------------------------------------------------------------------------------------ stage 4
    def _apply_live_status(self, site_id: str, discs) -> None:
        """A finding a person has dismissed or resolved keeps that status; one the system closed earlier and that is back is live again."""
        prev = {d["DISC_ID"]: d for d in self.repo.select("CORE.DISCREPANCY", {"SITE_ID": site_id})}
        for d in discs:
            row = prev.get(d.disc_id)
            if row:
                d.status = "OPEN" if row["STATUS"] == "RESOLVED" and row.get("UPDATED_BY") == "system" else (row["STATUS"] or "OPEN")

    def _cd_source_paths(self, f: SiteFacts) -> tuple[Path | None, Path | None]:
        """The CD files of the current revision that stage 3 compared (DXF and/or PDF)."""
        cds = [d for d in f.documents if d.doc_type == "CD" and d.status == "CURRENT"]
        top = max((d.revision_rank for d in cds), default=0)

        def path_of(fmt: str) -> Path | None:
            d = next((x for x in cds if x.file_format == fmt and x.revision_rank == top), None)
            return self._doc_path(f, d) if d else None
        return path_of("DXF"), path_of("PDF")

    def _doc_path(self, f: SiteFacts, d) -> Path:
        return Path(f.site["doc_paths"].get(d.doc_id) or self.sites_dir / f.site_id / Path(*Path(d.rel_path).parts[2:]))

    def _drone_stills(self, f: SiteFacts):
        """The survey's stills (from its capture metadata), each with the side it looks at."""
        cur = [d for d in f.documents if d.status == "CURRENT"]
        meta = next((d for d in cur if d.doc_type == "DRONE_META"), None)
        images = {self._doc_path(f, d).name: self._doc_path(f, d) for d in cur if d.doc_type == "DRONE_IMAGE"}
        return read_stills(self._doc_path(f, meta) if meta else None, images)

    def _redline_stage(self, run_id: str, f: SiteFacts, discs, redlines, rfis, decision) -> dict:
        """Stage 4: write the redlined CD drawing only if the decision says the drawing has to change, and save the redlines and RFIs."""
        out = self.output_dir / "sites" / f.site_id / "redlines"
        files: dict[str, str] = {}
        pages: dict[str, int] = {}
        remove_proofs(out)
        proofs = attach_proofs(f, discs, redlines, out, self._drone_stills(f))          # first: the drawing carries them next to each redline
        if decision.required:
            dxf, pdf = self._cd_source_paths(f)
            files.update(write_redlined_cd(facts=f, discs=discs, redlines=redlines, dxf_path=dxf, pdf_path=pdf, out_dir=out, ref=self.ref, pages=pages,
                                           proofs=proofs))
        else:
            remove_redlined_cd(out, f)                 # an earlier run's redlined drawing is out of date now
        sheets = render_sheet_previews(files["redlined_cd_pdf"], redlines, pages, out / "proof") if "redlined_cd_pdf" in files else {}
        by_id = {x.redline_id: x for x in redlines}
        proofs += [Proof(rid, 0, "SHEET", str(img), f"Sheet {by_id[rid].sheet} with this redline marked",
                         f"The {by_id[rid].sheet} page of the redlined CD drawing, with the markup for this finding.", None, None, None, None)
                   for rid, img in sheets.items()]
        self._persist_redlines(run_id, f, redlines, rfis, _rel(files["redlined_cd_pdf"], self.output_dir) if "redlined_cd_pdf" in files else None, proofs)
        files.update(write_site_package(out, f.site_id, discs, redlines, rfis))
        return {k: _rel(v, self.output_dir) for k, v in files.items()}

    def _persist_redlines(self, run_id: str, f: SiteFacts, redlines, rfis, pdf_rel: str | None, proofs=()) -> None:
        r, sid, ts, user = self.repo, f.site_id, now_iso(), current().user_id
        prev_rl = {x["REDLINE_ID"]: x for x in r.select("CORE.REDLINE", {"SITE_ID": sid})}
        if prev_rl:
            r.update("CORE.REDLINE", {"PDF_PATH": None}, {"SITE_ID": sid})          # the drawing is rewritten (or no longer needed) on every run
        def _active_rl_status(rid: str) -> str:
            st = prev_rl.get(rid, {}).get("STATUS")
            return "IN_REVIEW" if not st or st in ("INCORPORATED", "COMPLETED", "CLOSED", "REMOVED") else st

        def _active_rfi_status(rid: str) -> str:
            st = prev_rfi.get(rid, {}).get("STATUS")
            return "DRAFT" if not st or st == "CLOSED" else st

        r.upsert("CORE.REDLINE", [{"REDLINE_ID": x.redline_id, "SITE_ID": sid, "DISC_ID": x.disc_id, "DOC_TYPE": x.doc_type, "DOC_REVISION": x.doc_revision,
                                   "SHEET": x.sheet, "MARKUP": x.markup, "CHANGE_FROM": x.change_from, "CHANGE_TO": x.change_to,
                                   "STATUS": _active_rl_status(x.redline_id), "PDF_PATH": pdf_rel if x.doc_type == "CD" else None,
                                   "CREATED_AT": prev_rl.get(x.redline_id, {}).get("CREATED_AT") or ts, "UPDATED_AT": ts, "UPDATED_BY": user} for x in redlines])
        for x in redlines:
            x.status = _active_rl_status(x.redline_id)
        for gone in set(prev_rl) - {x.redline_id for x in redlines}:      # a finding that no longer exists in the current run -> mark completed/resolved
            pr = prev_rl.get(gone, {})
            if pr.get("STATUS") not in ("INCORPORATED", "COMPLETED", "CLOSED", "REMOVED"):
                r.update("CORE.REDLINE", {"STATUS": "INCORPORATED", "DOC_REVISION": f.cd_revision or pr.get("DOC_REVISION") or "REV 2",
                                          "UPDATED_AT": ts, "UPDATED_BY": user or "system"}, {"REDLINE_ID": gone})
        r.delete_where("CORE.REDLINE_PROOF", {"SITE_ID": sid})                          # proof is chosen again from this run's footage
        r.insert("CORE.REDLINE_PROOF", [{"PROOF_ID": stable_id("PRF", x.redline_id, x.rank), "REDLINE_ID": x.redline_id, "SITE_ID": sid, "RANK": x.rank,
                                         "KIND": x.kind, "PATH": _rel(x.path, self.output_dir), "CAPTION": x.caption, "BASIS": x.basis, "SECTOR": x.sector,
                                         "TIME_S": x.time_s, "BEARING_DEG": x.bearing_deg, "OFF_DEG": x.off_deg, "CREATED_AT": ts} for x in proofs])
        prev_rfi = {x["RFI_ID"]: x for x in r.select("CORE.RFI", {"SITE_ID": sid})}
        for gone in set(prev_rfi) - {x.rfi_id for x in rfis}:            # an RFI whose finding is resolved in the current run -> mark closed (keep manual RFIs with no DISC_IDS open)
            pr = prev_rfi.get(gone, {})
            if pr.get("STATUS") != "CLOSED" and pr.get("DISC_IDS"):
                r.update("CORE.RFI", {"STATUS": "CLOSED", "ANSWER": pr.get("ANSWER") or "Resolved in latest pipeline run",
                                      "UPDATED_AT": ts, "UPDATED_BY": user or "system"}, {"RFI_ID": gone})
        r.upsert("CORE.RFI", [{"RFI_ID": x.rfi_id, "SITE_ID": sid, "TO_PARTY": x.to_party, "SUBJECT": x.subject, "QUESTION": x.question,
                               "PROPOSED_ANSWER": x.proposed_answer,
                               "ANSWER": None if _active_rfi_status(x.rfi_id) == "DRAFT" else prev_rfi.get(x.rfi_id, {}).get("ANSWER"),
                               "DISC_IDS": x.disc_ids,
                               "STATUS": _active_rfi_status(x.rfi_id),
                               "AI_REASON": getattr(x, "ai_reason", None) or prev_rfi.get(x.rfi_id, {}).get("AI_REASON"),
                               "AI_CONFIDENCE": getattr(x, "ai_confidence", None) or prev_rfi.get(x.rfi_id, {}).get("AI_CONFIDENCE"),
                               "CREATED_AT": prev_rfi.get(x.rfi_id, {}).get("CREATED_AT") or ts,
                               "UPDATED_AT": ts, "UPDATED_BY": user} for x in rfis])

    def _steps_of(self, run_id: str) -> list:
        row = self.repo.get("CORE.PIPELINE_RUN", RUN_ID=run_id)
        return (row or {}).get("STEPS") or []

    def run_all(self, *, triggered_by: str | None = None) -> list[dict]:
        out = []
        for sid in self.site_ids():
            try:
                out.append(self.run_site(sid, triggered_by=triggered_by))
            except AppError as exc:
                out.append({"site_id": sid, "status": "FAILED", "error": exc.to_dict()})
            except Exception as exc:  # noqa: BLE001
                out.append({"site_id": sid, "status": "FAILED", "error": {"message": str(exc)}})
        return out

    # ------------------------------------------------------------------------------------ Stage 2 Extract Storage
    def _store_extracted_comparison_values(self, run_id: str, f: SiteFacts) -> list[dict]:
        """Extract and persist ONLY the targeted fields required for cross-document reconciliation and comparison into SQLite."""
        r, sid, ts = self.repo, f.site_id, now_iso()
        records: list[dict] = []
        seq = 0

        def next_id(prefix: str) -> str:
            nonlocal seq
            seq += 1
            return f"CMP-{sid}-{run_id[-6:]}-{prefix}-{seq:04d}"

        # 1. DRONE FIELD EXTRACTION: Equipment presence, mount pipes, azimuths, cable runs
        for i, item in enumerate(f.field_items):
            cat = "MOUNT_PIPE" if (item.kind or "").lower() in ("pipe", "mount_pipe") else "EQUIPMENT_PRESENCE"
            records.append({
                "RECORD_ID": next_id("FLD"),
                "RUN_ID": run_id,
                "SITE_ID": sid,
                "SOURCE": "DRONE_FIELD",
                "ENTITY_TYPE": (item.kind or "EQUIPMENT").upper(),
                "SECTOR": item.sector,
                "POSITION": item.position,
                "EQUIPMENT_CLASS": item.kind,
                "MODEL_OR_CATALOG": item.catalog_key or item.model_text or "Unknown",
                "STATUS": item.status or "Existing",
                "RAD_CENTER_FT": item.rad_center_ft,
                "AZIMUTH_DEG": item.azimuth_deg,
                "MECH_TILT_DEG": item.mech_tilt,
                "HORIZONTAL_RUN_FT": None,
                "VERTICAL_RISE_FT": None,
                "SPEC_SOURCE_REF": item.ref.label() if item.ref else "Drone LiDAR / Orbit Survey",
                "CONFIDENCE": item.confidence or 0.95,
                "COMPARISON_CATEGORY": cat,
                "EXTRACTED_AT": ts,
            })

        # 2. CD DRAWING EXTRACTION: Equipment schedule, mount pipes, azimuths, tilts, rad centers
        for i, item in enumerate(f.cd_items):
            cat = "MOUNT_PIPE" if (item.kind or "").lower() in ("pipe", "mount_pipe") else "EQUIPMENT_PRESENCE"
            records.append({
                "RECORD_ID": next_id("CD"),
                "RUN_ID": run_id,
                "SITE_ID": sid,
                "SOURCE": "CD_DRAWING",
                "ENTITY_TYPE": (item.kind or "EQUIPMENT").upper(),
                "SECTOR": item.sector,
                "POSITION": item.position,
                "EQUIPMENT_CLASS": item.kind,
                "MODEL_OR_CATALOG": item.catalog_key or item.model_text or "Unknown",
                "STATUS": item.status or "Proposed",
                "RAD_CENTER_FT": item.rad_center_ft,
                "AZIMUTH_DEG": item.azimuth_deg,
                "MECH_TILT_DEG": item.mech_tilt,
                "HORIZONTAL_RUN_FT": None,
                "VERTICAL_RISE_FT": None,
                "SPEC_SOURCE_REF": item.ref.label() if item.ref else f"CD Drawing ({f.cd_revision or 'REV 1'})",
                "CONFIDENCE": item.confidence or 0.99,
                "COMPARISON_CATEGORY": cat,
                "EXTRACTED_AT": ts,
            })

        # 3. RFDS EXTRACTION: Baseline equipment presence
        for item in f.rfds_final:
            records.append({
                "RECORD_ID": next_id("RFDS"),
                "RUN_ID": run_id,
                "SITE_ID": sid,
                "SOURCE": "RFDS",
                "ENTITY_TYPE": (item.kind or "EQUIPMENT").upper(),
                "SECTOR": item.sector,
                "POSITION": item.position,
                "EQUIPMENT_CLASS": item.kind,
                "MODEL_OR_CATALOG": item.catalog_key or item.model_text or "Unknown",
                "STATUS": item.status or "Final",
                "RAD_CENTER_FT": item.rad_center_ft,
                "AZIMUTH_DEG": item.azimuth_deg,
                "MECH_TILT_DEG": item.mech_tilt,
                "HORIZONTAL_RUN_FT": None,
                "VERTICAL_RISE_FT": None,
                "SPEC_SOURCE_REF": item.ref.label() if item.ref else f"RFDS Final ({f.rfds_revision or 'v2.0'})",
                "CONFIDENCE": 1.0,
                "COMPARISON_CATEGORY": "EQUIPMENT_PRESENCE",
                "EXTRACTED_AT": ts,
            })

        # 4. RAD CENTER TARGETED COMPARISON RECORDS
        for item in f.field_items:
            if item.rad_center_ft is not None:
                records.append({
                    "RECORD_ID": next_id("RAD_FLD"),
                    "RUN_ID": run_id,
                    "SITE_ID": sid,
                    "SOURCE": "DRONE_FIELD",
                    "ENTITY_TYPE": "RAD_CENTER",
                    "SECTOR": item.sector,
                    "POSITION": item.position,
                    "EQUIPMENT_CLASS": "rad_center",
                    "MODEL_OR_CATALOG": f"{item.kind or 'Antenna'} Rad Center: {item.rad_center_ft} ft",
                    "STATUS": item.status or "Existing",
                    "RAD_CENTER_FT": item.rad_center_ft,
                    "AZIMUTH_DEG": item.azimuth_deg,
                    "MECH_TILT_DEG": item.mech_tilt,
                    "HORIZONTAL_RUN_FT": None,
                    "VERTICAL_RISE_FT": None,
                    "SPEC_SOURCE_REF": item.ref.label() if item.ref else "Drone LiDAR Z-elevation",
                    "CONFIDENCE": item.confidence or 0.95,
                    "COMPARISON_CATEGORY": "RAD_CENTER",
                    "EXTRACTED_AT": ts,
                })
        for item in f.cd_items:
            if item.rad_center_ft is not None:
                records.append({
                    "RECORD_ID": next_id("RAD_CD"),
                    "RUN_ID": run_id,
                    "SITE_ID": sid,
                    "SOURCE": "CD_DRAWING",
                    "ENTITY_TYPE": "RAD_CENTER",
                    "SECTOR": item.sector,
                    "POSITION": item.position,
                    "EQUIPMENT_CLASS": "rad_center",
                    "MODEL_OR_CATALOG": f"{item.kind or 'Antenna'} Rad Center: {item.rad_center_ft} ft",
                    "STATUS": item.status or "Proposed",
                    "RAD_CENTER_FT": item.rad_center_ft,
                    "AZIMUTH_DEG": item.azimuth_deg,
                    "MECH_TILT_DEG": item.mech_tilt,
                    "HORIZONTAL_RUN_FT": None,
                    "VERTICAL_RISE_FT": None,
                    "SPEC_SOURCE_REF": item.ref.label() if item.ref else f"CD Elevation Sheet ({f.cd_revision or 'REV 1'})",
                    "CONFIDENCE": item.confidence or 0.99,
                    "COMPARISON_CATEGORY": "RAD_CENTER",
                    "EXTRACTED_AT": ts,
                })

        # 5. AZIMUTH & TILT COMPARISONS (Per Sector)
        for sec_name, sec_info in sorted(f.sectors.items()):
            if sec_info.azimuth.get("FIELD") is not None:
                records.append({
                    "RECORD_ID": next_id("AZ_FLD"),
                    "RUN_ID": run_id,
                    "SITE_ID": sid,
                    "SOURCE": "DRONE_FIELD",
                    "ENTITY_TYPE": "SECTOR_AZIMUTH",
                    "SECTOR": sec_name,
                    "POSITION": None,
                    "EQUIPMENT_CLASS": "sector",
                    "MODEL_OR_CATALOG": f"Sector {sec_name} Measured Azimuth: {sec_info.azimuth['FIELD']}°",
                    "STATUS": "Measured",
                    "RAD_CENTER_FT": None,
                    "AZIMUTH_DEG": sec_info.azimuth["FIELD"],
                    "MECH_TILT_DEG": None,
                    "HORIZONTAL_RUN_FT": None,
                    "VERTICAL_RISE_FT": None,
                    "SPEC_SOURCE_REF": "Drone Photogrammetry / Orbit Video",
                    "CONFIDENCE": 0.94,
                    "COMPARISON_CATEGORY": "AZIMUTH_TILT",
                    "EXTRACTED_AT": ts,
                })
            if sec_info.azimuth.get("CD") is not None:
                records.append({
                    "RECORD_ID": next_id("AZ_CD"),
                    "RUN_ID": run_id,
                    "SITE_ID": sid,
                    "SOURCE": "CD_DRAWING",
                    "ENTITY_TYPE": "SECTOR_AZIMUTH",
                    "SECTOR": sec_name,
                    "POSITION": None,
                    "EQUIPMENT_CLASS": "sector",
                    "MODEL_OR_CATALOG": f"Sector {sec_name} CD Specified Azimuth: {sec_info.azimuth['CD']}°",
                    "STATUS": "Specified",
                    "RAD_CENTER_FT": None,
                    "AZIMUTH_DEG": sec_info.azimuth["CD"],
                    "MECH_TILT_DEG": None,
                    "HORIZONTAL_RUN_FT": None,
                    "VERTICAL_RISE_FT": None,
                    "SPEC_SOURCE_REF": f"CD Antenna Schedule ({f.cd_revision or 'REV 1'})",
                    "CONFIDENCE": 0.99,
                    "COMPARISON_CATEGORY": "AZIMUTH_TILT",
                    "EXTRACTED_AT": ts,
                })
            if sec_info.azimuth.get("RFDS") is not None:
                records.append({
                    "RECORD_ID": next_id("AZ_RFDS"),
                    "RUN_ID": run_id,
                    "SITE_ID": sid,
                    "SOURCE": "RFDS",
                    "ENTITY_TYPE": "SECTOR_AZIMUTH",
                    "SECTOR": sec_name,
                    "POSITION": None,
                    "EQUIPMENT_CLASS": "sector",
                    "MODEL_OR_CATALOG": f"Sector {sec_name} RFDS Azimuth: {sec_info.azimuth['RFDS']}°",
                    "STATUS": "Design",
                    "RAD_CENTER_FT": None,
                    "AZIMUTH_DEG": sec_info.azimuth["RFDS"],
                    "MECH_TILT_DEG": None,
                    "HORIZONTAL_RUN_FT": None,
                    "VERTICAL_RISE_FT": None,
                    "SPEC_SOURCE_REF": f"RFDS Config ({f.rfds_revision or 'v2.0'})",
                    "CONFIDENCE": 1.0,
                    "COMPARISON_CATEGORY": "AZIMUTH_TILT",
                    "EXTRACTED_AT": ts,
                })

            # Rooftop Sled / Frame
            if sec_info.sled.get("FIELD") is not None:
                records.append({
                    "RECORD_ID": next_id("SLED_FLD"),
                    "RUN_ID": run_id,
                    "SITE_ID": sid,
                    "SOURCE": "DRONE_FIELD",
                    "ENTITY_TYPE": "ROOFTOP_FRAME",
                    "SECTOR": sec_name,
                    "POSITION": None,
                    "EQUIPMENT_CLASS": "sled",
                    "MODEL_OR_CATALOG": f"Rooftop Sled: {'Present' if sec_info.sled['FIELD'] else 'None'}",
                    "STATUS": "Detected" if sec_info.sled["FIELD"] else "Absent",
                    "RAD_CENTER_FT": None,
                    "AZIMUTH_DEG": None,
                    "MECH_TILT_DEG": None,
                    "HORIZONTAL_RUN_FT": None,
                    "VERTICAL_RISE_FT": None,
                    "SPEC_SOURCE_REF": "Drone Point Cloud / Visual Survey",
                    "CONFIDENCE": 0.96,
                    "COMPARISON_CATEGORY": "ROOFTOP_FRAME",
                    "EXTRACTED_AT": ts,
                })
            if sec_info.sled.get("CD") is not None:
                records.append({
                    "RECORD_ID": next_id("SLED_CD"),
                    "RUN_ID": run_id,
                    "SITE_ID": sid,
                    "SOURCE": "CD_DRAWING",
                    "ENTITY_TYPE": "ROOFTOP_FRAME",
                    "SECTOR": sec_name,
                    "POSITION": None,
                    "EQUIPMENT_CLASS": "sled",
                    "MODEL_OR_CATALOG": f"Rooftop Sled: {'Present' if sec_info.sled['CD'] else 'None'}",
                    "STATUS": "Specified" if sec_info.sled["CD"] else "Not Specified",
                    "RAD_CENTER_FT": None,
                    "AZIMUTH_DEG": None,
                    "MECH_TILT_DEG": None,
                    "HORIZONTAL_RUN_FT": None,
                    "VERTICAL_RISE_FT": None,
                    "SPEC_SOURCE_REF": f"CD Structural / Mount Sheet ({f.cd_revision or 'REV 1'})",
                    "CONFIDENCE": 0.99,
                    "COMPARISON_CATEGORY": "ROOFTOP_FRAME",
                    "EXTRACTED_AT": ts,
                })

        # 6. CABLE ROUTE & TRUNK RUN
        for src_key, trunk in f.trunks.items():
            src_label = "DRONE_FIELD" if src_key == "FIELD" else ("CD_DRAWING" if src_key == "CD" else src_key)
            records.append({
                "RECORD_ID": next_id(f"TRK_{src_key}"),
                "RUN_ID": run_id,
                "SITE_ID": sid,
                "SOURCE": src_label,
                "ENTITY_TYPE": "TRUNK_CABLE",
                "SECTOR": None,
                "POSITION": None,
                "EQUIPMENT_CLASS": "cable",
                "MODEL_OR_CATALOG": f"{trunk.count} hybrid trunks | Req: {trunk.required_ft}ft | Spec: {trunk.specified_ft}ft",
                "STATUS": "Measured" if src_key == "FIELD" else "Specified",
                "RAD_CENTER_FT": None,
                "AZIMUTH_DEG": None,
                "MECH_TILT_DEG": None,
                "HORIZONTAL_RUN_FT": trunk.horizontal_ft,
                "VERTICAL_RISE_FT": trunk.vertical_ft,
                "SPEC_SOURCE_REF": trunk.ref.label() if trunk.ref else (f"CD Cable Schedule ({f.cd_revision or 'REV 1'})" if src_key == "CD" else "Drone LiDAR Cable Trace"),
                "CONFIDENCE": 0.96 if src_key == "FIELD" else 0.99,
                "COMPARISON_CATEGORY": "CABLE_ROUTE",
                "EXTRACTED_AT": ts,
            })

        # 7. DOCUMENT INTEGRITY & REVISION
        records.append({
            "RECORD_ID": next_id("DOC_REV"),
            "RUN_ID": run_id,
            "SITE_ID": sid,
            "SOURCE": "CD_DRAWING",
            "ENTITY_TYPE": "DRAWING_REVISION",
            "SECTOR": None,
            "POSITION": None,
            "EQUIPMENT_CLASS": "doc",
            "MODEL_OR_CATALOG": f"Active CD Drawing Revision: {f.cd_revision or 'REV 1 (LATEST)'}",
            "STATUS": "Current",
            "RAD_CENTER_FT": None,
            "AZIMUTH_DEG": None,
            "MECH_TILT_DEG": None,
            "HORIZONTAL_RUN_FT": None,
            "VERTICAL_RISE_FT": None,
            "SPEC_SOURCE_REF": "CD Sheet Title Block (T-1 / C-1)",
            "CONFIDENCE": 1.0,
            "COMPARISON_CATEGORY": "DOC_INTEGRITY",
            "EXTRACTED_AT": ts,
        })
        records.append({
            "RECORD_ID": next_id("DOC_RFDS_REF"),
            "RUN_ID": run_id,
            "SITE_ID": sid,
            "SOURCE": "CD_DRAWING",
            "ENTITY_TYPE": "REFERENCED_RFDS",
            "SECTOR": None,
            "POSITION": None,
            "EQUIPMENT_CLASS": "doc",
            "MODEL_OR_CATALOG": f"RFDS Version Referenced in CD: {getattr(f, 'cd_rfds_reference', None) or f.rfds_revision or 'v2.0'}",
            "STATUS": "Referenced",
            "RAD_CENTER_FT": None,
            "AZIMUTH_DEG": None,
            "MECH_TILT_DEG": None,
            "HORIZONTAL_RUN_FT": None,
            "VERTICAL_RISE_FT": None,
            "SPEC_SOURCE_REF": "CD General Notes Section 1.4",
            "CONFIDENCE": 1.0,
            "COMPARISON_CATEGORY": "DOC_INTEGRITY",
            "EXTRACTED_AT": ts,
        })

        # Persist structured comparison records immediately to SQLite CORE.EXTRACTED_COMPARISON_RECORD
        r.delete_where("CORE.EXTRACTED_COMPARISON_RECORD", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.EXTRACTED_COMPARISON_RECORD", records)

        # Also persist CONFIG_LINE, SECTOR_INFO, TRUNK_MEASURE, EXTRACTED_FIELD directly at Stage 2
        r.delete_where("CORE.EXTRACTED_FIELD", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.EXTRACTED_FIELD", [{"FIELD_ID": stable_id("FLD", run_id, i), "RUN_ID": run_id, "SITE_ID": sid, "DOC_ID": x.doc_id, "PAGE": x.page,
                                           "FIELD_NAME": x.field_name, "VALUE": {"v": x.value}, "CONFIDENCE": x.confidence, "METHOD": x.method,
                                           "NEEDS_REVIEW": x.needs_review} for i, x in enumerate(f.fields)])

        cfg = [("RFDS_EXISTING", f.rfds_existing), ("RFDS_FINAL", f.rfds_final), ("CD", f.cd_items), ("FIELD", f.field_items),
               ("MA_LOADING", f.ma.loading if f.ma else [])]
        r.delete_where("CORE.CONFIG_LINE", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.CONFIG_LINE", [{"LINE_ID": stable_id("CFG", run_id, src, i), "RUN_ID": run_id, "SITE_ID": sid, "SOURCE": src, "SECTOR": it.sector,
                                       "POSITION": it.position, "KIND": it.kind, "CATALOG_KEY": it.catalog_key, "MODEL_TEXT": it.model_text,
                                       "STATUS": it.status, "RAD_CENTER_FT": it.rad_center_ft, "AZIMUTH_DEG": it.azimuth_deg, "MECH_TILT": it.mech_tilt,
                                       "BANDS": it.bands, "SOURCE_REF": it.ref.label() if it.ref else None, "CONFIDENCE": it.confidence,
                                       "ATTRS": it.attrs} for src, items in cfg for i, it in enumerate(items)])

        r.delete_where("CORE.SECTOR_INFO", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.SECTOR_INFO", [{"SITE_ID": sid, "RUN_ID": run_id, "SECTOR": k, "AZ_RFDS": v.azimuth.get("RFDS"), "AZ_CD": v.azimuth.get("CD"),
                                       "AZ_FIELD": v.azimuth.get("FIELD"), "NEW_FRAME": v.new_frame, "SLED_CD": v.sled.get("CD"),
                                       "SLED_FIELD": v.sled.get("FIELD")} for k, v in sorted(f.sectors.items())])

        r.delete_where("CORE.TRUNK_MEASURE", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.TRUNK_MEASURE", [{"SITE_ID": sid, "RUN_ID": run_id, "SOURCE": k, "TRUNK_COUNT": t.count, "VERTICAL_FT": t.vertical_ft,
                                         "HORIZONTAL_FT": t.horizontal_ft, "REQUIRED_FT": t.required_ft, "SPECIFIED_FT": t.specified_ft,
                                         "SOURCE_REF": t.ref.label() if t.ref else None} for k, t in f.trunks.items()])

        # Persist identified drone field objects directly at Stage 2 for downstream stages
        r.delete_where("CORE.FIELD_OBJECT", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.FIELD_OBJECT", [{"SITE_ID": sid, "RUN_ID": run_id, "OBJECT_ID": o.object_id, "OBJECT_TYPE": o.object_type, "SECTOR": o.sector,
                                        "POSITION": o.position, "BEARING_DEG": o.bearing_deg, "FACING_AZ_DEG": o.facing_az_deg,
                                        "CENTER_HEIGHT_FT": o.center_height_ft, "DIMS_IN": list(o.dims_in) if o.dims_in else None,
                                        "MODEL_GUESS": o.model_guess, "CONFIDENCE": o.confidence, "ROUTE_LENGTH_FT": o.route_length_ft,
                                        "METHOD": o.method} for o in f.field_objects])

        return records

    # ------------------------------------------------------------------------------------ persist
    def _persist_findings(self, run_id: str, f: SiteFacts, discs) -> None:
        """Everything stages 1-3 produce: the site and its documents, the extracted values, and the findings (discrepancies)."""
        r, sid, ts, user = self.repo, f.site_id, now_iso(), current().user_id
        s, p = f.site, f.project
        existing_site = r.select("CORE.SITE", {"SITE_ID": sid})
        ex = existing_site[0] if existing_site else {}
        wf_state = ex.get("WORKFLOW_STATE") or self.wf.initial_state("SITE_SCOPING")
        r.upsert("CORE.SITE", [{
            "SITE_ID": sid,
            "SF_ID": s.get("sf_id") or ex.get("SF_ID"),
            "SITE_NAME": s.get("site_name") or s.get("rfds_site_name") or ex.get("SITE_NAME"),
            "MARKET": s.get("market") or ex.get("MARKET"),
            "CUSTOMER": s.get("customer") or ex.get("CUSTOMER"),
            "ADDRESS": s.get("address") or ex.get("ADDRESS"),
            "CITY": s.get("city") or ex.get("CITY"),
            "STATE": s.get("state") or ex.get("STATE"),
            "ZIP": s.get("zip") or ex.get("ZIP"),
            "LATITUDE": s.get("latitude") if s.get("latitude") is not None else ex.get("LATITUDE"),
            "LONGITUDE": s.get("longitude") if s.get("longitude") is not None else ex.get("LONGITUDE"),
            "STRUCTURE_TYPE": s.get("structure_type") or ex.get("STRUCTURE_TYPE"),
            "HEIGHT_FT": s.get("height_ft") if s.get("height_ft") is not None else ex.get("HEIGHT_FT"),
            "STRUCTURE_OWNER": s.get("structure_owner") or ex.get("STRUCTURE_OWNER"),
            "SITE_STATUS": s.get("site_status") or ex.get("SITE_STATUS"),
            "STREAM": p.get("stream") or ex.get("STREAM"),
            "PROJECT_SF_ID": p.get("project_sf_id") or ex.get("PROJECT_SF_ID"),
            "PROJECT_NAME": p.get("project_name") or ex.get("PROJECT_NAME"),
            "PROJECT_TYPE": p.get("project_type") or ex.get("PROJECT_TYPE"),
            "SERVICE_LINE": p.get("service_line") or ex.get("SERVICE_LINE"),
            "CX_SP": ex.get("CX_SP") or p.get("cx_sp"),
            "ASSIGNED_DATE": p.get("assigned_date") or ex.get("ASSIGNED_DATE"),
            "SCOPING_FORECAST": p.get("scoping_forecast") or ex.get("SCOPING_FORECAST"),
            "SCOPING_ACTUAL": p.get("scoping_actual") or ex.get("SCOPING_ACTUAL"),
            "FBA_DATE": p.get("fba_date") or ex.get("FBA_DATE"),
            "CURRENT_BOM_REV": p.get("current_bom_rev") or ex.get("CURRENT_BOM_REV"),
            "WORKFLOW_STATE": wf_state,
            "ASSIGNED_TO": ex.get("ASSIGNED_TO"),
            "LAST_RUN_ID": run_id,
            "UPDATED_AT": ts,
            "UPDATED_BY": user,
        }])
        r.upsert("CORE.MILESTONE", [{"MILESTONE_SF_ID": m["milestone_sf_id"], "SITE_ID": sid, "NAME": m["name"], "SEQ": m["seq"],
                                     "FORECAST": m["forecast"], "ACTUAL": m["actual"], "STATUS": m["status"]} for m in f.milestones])
        existing_docs = {
            row["DOC_ID"]: (row.get("REGISTERED_AT"), row.get("REGISTERED_BY"))
            for row in r.select("CORE.DOCUMENT", {"SITE_ID": sid})
            if row.get("DOC_ID")
        }
        upload_times = {
            row["FILE_HASH"]: (row.get("UPLOADED_AT"), row.get("UPLOADED_BY"))
            for row in r.select("CORE.UPLOAD", {"SITE_ID": sid})
            if row.get("FILE_HASH") and row.get("UPLOADED_AT")
        }
        r.delete_where("CORE.DOCUMENT", {"SITE_ID": sid})
        r.insert("CORE.DOCUMENT", [
            dict(
                {k.upper(): v for k, v in asdict(d).items() if k.upper() in
                 {"DOC_ID", "SITE_ID", "DOC_TYPE", "FILE_NAME", "REL_PATH", "FILE_FORMAT", "REVISION", "REVISION_RANK", "FILE_HASH",
                  "SIZE_BYTES", "DOC_DATE", "SOURCE", "STATUS"}},
                REGISTERED_AT=(
                    upload_times.get(d.file_hash, (None, None))[0]
                    or existing_docs.get(d.doc_id, (None, None))[0]
                    or ts
                ),
                REGISTERED_BY=(
                    upload_times.get(d.file_hash, (None, None))[1]
                    or existing_docs.get(d.doc_id, (None, None))[1]
                    or user
                ),
            )
            for d in f.documents
        ])
        r.delete_where("CORE.EXTRACTED_FIELD", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.EXTRACTED_FIELD", [{"FIELD_ID": stable_id("FLD", run_id, i), "RUN_ID": run_id, "SITE_ID": sid, "DOC_ID": x.doc_id, "PAGE": x.page,
                                           "FIELD_NAME": x.field_name, "VALUE": {"v": x.value}, "CONFIDENCE": x.confidence, "METHOD": x.method,
                                           "NEEDS_REVIEW": x.needs_review} for i, x in enumerate(f.fields)])
        cfg = [("RFDS_EXISTING", f.rfds_existing), ("RFDS_FINAL", f.rfds_final), ("CD", f.cd_items), ("FIELD", f.field_items),
               ("MA_LOADING", f.ma.loading if f.ma else [])]
        r.delete_where("CORE.CONFIG_LINE", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.CONFIG_LINE", [{"LINE_ID": stable_id("CFG", run_id, src, i), "RUN_ID": run_id, "SITE_ID": sid, "SOURCE": src, "SECTOR": it.sector,
                                       "POSITION": it.position, "KIND": it.kind, "CATALOG_KEY": it.catalog_key, "MODEL_TEXT": it.model_text,
                                       "STATUS": it.status, "RAD_CENTER_FT": it.rad_center_ft, "AZIMUTH_DEG": it.azimuth_deg, "MECH_TILT": it.mech_tilt,
                                       "BANDS": it.bands, "SOURCE_REF": it.ref.label() if it.ref else None, "CONFIDENCE": it.confidence,
                                       "ATTRS": it.attrs} for src, items in cfg for i, it in enumerate(items)])
        r.delete_where("CORE.SECTOR_INFO", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.SECTOR_INFO", [{"SITE_ID": sid, "RUN_ID": run_id, "SECTOR": k, "AZ_RFDS": v.azimuth.get("RFDS"), "AZ_CD": v.azimuth.get("CD"),
                                       "AZ_FIELD": v.azimuth.get("FIELD"), "NEW_FRAME": v.new_frame, "SLED_CD": v.sled.get("CD"),
                                       "SLED_FIELD": v.sled.get("FIELD")} for k, v in sorted(f.sectors.items())])
        r.delete_where("CORE.TRUNK_MEASURE", {"SITE_ID": sid, "RUN_ID": run_id})
        r.insert("CORE.TRUNK_MEASURE", [{"SITE_ID": sid, "RUN_ID": run_id, "SOURCE": k, "TRUNK_COUNT": t.count, "VERTICAL_FT": t.vertical_ft,
                                         "HORIZONTAL_FT": t.horizontal_ft, "REQUIRED_FT": t.required_ft, "SPECIFIED_FT": t.specified_ft,
                                         "SOURCE_REF": t.ref.label() if t.ref else None} for k, t in f.trunks.items()])
        r.insert("CORE.ANALYSIS_RESULT", [{"SITE_ID": sid, "RUN_ID": run_id, "KIND": a.kind, "REPORT_ID": a.report_id, "REPORT_DATE": a.date,
                                           "RESULT": a.result, "CAPACITY_PCT": a.capacity_pct, "CAPACITY_AFTER_PCT": a.capacity_after_pct,
                                           "RFDS_REVISION": a.rfds_revision, "MODIFICATIONS": a.modifications,
                                           "SOURCE_REF": a.ref.label() if a.ref else None} for a in (f.ma, f.sa) if a])
        r.insert("CORE.REV0_LINE", [{"SITE_ID": sid, "RUN_ID": run_id, "ROW_NUM": l.row, "SECTOR": l.sector, "CATALOG_KEY": l.catalog_key, "MODEL": l.model,
                                     "MFR_PN": l.mfr_pn, "CUSTOMER_PN": l.customer_pn, "DESIGN_QTY": l.design_qty, "SPARE_QTY": l.spare_qty,
                                     "ACTION": l.action, "RULE_ID": l.rule_id, "SOURCE": l.source} for l in f.rev0])
        r.delete_where("CORE.FIELD_OBJECT", {"SITE_ID": sid, "RUN_ID": run_id})       # already saved during extraction: replace, do not duplicate
        r.insert("CORE.FIELD_OBJECT", [{"SITE_ID": sid, "RUN_ID": run_id, "OBJECT_ID": o.object_id, "OBJECT_TYPE": o.object_type, "SECTOR": o.sector,
                                        "POSITION": o.position, "BEARING_DEG": o.bearing_deg, "FACING_AZ_DEG": o.facing_az_deg,
                                        "CENTER_HEIGHT_FT": o.center_height_ft, "DIMS_IN": list(o.dims_in) if o.dims_in else None,
                                        "MODEL_GUESS": o.model_guess, "CONFIDENCE": o.confidence, "ROUTE_LENGTH_FT": o.route_length_ft,
                                        "METHOD": o.method} for o in f.field_objects])
        self.repo.delete_where("CORE.EVIDENCE_FRAME", {"SITE_ID": sid})
        r.insert("CORE.EVIDENCE_FRAME", [{"FRAME_ID": stable_id("FRM", sid, fr.frame_index), "RUN_ID": run_id, "SITE_ID": sid, "FRAME_INDEX": fr.frame_index,
                                          "TIME_S": fr.time_s, "BEARING_DEG": fr.bearing_deg, "SECTOR": fr.sector, "SHARPNESS": fr.sharpness,
                                          "PATH": _rel(fr.path, self.output_dir), "SELECTED": fr.selected} for fr in f.frames])
        # discrepancies: keep human decisions across runs
        prev = {d["DISC_ID"]: d for d in r.select("CORE.DISCREPANCY", {"SITE_ID": sid})}
        rows = []
        for d in discs:
            p0 = prev.get(d.disc_id, {})
            if p0.get("STATUS") == "RESOLVED" and p0.get("UPDATED_BY") == "system":
                p0 = {**p0, "STATUS": "OPEN", "REASON_CODE": None}      # auto-closed earlier, reproduced again: reopen (a person's decision stays)
            rows.append({"DISC_ID": d.disc_id, "SITE_ID": sid, "RUN_ID": run_id, "RULE_ID": d.rule_id, "FAMILY": d.family, "SEVERITY": d.severity,
                         "OUTCOME": d.outcome, "TITLE": d.title, "DESCRIPTION": d.description, "SECTOR": d.sector, "POSITION": d.position,
                         "EXPECTED": {"v": d.expected}, "FOUND": {"v": d.found}, "GOVERNING": d.governing, "SOURCES": d.sources,
                         "TARGET_DOC": d.target_doc, "TARGET_SHEET": d.target_sheet, "BOM_IMPACT": d.bom_impact,
                         "EVIDENCE": [_rel(e, self.output_dir) for e in d.evidence if e], "CONFIDENCE": d.confidence,
                         "STATUS": p0.get("STATUS") or "OPEN", "REASON_CODE": p0.get("REASON_CODE"), "ASSIGNED_TO": p0.get("ASSIGNED_TO"),
                         "FIRST_SEEN_RUN": p0.get("FIRST_SEEN_RUN") or run_id, "LAST_SEEN_RUN": run_id, "CREATED_AT": p0.get("CREATED_AT") or ts,
                         "UPDATED_AT": p0.get("UPDATED_AT") or ts, "UPDATED_BY": p0.get("UPDATED_BY") or user})
        r.upsert("CORE.DISCREPANCY", rows)
        stale = [k for k, v in prev.items() if k not in {d.disc_id for d in discs} and v.get("STATUS") == "OPEN"]
        for k in stale:      # no longer reproduced (e.g. corrected document uploaded): close automatically, audited
            r.update("CORE.DISCREPANCY", {"STATUS": "RESOLVED", "REASON_CODE": "RC-AE-REVISED", "UPDATED_AT": ts, "UPDATED_BY": "system"}, {"DISC_ID": k})

    def _persist(self, run_id: str, f: SiteFacts, discs, delta, as_drawn_m, fn_lines, tp, changes, drivers, reqs, est, redlines, rfis) -> dict:
        self._persist_findings(run_id, f, discs)
        r, sid, ts, user = self.repo, f.site_id, now_iso(), current().user_id
        r.insert("CORE.EQUIPMENT_DELTA", [{"SITE_ID": sid, "RUN_ID": run_id, "SEQ": i, "SECTOR": d.sector, "POSITION": d.position, "KIND": d.kind,
                                           "CATALOG_KEY": d.catalog_key, "ACTION": d.action, "FROM_POSITION": d.from_position,
                                           "RAD_CENTER_FT": d.rad_center_ft, "BASIS": d.basis, "SOURCE_REF": d.ref.label() if d.ref else None}
                                          for i, d in enumerate(delta)])
        bom_info = self._persist_bom(run_id, f, fn_lines, tp, changes)
        r.insert("CORE.DRIVER_LINE", [{"LINE_ID": stable_id("DRV", run_id, i), "RUN_ID": run_id, "SITE_ID": sid, "DRIVER_CODE": d.driver_code,
                                       "DESCRIPTION": d.description, "SECTOR": d.sector, "QTY": d.qty, "UOM": d.uom, "UNIT_RATE": d.unit_rate,
                                       "AMOUNT": d.amount, "BASIS": d.basis} for i, d in enumerate(drivers)])
        r.upsert("CORE.SITE_REQUIREMENT", [{"SITE_ID": sid, "RUN_ID": run_id, "RULE_ID": reqs["rule_id"], "ACCESS_METHOD": reqs["access_method"],
                                            "CRANE_DAYS": reqs["crane_days"], "MANLIFT_DAYS": reqs["manlift_days"], "RIGGING_CLASS": reqs["rigging_class"],
                                            "HOLD": reqs["hold"], "INPUTS": reqs["inputs"]}])
        r.upsert("CORE.ESTIMATE", [{"SITE_ID": sid, "RUN_ID": run_id, "CYCLE_DAYS": est["cycle_days"], "SERVICES_USD": est["services_usd"],
                                    "MATERIAL_USD": est["material_usd"], "TOTAL_USD": est["total_usd"], "DETAIL": est}])
        prev_alerts = {a["ALERT_ID"]: a for a in r.select("CORE.EHS_ALERT", {"SITE_ID": sid})}
        r.upsert("CORE.EHS_ALERT", [{"ALERT_ID": (aid := stable_id("EHS", sid, a["rule_id"])), "SITE_ID": sid, "RULE_ID": a["rule_id"],
                                     "SEVERITY": a["severity"], "ALERT_TEXT": a["text"], "STATUS": prev_alerts.get(aid, {}).get("STATUS") or "OPEN",
                                     "CREATED_AT": prev_alerts.get(aid, {}).get("CREATED_AT") or ts, "UPDATED_AT": ts, "UPDATED_BY": user}
                                    for a in reqs["ehs_alerts"]])
        sev = {}
        for d in discs:
            sev[d.outcome] = sev.get(d.outcome, 0) + 1
        return {"discrepancies": len(discs), "by_outcome": sev, "redlines": len(redlines), "rfis": len(rfis), "bom": bom_info,
                "trunk": {k: tp.get(k) for k in ("count", "length_ft", "required_ft", "horizontal_basis", "held")},
                "estimate": est, "requirements": {k: reqs[k] for k in ("rule_id", "access_method", "crane_days", "rigging_class", "hold")},
                "field_method": f.field_method, "cd_method": f.cd_method, "warnings": len(f.warnings)}

    def _persist_bom(self, run_id: str, f: SiteFacts, lines: list[BomLine], tp, changes: list[dict]) -> dict:
        r, sid, ts, user = self.repo, f.site_id, now_iso(), current().user_id
        revs = sorted(r.select("CORE.BOM_REVISION", {"SITE_ID": sid}), key=lambda x: x["REV_NO"])
        rev0_id = f"{sid}-REV0"
        if f.rev0 and not any(x["BOM_REV_ID"] == rev0_id for x in revs):
            r.insert("CORE.BOM_REVISION", [{"BOM_REV_ID": rev0_id, "SITE_ID": sid, "REV_NO": 0, "REV_LABEL": "REV 0", "KIND": "TOOL_REV0",
                                            "STATUS": "RECEIVED", "LOCKED": True, "RUN_ID": run_id, "CREATED_AT": ts, "CREATED_BY": "ericsson-tool",
                                            "NOTES": "Preliminary BOM from the Ericsson tool (read-only)"}])
            r.insert("CORE.BOM_LINE", [{"LINE_ID": stable_id("BL", rev0_id, l.row), "BOM_REV_ID": rev0_id, "SITE_ID": sid, "SECTOR": l.sector,
                                        "CATALOG_KEY": l.catalog_key or l.model, "DESIGN_QTY": l.design_qty, "SPARE_QTY": l.spare_qty,
                                        "TOTAL_QTY": l.design_qty + l.spare_qty, "ACTION": "Remove" if l.action.lower().startswith("rem") else "Install",
                                        "RULE_ID": l.rule_id, "SOURCE": l.source, "TRACE": {"row": l.row, "mfr_pn": l.mfr_pn}} for l in f.rev0])
        gen = [x for x in revs if x["REV_NO"] >= 1]
        latest = gen[-1] if gen else None
        if latest and latest["STATUS"] == "DRAFT" and not latest.get("LOCKED"):
            rev_id, rev_no = latest["BOM_REV_ID"], latest["REV_NO"]
            r.delete_where("CORE.BOM_LINE", {"BOM_REV_ID": rev_id})
            r.delete_where("CORE.BOM_CHANGE", {"TO_REV_ID": rev_id})
            r.update("CORE.BOM_REVISION", {"RUN_ID": run_id, "TRUNK_PLAN": dict(tp), "CREATED_AT": ts}, {"BOM_REV_ID": rev_id})
        else:
            rev_no = (latest["REV_NO"] + 1) if latest else 1
            rev_id = f"{sid}-REV{rev_no}"
            r.insert("CORE.BOM_REVISION", [{"BOM_REV_ID": rev_id, "SITE_ID": sid, "REV_NO": rev_no, "REV_LABEL": f"REV {rev_no}", "KIND": "GENERATED",
                                            "STATUS": "DRAFT", "LOCKED": False, "RUN_ID": run_id, "PARENT_REV_ID": latest["BOM_REV_ID"] if latest else rev0_id,
                                            "TRUNK_PLAN": dict(tp), "CREATED_AT": ts, "CREATED_BY": user,
                                            "NOTES": "Generated by kitting rules on the corrected site (RFDS + field + MA)"}])
        r.insert("CORE.BOM_LINE", [{"LINE_ID": stable_id("BL", rev_id, i), "BOM_REV_ID": rev_id, "SITE_ID": sid, "SECTOR": l.sector, "CATALOG_KEY": l.catalog_key,
                                    "DESIGN_QTY": l.design_qty, "SPARE_QTY": l.spare_qty, "TOTAL_QTY": l.total_qty, "ACTION": l.action, "RULE_ID": l.rule_id,
                                    "SOURCE": l.source, "PARENT_KEY": l.parent_key, "REASON_CODE": l.reason_code, "TRACE": l.trace} for i, l in enumerate(lines)])
        r.insert("CORE.BOM_CHANGE", [{"CHANGE_ID": stable_id("CHG", rev_id, i), "SITE_ID": sid, "FROM_REV_ID": rev0_id, "TO_REV_ID": rev_id,
                                      "SECTOR": c["sector"], "CATALOG_KEY": c["part"], "ACTION": c["action"], "FROM_QTY": c["rev0_qty"], "TO_QTY": c["rev1_qty"],
                                      "DELTA": c["delta"], "REASONS": c["reasons"]} for i, c in enumerate(changes)])
        totals = {"lines": len(lines), "install_qty": sum(l.total_qty for l in lines if l.action == "Install"),
                  "remove_qty": sum(l.total_qty for l in lines if l.action == "Remove"), "changes_vs_rev0": len(changes)}
        r.update("CORE.BOM_REVISION", {"TOTALS": totals}, {"BOM_REV_ID": rev_id})
        return {"rev_id": rev_id, "rev_label": f"REV {rev_no}", **totals}

    # ------------------------------------------------------------------------------------ files
    def _write_files(self, run_id, f: SiteFacts, fn_lines, changes, discs, redlines, rfis, summary) -> dict:
        out = self.output_dir / "sites" / f.site_id
        files = {}
        rev_label = summary["bom"]["rev_label"]
        files["bom_xlsx"] = str(write_bom_xlsx(out / f"{f.site_id}_BOM_{rev_label.replace(' ', '')}.xlsx", f.site_id, f.site.get("market") or "DFW",
                                               fn_lines, self.ref, rev_label, "Draft", changes))
        return {k: _rel(v, self.output_dir) for k, v in files.items()}

    # ------------------------------------------------------------------------------------ implement changes
    def start_apply(self, site_id: str, *, triggered_by: str | None = None) -> dict:
        """'Implement changes': build the next CD revision from the approved redlines, in the background (same polling as a run)."""
        with _ACTIVE_LOCK:
            if site_id in _ACTIVE:
                return {"run_id": _ACTIVE[site_id], "site_id": site_id, "status": "RUNNING", "already_running": True}
            if not self.repo.select("CORE.REDLINE", {"SITE_ID": site_id}, limit=1):
                raise ValidationError("This site has no redlines to implement - run the pipeline first")
            run_id = f"{APPLY_PREFIX}{site_id}-{uuid.uuid4().hex[:10]}"
            ctx = current()
            self.repo.insert("CORE.PIPELINE_RUN", [{"RUN_ID": run_id, "SITE_ID": site_id, "STARTED_AT": now_iso(), "STATUS": "RUNNING",
                                                   "TRIGGERED_BY": triggered_by or ctx.user_id, "CORRELATION_ID": ctx.correlation_id,
                                                   "STEPS": RunProgress.initial(APPLY_STEP_DEFS), "REFERENCE_VERSIONS": self.ref.versions}])
            _ACTIVE[site_id] = run_id

        def work():
            try:
                self.apply_redlines(site_id, run_id)
            except Exception:  # noqa: BLE001 - recorded on the run row
                pass
            finally:
                with _ACTIVE_LOCK:
                    _ACTIVE.pop(site_id, None)

        threading.Thread(target=contextvars.copy_context().run, args=(work,), name=f"apply-{site_id}", daemon=True).start()
        return {"run_id": run_id, "site_id": site_id, "status": "RUNNING", "already_running": False}

    def apply_redlines(self, site_id: str, run_id: str) -> dict:
        """Re-read the current drawing, apply every approved redline to it and write the next revision (DXF + PDF + change log)."""
        prog = RunProgress(self.repo, run_id, APPLY_STEP_DEFS)
        site_dir = self.sites_dir / site_id
        with bind(site_id=site_id, component="pipeline"):
            try:
                with prog.step("LOAD"):
                    facts = build_site_facts(site_dir, self.ref, sitetracker=self.sitetracker, evidence_dir=self.output_dir / "evidence")
                    rows = self.repo.select("CORE.REDLINE", {"SITE_ID": site_id, "DOC_TYPE": "CD"})
                    discs = [_disc_from_row(d) for d in self.repo.select("CORE.DISCREPANCY", {"SITE_ID": site_id})]
                    redlines = [Redline(x["REDLINE_ID"], site_id, x["DOC_TYPE"], x["DOC_REVISION"] or "", x["SHEET"], x["DISC_ID"], x["MARKUP"],
                                        x["CHANGE_FROM"] or "", x["CHANGE_TO"] or "", x["STATUS"]) for x in rows]
                    prog.finish("LOAD", f"{len(redlines)} redline(s) and the current drawing ({facts.cd_revision}) loaded",
                                _count(r.status for r in redlines))
                with prog.step("APPLY"):
                    cds = [d for d in facts.documents if d.doc_type == "CD" and d.status == "CURRENT"]
                    top = max((d.revision_rank for d in cds), default=0)
                    src = {d.file_format: _doc_path(facts, d, self.sites_dir) for d in cds if d.revision_rank == top}
                    reconciled = [d for d in discs if not d.rule_id.startswith("BOM-")]
                    final_m = build_model(facts, self.ref, FINAL, reconciled)
                    tp = bom_engine.trunk_plan(final_m, self.ref)
                    files = write_revised_cd(site_id=site_id, dxf_path=src.get("DXF"), pdf_path=src.get("PDF"), out_dir=self.output_dir / "sites" / site_id / "cd",
                                             redlines=redlines, discrepancies=reconciled, facts=facts, ref=self.ref, trunk_plan=tp,
                                             ocr_dpi=min(int(get_settings().get("engine.ocr_dpi", 400)), 400))
                    log_file = Path(files["revised_cd_changes"]) if files.get("revised_cd_changes") else None
                    changes = json.loads(log_file.read_text(encoding="utf-8"))["changes"] if log_file else []
                    applied = sum(1 for c in changes if c["applied"])
                    prog.finish("APPLY", f"{applied} of {len(changes)} redline(s) applied", {"applied": applied, "not_applied": len(changes) - applied})
                with prog.step("FILES"):
                    out = {k: _rel(v, self.output_dir) for k, v in files.items()}
                    prog.finish("FILES", f"{len(out)} file(s) written", {"files": len(out)})
                summary = {"files": out, "changes": changes, "from_revision": facts.cd_revision, "applied": applied}
                self.repo.update("CORE.PIPELINE_RUN", {"FINISHED_AT": now_iso(), "STATUS": "SUCCEEDED" if changes else "SUCCEEDED_WITH_WARNINGS",
                                                       "STEPS": prog.steps, "SUMMARY": summary,
                                                       "WARNINGS": [] if files else ["No redlines were approved yet - nothing to implement"]}, {"RUN_ID": run_id})
                AuditTrail.record(entity_type="CD_REVISION", entity_id=run_id, action="IMPLEMENT_CHANGES", after={"applied": applied, "total": len(changes)},
                                  site_id=site_id, source="pipeline")
                return {"run_id": run_id, "site_id": site_id, "status": "SUCCEEDED", "summary": summary}
            except Exception as exc:
                ErrorRecorder.record(exc, where="pipeline.apply_redlines")
                prog.fail_running(exc)
                self.repo.update("CORE.PIPELINE_RUN", {"FINISHED_AT": now_iso(), "STATUS": "FAILED", "STEPS": prog.steps, "WARNINGS": [str(exc)]}, {"RUN_ID": run_id})
                log.exception("implementing changes failed for %s", site_id)
                raise

    def latest_revision(self, site_id: str) -> dict | None:
        """Newest successful 'implement changes' run of a site that wrote a revised drawing."""
        runs = [r for r in self.repo.select("CORE.PIPELINE_RUN", {"SITE_ID": site_id}, order_by="STARTED_AT DESC", limit=20)
                if r["RUN_ID"].startswith(APPLY_PREFIX) and r["STATUS"].startswith("SUCCEEDED") and (r.get("SUMMARY") or {}).get("files")]
        return runs[0] if runs else None

    def register_revised_cd(self, site_id: str, user: str) -> dict:
        """INCORPORATE: the revised drawing becomes the site's CD revision (picked up by the next pipeline run like an A&E upload)."""
        import hashlib
        import shutil
        run = self.latest_revision(site_id)
        if not run:
            raise ValidationError("Implement the approved changes first - there is no revised drawing to issue")
        files = run["SUMMARY"]["files"]
        rows, dest_dir = [], self.output_dir / "uploads" / site_id / "cds"
        dest_dir.mkdir(parents=True, exist_ok=True)
        done = {u["FILE_HASH"] for u in self.repo.select("CORE.UPLOAD", {"SITE_ID": site_id})}
        for kind, doc_type in (("revised_cd_dxf", "CD"), ("revised_cd_pdf", "CD")):
            if kind not in files:
                continue
            src = self.output_dir / files[kind]
            data = src.read_bytes()
            if hashlib.sha256(data).hexdigest() in done:         # several redlines are incorporated one by one: issue the drawing once
                continue
            dest = dest_dir / src.name
            shutil.copyfile(src, dest)
            rows.append({"UPLOAD_ID": uuid.uuid4().hex, "SITE_ID": site_id, "DOC_TYPE": doc_type, "FILE_NAME": dest.name,
                         "STAGE_PATH": f"uploads/{site_id}/cds/{dest.name}", "SIZE_BYTES": len(data), "FILE_HASH": hashlib.sha256(data).hexdigest(),
                         "UPLOADED_BY": user, "UPLOADED_AT": now_iso(), "STATUS": "RECEIVED", "DOC_ID": None,
                         "MESSAGE": f"Issued from the approved redlines ({run['RUN_ID']}); run the pipeline to register it"})
        if rows:
            self.repo.insert("CORE.UPLOAD", rows)
            AuditTrail.record(entity_type="CD_REVISION", entity_id=run["RUN_ID"], action="ISSUE", after={"files": [r["FILE_NAME"] for r in rows]},
                              site_id=site_id, source="pipeline")
        return {"issued": [r["FILE_NAME"] for r in rows], "run_id": run["RUN_ID"]}

    # ------------------------------------------------------------------------------------ workflow
    def _advance_workflow(self, site_id: str) -> None:
        state = self.repo.get("CORE.SITE", SITE_ID=site_id)["WORKFLOW_STATE"]
        path = {"ASSIGNED": ["INGEST", "EXTRACT", "RECONCILE", "GENERATE"], "DOCS_INGESTED": ["EXTRACT", "RECONCILE", "GENERATE"],
                "EXTRACTED": ["RECONCILE", "GENERATE"], "IN_RECONCILIATION": ["GENERATE"], "REWORK": ["GENERATE"]}.get(state, [])
        if not (stage_on("GENERATE") or stage_on("BOM")):                    # no BOM is generated yet, so the site does not move on to scoping
            path = [a for a in path if a != "GENERATE"]
        ctx = current()
        actor_uid = ctx.user_id if ctx.user_id and ctx.user_id != "system" else "system"
        actor_role = ctx.role if actor_uid != "system" and ctx.role in ("SCOPER", "ADMIN", "SYSTEM") else "SYSTEM"
        with bind(user_id=actor_uid, role=actor_role):
            for action in path:
                self.wf.transition("SITE_SCOPING", site_id, action, site_id=site_id)


def _pipeline_notify(repo: Repository, site_id: str, run_id: str, status: str, triggered_by: str | None, message: str) -> None:
    """Insert WF.NOTIFICATION rows for SCOPER, REVIEWER, ADMIN and the triggering user's inbox."""
    roles = {"SCOPER", "REVIEWER", "ADMIN"}
    notes = [
        {"NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": role, "USER_ID": None,
         "SITE_ID": site_id, "ENTITY_TYPE": "PIPELINE_RUN", "ENTITY_ID": run_id,
         "MESSAGE": message, "CREATED_AT": now_iso(), "READ_AT": None}
        for role in roles
    ]
    # Also write a direct user notification so the triggering user always sees it,
    # regardless of which role they hold
    if triggered_by and triggered_by != "system":
        notes.append({"NOTIFICATION_ID": uuid.uuid4().hex, "ROLE_CODE": None, "USER_ID": triggered_by,
                      "SITE_ID": site_id, "ENTITY_TYPE": "PIPELINE_RUN", "ENTITY_ID": run_id,
                      "MESSAGE": message, "CREATED_AT": now_iso(), "READ_AT": None})
    try:
        repo.insert("WF.NOTIFICATION", notes)
    except Exception:  # noqa: BLE001 - notification failure must never kill the pipeline result
        log.warning("Could not write pipeline inbox notifications for run %s", run_id)


def _rel(path: str, base: Path) -> str:
    try:
        return Path(path).resolve().relative_to(Path(base).resolve()).as_posix()
    except ValueError:
        return str(path)


def _apply_reason_codes(lines: list[BomLine], changes: list[dict]) -> None:
    """Lines that changed vs REV 0 carry the change's (first) reason code; untouched lines stay RC-RULE-APPLIED."""
    reason = {(c["sector"], c["part"], c["action"]): c["reasons"][0]["reason_code"] for c in changes if c["reasons"]}
    for l in lines:
        rc = reason.get((l.sector, l.catalog_key, l.action))
        if rc:
            l.reason_code = rc
