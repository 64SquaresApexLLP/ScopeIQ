"""Inbox handoffs for RFDS site creation and the first complete scoping package."""
from __future__ import annotations

from scopeiq.common.errors import DataAccessError
from scopeiq.common.ids import stable_id
from scopeiq.common.logging import get_logger
from scopeiq.config import get_settings
from scopeiq.db.repository import Repository, now_iso
from scopeiq.extract.ma_sa import REQUIRED_KINDS

log = get_logger(__name__)
RFDS_SITE_CREATED = "RFDS_SITE_CREATED"
SITE_READY_FOR_SCOPING = "SITE_READY_FOR_SCOPING"
DOCUMENT_LABELS = {
    "RFDS": "RFDS", "CD": "CD", "MA": "MA", "SA": "SA", "BOM_REV0": "BOM",
    "DRONE_VIDEO": "Drone video", "DRONE_POINTCLOUD": "Drone point cloud", "DRONE_VENDOR": "Drone measurements",
    "DRONE_META": "Drone metadata",
}


def _notice_id(site_id: str, event: str) -> dict:
    return {"NOTIFICATION_ID": stable_id("NOTE", event, site_id, length=32)}


def _notify_once(r: Repository, site_id: str, event: str, role: str, message: str) -> None:
    key = _notice_id(site_id, event)
    if r.select("WF.NOTIFICATION", key, limit=1):
        return
    try:
        r.insert("WF.NOTIFICATION", [{**key, "ROLE_CODE": role, "USER_ID": None, "SITE_ID": site_id,
                                      "ENTITY_TYPE": event, "ENTITY_ID": site_id, "MESSAGE": message,
                                      "CREATED_AT": now_iso(), "READ_AT": None}])
    except DataAccessError:
        if not r.select("WF.NOTIFICATION", key, limit=1):
            raise


def notify_ae_site_created(r: Repository, site_id: str) -> None:
    _notify_once(r, site_id, RFDS_SITE_CREATED, "AE_ENGINEER",
                 f"The RFDS created site {site_id}. Upload the construction drawings and both the SA and MA reports.")


def _ready(types: set[str]) -> bool:
    settings = get_settings()
    requirements = ("RFDS", "CD",
                    *(settings.get("engine.required_documents", []) or []),
                    *(settings.get("engine.required_design_documents", []) or []))
    return all(types.intersection(str(group).split("|")) for group in requirements)


def should_register_scoping_package(r: Repository, site_id: str) -> bool:
    """Keep ordinary uploads staged until their documents could complete the handoff."""
    if r.select("WF.NOTIFICATION", _notice_id(site_id, SITE_READY_FOR_SCOPING), limit=1):
        return False
    current = r.select("CORE.DOCUMENT", {"SITE_ID": site_id, "STATUS": "CURRENT"})
    received = r.select("CORE.UPLOAD", {"SITE_ID": site_id, "STATUS": "RECEIVED"})
    return _ready({row["DOC_TYPE"] for row in current + received})


def notify_scoper_if_ready(r: Repository, site_id: str, registered: list[dict]) -> None:
    """Use the same current documents selected by the registry for a readiness snapshot."""
    current = [row for row in registered if row["status"] == "CURRENT"]
    if not _ready({row["doc_type"] for row in current}):
        return
    if not REQUIRED_KINDS <= {kind for row in current if row["doc_type"] == "MA_SA" for kind in row.get("analysis_kinds", ())}:
        return
    try:
        if not r.select("CORE.SITE", {"SITE_ID": site_id}, limit=1):
            return
        revisions: dict[str, set[str]] = {}
        for row in current:
            kind, revision = row["doc_type"], row.get("revision")
            if kind == "MA_SA":
                for analysis in row.get("analysis_kinds", ()):
                    revisions.setdefault(analysis, set()).add(revision or "on file")
                continue
            if kind not in DOCUMENT_LABELS and not revision:
                continue
            revisions.setdefault(kind, set()).add(revision or ("REV 0" if kind == "BOM_REV0" else "on file"))
        order = (*DOCUMENT_LABELS, *sorted(revisions.keys() - DOCUMENT_LABELS.keys()))
        summary = " · ".join(f"{DOCUMENT_LABELS.get(kind, kind)} {', '.join(sorted(revisions[kind]))}"
                             for kind in order if kind in revisions)
        _notify_once(r, site_id, SITE_READY_FOR_SCOPING, "SCOPER",
                     f"Review the documents for {site_id} before starting scoping.\nOn file at handoff · {summary}")
    except Exception:
        log.exception("Could not send the scoping readiness notification for %s", site_id)
