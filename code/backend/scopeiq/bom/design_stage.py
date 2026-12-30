"""Stage 5: read the RFDS and the MA/SA report of the site and turn them into structured design items.

For each document the format is checked first (Excel workbook or PDF), the matching reader is chosen, and the values are read in this
run. The result is a list of items (one per piece of equipment or mount change) with the catalog details of the model, stored in
CORE.DESIGN_ITEM. The BOM stage then works from these items; it never reads an earlier run's results.

The required RFDS and both analyses must be readable. Mount and structural reports are selected independently when their
revisions are issued separately.
"""
from __future__ import annotations

from pathlib import Path

from scopeiq.bom.engine import _source
from scopeiq.bom.rulebook import Rulebook
from scopeiq.common.errors import ExtractionError, MissingDataError
from scopeiq.common.logging import get_logger
from scopeiq.db.repository import now_iso
from scopeiq.domain import SECTOR_NAMES, SiteFacts
from scopeiq.engine.design import SiteModel
from scopeiq.extract import ma_sa, rfds
from scopeiq.common.ids import stable_id

log = get_logger(__name__)

READERS = {"xlsx": "Excel workbook reader", "xlsm": "Excel workbook reader", "pdf": "PDF text reader"}


def _doc_info(d) -> dict:
    ext = str(d.file_format or Path(d.file_name).suffix.lstrip(".")).lower()
    return {"doc_type": d.doc_type, "file_name": d.file_name, "format": ext.upper(), "revision": d.revision, "status": d.status,
            "tool": READERS.get(ext, "no reader for this format")}


def _read_analyses(facts: SiteFacts, catalog, required: bool) -> list[dict]:
    reports = sorted((d for d in facts.documents if d.doc_type == "MA_SA" and d.status == "CURRENT"),
                     key=lambda d: (-d.revision_rank, d.rel_path))
    paths = facts.site.get("doc_paths", {})
    found, docs = {}, []
    for d in reports:
        if found.keys() >= ma_sa.REQUIRED_KINDS:
            break
        if d.analysis_kinds and found.keys() >= set(d.analysis_kinds):
            continue
        info = _doc_info(d)
        path = Path(paths.get(d.doc_id) or "")
        if info["format"] != "PDF" or not path.is_file():
            raise ExtractionError(f"The MA/SA report {d.file_name} cannot be read. A readable PDF is required.",
                                  details={"site_id": facts.site_id, "source": "MA_SA"})
        mount, structure, fields = ma_sa.extract_ma_sa(path, site_id=facts.site_id, doc_id=d.doc_id, catalog=catalog)
        results = [a for a in (mount, structure) if a]
        if not results:
            raise ExtractionError(f"The MA/SA report {d.file_name} was read but holds no analysis result.",
                                  details={"site_id": facts.site_id, "source": "MA_SA"})
        selected = [a for a in results if a.kind not in found]
        if selected:
            selected_kinds = {a.kind for a in selected}
            found.update((a.kind, a) for a in selected)
            used = [f for f in fields if f.field_name.split(":", 1)[0] in selected_kinds]
            facts.fields += used
            docs.append(dict(info, values=len(used), result=" / ".join(f"{a.kind} {a.result}".strip() for a in selected)))
    missing = ma_sa.REQUIRED_KINDS - found.keys()
    if required and missing:
        raise MissingDataError(f"The required {' and '.join(sorted(missing))} analysis is missing for {facts.site_id}.",
                               details={"site_id": facts.site_id, "missing": sorted(missing)})
    facts.ma, facts.sa = found.get("MA"), found.get("SA")
    return docs


def read_design_documents(facts: SiteFacts, catalog, required: list[str]) -> list[dict]:
    """Read the RFDS and the current mount and structural analyses for this run."""
    paths = facts.site.get("doc_paths", {})
    out: list[dict] = []
    for doc_type, label in (("RFDS", "RFDS"), ("MA_SA", "MA/SA report")):
        d = facts.doc(doc_type)
        if d is None:
            if doc_type in required:
                raise MissingDataError(f"The {label} for site {facts.site_id} is missing. Upload it to the site's SharePoint folder, then run the pipeline again.",
                                       details={"site_id": facts.site_id, "missing": doc_type})
            out.append({"doc_type": doc_type, "file_name": "", "format": "", "revision": "", "status": "MISSING", "tool": "",
                        "note": "No report found: mount reinforcement was not evaluated" if doc_type == "MA_SA" else "Not found"})
            continue
        if doc_type == "MA_SA":
            out.extend(_read_analyses(facts, catalog, doc_type in required))
            continue
        info = _doc_info(d)
        path = Path(paths.get(d.doc_id) or "")
        if info["tool"].startswith("no reader") or not path.is_file():
            raise ExtractionError(f"The {label} {d.file_name} cannot be read: "
                                  f"{'the file is not on disk' if not path.is_file() else 'format .' + info['format'].lower() + ' is not supported (Excel or PDF expected)'}.",
                                  details={"site_id": facts.site_id, "source": doc_type})
        r = rfds.extract_rfds(path, site_id=facts.site_id, doc_id=d.doc_id, catalog=catalog)
        if not r.final and not r.existing:
            raise ExtractionError(f"The RFDS {d.file_name} was read but lists no equipment. Nothing to price.", details={"site_id": facts.site_id, "source": "RFDS"})
        facts.rfds_revision, facts.rfds_date, facts.rfds_history = r.revision, r.date, r.history
        facts.rfds_existing, facts.rfds_final = r.existing, r.final
        facts.basebands, facts.dc_load_added_w = r.basebands, r.dc_load_w
        facts.fields += r.fields
        for k, v in (r.site or {}).items():
            facts.site.setdefault(f"rfds_{k.lower().replace(' (ft)', '_ft').replace(' ', '_')}", v)
        info.update(template=r.template, values=len(r.fields), revision=r.revision or info["revision"])
        out.append(info)
    return out


def design_items(m: SiteModel, rb: Rulebook, run_id: str) -> list[dict]:
    """One row per piece of equipment and per mount change, with the catalog details printed beside it."""
    rows: list[dict] = []
    ts = now_iso()

    def row(sector, position, kind, key, model_text, action, qty, ref, **extra):
        it = rb.catalog.items.get(key) if key else None
        src, drawing = _source([ref])
        rows.append({"ITEM_ID": stable_id("DSN", run_id, len(rows)), "RUN_ID": run_id, "SITE_ID": m.site_id, "MARKET": m.market, "SECTOR": sector,
                     "POSITION": position, "KIND": kind, "TECHNOLOGY": (it.technology if it else "") or "", "BAND": (it.bands if it else "") or extra.get("bands", ""),
                     "CATEGORY": it.category if it else "", "SUBCATEGORY": it.subcategory if it else "", "MANUFACTURER": it.manufacturer if it else "",
                     "MODEL": it.model if it else model_text, "MANUFACTURER_PN": it.mfr_pn if it else "", "CUSTOMER_PN": it.customer_pn if it else "",
                     "DESCRIPTION": it.description if it else "Model not found in the material catalog", "UOM": it.uom if it else "EA",
                     "SUPPLY": it.supply if it else "", "ACTION": action, "QTY": qty, "RAD_CENTER_FT": extra.get("rad_center_ft"),
                     "AZIMUTH_DEG": extra.get("azimuth_deg"), "CATALOG_KEY": key or "", "MATCH_STATUS": "Matched" if it else "Not in catalog",
                     "SOURCE": src, "DRAWING": drawing, "SOURCE_DOC_ID": ref.doc_id if ref else "", "CONFIDENCE": extra.get("confidence"), "CREATED_AT": ts})

    for d in m.devices:
        row(d.sector, d.position, d.kind, d.key, d.model_text, {"New": "Install", "Remove": "Remove"}.get(d.status, "Existing"), 1.0, d.ref,
            bands=d.bands, rad_center_ft=d.rad_center_ft)
    for bb in m.basebands:
        row("SITE", None, "baseband", bb, "", "Install", 1.0, next((d.ref for d in m.devices if d.basis == "RFDS" and d.ref), None))
    for model in m.unmatched_basebands:
        row("SITE", None, "baseband", None, model, "Install", 1.0, None)
    for mod in m.ma_mods:
        row(str(mod.get("sector") or "SITE"), None, "mount reinforcement", mod.get("kit_key"), str(mod.get("text") or mod.get("kit_key") or ""), "Install",
            float(mod.get("qty") or 0), m.refs.get("ma"))
    return rows


def sector_label(code: str) -> str:
    return SECTOR_NAMES.get(code, "Site")
