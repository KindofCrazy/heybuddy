"""Rehearse the classroom demo against a disposable copy of the evaluated archive."""

import argparse
import asyncio
import json
import shutil
from datetime import date, timedelta
from pathlib import Path

from course_corpus import write_pdf
from live_provider import open_live

from personal_agent.archive.catalog import Catalog
from personal_agent.archive.retrieval import search, timeline
from personal_agent.archive.service import Archive
from personal_agent.memory.privacy import require_private_directory

EVENT = "Cedar Open Studio"
VENUE = "Maple Annex"
QUESTION = "Where was Cedar Open Studio scheduled and what item appears on its entrance sign?"


def prepare(root: Path, work: Path) -> tuple[Catalog, str, dict]:
    require_private_directory(work)
    prior = root / "raw-v2"
    report = json.loads((prior / "report.json").read_text(encoding="utf-8"))
    if report["dataset"] != "course-raw-files-v1" or not report["update"]["passed"]:
        raise ValueError("the verified course evaluation is required")
    imports = json.loads((prior / "imports.json").read_text(encoding="utf-8"))
    qa = json.loads((prior / "qa.json").read_text(encoding="utf-8"))["cases"][0]
    work.mkdir(parents=True, exist_ok=False)
    shutil.copytree(prior / "catalog", work / "catalog")
    return Catalog(work / "catalog"), imports["sample-01-1.pdf"]["id"], qa


async def run(args) -> None:
    catalog, agenda, recorded = prepare(args.root, args.work.resolve())
    note = args.work / "new-class-note.txt"
    note.write_text("Event: Cedar Open Studio\nTopic: workshop materials\n", encoding="utf-8")
    note_asset, _ = await Archive(catalog).ingest(note)
    print(f"1 | New original imported: {note_asset.name} ({note_asset.id}@1)", flush=True)

    hits = search(catalog, VENUE, kind="audio")
    if not hits or hits[0].evidence[0].asset.name != "sample-01-3.wav":
        raise RuntimeError("expected the linked voice memo")
    hit = hits[0].evidence[0]
    print(f"2 | {VENUE} → {hit.asset.name} / {hit.segment.location}", flush=True)

    print(f"3 | {QUESTION}", flush=True)
    if args.live:
        async with open_live(args.root, args.config_dir) as (model, budget):
            answer, sources = await Archive(catalog, model).ask(QUESTION)
            lookup = {item.id: item for item in sources}
            cited = {
                lookup[sid].asset.kind for row in answer.statements for sid in row.evidence_ids
            }
            if not {"document", "image"} <= cited:
                raise RuntimeError("two different media must be cited in the live demo")
            for row in answer.statements:
                print(row.text)
                for sid in row.evidence_ids:
                    item = lookup[sid]
                    print(f"   {item.asset.name} / {item.segment.location}")
            print(f"Real requests in course ledger: {budget.requests}", flush=True)
    else:
        print("Recorded verified model answer, collected before the first agenda revision.")
        for row in recorded["statements"]:
            print(row["text"])
            for item in row["sources"]:
                print(f"   {item['file']} / {item['location']}")

    [before] = timeline(catalog, EVENT)
    old = catalog.get(agenda)
    day = (date.fromisoformat(before.date) + timedelta(days=1)).isoformat()
    corrected = args.work / "new-agenda.pdf"
    write_pdf(corrected, ((f"Event: {EVENT}", f"Place: {VENUE}", f"Date: {day}"),))
    updated, _ = await Archive(catalog).ingest(corrected, replace=agenda)
    [after] = timeline(catalog, EVENT)
    assert after.date == day and updated.id == old.id
    previous = catalog.get(agenda, revision=old.revision)
    assert catalog.original(previous.sha256, previous.suffix).is_file()
    print(
        f"4 | Timeline {before.date} → {after.date}; old revision {old.revision} resolves",
        flush=True,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, default=Path.cwd())
    parser.add_argument("--live", action="store_true")
    asyncio.run(run(parser.parse_args()))


if __name__ == "__main__":
    main()
