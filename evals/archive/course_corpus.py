"""Generate the course's raw-file fixture with Windows Speech and FFmpeg."""

import argparse
import hashlib
import json
import os
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw, ImageFont
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject


@dataclass(frozen=True)
class Event:
    name: str
    where: str
    day: str
    plan: str
    sign: str
    audio: str
    video: str
    video_audio: str


EVENTS = (
    Event(
        "Cedar Open Studio",
        "Maple Annex",
        "2026-11-06",
        "watercolor workshop",
        "copper watering can",
        "bring the sealed envelope",
        "blue ribbon",
        "open the storage cabinet",
    ),
    Event(
        "Harbor Science Walk",
        "North Pier",
        "2026-11-14",
        "tide sampling",
        "red lifebuoy",
        "bring the field notebook",
        "gray lighthouse",
        "wait by the wooden fence",
    ),
    Event(
        "Star Film Night",
        "Juniper Hall",
        "2026-11-21",
        "silent film screening",
        "yellow ticket booth",
        "collect the spare battery",
        "green folding chair",
        "use the side entrance",
    ),
    Event(
        "Winter Repair Fair",
        "Brick Courtyard",
        "2026-12-03",
        "clock repair clinic",
        "round brass badge",
        "return the socket wrench",
        "white tool cabinet",
        "leave the main table clear",
    ),
)
SUFFIXES = {"document": "pdf", "image": "png", "audio": "wav", "video": "mp4"}

# All questions and expected source files are frozen by the generator before the first
# evaluation request. Each group uses opaque asset names and the same scope.
QA = (
    (
        1,
        "Where was Cedar Open Studio scheduled and what item appears on its entrance sign?",
        ("where", "sign"),
        ("document", "image"),
    ),
    (
        2,
        "What was on the Harbor Science Walk agenda and what did the voice memo ask me to bring?",
        ("plan", "audio"),
        ("document", "audio"),
    ),
    (
        3,
        "When was Star Film Night scheduled and what does the clip show?",
        ("day", "video"),
        ("document", "video"),
    ),
    (
        4,
        "Where was Winter Repair Fair scheduled and what tool should I return?",
        ("where", "audio"),
        ("document", "audio"),
    ),
)
NEGATIVE = ("What did I order at the Orion Observatory?", "Where was my scuba certificate stored?")


def filename(number: int, modality: str) -> str:
    index = tuple(SUFFIXES).index(modality)
    return f"sample-{number:02d}-{index + 1}.{SUFFIXES[modality]}"


def variants() -> list[dict]:
    cases = []
    for number, event in enumerate(EVENTS, 1):
        for modality, value in zip(
            SUFFIXES, (event.plan, event.sign, event.audio, event.video), strict=True
        ):
            for query in (value, f"Find the source about {value}"):
                cases.append({"query": query, "relevant": [filename(number, modality)]})
        cases.append(
            {
                "query": event.where,
                "kind": "audio",
                "relevant": [filename(number, "audio")],
            }
        )
        cases.append(
            {
                "query": event.where,
                "relevant": [filename(number, modality) for modality in SUFFIXES],
            }
        )
    return cases


def write_pdf(path: Path, pages: tuple[tuple[str, ...], ...]) -> None:
    name = NameObject
    writer = PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(612, 792)
        page[name("/Resources")] = DictionaryObject(
            {
                name("/Font"): DictionaryObject(
                    {
                        name("/F1"): DictionaryObject(
                            {
                                name("/Type"): name("/Font"),
                                name("/Subtype"): name("/Type1"),
                                name("/BaseFont"): name("/Helvetica"),
                            }
                        ),
                    }
                ),
            }
        )
        content = DecodedStreamObject()
        content.set_data(
            (
                "BT /F1 14 Tf 26 TL 52 724 Td "
                + " T* ".join(f"({line}) Tj" for line in lines)
                + " ET"
            ).encode("ascii")
        )
        page[name("/Contents")] = writer._add_object(content)
    writer.write(path)


def card(path: Path, event: str, item: str, kind: str) -> None:
    image = Image.new("RGB", (1100, 620), "#123945" if kind == "ENTRANCE SIGN" else "#30284c")
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((45, 50, 1055, 565), radius=36, fill="#f3eedc")
    draw.text((105, 117), kind, fill="#39676e", font=ImageFont.load_default(size=31))
    draw.text((105, 213), event.upper(), fill="#172b36", font=ImageFont.load_default(size=56))
    draw.text((105, 354), item.upper(), fill="#273c58", font=ImageFont.load_default(size=54))
    draw.line((105, 450, 965, 450), fill="#a97746", width=5)
    image.save(path)


def speak(path: Path, text: str) -> None:
    script = (
        "Add-Type -AssemblyName System.Speech; "
        "$voice = [System.Speech.Synthesis.SpeechSynthesizer]::new(); "
        "$voice.SelectVoice('Microsoft Zira Desktop'); $voice.Rate = -2; "
        "$voice.SetOutputToWaveFile($env:HEYBUDDY_COURSE_WAV); "
        "$voice.Speak($env:HEYBUDDY_COURSE_SPEECH); $voice.Dispose()"
    )
    subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
        env={
            **os.environ,
            "HEYBUDDY_COURSE_WAV": str(path),
            "HEYBUDDY_COURSE_SPEECH": text,
        },
        check=True,
        timeout=30,
    )


def build(output: Path) -> None:
    output.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="heybuddy-course-media-") as work:
        temporary = Path(work)
        for number, event in enumerate(EVENTS, 1):
            write_pdf(
                output / filename(number, "document"),
                (
                    ("Personal calendar export", "This page contains the cover only."),
                    (
                        f"{event.name} was scheduled for {event.day} at {event.where}.",
                        f"The program lists a {event.plan}.",
                    ),
                ),
            )
            card(output / filename(number, "image"), event.name, event.sign, "ENTRANCE SIGN")
            speak(
                output / filename(number, "audio"),
                f"Here is the voice memo for {event.name}. Please {event.audio}.",
            )
            frame = temporary / "frame.png"
            voice = temporary / f"clip-{number}.wav"
            card(frame, event.name, event.video, "VIDEO SCENE")
            speak(voice, f"This clip is from {event.name}. Please {event.video_audio}.")
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-nostdin",
                    "-loop",
                    "1",
                    "-framerate",
                    "12",
                    "-i",
                    str(frame),
                    "-i",
                    str(voice),
                    "-c:v",
                    "mpeg4",
                    "-c:a",
                    "aac",
                    "-pix_fmt",
                    "yuv420p",
                    "-shortest",
                    str(output / filename(number, "video")),
                ],
                check=True,
                timeout=45,
            )
    # This file stays outside the import list. The model never reads the manifest.
    files = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in output.iterdir()}
    data = {
        "dataset": "course-raw-files-v1",
        "assets": files,
        "events": [asdict(event) for event in EVENTS],
        "retrieval": variants(),
        "qa": [
            {
                "query": query,
                "facts": [getattr(EVENTS[number - 1], fact) for fact in fields],
                "sources": [filename(number, modality) for modality in modalities],
            }
            for number, query, fields, modalities in QA
        ],
        "unanswerable": NEGATIVE,
    }
    (output / "manifest.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    build(args.out.resolve())


if __name__ == "__main__":
    main()
