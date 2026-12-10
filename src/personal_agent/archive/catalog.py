"""Versioned SQLite catalog with transactionally updated search and graph projections."""

import os
import re
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from personal_agent.archive.models import (
    FORMATS,
    ArchiveError,
    Asset,
    Evidence,
    ProposedRelation,
    Segment,
    key,
)
from personal_agent.archive.topics import tags_in
from personal_agent.memory.privacy import require_private_directory

MAX_ASSETS = 1000
_SCHEMA_VERSION = 2
_TOPIC_SCHEMA = (
    """CREATE TABLE evidence_topics(
        evidence_id INTEGER NOT NULL REFERENCES segments(id),
        topic TEXT NOT NULL, quote TEXT NOT NULL, PRIMARY KEY(evidence_id,topic))""",
    "CREATE INDEX evidence_by_topic ON evidence_topics(topic,evidence_id)",
)
_SCHEMA = (
    "CREATE TABLE assets(id TEXT PRIMARY KEY, active_revision INTEGER NOT NULL)",
    """CREATE TABLE revisions(
        asset_id TEXT NOT NULL REFERENCES assets(id), revision INTEGER NOT NULL,
        name TEXT NOT NULL, kind TEXT NOT NULL, sha256 TEXT NOT NULL, suffix TEXT NOT NULL,
        imported_at TEXT NOT NULL, captured_at TEXT, PRIMARY KEY(asset_id,revision))""",
    "CREATE INDEX revision_hash ON revisions(sha256)",
    """CREATE TABLE segments(
        id INTEGER PRIMARY KEY, asset_id TEXT NOT NULL, revision INTEGER NOT NULL,
        source TEXT NOT NULL, text TEXT NOT NULL, extractor TEXT NOT NULL,
        page INTEGER, start_ms INTEGER, end_ms INTEGER, terms TEXT NOT NULL,
        FOREIGN KEY(asset_id,revision) REFERENCES revisions(asset_id,revision))""",
    "CREATE INDEX asset_segments ON segments(asset_id,revision,id)",
    """CREATE TABLE relations(
        evidence_id INTEGER NOT NULL REFERENCES segments(id),
        event TEXT NOT NULL, event_key TEXT NOT NULL,
        kind TEXT NOT NULL, value TEXT NOT NULL, value_key TEXT NOT NULL, quote TEXT NOT NULL,
        PRIMARY KEY(evidence_id,event_key,kind,value_key))""",
    "CREATE INDEX by_event ON relations(event_key,evidence_id)",
    "CREATE VIRTUAL TABLE segment_fts USING fts5(text, terms, tokenize='trigram')",
    """CREATE VIEW active_assets AS
        SELECT a.id, r.revision, r.name, r.kind, r.sha256, r.suffix, r.imported_at, r.captured_at
        FROM assets a JOIN revisions r
        ON r.asset_id=a.id AND r.revision=a.active_revision""",
    """CREATE VIEW active_evidence AS
        SELECT s.id AS evidence_id, s.source, s.text, s.extractor, s.terms,
            s.page, s.start_ms, s.end_ms, a.*
        FROM segments s JOIN active_assets a ON a.id=s.asset_id AND a.revision=s.revision""",
)


def asset_from(row: sqlite3.Row) -> Asset:
    return Asset(*(row[name] for name in Asset.__dataclass_fields__))


def evidence_from(row: sqlite3.Row) -> Evidence:
    segment = Segment(*(row[name] for name in Segment.__dataclass_fields__))
    return Evidence(row["evidence_id"], asset_from(row), segment)


class Catalog:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.path = self.root / "catalog.sqlite3"
        self.objects = self.root / "objects"

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        if self.path.is_symlink() or self.path.is_junction():
            raise ArchiveError("invalid_archive_path")
        db = sqlite3.connect(self.path, isolation_level=None, timeout=3.0)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    def initialize(self) -> None:
        require_private_directory(self.root)
        self.root.mkdir(parents=True, exist_ok=True)
        if self.objects.is_symlink() or self.objects.is_junction():
            raise ArchiveError("invalid_archive_path")
        self.objects.mkdir(exist_ok=True)
        with self.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] == _SCHEMA_VERSION:
                return
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0 and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
                for statement in (*_SCHEMA, *_TOPIC_SCHEMA):
                    db.execute(statement)
                db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            elif version == 1:
                for statement in _TOPIC_SCHEMA:
                    db.execute(statement)
                db.executemany(
                    "INSERT INTO evidence_topics VALUES(?,?,?)",
                    (
                        (row["id"], topic, quote)
                        for row in db.execute("SELECT id,text FROM segments")
                        for topic, quote in tags_in(row["text"])
                    ),
                )
                db.execute(f"PRAGMA user_version={_SCHEMA_VERSION}")
            elif version != _SCHEMA_VERSION:
                raise ArchiveError("unsupported_archive_schema")
            db.commit()

    def by_hash(self, digest: str) -> Asset | None:
        with self.connect() as db:
            row = self._by_hash(db, digest)
            return asset_from(row) if row else None

    @staticmethod
    def _by_hash(db: sqlite3.Connection, digest: str) -> sqlite3.Row | None:
        return db.execute(
            "SELECT * FROM active_assets WHERE sha256=? ORDER BY id LIMIT 1", (digest,)
        ).fetchone()

    def get(self, asset_id: str, revision: int | None = None) -> Asset:
        with self.connect() as db:
            if revision is None:
                row = db.execute("SELECT * FROM active_assets WHERE id=?", (asset_id,)).fetchone()
            else:
                row = db.execute(
                    "SELECT asset_id AS id,* FROM revisions WHERE asset_id=? AND revision=?",
                    (asset_id, revision),
                ).fetchone()
            if row is None:
                raise ArchiveError("asset_not_found")
            return asset_from(row)

    def evidence(
        self, asset_id: str, selected: int | None = None, revision: int | None = None
    ) -> list[Evidence]:
        asset = self.get(asset_id, revision)
        where = "s.asset_id=? AND s.revision=?"
        args = (asset.id, asset.revision)
        if selected is not None:
            where += " AND s.id=?"
            args += (selected,)
        with self.connect() as db:
            rows = db.execute(
                f"""SELECT s.id AS evidence_id,s.source,s.text,s.extractor,s.page,s.start_ms,
                    s.end_ms,r.asset_id AS id,r.revision,r.name,r.kind,r.sha256,r.suffix,
                    r.imported_at,r.captured_at
                    FROM segments s JOIN revisions r
                    ON (r.asset_id,r.revision)=(s.asset_id,s.revision)
                    WHERE {where} ORDER BY s.id""",
                args,
            ).fetchall()
        if selected is not None and not rows:
            raise ArchiveError("evidence_not_found")
        return [evidence_from(row) for row in rows]

    def original(self, digest: str, suffix: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{64}", digest) or suffix not in FORMATS:
            raise ArchiveError("invalid_asset_reference")
        path = self.objects / (digest + suffix)
        if path.is_symlink() or path.is_junction():
            raise ArchiveError("invalid_asset_reference")
        return path

    def topics(self, asset: Asset) -> list[tuple[str, str, int]]:
        with self.connect() as db:
            return [
                (r["topic"], r["quote"], r["id"])
                for r in db.execute(
                    "SELECT t.topic,t.quote,s.id FROM evidence_topics t JOIN segments s "
                    "ON s.id=t.evidence_id WHERE s.asset_id=? AND s.revision=? "
                    "ORDER BY t.topic,s.id",
                    (asset.id, asset.revision),
                )
            ]

    def publish(
        self,
        *,
        name: str,
        digest: str,
        snapshot: Path,
        segments: list[Segment],
        relations: list[ProposedRelation],
        expected: Asset | None,
        captured_at: str | None = None,
    ) -> tuple[Asset, bool]:
        suffix = snapshot.suffix
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if expected is None:
                existing = self._by_hash(db, digest)
                if existing:
                    return asset_from(existing), False
                if db.execute("SELECT count(*) FROM assets").fetchone()[0] >= MAX_ASSETS:
                    raise ArchiveError("asset_limit")
                asset_id, revision = uuid4().hex, 1
                db.execute("INSERT INTO assets VALUES(?,0)", (asset_id,))
            else:
                asset_id, revision = expected.id, expected.revision + 1
                current = db.execute(
                    "SELECT active_revision FROM assets WHERE id=?", (asset_id,)
                ).fetchone()
                if current is None or current[0] != expected.revision:
                    raise ArchiveError("revision_conflict")
                db.execute(
                    "DELETE FROM segment_fts WHERE rowid IN "
                    "(SELECT id FROM segments WHERE asset_id=? AND revision=?)",
                    (asset_id, expected.revision),
                )
            asset = Asset(
                asset_id,
                revision,
                name,
                FORMATS[suffix],
                digest,
                suffix,
                datetime.now(UTC).isoformat(timespec="seconds"),
                captured_at,
            )
            db.execute(
                "INSERT INTO revisions VALUES(?,?,?,?,?,?,?,?)",
                (
                    asset.id,
                    asset.revision,
                    asset.name,
                    asset.kind,
                    asset.sha256,
                    asset.suffix,
                    asset.imported_at,
                    asset.captured_at,
                ),
            )
            terms = " ".join(
                dict.fromkeys(
                    (asset.name, *(r.event for r in relations), *(r.value for r in relations))
                )
            )[:4096]
            ids = []
            for segment in segments:
                row = db.execute(
                    """INSERT INTO segments(asset_id,revision,source,text,extractor,page,
                       start_ms,end_ms,terms) VALUES(?,?,?,?,?,?,?,?,?) RETURNING id""",
                    (
                        asset.id,
                        asset.revision,
                        segment.source,
                        segment.text,
                        segment.extractor,
                        segment.page,
                        segment.start_ms,
                        segment.end_ms,
                        terms,
                    ),
                ).fetchone()
                ids.append(row[0])
                db.execute(
                    "INSERT INTO segment_fts(rowid,text,terms) VALUES(?,?,?)",
                    (row[0], segment.text, terms),
                )
                db.executemany(
                    "INSERT INTO evidence_topics VALUES(?,?,?)",
                    ((row[0], topic, quote) for topic, quote in tags_in(segment.text)),
                )
            db.executemany(
                "INSERT INTO relations VALUES(?,?,?,?,?,?,?)",
                [
                    (ids[r.segment], r.event, key(r.event), r.kind, r.value, key(r.value), r.quote)
                    for r in relations
                ],
            )
            original = self.original(digest, suffix)
            # The snapshot is on the same volume. A failed DB commit may leave an
            # unreferenced object; a committed revision always follows publication.
            if not original.exists():
                os.replace(snapshot, original)
            elif not original.is_file():
                raise ArchiveError("invalid_asset_reference")
            db.execute("UPDATE assets SET active_revision=? WHERE id=?", (revision, asset.id))
            db.commit()
            return asset, True

    def rebuild_search(self) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM segment_fts")
            db.execute(
                "INSERT INTO segment_fts(rowid,text,terms) "
                "SELECT evidence_id,text,terms FROM active_evidence"
            )
            db.commit()
