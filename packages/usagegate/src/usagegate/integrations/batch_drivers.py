import json
from collections.abc import AsyncIterator, Callable, Generator, Iterator, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final, Protocol, TypeVar

from usagegate.errors import UsageError
from usagegate.integrations.bindings import _plain
from usagegate_core.report import label

# How each provider's batch API is driven through its official SDK. A driver only makes requests
# and reads answers; admission and accounting are in usagegate.batches.
#
# Request methods are generators that yield one SDK call at a time as a function without
# arguments. The caller runs it, or awaits its result with an asynchronous SDK client, so both
# clients share one implementation. Only results are read twice, because iteration differs.
#
# Sources (read 2026-12-22):
#   OpenAI     developers.openai.com/api/docs/guides/batch
#   Anthropic  platform.claude.com/docs/en/build-with-claude/batch-processing
#   Gemini     ai.google.dev/gemini-api/docs/batch-api

T = TypeVar("T")
Steps = Generator[Callable[[], Any], Any, T]
Item = tuple[str, Mapping[str, Any]]

KEY: Final = "usagegate_batch"
"""Metadata field with the id of our ticket, which finds a batch whose creation was not answered."""


class BatchStatus(StrEnum):
    RUNNING = "running"
    CANCELLING = "cancelling"
    ENDED = "ended"


@dataclass(frozen=True, slots=True)
class Job:
    id: str
    status: BatchStatus
    raw: Any
    nothing_ran: bool = False
    """The provider refused the whole batch before it processed any request."""


@dataclass(frozen=True, slots=True, kw_only=True)
class ItemResult:
    custom_id: str
    response: Any = None
    """The provider's native response, if the request succeeded."""
    error: Any = None
    error_type: str | None = None
    http_status: int | None = None
    unbilled: bool = False
    """The provider reports an end for which it documents that the request is not charged."""


class BatchDriver(Protocol):
    protocol: str
    apis: tuple[str, ...]

    def upload(self, sdk: Any, key: str, api: str, items: Sequence[Item]) -> Steps[Any]:
        """Free preparation; repeating it has no cost. Its result is passed to ``create``."""
        ...

    def create(
        self, sdk: Any, key: str, api: str, prepared: Any, options: Mapping[str, Any]
    ) -> Steps[Job]:
        """Exactly one request: a batch must never be submitted twice."""
        ...

    def get(self, sdk: Any, batch_id: str) -> Steps[Job]: ...

    def cancel(self, sdk: Any, batch_id: str) -> Steps[Job]: ...

    def find(self, sdk: Any, key: str) -> Steps[str | None]:
        """The id of the batch created for ``key``, or None if the provider cannot tell."""
        ...

    def results(self, sdk: Any, job: Job) -> Iterator[ItemResult]: ...

    def results_async(self, sdk: Any, job: Job) -> AsyncIterator[ItemResult]: ...


def _get(source: object, name: str) -> Any:
    return source.get(name) if isinstance(source, Mapping) else getattr(source, name, None)


# ------------------------------------------------------------------------------ OpenAI
_ENDPOINTS: Final = {
    "chat.completions": "/v1/chat/completions",
    "responses": "/v1/responses",
    "embeddings": "/v1/embeddings",
}
_FIND_LIMIT: Final = 100


class OpenAIBatches:
    protocol = "openai"
    apis: tuple[str, ...] = tuple(_ENDPOINTS)
    # "You will be charged for tokens consumed from any completed requests": requests that did
    # not finish before the batch expired or was cancelled get one of these codes instead.
    unbilled = frozenset({"batch_expired", "batch_cancelled"})

    def upload(self, sdk: Any, key: str, api: str, items: Sequence[Item]) -> Steps[Any]:
        lines = (
            json.dumps(
                {
                    "custom_id": custom_id,
                    "method": "POST",
                    "url": _ENDPOINTS[api],
                    "body": _plain(request),
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            for custom_id, request in items
        )
        content = "\n".join(lines).encode()
        file = yield lambda: sdk.files.create(file=(f"{key}.jsonl", content), purpose="batch")
        return file.id

    def create(
        self, sdk: Any, key: str, api: str, prepared: Any, options: Mapping[str, Any]
    ) -> Steps[Job]:
        settings = {"completion_window": "24h", **options}
        metadata = {**(settings.pop("metadata", None) or {}), KEY: key}
        once = sdk.with_options(max_retries=0)
        batch = yield lambda: once.batches.create(
            input_file_id=prepared, endpoint=_ENDPOINTS[api], metadata=metadata, **settings
        )
        return self._job(batch)

    def get(self, sdk: Any, batch_id: str) -> Steps[Job]:
        return self._job((yield lambda: sdk.batches.retrieve(batch_id)))

    def cancel(self, sdk: Any, batch_id: str) -> Steps[Job]:
        return self._job((yield lambda: sdk.batches.cancel(batch_id)))

    def find(self, sdk: Any, key: str) -> Steps[str | None]:
        page = yield lambda: sdk.batches.list(limit=_FIND_LIMIT)
        for batch in page.data:
            if (batch.metadata or {}).get(KEY) == key:
                return str(batch.id)
        return None

    @staticmethod
    def _job(batch: Any) -> Job:
        ended = batch.status in ("completed", "failed", "expired", "cancelled")
        status = BatchStatus.ENDED if ended else BatchStatus.RUNNING
        if batch.status == "cancelling":
            status = BatchStatus.CANCELLING
        # "failed" means that the input file did not pass validation.
        refused = batch.status == "failed" and not (batch.output_file_id or batch.error_file_id)
        return Job(batch.id, status, batch, nothing_ran=refused)

    def _read(self, line: str) -> ItemResult:
        row = json.loads(line)
        response, error = row.get("response"), row.get("error")
        status = response.get("status_code") if response else None
        body = response.get("body") if response else None
        if status == 200 and not error:  # noqa: PLR2004
            return ItemResult(custom_id=row["custom_id"], response=body, http_status=status)
        found = error or (body.get("error") if isinstance(body, Mapping) else None) or {}
        code = found.get("code") or found.get("type")
        return ItemResult(
            custom_id=row["custom_id"],
            error=found,
            error_type=label(code),
            http_status=status,
            unbilled=response is None and code in self.unbilled,
        )

    @staticmethod
    def _files(job: Job) -> list[str]:
        return [f for f in (job.raw.output_file_id, job.raw.error_file_id) if f]

    def results(self, sdk: Any, job: Job) -> Iterator[ItemResult]:
        for file_id in self._files(job):
            with sdk.files.with_streaming_response.content(file_id) as content:
                for line in content.iter_lines():
                    if line.strip():
                        yield self._read(line)

    async def results_async(self, sdk: Any, job: Job) -> AsyncIterator[ItemResult]:
        for file_id in self._files(job):
            async with sdk.files.with_streaming_response.content(file_id) as content:
                async for line in content.iter_lines():
                    if line.strip():
                        yield self._read(line)


# --------------------------------------------------------------------------- Anthropic
class AnthropicBatches:
    protocol = "anthropic"
    apis: tuple[str, ...] = ("messages",)
    # "You aren't billed for these requests" is stated for each of these result types.
    unbilled = frozenset({"errored", "canceled", "expired"})

    def upload(self, sdk: Any, key: str, api: str, items: Sequence[Item]) -> Steps[Any]:
        del sdk, key, api
        yield from ()
        return [{"custom_id": custom_id, "params": dict(request)} for custom_id, request in items]

    def create(
        self, sdk: Any, key: str, api: str, prepared: Any, options: Mapping[str, Any]
    ) -> Steps[Job]:
        del key, api
        once = sdk.with_options(max_retries=0)
        batch = yield lambda: once.messages.batches.create(requests=prepared, **options)
        return self._job(batch)

    def get(self, sdk: Any, batch_id: str) -> Steps[Job]:
        return self._job((yield lambda: sdk.messages.batches.retrieve(batch_id)))

    def cancel(self, sdk: Any, batch_id: str) -> Steps[Job]:
        return self._job((yield lambda: sdk.messages.batches.cancel(batch_id)))

    def find(self, sdk: Any, key: str) -> Steps[str | None]:
        """Message Batches carry no metadata, so nothing links one to our ticket."""
        del sdk, key
        yield from ()
        return None

    @staticmethod
    def _job(batch: Any) -> Job:
        status = {"ended": BatchStatus.ENDED, "canceling": BatchStatus.CANCELLING}.get(
            batch.processing_status, BatchStatus.RUNNING
        )
        return Job(batch.id, status, batch)

    def _read(self, row: Any) -> ItemResult:
        result = row.result
        if result.type == "succeeded":
            return ItemResult(custom_id=row.custom_id, response=result.message)
        error = _get(_get(result, "error"), "error")
        kind = _get(error, "type")
        return ItemResult(
            custom_id=row.custom_id,
            error=error,
            error_type=f"{result.type}:{label(kind)}" if kind else str(result.type),
            unbilled=result.type in self.unbilled,
        )

    def results(self, sdk: Any, job: Job) -> Iterator[ItemResult]:
        for row in sdk.messages.batches.results(job.id):
            yield self._read(row)

    async def results_async(self, sdk: Any, job: Job) -> AsyncIterator[ItemResult]:
        async for row in await sdk.messages.batches.results(job.id):
            yield self._read(row)


# ------------------------------------------------------------------------------ Gemini
_GEMINI_ENDED: Final = frozenset(
    {"SUCCEEDED", "PARTIALLY_SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"}
)
_GEMINI_KEY: Final = "key"


class GeminiBatches:
    """Gemini Developer API batches with inline requests (at most 20 MB for the whole batch).

    The documentation does not say whether requests of a failed, cancelled or expired job are
    charged, so requests without a result stay uncertain.
    """

    protocol = "google"
    apis: tuple[str, ...] = ("generate_content",)

    def upload(self, sdk: Any, key: str, api: str, items: Sequence[Item]) -> Steps[Any]:
        del key, api
        yield from ()
        if getattr(getattr(sdk, "batches", None), "vertexai", False) or getattr(
            getattr(sdk, "_api_client", None), "vertexai", False
        ):
            raise UsageError(
                "Vertex AI batches read and write Cloud Storage or BigQuery and are not supported "
                "by submit_batch; use the Gemini Developer API"
            )
        models = {str(request.get("model")) for _, request in items}
        if len(models) != 1:
            raise UsageError("all requests of a Gemini batch need the same model")
        requests = []
        for custom_id, request in items:
            unknown = set(request) - {"model", "contents", "config"}
            if unknown:
                raise UsageError(f"unknown Gemini request fields: {', '.join(sorted(unknown))}")
            requests.append(
                {
                    "contents": request.get("contents"),
                    "config": request.get("config"),
                    "metadata": {_GEMINI_KEY: custom_id},
                }
            )
        return models.pop(), requests

    def create(
        self, sdk: Any, key: str, api: str, prepared: Any, options: Mapping[str, Any]
    ) -> Steps[Job]:
        del api
        model, requests = prepared
        http = {**(options.get("http_options") or {}), "retry_options": {"attempts": 1}}
        config = {**options, "display_name": key, "http_options": http}
        return self._job(
            (yield lambda: sdk.batches.create(model=model, src=requests, config=config))
        )

    def get(self, sdk: Any, batch_id: str) -> Steps[Job]:
        return self._job((yield lambda: sdk.batches.get(name=batch_id)))

    def cancel(self, sdk: Any, batch_id: str) -> Steps[Job]:
        yield lambda: sdk.batches.cancel(name=batch_id)
        return (yield from self.get(sdk, batch_id))

    def find(self, sdk: Any, key: str) -> Steps[str | None]:
        page = yield lambda: sdk.batches.list(config={"page_size": _FIND_LIMIT})
        for batch in page.page:
            if batch.display_name == key:
                return str(batch.name)
        return None

    @staticmethod
    def _job(batch: Any) -> Job:
        state = str(getattr(batch.state, "value", batch.state)).removeprefix("JOB_STATE_")
        status = BatchStatus.ENDED if state in _GEMINI_ENDED else BatchStatus.RUNNING
        if state == "CANCELLING":
            status = BatchStatus.CANCELLING
        return Job(batch.name, status, batch)

    def results(self, sdk: Any, job: Job) -> Iterator[ItemResult]:
        del sdk
        for row in _get(job.raw.dest, "inlined_responses") or ():
            error = row.error
            yield ItemResult(
                custom_id=(row.metadata or {}).get(_GEMINI_KEY, ""),
                response=row.response,
                error=error,
                error_type=None if error is None else f"status_{error.code}",
            )

    async def results_async(self, sdk: Any, job: Job) -> AsyncIterator[ItemResult]:
        for result in self.results(sdk, job):
            yield result


DRIVERS: Final[Mapping[str, BatchDriver]] = {
    "openai": OpenAIBatches(),
    "anthropic": AnthropicBatches(),
    "google": GeminiBatches(),
}
"""By provider, not by protocol: another provider's batch API needs its own verification."""


def run(steps: Steps[T]) -> T:
    try:
        call = next(steps)
        while True:
            try:
                answer = call()
            except BaseException as error:  # noqa: BLE001 - handed to the driver, then raised
                call = steps.throw(error)
            else:
                call = steps.send(answer)
    except StopIteration as done:
        result: T = done.value
        return result


async def run_async(steps: Steps[T]) -> T:
    try:
        call = next(steps)
        while True:
            try:
                answer = await call()
            except BaseException as error:  # noqa: BLE001 - handed to the driver, then raised
                call = steps.throw(error)
            else:
                call = steps.send(answer)
    except StopIteration as done:
        result: T = done.value
        return result
