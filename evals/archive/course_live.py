"""Evaluate the production archive from original files with a real, bounded Provider."""

import argparse
import asyncio
import hashlib
import json
import re
import shutil
from collections import Counter
from datetime import date, timedelta
from pathlib import Path
from statistics import mean
from tempfile import TemporaryDirectory

from course_corpus import filename, write_pdf
from live_provider import MODEL, open_live

from personal_agent.archive.catalog import Catalog
from personal_agent.archive.cognition import ArchiveModel, labeled_relations, verified_relations
from personal_agent.archive.extract import whisper_transcriber
from personal_agent.archive.models import ArchiveError
from personal_agent.archive.retrieval import search, timeline
from personal_agent.archive.service import Archive
from personal_agent.evaluation.heybuddy_bench.experiment import production_code_hash, write_json
from personal_agent.evaluation.runner import EvaluationLimit


def load_corpus(directory: Path) -> tuple[dict, str]:
    raw = (directory / "manifest.json").read_bytes()
    manifest = json.loads(raw)
    expected = {
        filename(group, kind)
        for group in range(1, 5)
        for kind in ("document", "image", "audio", "video")
    }
    if manifest["dataset"] != "course-raw-files-v1" or set(manifest["assets"]) != expected:
        raise ValueError("unexpected_course_manifest")
    for name, digest in manifest["assets"].items():
        if hashlib.sha256((directory / name).read_bytes()).hexdigest() != digest:
            raise ValueError("course_asset_changed")
    return manifest, hashlib.sha256(raw).hexdigest()


def retrieval_score(catalog, manifest, *, graph: bool) -> dict:
    rows = []
    for case in manifest["retrieval"]:
        hits = search(catalog, case["query"], kind=case.get("kind"), limit=3, graph=graph)
        filenames = [hit.evidence[0].asset.name for hit in hits]
        relevant = set(case["relevant"])
        rows.append(
            {
                **case,
                "returned": filenames,
                "first_correct": bool(filenames and filenames[0] in relevant),
                "recall_at_3": len(set(filenames) & relevant) / len(relevant),
            }
        )
    negatives = {
        query: [hit.evidence[0].asset.name for hit in search(catalog, query, graph=graph)]
        for query in manifest["unanswerable"]
    }
    return {
        "correct_at_1": sum(row["first_correct"] for row in rows),
        "questions": len(rows),
        "precision_at_1": mean(row["first_correct"] for row in rows),
        "recall_at_3": mean(row["recall_at_3"] for row in rows),
        "negative_false_hits": sum(bool(items) for items in negatives.values()),
        "negative_questions": len(negatives),
        "negatives": negatives,
        "rows": rows,
    }


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def _contains(answer: str, fact: str) -> bool:
    values = [fact]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", fact):
        day = date.fromisoformat(fact)
        values.extend((f"{day:%B} {day.day} {day.year}", f"{day.day} {day:%B} {day.year}"))
    return any(f" {_words(value)} " in f" {answer} " for value in values)


async def qa_sample(archive, case) -> dict:
    try:
        answer, sources = await archive.ask(case["query"])
    except ArchiveError as error:
        return {**case, "error": str(error), "strict_fact_match": False, "source_match": False}
    lookup = {item.id: item for item in sources}
    statements = [
        {
            "text": statement.text,
            "sources": [
                {
                    "file": lookup[sid].asset.name,
                    "source": lookup[sid].segment.source,
                    "location": lookup[sid].segment.location,
                    "quote": lookup[sid].segment.text,
                }
                for sid in dict.fromkeys(statement.evidence_ids)
            ],
        }
        for statement in answer.statements
    ]
    text = _words(" ".join(row["text"] for row in statements))
    cited = {source["file"] for statement in statements for source in statement["sources"]}
    return {
        **case,
        "statements": statements,
        "strict_fact_match": all(_contains(text, fact) for fact in case["facts"]),
        "source_match": set(case["sources"]) <= cited,
    }


async def update_sample(archive: Archive, row: dict, output: Path, identifier: str) -> dict:
    catalog = archive.catalog
    before = timeline(catalog, row["name"])
    old = catalog.get(identifier)
    initial = catalog.evidence(identifier, revision=old.revision)
    correction = output / "corrected-agenda.pdf"
    revised_day = (date.fromisoformat(row["day"]) + timedelta(days=1)).isoformat()
    write_pdf(
        correction,
        (
            (
                f"{row['name']} is now scheduled for {revised_day} at {row['where']}.",
                f"The revised program lists a {row['plan']}.",
            ),
        ),
    )
    newer, published = await archive.ingest(correction, replace=old.id)
    after = timeline(catalog, row["name"])
    before_days = sorted({item.date for item in before})
    after_days = sorted({item.date for item in after})
    return {
        "event": row["name"],
        "before": before_days,
        "after": after_days,
        "old_revision": old.revision,
        "new_revision": newer.revision,
        "old_reference_resolves": catalog.evidence(identifier, revision=old.revision) == initial,
        "passed": published
        and row["day"] in before_days
        and revised_day in after_days
        and row["day"] not in after_days,
    }


async def replay_asset(
    source: Path,
    previous: Catalog,
    identifier: str,
    expected_hash: str,
    catalog: Catalog,
    model: ArchiveModel,
):
    """Reindex real extracted content while holding the upstream predictions fixed."""
    earlier = previous.get(identifier, revision=1)
    if earlier.sha256 != expected_hash or earlier.name != source.name:
        raise ValueError("course_replay_identity_changed")
    segments = [item.segment for item in previous.evidence(identifier, revision=1)]
    proposals = labeled_relations(segments) + await model.relations(segments)
    with TemporaryDirectory(dir=catalog.root) as temporary:
        snapshot = Path(temporary) / source.name
        shutil.copyfile(source, snapshot)
        return catalog.publish(
            name=source.name,
            digest=expected_hash,
            snapshot=snapshot,
            segments=segments,
            relations=verified_relations(segments, proposals),
            expected=None,
            captured_at=earlier.captured_at,
        )


async def run(args) -> int:
    manifest, checksum = load_corpus(args.corpus)
    output = args.root / args.stage
    if output.exists():
        raise ValueError("course_stage_already_exists")
    previous = None
    before = {}
    if args.stage == "raw-v2":
        original = args.root / "raw-v1"
        report = json.loads((original / "report.json").read_text(encoding="utf-8"))
        if checksum != report["manifest_sha256"]:
            raise ValueError("course_replay_manifest_changed")
        previous = Catalog(original / "catalog")
        before = json.loads((original / "imports.json").read_text(encoding="utf-8"))
    async with open_live(args.root, args.config_dir) as (model, budget):
        await asyncio.to_thread(output.mkdir)
        catalog = Catalog(output / "catalog")
        catalog.initialize()
        archive = Archive(catalog, model, whisper_transcriber(args.whisper_model, "en"))
        imported = {}
        for file in manifest["assets"]:
            try:
                source = args.corpus / file
                if previous is not None and not file.startswith("sample-04-"):
                    asset, _ = await replay_asset(
                        source,
                        previous,
                        before[file]["id"],
                        manifest["assets"][file],
                        catalog,
                        model,
                    )
                    mode = "prior_real_extraction"
                else:
                    asset, _ = await archive.ingest(source)
                    mode = "from_raw"
                evidence = catalog.evidence(asset.id)
                imported[file] = {
                    "id": asset.id,
                    "mode": mode,
                    "sources": dict(Counter(item.segment.source for item in evidence)),
                }
            except ArchiveError as error:
                imported[file] = {"error": str(error)}
            print(f"import {file}: {imported[file]}", flush=True)
            write_json(output / "imports.json", imported)
            if not budget.usage_complete:
                raise EvaluationLimit("course_usage_unknown")

        baseline = retrieval_score(catalog, manifest, graph=False)
        graph = retrieval_score(catalog, manifest, graph=True)
        queries = []
        for index, case in enumerate(manifest["qa"], 1):
            sample = await qa_sample(archive, case)
            queries.append(sample)
            print(
                f"qa {index}: fact={sample['strict_fact_match']} source={sample['source_match']}",
                flush=True,
            )
            write_json(output / "qa.json", {"cases": queries})
            if not budget.usage_complete:
                raise EvaluationLimit("course_usage_unknown")

        identifier = imported[filename(1, "document")].get("id")
        try:
            update = (
                await update_sample(archive, manifest["events"][0], output, identifier)
                if (identifier)
                else {"passed": False, "error": "initial_document_missing"}
            )
        except ArchiveError as error:
            update = {"passed": False, "error": str(error)}
        result = {
            "dataset": manifest["dataset"],
            "manifest_sha256": checksum,
            "code_sha256": production_code_hash(),
            "model": MODEL,
            "assets": len(imported),
            "successful_imports": sum("id" in row for row in imported.values()),
            "replayed_imports": sum(
                row.get("mode") == "prior_real_extraction" for row in imported.values()
            ),
            "baseline": baseline,
            "graph": graph,
            "qa_strict_fact_match": sum(row["strict_fact_match"] for row in queries),
            "qa_expected_sources_cited": sum(row["source_match"] for row in queries),
            "qa_cases": len(queries),
            "update": update,
            "usage": budget.state(),
        }
        write_json(output / "report.json", result)
        print(
            f"complete assets={result['successful_imports']}/{len(imported)} "
            f"P@1 baseline={baseline['precision_at_1']:.1%} graph={graph['precision_at_1']:.1%} "
            f"update={update['passed']} requests={budget.requests}",
            flush=True,
        )
        return 0 if budget.usage_complete else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--corpus", type=Path, required=True)
    parser.add_argument("--whisper-model", type=Path, required=True)
    parser.add_argument("--config-dir", type=Path, required=True)
    parser.add_argument("--stage", choices=("raw-v1", "raw-v2"), default="raw-v1")
    parser.add_argument("--live", action="store_true", required=True)
    try:
        raise SystemExit(asyncio.run(run(parser.parse_args())))
    except (ArchiveError, EvaluationLimit) as error:
        print(f"course evaluation stopped: {error}")
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
