import asyncio
import json
import logging

import httpx
import pytest

from personal_agent.core.execution import CURRENT_SCOPE, CURRENT_THREAD, RunScope
from personal_agent.core.models import TextMessage
from personal_agent.llm.base import ProviderError
from personal_agent.llm.openai_provider import OpenAIProvider
from personal_agent.llm.telemetry import CALL_KIND, PrefixTelemetry, model_call
from tests.test_provider import make_client, response_body, text_item


@pytest.mark.parametrize("cached", [None, 0, 60])
@pytest.mark.parametrize("status", ["completed", "incomplete"])
async def test_cached_usage_and_safe_logs_preserve_unknown_zero_and_failure(caplog, cached, status):
    body = response_body([text_item("private response")], status=status)
    body["usage"] = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
    if cached is not None:
        body["usage"]["input_tokens_details"] = {"cached_tokens": cached}
    caplog.set_level(logging.INFO, logger="personal_agent.llm.telemetry")
    async with make_client(lambda _: httpx.Response(200, json=body)) as client:
        provider = OpenAIProvider(client, "test-model")
        with model_call("learning"):
            if status == "completed":
                response = await provider.generate(
                    [TextMessage(role="user", text="private input")], []
                )
                usage = response.usage
            else:
                with pytest.raises(ProviderError) as error:
                    await provider.generate([TextMessage(role="user", text="private input")], [])
                usage = error.value.diagnostics.usage
    assert usage.cached_input_tokens == cached
    metric = json.loads(caplog.records[-1].getMessage().removeprefix("provider_request "))
    assert metric["call_kind"] == "learning"
    assert metric["cached_input_tokens"] == cached
    assert metric["cached_input_ratio"] == (cached / 100 if cached is not None else None)
    assert metric["elapsed_ms"] >= 0
    assert metric["state"] == ("responded" if status == "completed" else "provider_error")
    assert "private" not in caplog.text
    assert CALL_KIND.get() == "other"


@pytest.mark.parametrize("cached", [-1, 101, "private invalid"])
async def test_invalid_cached_usage_stops_with_sanitized_error(cached):
    body = response_body([text_item("private response")])
    body["usage"] = {
        "input_tokens": 100,
        "output_tokens": 10,
        "total_tokens": 110,
        "input_tokens_details": {"cached_tokens": cached},
    }
    async with make_client(lambda _: httpx.Response(200, json=body)) as client:
        with pytest.raises(ProviderError) as error:
            await OpenAIProvider(client, "test-model").generate([], [])
    assert error.value.code == "malformed_response"
    assert "private" not in str(error.value)


def test_prefix_comparison_hashes_content_and_keeps_scope_kind_settings_separate():
    telemetry = PrefixTelemetry()
    original = [TextMessage(role="user", text="private input")]
    changed = [TextMessage(role="user", text="private change")]
    scope_token = CURRENT_SCOPE.set(RunScope("agent", "conversation", "cli"))
    thread_token = CURRENT_THREAD.set("thread-a")
    try:
        assert telemetry.compare(original, [], {})["prefix_comparison"] == "first_request"
        assert telemetry.compare(original, [], {})["prefix_comparison"] == "identical"
        change = telemetry.compare(changed, [], {})
        assert change["first_changed_block"] == "user"
        assert len(change["previous_hash"]) == len(change["current_hash"]) == 64
        assert "private" not in json.dumps(change)
        assert (
            telemetry.compare(changed, [], {"reasoning": "low"})["first_changed_block"]
            == "settings"
        )
        with model_call("organizer"):
            assert telemetry.compare(original, [], {})["prefix_comparison"] == "first_request"
        CURRENT_THREAD.set("thread-b")
        assert telemetry.compare(original, [], {})["prefix_comparison"] == "first_request"
        CURRENT_SCOPE.set(RunScope("agent", "other-conversation", "cli"))
        assert telemetry.compare(original, [], {})["prefix_comparison"] == "first_request"
        for index in range(70):
            CURRENT_THREAD.set(str(index))
            telemetry.compare(original, [], {})
        assert len(telemetry.previous) == 64
        assert "private" not in repr(telemetry.previous)
    finally:
        CURRENT_THREAD.reset(thread_token)
        CURRENT_SCOPE.reset(scope_token)


async def test_call_kind_is_restored_on_cancellation_and_does_not_cross_tasks():
    async def work(kind):
        with model_call(kind):
            await asyncio.sleep(0)
            assert CALL_KIND.get() == kind
            with pytest.raises(asyncio.CancelledError), model_call("compaction"):
                raise asyncio.CancelledError
            assert CALL_KIND.get() == kind

    await asyncio.gather(work("main"), work("routing"))
    assert CALL_KIND.get() == "other"
