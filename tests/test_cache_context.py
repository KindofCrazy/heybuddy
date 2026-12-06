import json
from types import SimpleNamespace

import pytest

from personal_agent.core.agent import Agent
from personal_agent.core.budget import ContextError
from personal_agent.core.context import ContextBuilder
from personal_agent.core.history import InMemoryHistory
from personal_agent.core.models import (
    AssistantMessage,
    ModelResponse,
    RunResult,
    TextMessage,
    ToolMessage,
    ToolResult,
)
from personal_agent.core.retrieval import RetrievalItem, RetrievalResult
from personal_agent.llm.telemetry import CALL_KIND, PrefixTelemetry
from personal_agent.tools.builtin import create_builtin_registry
from tests.fakes import FakeProvider, add_call


def historical_turn(history, name):
    run_id = history.begin(TextMessage(role="user", text=name))
    history.append(
        run_id,
        AssistantMessage(tool_calls=[add_call(name)], provider_data={"openai": [{"opaque": name}]}),
    )
    history.append(
        run_id,
        ToolMessage(result=ToolResult(call_id=name, name="add_numbers", ok=True, data=5)),
    )
    history.append(run_id, AssistantMessage(text="previous answer"))
    history.finish(run_id, RunResult(status="completed", rounds=2))
    return history.turns[-1]


async def test_dynamic_changes_follow_intact_history_and_precede_whole_current_run():
    history = InMemoryHistory()
    recent = historical_turn(history, "recent")
    older = historical_turn(InMemoryHistory(), "retrieved")
    state = {"kind": "execution_state", "revision": 0}
    clock = {"kind": "temporal_context", "current_time": "first time"}
    retrieval_calls = []

    def retrieve(*args):
        retrieval_calls.append(args)
        return RetrievalResult(
            items=[RetrievalItem(reference={"kind": "historical_run"}, turn=older)]
        )

    context = ContextBuilder(
        "fixed rules",
        history_store=history,
        temporal=lambda: clock.copy(),
        retriever=SimpleNamespace(retrieve=retrieve),
    )
    context.stable_contributors = [
        SimpleNamespace(context=lambda: {"kind": "skill_catalog", "skills": []})
    ]
    context.contributors = [SimpleNamespace(context=lambda: state.copy())]

    class Provider(FakeProvider):
        async def generate(self, *args, **kwargs):
            assert CALL_KIND.get() == "main"
            response = await super().generate(*args, **kwargs)
            state["revision"] += 1
            clock["current_time"] = "next time"
            return response

    provider = Provider(ModelResponse(tool_calls=[add_call("current")]), ModelResponse(text="5"))
    result = await Agent(provider, create_builtin_registry(), context).run("current request")
    assert result.status == "completed"
    assert len(retrieval_calls) == 1
    prefix_size = 2 + len(recent.messages)  # system + catalog + recent complete Run
    assert provider.requests[0][:prefix_size] == provider.requests[1][:prefix_size]
    assert provider.requests[0][2:prefix_size] == recent.messages
    for number, request in enumerate(provider.requests):
        assert json.loads(request[prefix_size].text)["current_time"] == (
            "first time" if number == 0 else "next time"
        )
        assert json.loads(request[prefix_size + 1].text)["revision"] == number
        assert request[prefix_size + 3 : prefix_size + 7] == older.messages
        assert request[prefix_size + 7].text == "current request"
    assert provider.requests[1][-2].tool_calls[0].id == "current"
    assert provider.requests[1][-1].result.call_id == "current"
    assert len(history.turns[-1].messages) == 4  # no injected data in Journal
    telemetry = PrefixTelemetry()
    telemetry.compare(provider.requests[0], [], {})
    change = telemetry.compare(provider.requests[1], [], {})
    assert change["first_changed_block"] == "temporal_context"
    assert change["block_index"] == prefix_size + 2  # settings/tools precede messages


def test_direct_build_keeps_complete_historical_tool_exchange_before_dynamic_context():
    history = InMemoryHistory()
    old = historical_turn(history, "old")
    context = ContextBuilder(history_store=history, temporal=lambda: {"kind": "temporal_context"})
    request = context.for_request(context.build("new input"))
    assert request[1:5] == old.messages
    assert json.loads(request[5].text)["kind"] == "temporal_context"
    assert request[6].text == "new input"


@pytest.mark.parametrize("attribute", ["stable_contributors", "contributors"])
def test_both_contributor_locations_enforce_existing_size_limit(attribute):
    context = ContextBuilder()
    setattr(context, attribute, [SimpleNamespace(context=lambda: {"body": "x" * 32769})])
    with pytest.raises(ContextError, match="Extension context exceeds budget"):
        context.for_request(context.build("hello"))
