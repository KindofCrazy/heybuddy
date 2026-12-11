"""Trusted import, source snapshot and archive question answering."""

import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from personal_agent.archive.catalog import Catalog
from personal_agent.archive.cognition import ArchiveModel, labeled_relations, verified_relations
from personal_agent.archive.extract import Transcriber, extract, image_capture_time
from personal_agent.archive.models import (
    FORMATS,
    MAX_FILE_BYTES,
    MAX_SEGMENTS,
    Answer,
    ArchiveError,
    Asset,
    Evidence,
)
from personal_agent.archive.retrieval import search
from personal_agent.archive.topics import topic_in_question


def _snapshot(source: Path, target: Path) -> str:
    if source.is_symlink() or source.is_junction() or not source.is_file():
        raise ArchiveError("invalid_source_file")
    digest = hashlib.sha256()
    size = 0
    with source.open("rb") as incoming, target.open("xb") as snapshot:
        while chunk := incoming.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_FILE_BYTES:
                raise ArchiveError("file_size_limit")
            digest.update(chunk)
            snapshot.write(chunk)
        snapshot.flush()
        os.fsync(snapshot.fileno())
    if not size:
        raise ArchiveError("empty_source_file")
    return digest.hexdigest()


class Archive:
    def __init__(
        self,
        catalog: Catalog,
        model: ArchiveModel | None = None,
        transcribe: Transcriber | None = None,
    ) -> None:
        self.catalog = catalog
        self.model = model
        self.transcribe = transcribe

    async def ingest(
        self,
        source: Path,
        *,
        replace: str | None = None,
        caption: str | None = None,
        video_audio_only: bool = False,
    ) -> tuple[Asset, bool]:
        suffix = source.suffix.lower()
        if suffix not in FORMATS:
            raise ArchiveError("unsupported_file_format")
        if caption is not None and (
            FORMATS[suffix] != "image" or not caption.strip() or len(caption) > 4000
        ):
            raise ArchiveError("invalid_caption")
        if video_audio_only and FORMATS[suffix] != "video":
            raise ArchiveError("video_audio_only_requires_video")
        expected = self.catalog.get(replace) if replace is not None else None
        if expected and expected.kind != FORMATS[suffix]:
            raise ArchiveError("replacement_kind_mismatch")

        with TemporaryDirectory(prefix="import-", dir=self.catalog.root) as workspace:
            snapshot = Path(workspace) / ("source" + suffix)
            digest = _snapshot(source, snapshot)
            existing = expected if expected is not None else self.catalog.by_hash(digest)
            if existing is not None and existing.sha256 == digest:
                return existing, False

            segments = await extract(
                snapshot,
                model=self.model,
                transcribe=self.transcribe,
                caption=caption,
                allow_video_audio_only=video_audio_only,
            )
            if not 1 <= len(segments) <= MAX_SEGMENTS:
                raise ArchiveError("segment_limit")
            proposals = labeled_relations(segments)
            if self.model is not None:
                proposals.extend(await self.model.relations(segments))
            relations = verified_relations(segments, proposals)
            return self.catalog.publish(
                name=source.name,
                digest=digest,
                snapshot=snapshot,
                segments=segments,
                relations=relations,
                expected=expected,
                captured_at=image_capture_time(snapshot) if FORMATS[suffix] == "image" else None,
            )

    async def ask(self, query: str) -> tuple[Answer, list[Evidence]]:
        if self.model is None:
            raise ArchiveError("ask_requires_provider")
        hits = search(self.catalog, query, limit=4, context=True)
        if not hits and (topic := topic_in_question(query)):
            hits = search(self.catalog, topic=topic, limit=4)
        # Preserve source diversity before adding a second passage from a file.
        evidence = [
            hit.evidence[index] for index in range(2) for hit in hits if len(hit.evidence) > index
        ]
        return await self.model.answer(query, evidence), evidence
