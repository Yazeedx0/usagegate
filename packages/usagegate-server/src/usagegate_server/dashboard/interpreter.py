import asyncio
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

from pydantic import ValidationError

from usagegate_server.dashboard.agent import Intent
from usagegate_server.db.management import ManagementError

# Trusted deployment wiring supplies a UsageGate AsyncClient per opted-in tenant.


_IN_FLIGHT = ContextVar("finops", default=False)


class MeteredClient(Protocol):
    def provider(self, provider_id: str) -> Any: ...


@dataclass(frozen=True)
class GuardedInterpreter:
    meter: MeteredClient
    provider_client: Any
    provider: str
    model: str
    timeout: float = 10

    async def interpret(self, question: str) -> Intent:
        if _IN_FLIGHT.get():
            raise ManagementError(409, "Recursive investigation")
        marker = _IN_FLIGHT.set(True)
        try:
            async with asyncio.timeout(self.timeout):
                response = await self.meter.provider(self.provider).chat(
                    self.provider_client,
                    model=self.model,
                    max_tokens=64,
                    tags={"service": "usagegate-finops"},
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                'Classify only. Return JSON {"tool":"summary","arabic":false}. '
                                "Allowed tools: summary, remaining, uncertain, compare, simulate. "
                                "simulate means twice the volume. Match the language. "
                                "No numbers, identifiers, prose, or actions."
                            ),
                        },
                        {"role": "user", "content": question},
                    ],
                )
                return Intent.model_validate_json(response.choices[0].message.content)
        except (ValidationError, TypeError, IndexError, AttributeError) as exc:
            raise ManagementError(422, "Invalid model response") from exc
        except Exception as exc:
            # SDK and compatible provider exceptions may contain secrets or user input.
            raise ManagementError(503, "Metered interpreter unavailable") from exc
        finally:
            _IN_FLIGHT.reset(marker)
