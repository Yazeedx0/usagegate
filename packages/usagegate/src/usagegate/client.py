import asyncio
import os
import random
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from types import TracebackType
from typing import Any, Final, TypeVar

import httpx

from usagegate.admission import (
    AdmissionClient,
    AdmissionSettings,
    AdmissionUnknown,
    AsyncAdmissionClient,
)
from usagegate.batches import AsyncBatch, Batch, TicketStore, submit, submit_async
from usagegate.bounds import Bound, MeasuredCall, measure, quote
from usagegate.context import current_tags
from usagegate.errors import EnforcementUnavailable, UnboundedRequest, UsageError
from usagegate.integrations.base import (
    AsyncGuardedStream,
    Endpoint,
    GuardedStream,
    open_stream_async,
    open_stream_sync,
    parsed,
    run_async,
    run_sync,
    stream_closer,
    stream_events,
    stream_events_async,
)
from usagegate.integrations.bindings import BINDINGS, Binding, genai_request_profile, resolve
from usagegate.integrations.guard import guard, native_provider
from usagegate.leases import EnforcementStatus
from usagegate.lifecycle import CallState
from usagegate.reservation import AsyncReservation, Reservation
from usagegate.shipping import SpoolRuntime
from usagegate_core.admission import MAX_LEASE_SECONDS, BoundQuality
from usagegate_core.bounds import (
    EnvelopeBound,
    ProfileRegistry,
    UnboundedRequestError,
    bound_measurement,
    builtin_profiles,
    compile_envelope,
)
from usagegate_core.capabilities import Capability, Kind, Level, builtin_capabilities
from usagegate_core.measurement import RequestMeasurement
from usagegate_core.nonbillable import NonBillableRegistry, builtin_registry
from usagegate_core.pricing import builtin_catalog_for
from usagegate_core.pricing.catalog import PriceCatalog
from usagegate_core.pricing.engine import CatalogStack
from usagegate_core.usage import DIMENSIONS

C = TypeVar("C")
DEFAULT_LEASE_SECONDS: Final = 600
MAX_CUSTOMER_ID_LENGTH: Final = 128


class _Base:
    def __init__(
        self,
        *,
        server_url: str,
        api_key: str,
        spool_dir: str | os.PathLike[str],
        tags: Mapping[str, str] | None = None,
        customer: str | None = None,
        strict: bool = False,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
        catalog: PriceCatalog | None = None,
        profiles: ProfileRegistry | None = None,
        non_billable: NonBillableRegistry | None = None,
        admission_timeout: float = 10.0,
        spool_limit_bytes: int = 1 << 30,
        ship: bool = True,
        client_leases: bool = False,
        fail_open: bool = False,
        ephemeral: bool = False,
        trust_batch_results: bool = False,
    ) -> None:
        """``client_leases`` and ``fail_open`` let this process act on the failure policy that
        its budgets configure on the server (FAILURE_SEMANTICS §4); neither has any effect on a
        budget without that policy. ``client_leases`` admits calls from capacity reserved in
        advance. ``fail_open`` dispatches calls *without enforcement* while admission is
        unavailable: UsageGate gives no bound for what they can cost.

        ``ephemeral`` declares that ``spool_dir`` does not survive a restart (serverless, tmpfs).
        The record of a dispatched call can then be lost, so every call whose budgets are not
        all ``fail_open`` is refused.

        ``trust_batch_results`` releases batch requests that the provider reports as cancelled,
        expired or refused, for which its documentation says that nothing is charged. This is the
        provider's statement and not verified by an experiment (ADR-0025), so by default such
        requests stay charged as uncertain.

        ``catalog`` and ``profiles`` replace the server's bound computation for this client. The
        server cannot check bounds from prices that it does not have, so prefer an organization
        catalog on the server. Charges are always computed there.
        """
        if ephemeral and (client_leases or not fail_open):
            raise ValueError("ephemeral needs fail_open=True and excludes client_leases")
        if (client_leases or fail_open) and not ship:
            raise ValueError("client_leases and fail_open need background shipping (ship=True)")
        if not 1 <= lease_seconds <= MAX_LEASE_SECONDS:
            raise ValueError(f"lease_seconds must be in [1, {MAX_LEASE_SECONDS}]")
        if customer is not None and not 0 < len(customer) <= MAX_CUSTOMER_ID_LENGTH:
            raise ValueError("customer must be a non-empty identifier of at most 128 characters")
        self.default_tags = dict(tags or {})
        if customer is not None and self.default_tags.get("customer") not in (None, customer):
            raise ValueError("customer conflicts with the configured customer tag")
        self.customer = customer
        self.strict = strict
        self.lease_seconds = lease_seconds
        self.catalog_override = catalog
        self.prices_locally = catalog is not None or profiles is not None
        """Bounds come from this client's own catalog or profiles. Else the server computes
        them, and a price correction there applies to every client at once."""
        self.profiles = profiles or builtin_profiles()
        self.non_billable = non_billable or builtin_registry()
        self.settings = AdmissionSettings(server_url, api_key, admission_timeout)
        self.runtime = SpoolRuntime(
            Path(spool_dir),
            server_url=server_url,
            api_key=api_key,
            limit=spool_limit_bytes,
            ship=ship,
            client_leases=client_leases,
            fail_open=fail_open,
            ephemeral=ephemeral,
        )
        self.ephemeral = ephemeral
        self.trust_batch_results = trust_batch_results
        self._providers: dict[tuple[str, str], Capability] = {
            (c.provider, c.api): c for c in builtin_capabilities()
        }
        self._stacks: dict[str, CatalogStack] = {}

    # ------------------------------------------------------------------ providers
    def register_provider(
        self,
        provider: str,
        *,
        protocol: str = "openai",
        apis: tuple[str, ...] = ("chat.completions",),
        name: str | None = None,
        base_url: str | None = None,
        self_hosted: bool = False,
        ignored_usage_counters: tuple[str, ...] = (),
    ) -> None:
        """Register a custom endpoint that reproduces a native protocol (this client only).

        Usage is read with the protocol's adapter; bound profiles are the protocol's,
        downgraded to provisional. Prices come from the organization ``catalog`` given to the
        client, or pass ``bound=Bound.manual(...)`` per call. Custom providers are never
        strict-eligible.
        """
        for api in apis:
            if (protocol, api) not in BINDINGS:
                raise ValueError(f"no guarded binding for protocol {protocol}/{api}")
            if (provider, api) in self._providers:
                raise ValueError(f"{provider}/{api} is already registered")
        for api in apis:
            self._providers[(provider, api)] = Capability(
                provider=provider,
                api=api,
                name=name or provider,
                kind=Kind.SELF_HOSTED if self_hosted else Kind.COMPATIBLE,
                protocol=protocol if protocol != provider else "",
                usage=Level.PROVISIONAL,
                streaming=Level.PROVISIONAL,
                dimensions=tuple(d for d in DIMENSIONS if d.startswith(("input.", "output."))),
                pricing=Level.UNSUPPORTED,
                upper_bound=Level.PROVISIONAL,
                strict_eligible=False,
                evidence=("registered at runtime",),
                limitations=("custom registration: no UsageGate verification",),
                verified_on=date.today(),  # noqa: DTZ011 - informational only
                sdk={"openai": "openai", "anthropic": "anthropic"}.get(protocol, "google-genai"),
                sdk_integration=Level.PROVISIONAL,
                retry=Level.PROVISIONAL,
                base_url=base_url,
                ignored_usage_counters=ignored_usage_counters,
            )

    def _require_provider(self, provider: str) -> str:
        if not any(p == provider for p, _ in self._providers):
            raise UsageError(
                f"{provider!r} is not a registered provider; see docs/PROVIDER_MATRIX.md or "
                "call register_provider()"
            )
        return provider

    def capability(self, provider: str, api: str) -> Capability:
        found = self._providers.get((provider, api))
        if found is None:
            raise UsageError(
                f"{provider}/{api} is not a registered provider endpoint; see the provider "
                "matrix or call register_provider()"
            )
        return found

    def supports(self, provider: str, api: str) -> bool:
        return (provider, api) in self._providers

    def capability_protocol(self, provider: str) -> str:
        """The native protocol that ``provider`` speaks: openai, anthropic or google."""
        self._require_provider(provider)
        return next(c.protocol_provider for (p, _), c in self._providers.items() if p == provider)

    def _endpoint(self, provider: str, api: str) -> tuple[Endpoint, Binding]:
        capability = self.capability(provider, api)
        protocol = capability.protocol_provider
        binding = BINDINGS.get((protocol, api))
        if binding is None:
            raise UsageError(f"no guarded call for {provider}/{api}")
        endpoint = Endpoint(
            provider=provider,
            api=api,
            protocol=protocol,
            ignored=frozenset(capability.ignored_usage_counters),
        )
        return endpoint, binding

    def stack(self, provider: str) -> CatalogStack:
        """Builtin prices for ``provider`` plus the organization override, if configured."""
        stack = self._stacks.get(provider)
        if stack is None:
            stack = CatalogStack(builtin_catalog_for(provider), organization=self.catalog_override)
            self._stacks[provider] = stack
        return stack

    def quote(
        self,
        provider: str,
        api: str,
        request: Mapping[str, object],
        *,
        strict: bool | None = None,
    ) -> Bound:
        """What one attempt of ``request`` can cost at most (pure; no I/O).

        This is computed with the prices of this package, or with the client's ``catalog``. If
        the client has no catalog of its own, the server computes the bound again when a call is
        admitted, with the prices that are active there. ``fetch_quote`` asks for that one.
        """
        call = self._measure(provider, api, request, strict=strict)
        bound = quote(
            provider,
            api,
            request,
            stack=self.stack(provider),
            profiles=self.profiles,
            strict=call.strict,
            protocol=self.capability(provider, api).protocol or None,
        )
        return bound if self.prices_locally else replace(bound, measured=call)

    def _measure(
        self, provider: str, api: str, request: Mapping[str, object], *, strict: bool | None
    ) -> MeasuredCall:
        return measure(
            provider,
            api,
            request,
            strict=self.strict if strict is None else strict,
            protocol=self.capability(provider, api).protocol or None,
        )

    def _estimate(self, measurement: RequestMeasurement) -> EnvelopeBound:
        """For calls without enforcement (fail_open) whose prices the server never sent."""
        try:
            envelope = compile_envelope(
                measurement,
                stack=self.stack(measurement.provider),
                profiles=self.profiles,
                at=datetime.now(UTC),
            )
        except UnboundedRequestError as error:
            raise UnboundedRequest(error.reasons) from error
        return bound_measurement(envelope, measurement)

    @staticmethod
    def _quoted(call: MeasuredCall, answer: Mapping[str, Any]) -> Bound:
        return Bound(
            provider=call.provider,
            api=call.api,
            model=call.model,
            hold_nano=int(answer["bound_nano"]),
            quality=BoundQuality(answer["bound_quality"]),
            reasons=tuple(answer["reasons"]),
            requested=call.requested,
            measured=call,
        )

    def enforcement_status(self) -> EnforcementStatus:
        """Leases held and ``fail_open`` activity of this process (for metrics and alerts)."""
        leases = self.runtime.leases
        if leases is None:
            return EnforcementStatus(
                leases=0,
                lease_remaining_nano=0,
                fail_open_active=False,
                unenforced_calls=0,
                unenforced_bound_nano=0,
                unwritten_facts=0,
            )
        return leases.status()

    def _state(
        self,
        bound: Bound | MeasuredCall,
        tags: Mapping[str, str] | None,
        logical_call_id: uuid.UUID | None,
        lease_seconds: int | None,
    ) -> CallState:
        spool = self.runtime.spool  # first: starts this process's runtime (also after a fork)
        return CallState(
            spool=spool,
            leases=self.runtime.leases,
            ephemeral=self.ephemeral,
            bound=bound,
            tags={**self.default_tags, **current_tags(), **(tags or {})},
            lease_seconds=lease_seconds or self.lease_seconds,
            registry=self.non_billable,
            logical_call_id=logical_call_id,
            customer=self.customer,
            reads_reports=lambda: self.runtime.reads_reports,
            estimate=self._estimate,
        )

    def _prepare(
        self,
        provider: str,
        api: str,
        kwargs: dict[str, Any],
        *,
        bound: Bound | None,
        strict: bool | None,
    ) -> tuple[Endpoint, Binding, Bound | MeasuredCall]:
        endpoint, binding = self._endpoint(provider, api)
        binding.refuse(kwargs)
        if bound is not None:
            if (bound.provider, bound.api) != (provider, api):
                raise UsageError("the bound was computed for a different provider endpoint")
            return endpoint, binding, bound
        request = binding.shape(kwargs)
        if self.prices_locally:
            return endpoint, binding, self.quote(provider, api, request, strict=strict)
        return endpoint, binding, self._measure(provider, api, request, strict=strict)


class Client(_Base):
    """Synchronous UsageGate client. Thread-safe; one per process is typical.

    Example::

        ug = usagegate.Client(
            server_url="https://usagegate.internal",
            api_key=os.environ["USAGEGATE_KEY"],
            spool_dir="/var/lib/usagegate/spool",
        )
        reply = ug.openai.chat(openai_client, tags={"team": "search"}, model=..., messages=...)

    The API key needs the ``admit`` and ``ingest`` scopes. ``spool_dir`` must be local
    persistent storage (it holds the durable dispatch intents, FAILURE_SEMANTICS §2.2).
    """

    def __init__(
        self,
        *,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        jitter: Callable[[], float] = random.random,
        **settings: Any,
    ) -> None:
        super().__init__(**settings)
        self._sleep = sleep
        self._jitter = jitter
        self._pid = os.getpid()
        self._admission = AdmissionClient(
            self.settings, http=http, on_answer=self.runtime.server_answered
        )

    @property
    def admission(self) -> AdmissionClient:
        if self._pid != os.getpid():  # forked child: never reuse the parent's connections
            self._pid = os.getpid()
            self._admission = AdmissionClient(self.settings, on_answer=self.runtime.server_answered)
        return self._admission

    def fetch_quote(
        self,
        provider: str,
        api: str,
        request: Mapping[str, object],
        *,
        strict: bool | None = None,
    ) -> Bound:
        """The bound that the server would reserve now for one attempt of ``request``.

        One round trip that reserves nothing. No guarded call needs it."""
        call = self._measure(provider, api, request, strict=strict)
        try:
            answer = self.admission.quote(call.measurements[0])
        except AdmissionUnknown as error:
            raise EnforcementUnavailable("fail_closed", f"no answer for {error}") from None
        return self._quoted(call, answer)

    def reserve(
        self,
        bound: Bound | MeasuredCall,
        *,
        tags: Mapping[str, str] | None = None,
        logical_call_id: uuid.UUID | None = None,
        lease_seconds: int | None = None,
    ) -> Reservation:
        """A reservation for one logical call (core API, any provider or endpoint).

        Use it as ``with ug.reserve(bound) as r:`` and run attempts with ``r.attempts()``.
        """
        return Reservation(
            self._state(bound, tags, logical_call_id, lease_seconds),
            self.admission,
            sleep=self._sleep,
            sample=self._jitter,
        )

    def guard(
        self, client: C, *, provider: str | None = None, tags: Mapping[str, str] | None = None
    ) -> C:
        """A copy of a provider SDK client to hand to a framework: its model calls are admitted
        and accounted for, and endpoints that UsageGate does not meter are refused.

        ``provider`` is needed for an endpoint other than the SDK's own, e.g. ``"groq"``.
        """
        return guard(self, client, provider=provider or native_provider(client), tags=tags)

    def provider(self, provider: str) -> "ProviderCalls":
        """Guarded calls for a registered provider (e.g. ``ug.provider("groq").chat(...)``)."""
        return ProviderCalls(self, self._require_provider(provider))

    @property
    def openai(self) -> "ProviderCalls":
        return ProviderCalls(self, "openai")

    @property
    def anthropic(self) -> "ProviderCalls":
        return ProviderCalls(self, "anthropic")

    @property
    def gemini(self) -> "ProviderCalls":
        return ProviderCalls(self, "google")

    def flush(self, timeout: float = 10.0) -> bool:
        """Block until every recorded fact is shipped (or ``timeout``); True if all shipped."""
        return self.runtime.flush(timeout)

    def close(self, timeout: float = 10.0) -> None:
        self.runtime.close(timeout)
        self._admission.close()

    def __enter__(self) -> "Client":
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        self.close()


class AsyncClient(_Base):
    """Asynchronous UsageGate client with the same financial semantics as :class:`Client`.

    Spool writes are synchronous (bounded fsync) and deliberately not awaited, so a
    cancellation can never interrupt a durable record (SDK_DESIGN §7).
    """

    def __init__(
        self,
        *,
        http: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        **settings: Any,
    ) -> None:
        super().__init__(**settings)
        self._sleep = sleep
        self._jitter = jitter
        self._admission = AsyncAdmissionClient(
            self.settings, http=http, on_answer=self.runtime.server_answered
        )

    async def fetch_quote(
        self,
        provider: str,
        api: str,
        request: Mapping[str, object],
        *,
        strict: bool | None = None,
    ) -> Bound:
        """The bound that the server would reserve now for one attempt of ``request``.

        One round trip that reserves nothing. No guarded call needs it."""
        call = self._measure(provider, api, request, strict=strict)
        try:
            answer = await self._admission.quote(call.measurements[0])
        except AdmissionUnknown as error:
            raise EnforcementUnavailable("fail_closed", f"no answer for {error}") from None
        return self._quoted(call, answer)

    def reserve(
        self,
        bound: Bound | MeasuredCall,
        *,
        tags: Mapping[str, str] | None = None,
        logical_call_id: uuid.UUID | None = None,
        lease_seconds: int | None = None,
    ) -> AsyncReservation:
        return AsyncReservation(
            self._state(bound, tags, logical_call_id, lease_seconds),
            self._admission,
            sleep=self._sleep,
            sample=self._jitter,
        )

    def guard(
        self, client: C, *, provider: str | None = None, tags: Mapping[str, str] | None = None
    ) -> C:
        """A copy of a provider SDK client to hand to a framework: its model calls are admitted
        and accounted for, and endpoints that UsageGate does not meter are refused.

        ``provider`` is needed for an endpoint other than the SDK's own, e.g. ``"groq"``.
        """
        return guard(self, client, provider=provider or native_provider(client), tags=tags)

    def provider(self, provider: str) -> "AsyncProviderCalls":
        return AsyncProviderCalls(self, self._require_provider(provider))

    @property
    def openai(self) -> "AsyncProviderCalls":
        return AsyncProviderCalls(self, "openai")

    @property
    def anthropic(self) -> "AsyncProviderCalls":
        return AsyncProviderCalls(self, "anthropic")

    @property
    def gemini(self) -> "AsyncProviderCalls":
        return AsyncProviderCalls(self, "google")

    async def flush(self, timeout: float = 10.0) -> bool:
        """Wait until recorded facts are shipped; False if facts remain after ``timeout``.

        Runs in a worker thread: waiting never blocks the event loop.
        """
        return await asyncio.to_thread(self.runtime.flush, timeout)

    async def aclose(self, timeout: float = 10.0) -> None:
        """Flush (bounded), stop the shipper and close connections without blocking the loop."""
        await asyncio.to_thread(self.runtime.close, timeout)
        await self._admission.aclose()

    async def __aenter__(self) -> "AsyncClient":
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        await self.aclose()


def _sdk_target(
    binding: Binding, client: object, *, stream: bool, aio: bool, method: str | None = None
) -> Any:
    """The SDK method for one attempt, on a client copy with the SDK's own retries off."""
    if binding.protocol == "google":
        base = client.aio if aio else client  # type: ignore[attr-defined]
        method = binding.method + ("_stream" if stream else "")
        return resolve(base, method)
    disabled = client.with_options(max_retries=0)  # type: ignore[attr-defined]
    return resolve(disabled, method or binding.method)


def _profile(binding: Binding, client: object, kwargs: Mapping[str, Any]) -> tuple[Any, int]:
    profile = binding.profile(client)
    if binding.protocol == "google":
        return genai_request_profile(kwargs.get("config"), profile)
    return profile


class ProviderCalls:
    """Guarded calls for one provider. Arguments after ``client`` are the SDK's own.

    Every method takes ``tags`` (budget selection), ``bound`` (override the computed bound)
    and ``strict`` (override the client default), and returns the SDK's native response.
    """

    def __init__(self, ug: Client, provider: str) -> None:
        self._ug = ug
        self._provider = provider

    def _call(
        self,
        api: str,
        client: object,
        kwargs: dict[str, Any],
        *,
        tags: Mapping[str, str] | None,
        bound: Bound | None,
        strict: bool | None,
        method: str | None = None,
    ) -> Any:
        endpoint, binding, quoted = self._ug._prepare(
            self._provider, api, kwargs, bound=bound, strict=strict
        )
        profile, retries = _profile(binding, client, kwargs)
        target = _sdk_target(binding, client, stream=False, aio=False, method=method)
        return run_sync(
            self._ug.reserve(quoted, tags=tags),
            lambda n: target(**binding.prepare(kwargs, n, stream=False)),
            lambda response: endpoint.adapter().respond(parsed(response)),
            profile=profile,
            max_retries=retries,
        )

    def _stream(
        self,
        api: str,
        client: object,
        kwargs: dict[str, Any],
        *,
        tags: Mapping[str, str] | None,
        bound: Bound | None,
        strict: bool | None,
        method: str | None = None,
    ) -> GuardedStream[Any]:
        endpoint, binding, quoted = self._ug._prepare(
            self._provider, api, kwargs, bound=bound, strict=strict
        )
        if not binding.streams:
            raise UsageError(f"{self._provider}/{api} has no streaming variant")
        profile, retries = _profile(binding, client, kwargs)
        target = _sdk_target(binding, client, stream=True, aio=False, method=method)
        return open_stream_sync(
            self._ug.reserve(quoted, tags=tags),
            lambda n: target(**binding.prepare(kwargs, n, stream=True)),
            endpoint.adapter(),
            profile=profile,
            max_retries=retries,
            iterate=stream_events,
            closer=stream_closer,
        )

    def call(
        self,
        api: str,
        client: object,
        kwargs: dict[str, Any],
        *,
        method: str,
        stream: bool,
        tags: Mapping[str, str] | None,
    ) -> Any:
        """One call for a guarded client (see :func:`usagegate.integrations.guard.guard`)."""
        run = self._stream if stream else self._call
        return run(api, client, kwargs, tags=tags, bound=None, strict=None, method=method)

    def chat(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.chat.completions.create(**kwargs)``, guarded."""
        return self._call("chat.completions", client, kwargs, tags=tags, bound=bound, strict=strict)

    def chat_stream(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> GuardedStream[Any]:
        """Streaming chat completion; sets ``stream_options.include_usage``."""
        return self._stream(
            "chat.completions", client, kwargs, tags=tags, bound=bound, strict=strict
        )

    def responses(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.responses.create(**kwargs)``, guarded."""
        return self._call("responses", client, kwargs, tags=tags, bound=bound, strict=strict)

    def responses_stream(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> GuardedStream[Any]:
        """Streaming Responses API call, guarded."""
        return self._stream("responses", client, kwargs, tags=tags, bound=bound, strict=strict)

    def embeddings(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.embeddings.create(**kwargs)``, guarded."""
        return self._call("embeddings", client, kwargs, tags=tags, bound=bound, strict=strict)

    def messages(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.messages.create(**kwargs)``, guarded (Anthropic and compatibles)."""
        return self._call("messages", client, kwargs, tags=tags, bound=bound, strict=strict)

    def messages_stream(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> GuardedStream[Any]:
        """Streaming Anthropic message, guarded."""
        return self._stream("messages", client, kwargs, tags=tags, bound=bound, strict=strict)

    def generate_content(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.models.generate_content(**kwargs)``, guarded."""
        return self._call("generate_content", client, kwargs, tags=tags, bound=bound, strict=strict)

    def generate_content_stream(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> GuardedStream[Any]:
        """Streaming ``generate_content`` (google-genai), guarded."""
        return self._stream(
            "generate_content", client, kwargs, tags=tags, bound=bound, strict=strict
        )

    def submit_batch(
        self,
        client: object,
        items: Sequence[tuple[str, Mapping[str, Any]]],
        /,
        *,
        api: str | None = None,
        tags: Mapping[str, str] | None = None,
        strict: bool | None = None,
        **options: Any,
    ) -> Batch:
        """Submit many requests as one provider batch (OpenAI, Anthropic, Gemini).

        ``items`` are pairs of a unique ``custom_id`` and the keyword arguments of the single
        call. All of them are reserved before the batch is created, at standard prices, or
        nothing is submitted. Further ``options`` go to the SDK's batch creation call.
        """
        return submit(
            self._ug,
            self._provider,
            client,
            items,
            api=api,
            tags=tags,
            strict=strict,
            options=options,
        )

    def batch(self, client: object, batch_id: str, /) -> Batch:
        """An open batch by its UsageGate id, also after a restart or in another process that
        uses the same ``spool_dir``."""
        store = TicketStore(self._ug.runtime.directory)
        ticket = store.load(batch_id)
        if ticket.provider != self._provider:
            raise UsageError(f"batch {batch_id} belongs to {ticket.provider}")
        return Batch(self._ug, client, ticket, store)

    def batches(self, client: object, /) -> "list[Batch]":
        """Every batch of this provider that is not settled yet, oldest first."""
        store = TicketStore(self._ug.runtime.directory)
        tickets = [store.load(batch_id) for batch_id in store.open_ids()]
        return [Batch(self._ug, client, t, store) for t in tickets if t.provider == self._provider]


class AsyncProviderCalls:
    """Asynchronous guarded calls; same arguments as :class:`ProviderCalls`."""

    def __init__(self, ug: AsyncClient, provider: str) -> None:
        self._ug = ug
        self._provider = provider

    async def _call(
        self,
        api: str,
        client: object,
        kwargs: dict[str, Any],
        *,
        tags: Mapping[str, str] | None,
        bound: Bound | None,
        strict: bool | None,
        method: str | None = None,
    ) -> Any:
        endpoint, binding, quoted = self._ug._prepare(
            self._provider, api, kwargs, bound=bound, strict=strict
        )
        profile, retries = _profile(binding, client, kwargs)
        target = _sdk_target(binding, client, stream=False, aio=True, method=method)
        return await run_async(
            self._ug.reserve(quoted, tags=tags),
            lambda n: target(**binding.prepare(kwargs, n, stream=False)),
            lambda response: endpoint.adapter().respond(response),
            profile=profile,
            max_retries=retries,
        )

    async def _stream(
        self,
        api: str,
        client: object,
        kwargs: dict[str, Any],
        *,
        tags: Mapping[str, str] | None,
        bound: Bound | None,
        strict: bool | None,
        method: str | None = None,
    ) -> AsyncGuardedStream[Any]:
        endpoint, binding, quoted = self._ug._prepare(
            self._provider, api, kwargs, bound=bound, strict=strict
        )
        if not binding.streams:
            raise UsageError(f"{self._provider}/{api} has no streaming variant")
        profile, retries = _profile(binding, client, kwargs)
        target = _sdk_target(binding, client, stream=True, aio=True, method=method)
        return await open_stream_async(
            self._ug.reserve(quoted, tags=tags),
            lambda n: target(**binding.prepare(kwargs, n, stream=True)),
            endpoint.adapter(),
            profile=profile,
            max_retries=retries,
            iterate=stream_events_async,
            closer=_async_closer,
        )

    async def call(
        self,
        api: str,
        client: object,
        kwargs: dict[str, Any],
        *,
        method: str,
        stream: bool,
        tags: Mapping[str, str] | None,
    ) -> Any:
        """One call for a guarded client (see :func:`usagegate.integrations.guard.guard`)."""
        run = self._stream if stream else self._call
        return await run(api, client, kwargs, tags=tags, bound=None, strict=None, method=method)

    async def chat(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.chat.completions.create(**kwargs)``, guarded."""
        return await self._call(
            "chat.completions", client, kwargs, tags=tags, bound=bound, strict=strict
        )

    async def chat_stream(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> AsyncGuardedStream[Any]:
        """Streaming chat completion; sets ``stream_options.include_usage``."""
        return await self._stream(
            "chat.completions", client, kwargs, tags=tags, bound=bound, strict=strict
        )

    async def responses(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.responses.create(**kwargs)``, guarded."""
        return await self._call("responses", client, kwargs, tags=tags, bound=bound, strict=strict)

    async def responses_stream(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> AsyncGuardedStream[Any]:
        """Streaming Responses API call, guarded."""
        return await self._stream(
            "responses", client, kwargs, tags=tags, bound=bound, strict=strict
        )

    async def embeddings(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.embeddings.create(**kwargs)``, guarded."""
        return await self._call("embeddings", client, kwargs, tags=tags, bound=bound, strict=strict)

    async def messages(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.messages.create(**kwargs)``, guarded (Anthropic and compatibles)."""
        return await self._call("messages", client, kwargs, tags=tags, bound=bound, strict=strict)

    async def messages_stream(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> AsyncGuardedStream[Any]:
        """Streaming Anthropic message, guarded."""
        return await self._stream("messages", client, kwargs, tags=tags, bound=bound, strict=strict)

    async def generate_content(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> Any:
        """``client.models.generate_content(**kwargs)``, guarded."""
        return await self._call(
            "generate_content", client, kwargs, tags=tags, bound=bound, strict=strict
        )

    async def generate_content_stream(
        self,
        client: object,
        /,
        *,
        tags: Mapping[str, str] | None = None,
        bound: Bound | None = None,
        strict: bool | None = None,
        **kwargs: Any,
    ) -> AsyncGuardedStream[Any]:
        """Streaming ``generate_content`` (google-genai), guarded."""
        return await self._stream(
            "generate_content", client, kwargs, tags=tags, bound=bound, strict=strict
        )

    async def submit_batch(
        self,
        client: object,
        items: Sequence[tuple[str, Mapping[str, Any]]],
        /,
        *,
        api: str | None = None,
        tags: Mapping[str, str] | None = None,
        strict: bool | None = None,
        **options: Any,
    ) -> AsyncBatch:
        return await submit_async(
            self._ug,
            self._provider,
            self._batch_sdk(client),
            items,
            api=api,
            tags=tags,
            strict=strict,
            options=options,
        )

    def batch(self, client: object, batch_id: str, /) -> AsyncBatch:
        """An open batch by its UsageGate id, also after a restart or in another process that
        uses the same ``spool_dir``."""
        store = TicketStore(self._ug.runtime.directory)
        ticket = store.load(batch_id)
        if ticket.provider != self._provider:
            raise UsageError(f"batch {batch_id} belongs to {ticket.provider}")
        return AsyncBatch(self._ug, self._batch_sdk(client), ticket, store)

    def batches(self, client: object, /) -> "list[AsyncBatch]":
        """Every batch of this provider that is not settled yet, oldest first."""
        store = TicketStore(self._ug.runtime.directory)
        tickets = [store.load(batch_id) for batch_id in store.open_ids()]
        return [
            AsyncBatch(self._ug, self._batch_sdk(client), t, store)
            for t in tickets
            if t.provider == self._provider
        ]

    def _batch_sdk(self, client: Any) -> Any:
        return client.aio if self._provider == "google" else client


def _async_closer(stream: object) -> Any:
    http = getattr(stream, "http_response", None)
    if http is not None:  # the raw response was asked for
        return http.aclose
    return getattr(stream, "close", None) or getattr(stream, "aclose", None)
