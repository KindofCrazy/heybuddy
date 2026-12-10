"""Archive records and the bounded outputs accepted from a model."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from typing import Literal

from pydantic import Field

from personal_agent.core.models import Model

MediaKind = Literal["document", "image", "audio", "video"]
SourceKind = Literal[
    "pdf_text", "document_text", "ocr_text", "visual_description", "transcript", "user_caption"
]
RelationKind = Literal["records", "at", "topic", "planned_for", "occurred_on", "dated"]

FORMATS: dict[str, MediaKind] = {
    ".pdf": "document",
    ".docx": "document",
    ".md": "document",
    ".txt": "document",
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".webp": "image",
    ".wav": "audio",
    ".mp3": "audio",
    ".m4a": "audio",
    ".flac": "audio",
    ".ogg": "audio",
    ".mp4": "video",
    ".mov": "video",
    ".mkv": "video",
    ".webm": "video",
}
MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_SEGMENTS = 256
MAX_SEGMENT_CHARS = 1000


class ArchiveError(Exception):
    """A fixed diagnostic safe to show in the CLI."""


def key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def clock(ms: int) -> str:
    seconds, fraction = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    return f"{minutes:02d}:{seconds:02d}.{fraction:03d}"


def literal_date(text: str) -> str | None:
    match = re.fullmatch(r"(\d{4})[-年](\d{1,2})[-月](\d{1,2})日?", key(text))
    if match:
        try:
            return date(*map(int, match.groups())).isoformat()
        except ValueError:
            pass
    return None


DATE_PATTERN = re.compile(r"(?<!\d)\d{4}[-年]\d{1,2}[-月]\d{1,2}日?(?!\d)")


@dataclass(frozen=True)
class Segment:
    source: SourceKind
    text: str
    extractor: str
    page: int | None = None
    start_ms: int | None = None
    end_ms: int | None = None

    @property
    def location(self) -> str:
        if self.page is not None:
            return f"第 {self.page} 页"
        if self.start_ms is not None:
            start = clock(self.start_ms)
            if self.end_ms is not None:
                return f"{start}–{clock(self.end_ms)}"
            return f"采样帧 {start}"
        if self.source == "document_text":
            return "文档正文"
        return "整张图片"


@dataclass(frozen=True)
class Asset:
    id: str
    revision: int
    name: str
    kind: MediaKind
    sha256: str
    suffix: str
    imported_at: str
    captured_at: str | None = None


@dataclass(frozen=True)
class Evidence:
    id: int
    asset: Asset
    segment: Segment


class ProposedRelation(Model):
    segment: int = Field(ge=0, lt=MAX_SEGMENTS)
    event: str = Field(min_length=1, max_length=80)
    kind: RelationKind
    value: str = Field(min_length=1, max_length=100)
    quote: str = Field(min_length=1, max_length=MAX_SEGMENT_CHARS)


class Relations(Model):
    relations: list[ProposedRelation] = Field(max_length=32)


class Description(Model):
    description: str = Field(min_length=1, max_length=MAX_SEGMENT_CHARS)


class OCRText(Model):
    text: str = Field(max_length=6000)


class Statement(Model):
    text: str = Field(min_length=1, max_length=450)
    evidence_ids: list[int] = Field(min_length=1, max_length=4)


class Answer(Model):
    statements: list[Statement] = Field(max_length=8)


class AnswerCheck(Model):
    supported: bool
