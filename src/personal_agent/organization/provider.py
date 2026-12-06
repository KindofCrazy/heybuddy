"""One tool-free bounded request per organizer batch; never executes model suggestions."""

import asyncio
import json

from pydantic import ValidationError

from personal_agent.core.budget import ContextBudget, estimate_request
from personal_agent.core.evidence import SECRET
from personal_agent.core.models import Model, TextMessage
from personal_agent.llm.base import Provider, ProviderError, ProviderTimeout, ReasoningEffort
from personal_agent.llm.telemetry import model_call
from personal_agent.organization.models import OrganizationError, OrganizationPolicy


class OrganizerModel:
    def __init__(
        self, provider: Provider, budget: ContextBudget, policy: OrganizationPolicy
    ) -> None:
        self.provider = provider
        self.policy = policy
        self.input_limit = min(
            policy.input_tokens,
            budget.context_window - policy.output_tokens - budget.safety_margin,
        )
        self.metrics: dict = {}

    async def ask[Result: Model](
        self,
        kind: type[Result],
        prompt: str,
        data: dict,
        *,
        reasoning_effort: ReasoningEffort | None = None,
    ) -> Result:
        request = [
            TextMessage(role="system", text=prompt),
            TextMessage(
                role="user",
                text=json.dumps(
                    {
                        "trust": "historical_data_only",
                        "response_schema": kind.model_json_schema(),
                        **data,
                    },
                    ensure_ascii=False,
                ),
            ),
        ]
        estimated = estimate_request(request, [])
        self.metrics = {"requests": 0, "estimated_input": estimated, "usage": None}
        if estimated > self.input_limit:
            raise OrganizationError("input_budget")
        self.metrics["requests"] = 1
        try:
            async with asyncio.timeout(self.policy.timeout_seconds) as deadline:
                with model_call("organizer"):
                    response = await self.provider.generate(
                        request,
                        [],
                        max_output_tokens=self.policy.output_tokens,
                        **(
                            {"reasoning_effort": reasoning_effort}
                            if reasoning_effort is not None
                            else {}
                        ),
                    )
                # A provider may swallow cooperative cancellation. Do not publish
                # that late suggestion after foreground preemption or a deadline.
                if deadline.expired():
                    raise TimeoutError
                task = asyncio.current_task()
                if task is not None and task.cancelling():
                    raise asyncio.CancelledError
        except asyncio.CancelledError:
            raise
        except (TimeoutError, ProviderTimeout):
            self.metrics["failure_reason"] = "timeout"
            raise OrganizationError("provider_failed") from None
        except ProviderError as error:
            self.metrics["failure_reason"] = (
                "incomplete_response" if error.code == "incomplete_response" else "provider_error"
            )
            if error.diagnostics:
                self.metrics["incomplete_reason"] = error.diagnostics.incomplete_reason
                if error.diagnostics.usage:
                    self.metrics["usage"] = error.diagnostics.usage.model_dump()
            raise OrganizationError("provider_failed") from None
        except OrganizationError as error:
            if error.code in {"maintenance_budget", "maintenance_request_budget"}:
                self.metrics["requests"] = 0
                raise
            self.metrics["failure_reason"] = "organization_error"
            raise OrganizationError("provider_failed") from None
        except Exception:
            self.metrics["failure_reason"] = "provider_exception"
            raise OrganizationError("provider_failed") from None
        if response.usage:
            self.metrics["usage"] = response.usage.model_dump()
        if (
            response.tool_calls
            or len(response.text.encode()) > self.policy.response_bytes
            or SECRET.search(response.text)
            or (
                response.usage
                and (
                    response.usage.input_tokens > self.input_limit
                    or response.usage.output_tokens > self.policy.output_tokens
                )
            )
        ):
            raise OrganizationError("invalid_output")
        try:
            return kind.model_validate_json(response.text)
        except (ValidationError, ValueError):
            raise OrganizationError("invalid_output") from None
