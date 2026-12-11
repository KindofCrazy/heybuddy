"""Separate trusted CLI for the local archive."""

import argparse
import asyncio
import sqlite3
import sys
import unicodedata
from contextlib import asynccontextmanager
from pathlib import Path

from openai import AsyncOpenAI
from pydantic import ValidationError

from personal_agent.archive.catalog import Catalog
from personal_agent.archive.cognition import OUTPUT_TOKENS, ArchiveModel, RequestImage
from personal_agent.archive.extract import whisper_transcriber
from personal_agent.archive.models import ArchiveError, Evidence
from personal_agent.archive.retrieval import relationships, search, timeline
from personal_agent.archive.service import Archive
from personal_agent.archive.topics import TOPICS
from personal_agent.config import default_memory_root, load_settings
from personal_agent.core.memory import CoreMemoryError
from personal_agent.llm.openai_provider import OpenAIProvider

_SOURCE = {
    "pdf_text": "文档原文",
    "document_text": "文档原文",
    "ocr_text": "扫描页识别",
    "transcript": "转写",
    "visual_description": "视觉识别",
    "user_caption": "用户图注",
}
_RELATION = {
    "records": "记录事件",
    "at": "地点",
    "topic": "主题",
    "dated": "资料日期",
    "planned_for": "计划日期",
    "occurred_on": "发生日期",
}


def _safe(value: str) -> str:
    return "".join(char for char in value if unicodedata.category(char)[0] != "C" or char == "\n")


def _source(evidence: Evidence) -> str:
    return (
        f"{_safe(evidence.asset.name)} · {evidence.segment.location} "
        f"（{_SOURCE[evidence.segment.source]}，{evidence.asset.id}@{evidence.asset.revision}"
        f"#{evidence.id}）"
    )


@asynccontextmanager
async def _model(enabled: bool):
    if not enabled:
        yield None
        return
    settings = load_settings()
    images = RequestImage()
    budget = settings.context_budget()
    async with AsyncOpenAI(
        api_key=settings.api_key.get_secret_value(),
        base_url=str(settings.base_url) if settings.base_url else None,
        timeout=settings.request_timeout_seconds,
        max_retries=0,
    ) as client:
        provider = OpenAIProvider(client, settings.model, images, json_mode=True)
        yield ArchiveModel(
            provider,
            images,
            budget.context_window - budget.safety_margin - OUTPUT_TOKENS,
            settings.request_timeout_seconds,
            settings.model,
        )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="HeyBuddy 多模态资料归档")
    parser.add_argument("--root", type=Path, default=default_memory_root().parent / "archive")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("import", "replace"):
        command = commands.add_parser(name, help="导入资料" if name == "import" else "替换某份资料")
        if name == "replace":
            command.add_argument("asset")
        command.add_argument("file", type=Path)
        command.add_argument("--caption", help="用户提供的图注")
        command.add_argument("--whisper-model", type=Path)
        command.add_argument("--language", choices=("auto", "zh", "en"), default="auto")
        command.add_argument("--video-audio-only", action="store_true")
        command.add_argument("--use-provider", action="store_true", help="允许发送资料给配置的模型")
    lookup = commands.add_parser("search", help="按文件检索资料")
    lookup.add_argument("query", nargs="?")
    lookup.add_argument("--topic", help="按主题标签或其别名检索，例如 美术、烹饪")
    lookup.add_argument("--kind", choices=("document", "image", "audio", "video"))
    lookup.add_argument("--date")
    lookup.add_argument("--limit", type=int, default=5)
    lookup.add_argument("--no-graph", action="store_true")
    show = commands.add_parser("show", help="定位原件及其证据")
    show.add_argument("asset")
    show.add_argument("--evidence", type=int)
    show.add_argument("--revision", type=int)
    ask = commands.add_parser("ask", help="基于资料回答并给出引用")
    ask.add_argument("query")
    ask.add_argument("--use-provider", required=True, action="store_true")
    commands.add_parser("rebuild-search", help="从当前证据重建全文索引")
    for name, description in (
        ("timeline", "生成可引用的 Markdown 时间线"),
        ("graph", "查询事件关联及其证据"),
    ):
        command = commands.add_parser(name, help=description)
        command.add_argument("event", nargs="?" if name == "timeline" else None)
        command.add_argument("--limit", type=int, default=30)
    return parser


async def _run(args: argparse.Namespace) -> None:
    catalog = Catalog(args.root)
    catalog.initialize()
    command = args.command
    if command in {"import", "replace"}:
        transcribe = (
            whisper_transcriber(args.whisper_model, args.language) if args.whisper_model else None
        )
        async with _model(args.use_provider) as model:
            asset, created = await Archive(catalog, model, transcribe).ingest(
                args.file,
                replace=getattr(args, "asset", None),
                caption=args.caption,
                video_audio_only=args.video_audio_only,
            )
        status = "已导入" if created else "已存在"
        print(f"{status} {_safe(asset.name)} · {asset.id}@{asset.revision}")
    elif command == "search":
        hits = search(
            catalog,
            args.query,
            kind=args.kind,
            day=args.date,
            limit=args.limit,
            graph=not args.no_graph,
            topic=args.topic,
        )
        if not hits:
            print("没有检索到相关资料。")
        for index, hit in enumerate(hits, 1):
            head, *rest = hit.evidence
            marker = " [图谱关联]" if hit.via_graph else ""
            print(f"{index}. {_source(head)}{marker}")
            for item in rest:
                print(f"   {_source(item)}")
    elif command == "show":
        asset = catalog.get(args.asset, args.revision)
        original = catalog.original(asset.sha256, asset.suffix)
        if not original.is_file():
            raise ArchiveError("original_unavailable")
        print(f"原件 {_safe(str(original))}")
        if asset.captured_at:
            print(f"拍摄时间（EXIF）{asset.captured_at}")
        tags = catalog.topics(asset)
        for item in catalog.evidence(asset.id, args.evidence, asset.revision):
            print(f"\n{_source(item)}\n{_safe(item.segment.text)}")
            for topic, quote, evidence_id in tags:
                if evidence_id == item.id:
                    print(f"  主题 · {TOPICS[topic][0]} ← {_safe(quote)}")
    elif command == "ask":
        async with _model(args.use_provider) as model:
            answer, evidence = await Archive(catalog, model).ask(args.query)
        if not answer.statements:
            print("资料不足，无法回答。")
        sources = {item.id: item for item in evidence}
        for statement in answer.statements:
            print(_safe(statement.text))
            for evidence_id in dict.fromkeys(statement.evidence_ids):
                print(f"  · {_source(sources[evidence_id])}")
    elif command == "timeline":
        entries = timeline(catalog, args.event, args.limit)
        print("# 资料时间线")
        for entry in entries:
            print(f"\n- {entry.date} · {_safe(entry.event)}（{_RELATION[entry.kind]}）")
            for item in entry.evidence:
                print(f"  - {_source(item)}")
        if not entries:
            print("\n没有可定位日期的事件。")
    elif command == "graph":
        entries = relationships(catalog, args.event, args.limit)
        for event, kind, value, item in entries:
            print(f"{_safe(event)} · {_RELATION[kind]} · {_safe(value)} ← {_source(item)}")
        if not entries:
            print("没有找到相关关系。")
    elif command == "rebuild-search":
        catalog.rebuild_search()
        print("资料全文索引已重建。")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        asyncio.run(_run(args))
    except (ArchiveError, CoreMemoryError) as error:
        print(f"资料归档失败 [{getattr(error, 'code', str(error))}]", file=sys.stderr)
        return 2
    except ValidationError:
        print("资料归档失败 [provider_configuration]", file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("资料归档失败 [storage_or_io_error]", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
