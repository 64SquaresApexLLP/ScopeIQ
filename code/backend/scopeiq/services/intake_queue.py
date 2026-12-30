"""Durable intake records and private staging for files waiting to be filed."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from scopeiq.common.errors import ValidationError
from scopeiq.config import get_settings


class IntakeQueue:
    def __init__(self):
        settings = get_settings()
        output = settings.path("paths.output_dir").resolve()
        configured = settings.get("intake.directory")
        self.root = (settings.path("intake.directory") if configured else output.with_name(f".{output.name}-site-intake")).resolve()
        if self.root == output or output in self.root.parents:
            raise ValidationError("The site intake directory must be outside the public output directory.")

    @contextmanager
    def database(self, *, write: bool = False):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = sqlite3.connect(self.root / "intakes.sqlite3", timeout=60)
        try:
            db.execute("""CREATE TABLE IF NOT EXISTS intake (
                id TEXT PRIMARY KEY, owner_id TEXT NOT NULL, site_id TEXT, status TEXT NOT NULL, payload TEXT NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS intake_waiting ON intake (site_id, status)")
            if write:
                # Serialize filing across API workers, including uploads for the same site or package.
                db.execute("BEGIN IMMEDIATE")
            with db:
                yield db
        finally:
            db.close()

    def staging(self, intake_id: str) -> Path:
        return self.root / intake_id

    @staticmethod
    def save(db: sqlite3.Connection, item: dict) -> None:
        db.execute("""INSERT INTO intake VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET site_id=excluded.site_id, status=excluded.status, payload=excluded.payload""",
                   (item["id"], item["owner_id"], item["site_id"], item["status"], json.dumps(item)))

    @staticmethod
    def get(db: sqlite3.Connection, intake_id: str) -> dict | None:
        row = db.execute("SELECT payload FROM intake WHERE id = ?", (intake_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def recent(self, owner_id: str | None) -> list[dict]:
        query = "SELECT payload FROM intake WHERE status <> 'DISCARDED'"
        params = ()
        if owner_id is not None:
            query += " AND owner_id = ?"
            params = (owner_id,)
        with self.database() as db:
            rows = db.execute(query + " ORDER BY status = 'FILED', rowid DESC LIMIT 100", params).fetchall()
        return [json.loads(payload) for (payload,) in rows]

    def waiting(self, site_id: str) -> list[str]:
        if not (self.root / "intakes.sqlite3").is_file():
            return []
        with self.database() as db:
            rows = db.execute("SELECT id FROM intake WHERE site_id = ? AND status = 'WAITING_FOR_SITE' ORDER BY rowid", (site_id,))
            return [upload_id for (upload_id,) in rows]
