"""Reproduce the independent course holdout on Windows with --live."""

import argparse
import asyncio
import hashlib
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from course_corpus import card, speak, write_pdf
from course_live import _contains, _words
from live_provider import MODEL, open_live

from personal_agent.archive.catalog import Catalog
from personal_agent.archive.extract import whisper_transcriber
from personal_agent.archive.models import ArchiveError
from personal_agent.archive.retrieval import search
from personal_agent.archive.service import Archive
from personal_agent.evaluation.heybuddy_bench.experiment import write_json

DATASET = "course-blind-final-2026-12-10"
SUFFIXES = ("pdf", "png", "wav", "mp4")
SOURCES = (
    (
        "Harbor Film Night",
        (
            "Harbor Film Night was scheduled for 2026-07-18 at Onyx Pavilion.",
            "The evening schedule lists a silent film and a short intermission.",
            "Ada reserved a seat. This is a reservation list.",
        ),
        "SILENT FILM",
        "Harbor Film Night voice note. Please arrive early for the film screening.",
        "WELCOME DESK",
        "Harbor Film Night clip. The welcome desk has a lantern stamp.",
    ),
    (
        "Willow Repair Clinic",
        (
            "Willow Repair Clinic was scheduled for 2026-10-12 at Brass Garage.",
            "The soldering checklist specifies copper wire.",
            "Emily was invited to fix a broken clock. This is a preparation note.",
        ),
        "SOLDERING",
        "Willow Repair Clinic voice note. Bring a socket wrench and safety glasses.",
        "TOOL TABLE",
        "Willow Repair Clinic clip. The tool table is under the green awning.",
    ),
    (
        "Marble Book Exchange",
        (
            "Marble Book Exchange was scheduled for 2026-11-19 at Pearl Library.",
            "The book club program lists a paperback exchange and a winter novel.",
            "The final count of books is stored in a separate inventory.",
        ),
        "BOOK CLUB",
        "Marble Book Exchange voice note. Leave returned books at the book club table.",
        "QUIET CORRIDOR",
        "Marble Book Exchange location clip. The corridor leads to the upper stairs.",
    ),
)
LOOKUPS = (
    ("Harbor Film Night", None, None, (11, 12, 13, 14)),
    ("Willow Repair Clinic", None, None, (21, 22, 23, 24)),
    ("Marble Book Exchange", None, None, (31, 32, 33, 34)),
    ("copper wire", None, None, (21,)),
    ("green awning", None, None, (24,)),
    ("winter novel", None, None, (31,)),
    ("Onyx Pavilion", None, "audio", (13,)),
    ("film screening", None, "audio", (13,)),
    (None, "电影", None, (11, 12, 13)),
    (None, "maintenance", None, (21, 22, 23)),
    (None, "读书", None, (31, 32, 33)),
    (None, "literature", "document", (31,)),
    (None, "旅行", None, ()),
    ("Which trumpet was sold at the auction?", None, None, ()),
)
QA = (
    ("Where was Harbor Film Night scheduled?", ("Onyx Pavilion",), (11,)),
    ("On what date was Marble Book Exchange scheduled?", ("2026-11-19",), (31,)),
    ("What type of wire does the Willow Repair Clinic checklist specify?", ("copper",), (21,)),
    ("What color is the awning above the tool table at Willow Repair Clinic?", ("green",), (24,)),
    ("Did Ada actually attend Harbor Film Night?", (), ()),
    ("How many books were exchanged at the Marble Book Exchange?", (), ()),
    ("Did Emily actually fix the clock at Willow Repair Clinic?", (), ()),
    ("How much did Ada pay for Harbor Film Night?", (), ()),
)


def filename(code):
    group, position = divmod(code, 10)
    return f"packet-{group}-{position}.{SUFFIXES[position - 1]}"


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def fixture():
    return {
        "dataset": DATASET,
        "inputs": SOURCES,
        "lookups": LOOKUPS,
        "qa": QA,
    }


def build(path):
    path.mkdir(parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="heybuddy-course-holdout-") as work:
        temporary = Path(work)
        frame, voice = temporary / "frame.png", temporary / "voice.wav"
        for group, (event, document, photo, audio, video, narration) in enumerate(SOURCES, 1):
            code = group * 10
            write_pdf(path / filename(code + 1), (document,))
            card(path / filename(code + 2), event, photo, "DISPLAY SIGN")
            speak(path / filename(code + 3), audio)
            card(frame, event, video, "LOCATION CLIP")
            speak(voice, narration)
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
                    str(path / filename(code + 4)),
                ],
                check=True,
                timeout=45,
            )
    write_json(
        path / "frozen.json",
        {
            "protocol": json.loads(json.dumps(fixture())),
            "sources": {file.name: sha(file) for file in sorted(path.iterdir())},
        },
    )


def retrieval(catalog):
    rows = []
    for query, topic, kind, expected in LOOKUPS:
        relevant = sorted(map(filename, expected))
        found = [
            hit.evidence[0].asset.name for hit in search(catalog, query, topic=topic, kind=kind)
        ]
        rows.append(
            {
                "query": query,
                "topic": topic,
                "kind": kind,
                "expected": relevant,
                "returned": found,
                "correct": len(set(relevant).intersection(found)),
            }
        )
    return rows


def scores(rows):
    found = sum(len(row["returned"]) for row in rows)
    correct = sum(row["correct"] for row in rows)
    targets = sum(len(row["expected"]) for row in rows)
    positives = [row for row in rows if row["expected"]]
    return {
        "returned": found,
        "correct": correct,
        "expected": targets,
        "precision": correct / found if found else 0,
        "macro_recall": sum(row["correct"] / len(row["expected"]) for row in positives)
        / len(positives)
        if positives
        else 0,
        "hit_queries": sum(row["correct"] > 0 for row in positives),
        "positive_queries": len(positives),
        "multi_result_queries": sum(len(row["returned"]) >= 2 for row in rows),
        "empty_queries": sum(not row["expected"] and not row["returned"] for row in rows),
        "negative_queries": len(rows) - len(positives),
    }


async def evaluate(args):
    frozen_path = args.corpus / "frozen.json"
    frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
    if frozen["protocol"] != json.loads(json.dumps(fixture())) or any(
        sha(args.corpus / name) != checksum for name, checksum in frozen["sources"].items()
    ):
        raise SystemExit("Frozen holdout differs from its protocol or source checksums.")
    if args.run.exists():
        raise SystemExit("Use a fresh evaluation directory.")
    catalog = Catalog(args.run / "catalog")
    catalog.initialize()
    imports = []
    qa = []
    async with open_live(args.run, args.config_dir) as (model, budget):
        archive = Archive(catalog, model, whisper_transcriber(args.whisper_model, "en"))
        for name in frozen["sources"]:
            before = budget.requests
            asset, _ = await archive.ingest(args.corpus / name)
            evidence = catalog.evidence(asset.id)
            imports.append(
                {
                    "file": name,
                    "kind": asset.kind,
                    "sources": sorted({item.segment.source for item in evidence}),
                    "tags": sorted({tag for tag, _, _ in catalog.topics(asset)}),
                    "api_calls": budget.requests - before,
                }
            )
            print(f"import {name}: {budget.requests} API calls so far", flush=True)
        for question, facts, expected in QA:
            before = budget.requests
            try:
                answer, evidence = await archive.ask(question)
            except ArchiveError as error:
                qa.append(
                    {
                        "question": question,
                        "answerable": bool(facts),
                        "passed": False,
                        "error": str(error),
                        "api_calls": budget.requests - before,
                    }
                )
                print(f"qa {len(qa)}: failure ({error})", flush=True)
                continue
            shown = {item.id: item.asset.name for item in evidence}
            sources = sorted({shown[i] for s in answer.statements for i in s.evidence_ids})
            statement = " ".join(s.text for s in answer.statements)
            elapsed_calls = budget.requests - before
            passed = (
                all(_contains(_words(statement), fact) for fact in facts)
                and set(sources).intersection(map(filename, expected))
                if facts
                else not statement and bool(shown) and elapsed_calls > 0
            )
            qa.append(
                {
                    "question": question,
                    "answerable": bool(facts),
                    "passed": bool(passed),
                    "expected": list(facts),
                    "expected_sources": list(map(filename, expected)),
                    "answer": statement,
                    "sources": sources,
                    "offered": sorted(set(shown.values())),
                    "api_calls": elapsed_calls,
                }
            )
            print(
                f"qa {len(qa)}: {'pass' if passed else 'fail'} ({elapsed_calls} calls)", flush=True
            )
        ledger = json.loads(budget.path.read_text(encoding="utf-8"))
    rows = retrieval(catalog)
    write_json(
        args.run / "report.json",
        {
            "dataset": DATASET,
            "model": MODEL,
            "frozen_sha256": sha(frozen_path),
            "archive_code_sha256": production_hash(),
            "files": imports,
            "retrieval": rows,
            "retrieval_scores": scores(rows),
            "topic_scores": scores([row for row in rows if row["topic"]]),
            "keyword_scores": scores([row for row in rows if row["query"]]),
            "qa": qa,
            "ledger": ledger,
        },
    )


def production_hash():
    import personal_agent.archive

    digest = hashlib.sha256()
    for file in sorted(Path(personal_agent.archive.__file__).parent.glob("*.py")):
        digest.update(file.name.encode())
        digest.update(file.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    freeze = commands.add_parser("freeze")
    freeze.add_argument("corpus", type=Path)
    live = commands.add_parser("evaluate")
    live.add_argument("corpus", type=Path)
    live.add_argument("--run", type=Path, required=True)
    live.add_argument("--config-dir", type=Path, required=True)
    live.add_argument("--whisper-model", type=Path, required=True)
    live.add_argument("--live", action="store_true", required=True)
    args = parser.parse_args()
    if args.command == "freeze":
        build(args.corpus.resolve())
    else:
        asyncio.run(evaluate(args))


if __name__ == "__main__":
    main()
