"""Bounded file decoding from a private snapshot of a trusted CLI input."""

import asyncio
import io
import json
import math
import shutil
import subprocess
from collections.abc import Awaitable, Callable, Iterator
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from PIL import ExifTags, Image

from personal_agent.archive.cognition import ArchiveModel
from personal_agent.archive.models import MAX_SEGMENT_CHARS, MAX_SEGMENTS, ArchiveError, Segment

MAX_PAGES = 80
MAX_DURATION = 180.0
_MEDIA_FORMATS = {".mp3": "mp3", ".wav": "wav", ".mp4": "mov"}


def _chunks(text: str) -> Iterator[str]:
    text = text.strip().replace("\x00", "")
    while len(text) > MAX_SEGMENT_CHARS:
        split = text.rfind("\n", 600, MAX_SEGMENT_CHARS)
        if split < 0:
            split = MAX_SEGMENT_CHARS
        chunk, text = text[:split].strip(), text[split:].lstrip()
        if chunk:
            yield chunk
    if text:
        yield text


def pdf_segments(raw: bytes) -> list[Segment]:
    try:
        from pypdf import PdfReader, __version__
    except ImportError:
        raise ArchiveError("install_archive_extra") from None
    try:
        with io.BytesIO(raw) as stream:
            reader = PdfReader(stream)
            if reader.is_encrypted:
                raise ArchiveError("encrypted_pdf")
            if len(reader.pages) > MAX_PAGES:
                raise ArchiveError("pdf_page_limit")
            extracted = []
            for page, data in enumerate(reader.pages, 1):
                for chunk in _chunks(data.extract_text() or ""):
                    extracted.append(Segment("pdf_text", chunk, f"pypdf/{__version__}", page=page))
                    if len(extracted) > MAX_SEGMENTS:
                        raise ArchiveError("segment_limit")
            if not extracted:
                raise ArchiveError("pdf_has_no_text_layer")
            return extracted
    except ArchiveError:
        raise
    except Exception:
        raise ArchiveError("invalid_pdf") from None


async def _command(name: str, *args: str, max_seconds: int = 30) -> bytes:
    program = shutil.which(name)
    if not program or Path(program).suffix.lower() in {".cmd", ".bat", ".ps1"}:
        raise ArchiveError(f"missing_tool:{name}")
    try:
        child = await asyncio.create_subprocess_exec(
            program,
            *args,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
        )
    except OSError:
        raise ArchiveError(f"media_tool_failed:{name}") from None
    try:
        async with asyncio.timeout(max_seconds):
            output, _ = await child.communicate()
    except (TimeoutError, asyncio.CancelledError) as error:
        if child.returncode is None:
            with suppress(ProcessLookupError):
                child.kill()
        await child.communicate()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise ArchiveError(f"media_tool_timeout:{name}") from None
    if child.returncode != 0:
        raise ArchiveError(f"media_tool_failed:{name}")
    return output


def _input(path: Path) -> tuple[str, ...]:
    return ("-protocol_whitelist", "file", "-f", _MEDIA_FORMATS[path.suffix], "-i", str(path))


async def _probe(path: Path) -> tuple[float, bool, bool]:
    raw = await _command(
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "format=duration:stream=codec_type:stream_disposition=attached_pic",
        "-of",
        "json",
        *_input(path),
    )
    try:
        metadata = json.loads(raw)
        duration = float(metadata["format"]["duration"])
        streams = metadata["streams"]
        audio = any(stream["codec_type"] == "audio" for stream in streams)
        video = any(
            stream["codec_type"] == "video"
            and not stream.get("disposition", {}).get("attached_pic")
            for stream in streams
        )
    except (KeyError, TypeError, ValueError):
        raise ArchiveError("invalid_media_metadata") from None
    if not math.isfinite(duration) or not 0 < duration <= MAX_DURATION:
        raise ArchiveError("media_duration_limit")
    return duration, audio, video


async def _audio_track(source: Path, target: Path) -> None:
    await _command(
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        *_input(source),
        "-map",
        "0:a:0",
        "-vn",
        "-t",
        str(MAX_DURATION),
        "-ac",
        "1",
        "-ar",
        "16000",
        "-c:a",
        "pcm_s16le",
        str(target),
    )


async def _video_frame(source: Path, target: Path, offset: float) -> bytes:
    await _command(
        "ffmpeg",
        "-v",
        "error",
        "-nostdin",
        "-ss",
        f"{offset:.3f}",
        *_input(source),
        "-map",
        "0:V:0",
        "-frames:v",
        "1",
        "-vf",
        "scale=w='min(iw,1536)':h='min(ih,1536)':force_original_aspect_ratio=decrease",
        str(target),
    )
    return await asyncio.to_thread(target.read_bytes)


type Transcriber = Callable[[Path, int], Awaitable[list[Segment]]]


def whisper_transcriber(model: Path, language: str) -> Transcriber:
    if not model.is_file():
        raise ArchiveError("whisper_model_unavailable")
    model = model.resolve()

    async def transcribe(audio: Path, duration_ms: int) -> list[Segment]:
        target = audio.with_name("transcript")
        await _command(
            "whisper-cli",
            "-m",
            str(model),
            "-l",
            language,
            "-f",
            str(audio),
            "-oj",
            "-of",
            str(target),
            "-np",
            max_seconds=240,
        )
        try:
            with target.with_suffix(".json").open("rb") as stream:
                raw = stream.read(1024 * 1024 + 1)
            if len(raw) > 1024 * 1024:
                raise ArchiveError("transcript_limit")
            extracted = []
            for line in json.loads(raw)["transcription"]:
                start, end = line["offsets"]["from"], line["offsets"]["to"]
                if (
                    type(start) is not int
                    or type(end) is not int
                    or not 0 <= start < min(end, duration_ms)
                    or end > duration_ms + 1000
                ):
                    raise ArchiveError("invalid_transcript_timestamp")
                for chunk in _chunks(line["text"]):
                    extracted.append(
                        Segment(
                            "transcript",
                            chunk,
                            f"whisper.cpp/{model.name}",
                            start_ms=start,
                            end_ms=min(end, duration_ms),
                        )
                    )
                    if len(extracted) > MAX_SEGMENTS:
                        raise ArchiveError("segment_limit")
            return extracted
        except (OSError, KeyError, TypeError, ValueError, AttributeError):
            raise ArchiveError("invalid_transcript") from None

    return transcribe


def _check_still(raw: bytes) -> None:
    # Validate that an offline caption really points to a supported, decodable image.
    from personal_agent.channels.qq.config import QQError
    from personal_agent.channels.qq.images import normalize_image

    try:
        normalize_image(raw)
    except QQError:
        raise ArchiveError("invalid_image") from None


def image_capture_time(path: Path) -> str | None:
    """Keep the original EXIF timezone only if the camera supplied one."""
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            fields = exif.get_ifd(ExifTags.IFD.Exif) or exif
            stamp = fields.get(ExifTags.Base.DateTimeOriginal, "")
            offset = fields.get(ExifTags.Base.OffsetTimeOriginal, "")
        captured = datetime.strptime(stamp, "%Y:%m:%d %H:%M:%S")
        if offset:
            with suppress(ValueError, TypeError):
                captured = datetime.strptime(stamp + offset, "%Y:%m:%d %H:%M:%S%z")
        return captured.isoformat()
    except (OSError, SyntaxError, TypeError, ValueError):
        return None


async def extract(
    path: Path,
    *,
    model: ArchiveModel | None = None,
    transcribe: Transcriber | None = None,
    caption: str | None = None,
    allow_video_audio_only: bool = False,
) -> list[Segment]:
    suffix = path.suffix
    if suffix == ".pdf":
        raw = await asyncio.to_thread(path.read_bytes)
        return await asyncio.to_thread(pdf_segments, raw)
    if suffix in {".jpg", ".jpeg", ".png"}:
        raw = await asyncio.to_thread(path.read_bytes)
        if model is not None:
            segments = [Segment("visual_description", await model.describe(raw), model.name)]
        elif caption:
            await asyncio.to_thread(_check_still, raw)
            segments = []
        else:
            raise ArchiveError("image_requires_provider_or_caption")
        if caption:
            segments.extend(Segment("user_caption", text, "user") for text in _chunks(caption))
        return segments

    duration, has_audio, has_video = await _probe(path)
    segments = []
    video = suffix == ".mp4"
    if (video and not has_video) or (not video and not has_audio):
        raise ArchiveError("missing_media_track")
    if video and model is None and not allow_video_audio_only:
        raise ArchiveError("video_requires_visual_provider")
    if allow_video_audio_only and (model is not None or not has_audio):
        raise ArchiveError("video_audio_only_requires_audio_and_no_provider")
    if has_audio:
        if transcribe is None:
            raise ArchiveError("whisper_model_required")
        audio = path.with_name("audio.wav") if path.suffix != ".wav" else path.with_name("mono.wav")
        await _audio_track(path, audio)
        segments.extend(await transcribe(audio, math.ceil(duration * 1000)))
    if video and model is not None:
        for index, ratio in enumerate((0.2, 0.5, 0.8), 1):
            offset = int(duration * ratio * 1000)
            target = path.with_name(f"frame-{index}.jpg")
            image = await _video_frame(path, target, offset / 1000)
            segments.append(
                Segment(
                    "visual_description", await model.describe(image), model.name, start_ms=offset
                )
            )
    if not segments:
        raise ArchiveError("media_has_no_evidence")
    return segments
