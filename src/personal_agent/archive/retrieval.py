"""File-level ranking and evidence-bound graph queries."""

import re
from collections import defaultdict
from dataclasses import dataclass

from personal_agent.archive.catalog import Catalog, evidence_from
from personal_agent.archive.models import (
    DATE_PATTERN,
    ArchiveError,
    Evidence,
    MediaKind,
    key,
    literal_date,
)
from personal_agent.storage.recall import query_budget

MAX_QUERY = 240
MAX_RESULTS = 20
_QUERY_PARTS = re.compile(r"[\w]+", flags=re.UNICODE)
_FILLER = re.compile(r"请问|告诉我|帮我|搜索|查找|是什么|在哪里|有哪些|什么时候|哪一天|的")
_CJK = re.compile(r"[\u3400-\u9fff]")
_QUERY_WORDS = frozenset(
    "about and are can could did does find for from has have how into locate me my "
    "of on or please search show source tell that the this was were what when where "
    "which who why with would you your".split()
)


@dataclass(frozen=True)
class Hit:
    evidence: tuple[Evidence, ...]
    via_graph: bool = False


@dataclass(frozen=True)
class TimelineEntry:
    event: str
    kind: str
    date: str
    evidence: tuple[Evidence, ...]


def _query(text: str) -> str:
    if len(text) > MAX_QUERY or not (value := key(text)):
        raise ArchiveError("invalid_query")
    return value


def _terms(query: str) -> tuple[list[str], list[str]]:
    terms: list[str] = []
    short: list[str] = []
    for part in _QUERY_PARTS.findall(_FILLER.sub(" ", query)):
        if part in _QUERY_WORDS:
            continue
        if len(part) >= 3:
            terms.append(part)
            if _CJK.search(part) and len(part) > 3:
                terms.extend(part[i : i + 3] for i in range(len(part) - 2))
        elif len(part) == 2:
            short.append(part)
    return list(dict.fromkeys(terms))[:32], list(dict.fromkeys(short))[:8]


def _phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def search(
    catalog: Catalog,
    query: str,
    *,
    kind: MediaKind | None = None,
    day: str | None = None,
    limit: int = 5,
    graph: bool = True,
) -> list[Hit]:
    query = _query(query)
    if not 1 <= limit <= MAX_RESULTS:
        raise ArchiveError("invalid_search_limit")
    if day is not None and not (day := literal_date(day)):
        raise ArchiveError("invalid_date")
    terms, short = _terms(query)
    # A full ISO date in the question also provides a keyword for dated relations.
    if match := DATE_PATTERN.search(query):
        if date_term := literal_date(match[0]):
            terms = [date_term, *_terms(query.replace(match[0], " "))[0]][:32]
    fts = " OR ".join(map(_phrase, terms))
    media_filter = "AND e.kind=?" if kind else ""
    date_filter = (
        "AND (substr(e.captured_at,1,10)=? OR EXISTS "
        "(SELECT 1 FROM relations d JOIN active_evidence p "
        "ON p.evidence_id=d.evidence_id WHERE p.id=e.id "
        "AND d.kind IN ('dated','planned_for','occurred_on') AND d.value=?))"
        if day
        else ""
    )
    filters = tuple(value for value in (kind, day, day) if value is not None)
    candidates: dict[int, tuple[int, Evidence]] = {}
    with catalog.connect() as db, query_budget(db):
        db.execute("BEGIN")
        if fts:
            rows = db.execute(
                f"""WITH scored AS MATERIALIZED (
                    SELECT e.*, bm25(segment_fts, 1.0, 0.35) AS score
                    FROM segment_fts JOIN active_evidence e ON e.evidence_id=segment_fts.rowid
                    WHERE segment_fts MATCH ? {media_filter} {date_filter}
                ), ranked AS (
                    SELECT *, ROW_NUMBER() OVER (PARTITION BY id ORDER BY score,evidence_id) AS n
                    FROM scored
                )
                SELECT * FROM ranked WHERE n<=2 ORDER BY score,evidence_id LIMIT 100""",
                (fts, *filters),
            )
            for position, row in enumerate(rows):
                item = evidence_from(row)
                candidates[item.id] = (200 - position, item)
        for word in short:
            # FTS5 trigrams cannot match two-character names. Bound the exact fallback.
            rows = db.execute(
                f"""WITH recent AS MATERIALIZED (
                    SELECT * FROM active_evidence ORDER BY evidence_id DESC LIMIT 3000
                ), ranked AS (
                    SELECT e.*, ROW_NUMBER() OVER (PARTITION BY id ORDER BY evidence_id DESC) AS n
                    FROM recent e
                    WHERE (instr(lower(name),?)>0 OR instr(lower(terms),?)>0
                           OR instr(lower(text),?)>0) {media_filter} {date_filter}
                )
                SELECT * FROM ranked WHERE n<=2 ORDER BY evidence_id DESC LIMIT 50""",
                (word, word, word, *filters),
            )
            for position, row in enumerate(rows):
                item = evidence_from(row)
                candidates.setdefault(item.id, (100 - position, item))
        if day and not candidates and query == day:
            for row in db.execute(
                f"SELECT e.* FROM active_evidence e WHERE 1=1 {media_filter} {date_filter} "
                "ORDER BY evidence_id DESC LIMIT 100",
                filters,
            ):
                item = evidence_from(row)
                candidates[item.id] = (100, item)
        direct_assets = {item.asset.id for _, item in candidates.values()}
        if graph:
            # Use explicit relations to seed events and an exact event mention to
            # find additional evidence, even when per-file extraction omitted records.
            rows = db.execute(
                f"""WITH events AS (
                    SELECT DISTINCT r.event_key FROM relations r
                    JOIN active_evidence a ON a.evidence_id=r.evidence_id
                    WHERE (length(r.event_key)>=2 AND instr(?,r.event_key)>0)
                       OR (length(r.value_key)>=2 AND instr(?,r.value_key)>0)
                    ORDER BY r.event_key LIMIT 12
                ), linked AS (
                    SELECT r.evidence_id FROM events
                    JOIN relations r USING(event_key)
                    UNION
                    SELECT e.evidence_id FROM events v JOIN active_evidence e
                    ON length(v.event_key)>=3 AND instr(lower(e.text),v.event_key)>0
                ), eligible AS (
                    SELECT e.evidence_id FROM linked JOIN active_evidence e USING(evidence_id)
                    WHERE 1=1 {media_filter} {date_filter}
                ), ranked AS (
                    SELECT e.*, ROW_NUMBER() OVER (PARTITION BY e.id ORDER BY e.evidence_id) AS n
                    FROM eligible JOIN active_evidence e USING(evidence_id)
                )
                SELECT * FROM ranked WHERE n<=2 ORDER BY evidence_id LIMIT 80""",
                (query, query, *filters),
            )
            for row in rows:
                item = evidence_from(row)
                existing_score, _ = candidates.get(item.id, (0, item))
                candidates[item.id] = (existing_score + 130, item)

    grouped: dict[str, list[Evidence]] = defaultdict(list)
    for _, item in sorted(candidates.values(), key=lambda pair: (-pair[0], pair[1].id)):
        grouped[item.asset.id].append(item)
    return [
        Hit(tuple(evidence[:2]), asset not in direct_assets)
        for asset, evidence in list(grouped.items())[:limit]
    ]


def timeline(catalog: Catalog, event: str | None, limit: int = 30) -> list[TimelineEntry]:
    event_key = _query(event) if event is not None else ""
    if not 1 <= limit <= 100:
        raise ArchiveError("invalid_timeline_limit")
    with catalog.connect() as db, query_budget(db):
        rows = db.execute(
            """WITH dates AS (
                SELECT r.event_key,r.kind,r.value FROM relations r
                JOIN active_evidence e ON e.evidence_id=r.evidence_id
                WHERE r.kind IN ('dated','planned_for','occurred_on') AND instr(r.event_key,?)>0
                GROUP BY r.event_key,r.kind,r.value ORDER BY r.value,r.event_key,r.kind LIMIT ?
            ), ranked AS (
                SELECT r.event_key,r.event,r.kind AS date_kind,r.value,e.*,
                  ROW_NUMBER() OVER (
                    PARTITION BY r.event_key,r.kind,r.value ORDER BY e.evidence_id
                  ) AS n
                FROM dates d JOIN relations r
                ON (r.event_key,r.kind,r.value)=(d.event_key,d.kind,d.value)
                JOIN active_evidence e ON e.evidence_id=r.evidence_id
            )
            SELECT * FROM ranked WHERE n<=4 ORDER BY value,event_key,date_kind,evidence_id""",
            (event_key, limit),
        )
        grouped = {}
        for row in rows:
            identity = (row["event_key"], row["date_kind"], row["value"])
            _, evidence = grouped.setdefault(identity, (row["event"], []))
            evidence.append(evidence_from(row))
    return [
        TimelineEntry(name, kind, day, tuple(evidence))
        for (_, kind, day), (name, evidence) in grouped.items()
    ]


def relationships(
    catalog: Catalog, event: str, limit: int = 30
) -> list[tuple[str, str, str, Evidence]]:
    event_key = _query(event)
    if not 1 <= limit <= 100:
        raise ArchiveError("invalid_graph_limit")
    with catalog.connect() as db, query_budget(db):
        rows = db.execute(
            """SELECT r.event,r.kind AS relation,r.value,e.*
               FROM relations r JOIN active_evidence e USING(evidence_id)
               WHERE instr(r.event_key,?)>0 OR r.value_key=?
               ORDER BY r.event_key,r.kind,r.value,e.evidence_id LIMIT ?""",
            (event_key, event_key, limit),
        )
        return [(r["event"], r["relation"], r["value"], evidence_from(r)) for r in rows]
