"""Bounded prefix diagnostics; retain hashes, never prompt text or provider bodies."""

import hashlib
import json
import logging
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal

from personal_agent.core.execution import CURRENT_SCOPE, CURRENT_THREAD
from personal_agent.core.models import Message, TextMessage, ToolDefinition

logger = logging.getLogger(__name__)
CallKind = Literal["main", "routing", "learning", "reflection", "organizer", "compaction", "other"]
CALL_KIND: ContextVar[CallKind] = ContextVar("model_call_kind", default="other")
BLOCK_KINDS = frozenset(
    {
        "agent_core_memory",
        "skill_catalog",
        "thread_working_summary",
        "conversation_summary",
        "temporal_context",
        "proactive_messages",
        "execution_state",
        "background_results",
        "active_thread",
        "character_context",
        "working_context_reference",
        "run_working_summary",
    }
)


@contextmanager
def model_call(kind: CallKind) -> Iterator[None]:
    token = CALL_KIND.set(kind)
    try:
        yield
    finally:
        CALL_KIND.reset(token)


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False).encode()).hexdigest()


class PrefixTelemetry:
    def __init__(self) -> None:
        self.previous: OrderedDict[tuple, list[tuple[str, str]]] = OrderedDict()

    def compare(self, messages: list[Message], tools: list[ToolDefinition], settings: dict) -> dict:
        scope = CURRENT_SCOPE.get()
        key = (
            CALL_KIND.get(),
            (scope.agent_id, scope.conversation_id, scope.source) if scope else None,
            CURRENT_THREAD.get(),
        )
        blocks = [
            ("settings", digest(settings)),
            ("tools", digest([tool.model_dump() for tool in tools])),
        ]
        for message in messages:
            kind = message.role
            if isinstance(message, TextMessage) and message.role == "user":
                try:
                    data = json.loads(message.text)
                except (ValueError, RecursionError):
                    data = None
                if isinstance(data, dict) and isinstance(data.get("kind"), str):
                    if data["kind"] in BLOCK_KINDS:
                        kind = data["kind"]
            blocks.append((kind, digest(message.model_dump())))
        previous = self.previous.pop(key, None)
        self.previous[key] = blocks
        if len(self.previous) > 64:
            self.previous.popitem(last=False)
        if previous is None:
            return {"prefix_comparison": "first_request"}
        for index in range(max(len(previous), len(blocks))):
            before = previous[index] if index < len(previous) else None
            after = blocks[index] if index < len(blocks) else None
            if before != after:
                return {
                    "prefix_comparison": "changed",
                    "first_changed_block": (after or before)[0],
                    "block_index": index,
                    "previous_hash": before[1] if before else None,
                    "current_hash": after[1] if after else None,
                }
        return {"prefix_comparison": "identical"}
