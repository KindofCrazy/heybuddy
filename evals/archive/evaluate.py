"""Offline file-retrieval benchmark over frozen synthetic extracted evidence."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from personal_agent.archive.catalog import Catalog
from personal_agent.archive.cognition import labeled_relations, verified_relations
from personal_agent.archive.models import Segment
from personal_agent.archive.retrieval import search

# Each group contains one document, image, audio recording and video. Filenames
# are opaque and excluded from the manually specified queries and relevance rules.
EVENTS = (
    (
        "Orchid Walk",
        "Fern Hall",
        "2026-10-19",
        (
            "The sketching workshop begins at noon.",
            "A bright copper watering can is beside the entrance.",
            "Bring the folded paper map from the front desk.",
            "A blue ribbon is tied to the wooden trellis.",
        ),
        ("sketching workshop", "copper watering can", "folded paper map", "wooden trellis"),
    ),
    (
        "陶艺交流会",
        "北岸工坊",
        "2026-10-25",
        (
            "上午先安排釉色配方分享，再分组烧制。",
            "入口有一只青瓷花瓶，旁边放着作品牌。",
            "请记得归还便携电子秤，柜台下午关闭。",
            "转台边缘贴有黄色圆形标签，背景是工坊窗户。",
        ),
        ("釉色配方", "青瓷花瓶", "便携电子秤", "黄色圆形标签"),
    ),
    (
        "潮汐观测",
        "青湾码头",
        "2026-11-03",
        (
            "水位采样从西侧栈桥开始，有两次读数。",
            "护栏上挂着红色救生圈和港区编号。",
            "返程前把测深仪收进工具箱。",
            "镜头掠过灰色灯塔，岸边可见木船。",
        ),
        ("水位采样", "红色救生圈", "测深仪", "灰色灯塔"),
    ),
    (
        "周末读书会",
        "梧桐书院",
        "2026-11-16",
        (
            "本周讨论南方民俗，推迟开放问答。",
            "桌面放着一盏玻璃台灯与黑色书签。",
            "活动结束之后借走蓝封面的地方志。",
            "画面里出现折叠投影幕和双排座椅。",
        ),
        ("南方民俗", "玻璃台灯", "地方志", "折叠投影幕"),
    ),
    (
        "Winter Repair Cafe",
        "Brick Courtyard",
        "2026-12-01",
        (
            "The soldering desk accepts clocks and radios.",
            "A round brass badge hangs above the entrance.",
            "Return the precision screwdriver to the host.",
            "A green compressor rests beside a workbench.",
        ),
        ("soldering desk", "brass badge", "precision screwdriver", "green compressor"),
    ),
)
SOURCES = (
    (".pdf", "document", "pdf_text", {"page": 2}),
    (".jpg", "image", "visual_description", {}),
    (".wav", "audio", "transcript", {"start_ms": 400, "end_ms": 1600}),
    (".mp4", "video", "visual_description", {"start_ms": 1800}),
)
UNANSWERABLE = ("北极企鹅调查", "caramel microwave", "深海采矿船", "flying saucer", "象棋冠军")


def _build(catalog: Catalog, directory: Path) -> list[tuple[str, str | None, set[str]]]:
    cases = []
    for group, (event, place, day, texts, queries) in enumerate(EVENTS, 1):
        filenames = []
        for index, (suffix, _kind, source, location) in enumerate(SOURCES):
            name = f"item-{group}-{index}{suffix}"
            path = directory / name
            data = name.encode()
            path.write_bytes(data)
            text = f"Event: {event}\n{texts[index]}"
            if index == 0:
                text += f"\nPlace: {place}\nDate: {day}"
            segments = [Segment(source, text, "fixed evaluation evidence", **location)]
            catalog.publish(
                name=name,
                digest=hashlib.sha256(data).hexdigest(),
                snapshot=path,
                segments=segments,
                expected=None,
                relations=verified_relations(segments, labeled_relations(segments)),
            )
            filenames.append(name)
            cases.append((queries[index], None, {name}))
        # Only the document names the venue; the graph can lead to related audio.
        cases.append((place, "audio", {filenames[2]}))
        # Unfiltered query measures whether the first three results span sources.
        cases.append((place, None, set(filenames)))
    return cases


def _score(catalog: Catalog, cases, graph: bool) -> dict:
    by_track = {"direct": [0, 0], "linked_audio": [0, 0], "venue": [0, 0]}
    recall = 0.0
    for query, kind, relevant in cases:
        results = [
            hit.evidence[0].asset.name
            for hit in search(catalog, query, kind=kind, limit=3, graph=graph)
        ]
        track = "linked_audio" if kind else "venue" if len(relevant) > 1 else "direct"
        by_track[track][0] += int(bool(results) and results[0] in relevant)
        by_track[track][1] += 1
        recall += len(set(results) & relevant) / len(relevant)
    correct = sum(result[0] for result in by_track.values())
    false_hits = sum(bool(search(catalog, query, graph=graph)) for query in UNANSWERABLE)
    return {
        "precision_at_1": round(correct / len(cases), 4),
        "correct_at_1": correct,
        "answerable_questions": len(cases),
        "recall_at_3": round(recall / len(cases), 4),
        "negative_false_hits": false_hits,
        "unanswerable_questions": len(UNANSWERABLE),
        "correct_and_total_by_track": by_track,
    }


def main():
    with TemporaryDirectory(prefix="heybuddy-archive-eval-") as work:
        directory = Path(work)
        catalog = Catalog(directory / "archive")
        catalog.initialize()
        cases = _build(catalog, directory)
        results = {
            "fixture": "synthetic_extracted_evidence_v1",
            "source_files": len(EVENTS) * len(SOURCES),
            "keyword": _score(catalog, cases, graph=False),
            "keyword_plus_graph": _score(catalog, cases, graph=True),
        }
        print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
