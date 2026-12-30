"""Stage, identify and file uploads using the existing site library conventions."""
from __future__ import annotations

import hashlib
import os
import shutil
from pathlib import Path
from uuid import uuid4

from scopeiq.common.errors import Conflict, ValidationError
from scopeiq.common.ids import file_sha256
from scopeiq.config import get_settings
from scopeiq.extract.registry import classify, parse_revision
from scopeiq.extract.site_identity import SITE_CODE, read_document, read_survey_id, site_codes
from scopeiq.integrations.sharepoint import TYPE_FOLDERS, GraphSharePoint, safe_file_name

DRONE_TYPES = {
    ".json": "DRONE_META", ".csv": "DRONE_VENDOR", ".las": "DRONE_POINTCLOUD", ".laz": "DRONE_POINTCLOUD",
    ".jpg": "DRONE_IMAGE", ".jpeg": "DRONE_IMAGE", ".png": "DRONE_IMAGE", ".tif": "DRONE_IMAGE",
    ".mp4": "DRONE_VIDEO", ".mov": "DRONE_VIDEO", ".avi": "DRONE_VIDEO",
}
DOCUMENT_FORMATS = {"RFDS": {".pdf", ".xlsx", ".xlsm"}, "CD": {".pdf", ".dxf"}, "MA_SA": {".pdf"}}
MEGABYTE = 1024 * 1024


def stage_files(directory: Path, kind: str, files: list) -> tuple[list[dict], list[str], list[str], dict]:
    if not files or (kind != "DRONE" and len(files) != 1) or len(files) > 50:
        raise ValidationError("Select one document, or up to 50 files for a single drone survey.")
    limit = int(get_settings().get("sharepoint.max_upload_mb", 400)) * MEGABYTE
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    entries, document_ids, fields = [], [], {}
    name_ids: set[str] = set()
    names: set[str] = set()
    for index, upload in enumerate(files):
        name = safe_file_name(upload.filename)
        extension = Path(name).suffix.lower()
        doc_type = DRONE_TYPES.get(extension) if kind == "DRONE" else kind if extension in DOCUMENT_FORMATS[kind] else None
        if doc_type is None:
            raise ValidationError(f"'{name}' is not a supported file for this upload type.")
        if name.casefold() in names:
            raise ValidationError(f"The upload contains more than one file named '{name}'.")
        names.add(name.casefold())
        if doc_type in {"DRONE_META", "DRONE_VENDOR"} and any(e["doc_type"] == doc_type for e in entries):
            raise ValidationError("Include one metadata JSON and one measurements CSV at most per survey.")
        stored = f"{index}{extension}"
        path = directory / stored
        digest, size = hashlib.sha256(), 0
        with path.open("xb") as dest:
            for chunk in iter(lambda: upload.file.read(MEGABYTE), b""):
                size += len(chunk)
                if size > limit or (doc_type == "DRONE_META" and size > MEGABYTE):
                    raise ValidationError(f"'{name}' exceeds the upload size limit.")
                digest.update(chunk)
                dest.write(chunk)
        if not size:
            raise ValidationError(f"'{name}' is empty.")
        entries.append(dict(name=name, staged=stored, doc_type=doc_type, sha256=digest.hexdigest()))
        name_ids.update(site_codes(name))
        if doc_type == "DRONE_META":
            document_ids = read_survey_id(path)
        elif kind != "DRONE":
            document_ids, fields = read_document(path, kind)
    return entries, document_ids, sorted(name_ids), fields


def _file_name(entry: dict, site_id: str, revision: str) -> str:
    name, doc_type = entry["name"], entry["doc_type"]
    if doc_type.startswith("DRONE_"):
        if doc_type == "DRONE_META" and not name.lower().endswith("capture_metadata.json"):
            return f"{site_id}_capture_metadata.json"
        if doc_type == "DRONE_VENDOR" and not name.lower().endswith("vendor_measurements.csv"):
            return f"{site_id}_vendor_measurements.csv"
        return name
    # Review can approve the content ID when the document was given the wrong filename.
    ids = site_codes(name)
    if ids and ids != [site_id]:
        name = SITE_CODE.sub(site_id, name)
    if not site_codes(name):
        name = f"{site_id}_{name}"
    if classify(f"{TYPE_FOLDERS[doc_type]}/{name}") != doc_type:
        name = f"{site_id}_{doc_type}_{name.removeprefix(site_id + '_')}"
    if revision and not parse_revision(name)[0]:
        path = Path(name)
        name = f"{path.stem}_{revision.replace(' ', '')}{path.suffix}"
    return safe_file_name(name)


def _lookup_local(directory: Path, file_name: str) -> Path | None:
    if directory.is_dir():
        return next((p for p in directory.iterdir() if p.is_file() and p.name.casefold() == file_name.casefold()), None)
    return None


def _same_graph_file(store: GraphSharePoint, site_id: str, folder: str, name: str, checksum: str) -> bool:
    path = f"{store.library_root}/{site_id}/{folder}/{name}"
    digest = hashlib.sha256()
    with store.http.stream("GET", store.GRAPH + store._item(path) + ":/content", headers=store._auth(), follow_redirects=True) as response:
        from scopeiq.integrations.sharepoint import SharePointError

        if response.is_error:
            raise SharePointError(f"Could not verify the existing file '{name}' in SharePoint.")
        for chunk in response.iter_bytes(chunk_size=MEGABYTE):
            digest.update(chunk)
    return digest.hexdigest() == checksum


def file_package(item: dict, directory: Path, store) -> list[dict]:
    """Check every destination before writing. An already filed file can be retried safely."""
    site_id = item["site_id"]
    if not store.site_exists(site_id):
        store.create_site_folder(site_id)
    listed = {(row["folder"], row["name"].casefold()): row for row in store.list_files(site_id)}
    settings = get_settings()
    inputs = settings.path("paths.sites_dir") / site_id
    uploads = settings.path("paths.upload_dir") / site_id
    local_library = getattr(store, "base", None)
    graph = isinstance(store, GraphSharePoint)
    plan, destinations = [], set()
    for entry in item["files"]:
        folder = TYPE_FOLDERS[entry["doc_type"]]
        name = _file_name(entry, site_id, item["revision"])
        key = (folder, name.casefold())
        if key in destinations:
            raise Conflict(f"More than one file would be filed as '{name}'. Use distinct names and upload again.")
        destinations.add(key)
        remote = listed.get(key)
        target_name = remote["name"] if remote else name
        pipeline_copy = _lookup_local(inputs / folder, target_name)
        manual_copy = _lookup_local(uploads / folder, target_name)
        library_copy = _lookup_local(local_library / site_id / folder, target_name) if local_library else None
        checksum = entry["sha256"]
        copies = [p for p in (pipeline_copy, manual_copy, library_copy) if p]
        remote_match = not remote or remote.get("hash") == checksum
        if remote and not remote.get("hash"):
            remote_match = library_copy is not None and file_sha256(library_copy) == checksum
            if graph:
                remote_match = _same_graph_file(store, site_id, folder, target_name, checksum)
        if not remote_match or any(file_sha256(p) != checksum for p in copies):
            raise Conflict(f"'{target_name}' already exists with different content. Give the new file a distinct revision or filename and upload again.")
        if not remote and pipeline_copy:
            target_name = pipeline_copy.name
        plan.append((entry, folder, target_name, bool(remote), bool(pipeline_copy)))

    results = []
    for entry, folder, name, already_stored, mirrored in plan:
        source = directory / entry["staged"]
        if not already_stored:
            store.upload(site_id, name, source.read_bytes(), entry["doc_type"])
        if not mirrored and (graph or not (inputs / folder / name).is_file()):
            target = inputs / folder / name
            target.parent.mkdir(parents=True, exist_ok=True)
            temporary = target.with_name(f".{uuid4().hex}.intake")
            try:
                shutil.copyfile(source, temporary)
                os.replace(temporary, target)
            finally:
                temporary.unlink(missing_ok=True)
        results.append(dict(name=name, folder=folder, sha256=entry["sha256"], already_stored=already_stored))
    return results
