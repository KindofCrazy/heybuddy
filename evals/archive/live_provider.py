"""Explicit course evaluation access to the configured DeepSeek account."""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from openai import AsyncOpenAI
from pydantic import ValidationError

from personal_agent.archive.cognition import OUTPUT_TOKENS, ArchiveModel, RequestImage
from personal_agent.archive.models import ArchiveError
from personal_agent.config import load_settings
from personal_agent.evaluation.heybuddy_bench.experiment import SessionBudget, write_json
from personal_agent.evaluation.runner import EvaluationLimit
from personal_agent.file_lock import FileLock
from personal_agent.llm.base import ProviderError
from personal_agent.llm.openai_provider import OpenAIProvider
from personal_agent.memory.privacy import require_private_directory

MODEL = "deepseek-flash"
PROTOCOL = {
    # High-traffic, uncached CNY rates, checked 2026-12-09.
    "input_price_cny": 2.0,
    "output_price_cny": 8.0,
    "max_cost_cny": 2.0,
    "max_tokens": 500_000,
    "max_requests": 72,
    "model": MODEL,
}


class MeasuredProvider:
    def __init__(self, provider: OpenAIProvider, budget: SessionBudget):
        self.provider = provider
        self.budget = budget

    async def generate(self, messages, tools, *, max_output_tokens=None, reasoning_effort=None):
        self.budget.reserve(messages, tools, max_output_tokens)
        try:
            result = await self.provider.generate(
                messages,
                tools,
                max_output_tokens=max_output_tokens,
                reasoning_effort=reasoning_effort or "none",
            )
        except ProviderError as error:
            usage = error.diagnostics.usage if error.diagnostics else None
            self.budget.observe(usage)
            write_json(
                self.budget.path.parent / "last-api-error.json",
                {
                    "request": self.budget.requests,
                    "code": error.code,
                    "http": error.status_code,
                    "usage_known": usage is not None,
                },
            )
            raise
        self.budget.observe(result.usage)
        if result.usage is None:
            raise EvaluationLimit("course_usage_unknown")
        return result


@asynccontextmanager
async def open_live(
    root: Path, config_dir: Path
) -> AsyncIterator[tuple[ArchiveModel, SessionBudget]]:
    """Reuse the host's runtime config loader, and only send to the pinned official endpoint."""
    try:
        settings = load_settings(config_dir / ".env")
    except (OSError, ValidationError):
        raise ArchiveError("course_live_config_unavailable") from None
    endpoint = urlsplit(str(settings.base_url)) if settings.base_url else None
    if (
        endpoint is None
        or endpoint.scheme != "https"
        or endpoint.netloc != "api.deepseek.com"
        or endpoint.path.rstrip("/") not in {"", "/v1"}
        or endpoint.query
        or endpoint.fragment
    ):
        raise ArchiveError("course_live_requires_official_deepseek_config")

    require_private_directory(root)
    await asyncio.to_thread(root.mkdir, exist_ok=True, parents=True)
    protocol_hash = hashlib.sha256(json.dumps(PROTOCOL, sort_keys=True).encode()).hexdigest()
    with FileLock(root / "live.lock"):
        budget = SessionBudget(root / "ledger.json", PROTOCOL, protocol_hash)
        images = RequestImage()
        policy = settings.context_budget()
        async with AsyncOpenAI(
            api_key=settings.api_key.get_secret_value(),
            base_url=str(settings.base_url),
            timeout=30,
            max_retries=0,
        ) as client:
            provider = OpenAIProvider(client, MODEL, images, json_mode=True)
            yield (
                ArchiveModel(
                    MeasuredProvider(provider, budget),
                    images,
                    policy.context_window - policy.safety_margin - OUTPUT_TOKENS,
                    35,
                    MODEL,
                ),
                budget,
            )
