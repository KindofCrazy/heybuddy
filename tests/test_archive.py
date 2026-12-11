import asyncio
import json
import shutil
import sqlite3
import subprocess
import wave
from pathlib import Path
from zipfile import ZipFile

import pytest
from PIL import Image

from personal_agent.archive.catalog import Catalog
from personal_agent.archive.cognition import ArchiveModel, RequestImage
from personal_agent.archive.extract import whisper_transcriber
from personal_agent.archive.models import ArchiveError, Segment
from personal_agent.archive.retrieval import relationships, search, timeline
from personal_agent.archive.service import Archive
from personal_agent.core.models import ModelResponse


class FixtureProvider:
    def __init__(self, images):
        self.images = images
        self.requests = []
        self.bad_citation = False
        self.supported = True

    async def generate(self, messages, tools, **kwargs):
        assert tools == []
        request = messages[-1]
        data = json.loads(request.text)["source_data"]
        self.requests.append(data)
        if request.images:
            assert self.images.read_image(request.images[0]).startswith(b"\xff\xd8")
            schema = json.loads(request.text)["schema"]["properties"]
            if "text" in schema:
                output = {"text": "Event: Orchid Walk\nPlace: Fern Hall"}
            else:
                output = {"description": "Event: Orchid Walk\nPlace: Fern Hall"}
        elif "segments" in data:
            # One verifiable relation and one plausible-looking fabricated quote.
            output = {
                "relations": [
                    {
                        "segment": 0,
                        "event": "Orchid Walk",
                        "kind": "at",
                        "value": "Fern Hall",
                        "quote": "Event: Orchid Walk\nPlace: Fern Hall",
                    },
                    {
                        "segment": 0,
                        "event": "Orchid Walk",
                        "kind": "at",
                        "value": "Invented Bay",
                        "quote": "Orchid Walk at Invented Bay",
                    },
                ]
            }
        elif "proposed" in data:
            output = {"supported": self.supported}
        else:
            ids = [row["id"] for row in data["evidence"]]
            output = {
                "statements": [
                    {
                        "text": "The Orchid Walk began with a sketching workshop at Fern Hall.",
                        "evidence_ids": [987654321] if self.bad_citation else ids[:2],
                    }
                ]
            }
        return ModelResponse(text=json.dumps(output))


@pytest.fixture
def catalog(tmp_path):
    instance = Catalog(tmp_path / "archive")
    instance.initialize()
    return instance


@pytest.fixture
def model():
    images = RequestImage()
    return ArchiveModel(FixtureProvider(images), images, 12000, 5, "fixture")


def _picture(path, color="green"):
    Image.new("RGB", (40, 40), color).save(path)
    return path


def _pdf(path, pages):
    pypdf = pytest.importorskip("pypdf")
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    name = NameObject
    writer = pypdf.PdfWriter()
    for lines in pages:
        page = writer.add_blank_page(220, 220)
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
        stream = DecodedStreamObject()
        text = "BT /F1 10 Tf 18 TL 20 180 Td "
        text += " T* ".join(f"({line}) Tj" for line in lines)
        stream.set_data((text + " ET").encode())
        page[name("/Contents")] = writer._add_object(stream)
    writer.write(path)
    return path


async def test_theme_alias_backfill_and_revision_visibility(catalog, tmp_path):
    first = tmp_path / "abstract.txt"
    first.write_text("At the workshop we practiced linocut and discussed 油画.", encoding="utf-8")
    archive = Archive(catalog)
    original, _ = await archive.ingest(first)
    assert [hit.evidence[0].asset for hit in search(catalog, topic="美术")] == [original]
    with catalog.connect() as db:
        db.execute("DROP TABLE evidence_topics")
        db.execute("PRAGMA user_version=1")
    catalog.initialize()
    topic, quote, evidence_id = catalog.topics(original)[0]
    assert (topic, quote) == ("visual-arts", "linocut")
    assert catalog.evidence(original.id, evidence_id)[0].segment.text
    with pytest.raises(ArchiveError, match="unknown_topic"):
        search(catalog, topic="invented topic")

    updated = tmp_path / "new.txt"
    updated.write_text("A sourdough recipe with whole wheat flour.", encoding="utf-8")
    replacement, _ = await archive.ingest(updated, replace=original.id)
    assert not search(catalog, topic="美术")
    assert not search(catalog, topic="cuisine", kind="image")
    assert [hit.evidence[0].asset for hit in search(catalog, topic="cuisine")] == [replacement]
    assert catalog.topics(original) == [(topic, quote, evidence_id)]


async def test_list_filters_weak_matches_and_keeps_multiple_files(catalog, tmp_path):
    archive = Archive(catalog)
    keep = set()
    for index, content in enumerate(
        (
            "You will find the cobalt ink in the drawer.",
            "We bought extra cobalt ink.",
            "The cobalt canister is for cleaning the shelves.",
            "Wait at the reception desk.",
        )
    ):
        file = tmp_path / f"note-{index}.txt"
        file.write_text(content, encoding="utf-8")
        asset, _ = await archive.ingest(file)
        if index < 2:
            keep.add(asset.id)
    assert {hit.evidence[0].asset.id for hit in search(catalog, "cobalt ink")} == keep
    assert not search(catalog, "Where at was the bracelet auction?")


async def test_independent_answer_check_can_reject_in_context_citation(catalog, tmp_path, model):
    plan = tmp_path / "schedule.txt"
    plan.write_text(
        "Orchid Walk is planned at Fern Hall. No attendance recorded.", encoding="utf-8"
    )
    archive = Archive(catalog, model)
    await archive.ingest(plan)
    model.provider.supported = False
    result, evidence = await archive.ask("Did I attend Orchid Walk?")
    assert evidence
    assert not result.statements
    assert len(model.provider.requests[-1]["proposed"]) == 1


async def test_archive_ask_uses_topic_for_cross_language_questions(catalog, tmp_path, model):
    archive = Archive(catalog)
    cinema = tmp_path / "agenda.txt"
    cinema.write_text("Harbor Film Night is a silent film screening.", encoding="utf-8")
    reading = tmp_path / "memo.txt"
    reading.write_text("The reading group meets at the library.", encoding="utf-8")
    asset, _ = await archive.ingest(cinema)
    await archive.ingest(reading)

    question = "我的电影安排怎么样"
    assert not search(catalog, question)
    model_archive = Archive(catalog, model)
    answer, offered = await model_archive.ask(question)
    assert {item.asset.id for item in offered} == {asset.id}
    assert answer.statements[0].evidence_ids == [offered[0].id]
    assert model.provider.requests[0]["question"] == question
    before = len(model.provider.requests)

    for unsupported in ("电影和阅读有哪些安排", "Where is the cart kept?"):
        answer, offered = await model_archive.ask(unsupported)
        assert not offered
        assert not answer.statements
    assert len(model.provider.requests) == before


async def test_real_pdf_and_image_to_source_linked_answer(catalog, tmp_path, model):
    pdf = _pdf(
        tmp_path / "itinerary.pdf",
        [
            ["Travel notes"],
            ["Event: Orchid Walk", "Plan: a sketching workshop", "Date: 2026-10-19"],
        ],
    )
    photo_path = tmp_path / "entrance.jpg"
    exif = Image.Exif()
    exif[36867] = "2026:10:18 09:30:00"
    Image.new("RGB", (40, 40), "green").save(photo_path, exif=exif)
    photo, created = await Archive(catalog, model).ingest(photo_path)
    doc, _ = await Archive(catalog).ingest(pdf)
    assert created and all(asset.kind in {"image", "document"} for asset in (photo, doc))
    assert not relationships(catalog, "Invented Bay")
    assert search(catalog, "Fern Hall", graph=False)[0].evidence[0].asset.id == photo.id
    assert photo.captured_at == "2026-10-18T09:30:00"
    assert search(catalog, "Fern Hall", day="2026-10-18")[0].evidence[0].asset.id == photo.id
    assert {hit.evidence[0].asset.id for hit in search(catalog, "Fern Hall")} == {photo.id, doc.id}
    assert [row.date for row in timeline(catalog, "Orchid Walk")] == ["2026-10-19"]

    archive = Archive(Catalog(catalog.root), model)
    answer, evidence = await archive.ask("Fern Hall")
    cited = [item for item in evidence if item.id in answer.statements[0].evidence_ids]
    assert {item.asset.id for item in cited} == {photo.id, doc.id}
    assert any(item.segment.page == 2 for item in cited)
    assert all(catalog.original(item.asset.sha256, item.asset.suffix).is_file() for item in cited)

    model.provider.bad_citation = True
    with pytest.raises(ArchiveError, match="invalid_answer_citation"):
        await archive.ask("Fern Hall")
    calls = len(model.provider.requests)
    assert not (await archive.ask("Zyxwvut"))[0].statements
    assert len(model.provider.requests) == calls


async def test_replace_updates_graph_and_index_with_a_resolvable_old_reference(catalog, tmp_path):
    image = _picture(tmp_path / "venue.png")
    shared = _picture(tmp_path / "other.png", "blue")
    archive = Archive(catalog)
    old, _ = await archive.ingest(
        image, caption="事件：银枫展览\n地点：环形展馆\n计划日期：2026-11-02"
    )
    duplicate, added = await archive.ingest(image)
    assert duplicate == old and not added
    await archive.ingest(shared, caption="事件：银枫展览\n地点：苏州\n发生日期：2026年11月3日")
    assert len(search(catalog, "苏州")) == 2
    assert {entry.kind for entry in timeline(catalog, "银枫展览")} == {"planned_for", "occurred_on"}

    old_evidence = catalog.evidence(old.id)[0]
    _picture(image, "orange")
    changed, _ = await archive.ingest(
        image, replace=old.id, caption="事件：银枫展览\n地点：方形礼堂\n计划日期：2026-11-04"
    )
    assert changed.revision == 2
    assert not search(catalog, "环形展馆")
    assert search(catalog, "方形礼堂")[0].evidence[0].asset.id == old.id
    assert [entry.date for entry in timeline(catalog, None)] == ["2026-11-03", "2026-11-04"]
    assert catalog.evidence(old.id, old_evidence.id, 1) == [old_evidence]
    assert catalog.original(old.sha256, old.suffix).is_file()
    before = search(catalog, "方形礼堂")
    catalog.rebuild_search()
    assert search(catalog, "方形礼堂") == before


async def test_failed_publication_and_invalid_input_preserve_current_evidence(catalog, tmp_path):
    image = _picture(tmp_path / "venue.png")
    archive = Archive(catalog)
    asset, _ = await archive.ingest(image, caption="事件：公开讲座\n地点：绿谷展厅")
    image.write_bytes(b"not an image")
    with pytest.raises(ArchiveError, match="invalid_image"):
        await archive.ingest(image, replace=asset.id, caption="地点：无关会场")
    with catalog.connect() as db:
        db.execute(
            "CREATE TRIGGER reject_update BEFORE UPDATE OF active_revision ON assets "
            "BEGIN SELECT RAISE(ABORT,'injected failure'); END"
        )
    _picture(image, "red")
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        await archive.ingest(image, replace=asset.id, caption="事件：公开讲座\n地点：红谷展厅")
    assert catalog.get(asset.id) == asset
    assert not search(catalog, "红谷")
    assert search(catalog, "绿谷展厅")[0].evidence[0].asset == asset
    assert len(relationships(catalog, "公开讲座")) == 2


async def test_docx_and_plain_text_enable_links_without_an_extracted_edge(catalog, tmp_path):
    source = tmp_path / "agenda.docx"
    with ZipFile(source, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body>"
            "<w:p><w:r><w:t>Event: Glass Fair</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>Place: Meadow Annex</w:t></w:r></w:p>"
            "</w:body></w:document>",
        )
    memo = tmp_path / "memo.md"
    memo.write_text("A voice note for Glass Fair. Pick up the copper crate.", encoding="utf-8")
    documents = Archive(catalog)
    tagged, _ = await documents.ingest(source)
    linked, _ = await documents.ingest(memo)
    assert catalog.evidence(tagged.id)[0].segment.location == "文档正文"
    assert [hit.evidence[0].asset.id for hit in search(catalog, "Meadow Annex", graph=False)] == [
        tagged.id
    ]
    assert {hit.evidence[0].asset.id for hit in search(catalog, "Meadow Annex")} == {
        tagged.id,
        linked.id,
    }
    assert not search(catalog, "What was the price of the platinum necklace?")


@pytest.mark.skipif(not shutil.which("pdftoppm"), reason="no local Poppler page renderer")
async def test_scanned_page_is_located_and_marked_as_ocr(catalog, tmp_path, model):
    pytest.importorskip("pypdf")
    scan = tmp_path / "scanned.pdf"
    Image.new("RGB", (120, 80), "green").save(scan, format="PDF")
    with pytest.raises(ArchiveError, match="pdf_has_no_text_layer"):
        await Archive(catalog).ingest(scan)
    asset, _ = await Archive(catalog, model).ingest(scan)
    evidence = catalog.evidence(asset.id)[0]
    assert evidence.segment.source == "ocr_text"
    assert evidence.segment.page == 1
    assert search(catalog, "Fern Hall")[0].evidence[0].id == evidence.id


async def test_whisper_cli_transcript_offsets_and_out_of_range_data(monkeypatch, tmp_path):
    model_path = tmp_path / "weights.bin"
    model_path.touch()
    out_of_range = False

    async def command(executable, *args, max_seconds):
        assert executable == "whisper-cli"
        assert str(model_path) in args and max_seconds == 240
        prefix = Path(args[args.index("-of") + 1])
        prefix.with_suffix(".json").write_text(
            json.dumps(
                {
                    "transcription": [
                        {
                            "text": "附近有一条木栈道。",
                            "offsets": {"from": 130, "to": 2500 if out_of_range else 800},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        return b""

    monkeypatch.setattr("personal_agent.archive.extract._command", command)
    transcribe = whisper_transcriber(model_path, "zh")
    segments = await transcribe(tmp_path / "recording.wav", 1000)
    assert segments[0].start_ms == 130 and segments[0].end_ms == 800
    out_of_range = True
    with pytest.raises(ArchiveError, match="invalid_transcript_timestamp"):
        await transcribe(tmp_path / "recording.wav", 1000)


@pytest.mark.skipif(
    not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="no local FFmpeg"
)
async def test_audio_and_video_use_original_timestamps(catalog, tmp_path, model):
    audio = tmp_path / "note.wav"
    with wave.open(str(audio), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0" * 32000)
    await asyncio.to_thread(
        subprocess.run,
        [
            shutil.which("ffmpeg"),
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=c=green:s=64x64:r=10:d=1",
            "-i",
            str(audio),
            "-c:v",
            "mpeg4",
            "-c:a",
            "aac",
            str(tmp_path / "clip.mp4"),
        ],
        check=True,
        timeout=30,
    )

    async def transcribe(path: Path, duration: int) -> list[Segment]:
        with wave.open(str(path), "rb") as stream:
            assert stream.getframerate() == 16000 and stream.getnchannels() == 1
        assert duration >= 1000
        return [Segment("transcript", "Event: Orchid Walk", "fixture", start_ms=100, end_ms=800)]

    archive = Archive(catalog, model, transcribe)
    recorded, _ = await archive.ingest(audio)
    video, _ = await archive.ingest(tmp_path / "clip.mp4")
    assert catalog.evidence(recorded.id)[0].segment.location == "00:00.100–00:00.800"
    segments = [entry.segment for entry in catalog.evidence(video.id)]
    assert [segment.source for segment in segments] == ["transcript", *["visual_description"] * 3]
    assert [segment.start_ms for segment in segments] == [100, 200, 500, 800]
    assert search(catalog, "Fern Hall", kind="video")[0].evidence[0].asset.id == video.id
