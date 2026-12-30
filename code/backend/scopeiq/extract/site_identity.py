"""Read site identity before ScopeIQ has a site or document record."""
from __future__ import annotations

import json
import re
from pathlib import Path

import openpyxl
from pypdf import PdfReader

from scopeiq.common.errors import ValidationError
from scopeiq.common.logging import get_logger
from scopeiq.config import get_settings

log = get_logger(__name__)
SITE_CODE = re.compile(r"(?<![A-Z0-9])([A-Z]{4}[0-9]{4})(?![A-Z0-9])", re.I)
SITE_LABEL = r"(?:\bsite[ _-]*(?:id|identifier|number|no\.?|code|#)|\bsite(?=\s*:))"
SITE_FIELD = re.compile(rf"{SITE_LABEL}[ \t]*[:=#-]?[ \t\r\n]*({SITE_CODE.pattern})", re.I)
REPORT_SITE = re.compile(rf"(?:\b(?:Mount|Structural)\s+Analysis[^\n]{{0,60}}?[-:|]\s*|\b(?:MA|SA)-)({SITE_CODE.pattern})", re.I)
RFDS_TITLE = re.compile(r"\b(?:RF\s+(?:DATA|DESIGN)\s+SHEET|RFDS)\b", re.I)
FORM_FIELDS = {
    "site name": "site_name", "city": "city", "state": "state", "province": "state",
    "latitude": "latitude", "longitude": "longitude", "structure type": "structure_type",
    "structure height ft": "height_ft", "structure height": "height_ft", "tower height ft": "height_ft",
    "tower height": "height_ft", "height ft": "height_ft", "height": "height_ft",
    "address": "address", "site address": "address", "market": "market", "zip": "zip",
    "zip code": "zip", "postal code": "zip", "rfds revision": "revision",
}
ID_KEYS = {"site id", "site identifier", "site number", "site no", "site code"}
STRUCTURES = {
    "monopole": "Monopole", "self support": "Self-support tower", "self support tower": "Self-support tower",
    "self supporting tower": "Self-support tower", "guyed": "Guyed tower", "guyed tower": "Guyed tower",
    "rooftop": "Rooftop", "roof top": "Rooftop",
}


def site_codes(text: str) -> list[str]:
    return sorted({match.group(1).upper() for match in SITE_CODE.finditer(text)})


def _key(value: object) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value).lower()))


def _value(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _rfds_xlsx(path: Path) -> list[tuple[object, object]]:
    with path.open("rb") as handle:
        workbook = openpyxl.load_workbook(handle, read_only=True, data_only=True)
        try:
            by_name = {_key(name): name for name in workbook.sheetnames}
            name = by_name.get("site info") or by_name.get("rfds")
            if name is None:
                raise ValidationError("The spreadsheet needs an RFDS or Site Info sheet.")
            pairs = []
            for row in workbook[name].iter_rows(max_row=100, max_col=12, values_only=True):
                if _key(row[0]) == "sector":
                    break
                pairs.extend(zip(row, row[1:]))
            return pairs
        finally:
            workbook.close()


def _rfds_fields(pairs: list[tuple[object, object]]) -> tuple[list[str], dict[str, str]]:
    ids, fields = set(), {}
    for label, value in pairs:
        key, text = _key(label), _value(value)
        if key in ID_KEYS:
            ids.update(site_codes(text))
        field = FORM_FIELDS.get(key)
        if not field or not text or _key(text) in FORM_FIELDS:
            continue
        if field == "structure_type":
            text = STRUCTURES.get(_key(text), "")
        if field == "height_ft":
            number = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(?:ft\.?|feet|')?", text, re.I)
            text = number.group(1) if number else ""
        if text:
            fields.setdefault(field, text)
    return sorted(ids), fields


def _dxf_text(path: Path) -> str:
    import ezdxf

    drawing = ezdxf.readfile(str(path))
    text = []
    for layout in [*drawing.layouts, *drawing.blocks]:
        for entity in layout.query("TEXT MTEXT INSERT"):
            if entity.dxftype() == "INSERT":
                text.extend(f"{a.dxf.tag}: {a.dxf.text}" for a in entity.attribs)
            else:
                text.append(entity.plain_text())
    return "\n".join(text)


def _cover_ocr(path: Path) -> str:
    if not get_settings().get("engine.ocr_enabled", True):
        return ""
    import pymupdf
    from PIL import Image
    from scopeiq.outputs.redline_markup import _tesseract

    try:
        with pymupdf.open(path) as pdf:
            page = pdf[0]
            scale = min(4, 5400 / max(page.rect.width, page.rect.height))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), colorspace=pymupdf.csGRAY)
            image = Image.frombytes("L", (pix.width, pix.height), pix.samples)
        engine = _tesseract()
        data = engine.image_to_data(image, config="--psm 11", output_type=engine.Output.DICT, timeout=15)
        lines: dict[tuple[int, int, int], list[str]] = {}
        for index, word in enumerate(data["text"]):
            if not word.strip():
                continue
            if site_codes(word) and float(data["conf"][index]) < 85:
                word = "?"
            line = (data["block_num"][index], data["par_num"][index], data["line_num"][index])
            lines.setdefault(line, []).append(word)
        return "\n".join(" ".join(words) for words in lines.values())
    except Exception as exc:
        log.info("Intake cover OCR unavailable: %s", type(exc).__name__)
        return ""


def read_document(path: Path, kind: str) -> tuple[list[str], dict[str, str]]:
    """Return only IDs supported by a document label or a report heading."""
    try:
        if path.suffix.lower() in {".xlsx", ".xlsm"}:
            return _rfds_fields(_rfds_xlsx(path))
        used_ocr = False
        if path.suffix.lower() == ".dxf":
            text = _dxf_text(path)
        else:
            with path.open("rb") as handle:
                pages = PdfReader(handle).pages
                if not pages:
                    raise ValidationError("The PDF has no pages.")
                text = "\n".join(p.extract_text(extraction_mode="layout") or "" for p in pages[:3])
            if not text.strip():
                text = _cover_ocr(path)
                used_ocr = True
        fields = {}
        ids = {match.group(1).upper() for match in SITE_FIELD.finditer(text)}
        if kind == "RFDS":
            if not RFDS_TITLE.search(text):
                raise ValidationError("ScopeIQ could not verify that this PDF is an RFDS. Use a readable RFDS PDF or spreadsheet.")
            pairs = []
            for line in text.splitlines():
                if re.match(r"\s*(?:EXISTING|FINAL) CONFIGURATION", line, re.I):
                    break
                cells = re.split(r"\s{2,}", line.strip())
                pairs.extend(zip(cells, cells[1:]))
                label, sep, value = line.partition(":")
                if sep:
                    pairs.append((label, re.split(r"\s{2,}", value.strip())[0]))
            field_ids, fields = _rfds_fields(pairs)
            ids.update(field_ids)
        if kind == "MA_SA":
            ids.update(match.group(1).upper() for match in REPORT_SITE.finditer(text))
        if not ids and path.suffix.lower() == ".pdf" and kind != "RFDS" and not used_ocr:
            ocr = _cover_ocr(path)
            ids.update(match.group(1).upper() for match in SITE_FIELD.finditer(ocr))
            if kind == "MA_SA":
                ids.update(match.group(1).upper() for match in REPORT_SITE.finditer(ocr))
        return sorted(ids), fields
    except ValidationError:
        raise
    except Exception as exc:
        raise ValidationError("ScopeIQ could not open the document. Check the file format and try again.") from exc


def read_survey_id(path: Path) -> list[str]:
    try:
        with path.open(encoding="utf-8-sig") as handle:
            data = json.load(handle)
        if not isinstance(data, dict):
            raise ValueError("Expected a JSON object")
        fields = data.get("site")
        pairs = list(data.items())
        if isinstance(fields, dict):
            pairs.extend(("site_id" if _key(k) == "id" else k, v) for k, v in fields.items())
        return sorted({sid for key, value in pairs if _key(key) in ID_KEYS for sid in site_codes(_value(value))})
    except (UnicodeError, OSError, ValueError) as exc:
        raise ValidationError("Drone survey metadata must be a readable JSON object.") from exc
