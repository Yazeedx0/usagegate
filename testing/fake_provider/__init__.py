import asyncio
import json
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any, Final

# A scriptable, wire-compatible fake of the OpenAI (chat, responses, embeddings), Anthropic
# (messages) and Gemini (generateContent, streamGenerateContent) HTTP APIs, with an
# authoritative billing log. It serves the real provider SDKs in
# process (httpx / httpx2 MockTransport) or over HTTP (``asgi``). No content is generated
# beyond a fixed placeholder, and the billing model is deliberately pessimistic: a cut stream
# is billed in full (X5 is unverified) and a scripted ``bill=True`` failure bills the request.

PLACEHOLDER: Final = "ok"


@dataclass(frozen=True, slots=True, kw_only=True)
class Step:
    """How the fake answers one request (scripts are consumed in order; default: success)."""

    status: int = 200
    headers: dict[str, str] = field(default_factory=dict)
    error_type: str | None = None
    connect_error: bool = False
    """Fail before any byte is sent (httpx ConnectError): the provider sees nothing."""
    cut_after: int | None = None
    """Stream: events delivered before the connection drops; non-stream: drop the body."""
    omit_usage: bool = False
    output_tokens: int = 5
    bill: bool | None = None
    """Bill this request even though it failed (bill-then-fail), or override a success."""
    delay: float = 0.0
    service_tier: str | None = "default"
    """OpenAI-protocol ``service_tier`` in the response body; ``None`` omits the field."""
    tool_calls: tuple[tuple[str, str], ...] = ()
    """OpenAI protocol: (name, JSON arguments) of the tools the model asks for, instead of text."""


@dataclass(frozen=True, slots=True)
class Billed:
    number: int
    protocol: str
    status: int
    input_tokens: int
    output_tokens: int
    billed: bool


@dataclass(frozen=True, slots=True)
class Seen:
    number: int
    method: str
    path: str
    headers: dict[str, str]
    """Values of x-stainless-* / x-goog-* headers only (never credentials)."""
    header_names: frozenset[str]
    at: float


@dataclass(slots=True)
class _Reply:
    status: int
    headers: dict[str, str]
    chunks: list[bytes]
    cut_after: int | None
    delay: float = 0.0


def _protocol(path: str) -> str:
    if path.endswith("/chat/completions"):
        return "openai.chat"
    if path.endswith("/responses"):
        return "openai.responses"
    if path.endswith("/embeddings"):
        return "openai.embeddings"
    if path.endswith("/messages"):
        return "anthropic.messages"
    if ":generateContent" in path or ":streamGenerateContent" in path:
        return "gemini.generate"
    return "unknown"


def _sse(event: dict[str, Any], name: str | None = None) -> bytes:
    prefix = f"event: {name}\n" if name else ""
    return (prefix + "data: " + json.dumps(event) + "\n\n").encode()


class FakeProvider:
    """Thread-safe scripted provider. ``script`` steps are consumed one per request."""

    def __init__(self, script: Iterable[Step] = (), *, default: Step | None = None) -> None:
        self._lock = threading.Lock()
        self._script: deque[Step] = deque(script)
        self.default = default or Step()
        self.billing: list[Billed] = []
        self.seen: list[Seen] = []

    def push(self, *steps: Step) -> None:
        with self._lock:
            self._script.extend(steps)

    def _next(self, method: str, path: str, headers: dict[str, str]) -> tuple[int, Step]:
        with self._lock:
            step = self._script.popleft() if self._script else self.default
            number = len(self.seen) + 1
            kept = {k: v for k, v in headers.items() if k.startswith(("x-stainless", "x-goog"))}
            names = frozenset(k.lower() for k in headers)
            self.seen.append(Seen(number, method, path, kept, names, time.monotonic()))
            return number, step

    # ------------------------------------------------------------------ responses
    def reply(self, method: str, path: str, headers: dict[str, str], body: bytes) -> _Reply | None:
        """The scripted reply, or ``None`` for a connect error (nothing reached the provider)."""
        number, step = self._next(method, path, headers)
        if step.connect_error:
            with self._lock:
                self.seen.pop()
            return None
        protocol = _protocol(path)
        request = json.loads(body or b"{}")
        input_tokens = max(1, len(body) // 4)
        cap = (
            request.get("max_tokens")
            or request.get("max_completion_tokens")
            or (request.get("generationConfig", {}).get("maxOutputTokens"))
        )
        output_tokens = min(step.output_tokens, cap) if isinstance(cap, int) else step.output_tokens
        stream = bool(request.get("stream")) or ":streamGenerateContent" in path
        if step.status >= 400:  # noqa: PLR2004
            billed = bool(step.bill)
            self._bill(number, protocol, step.status, input_tokens, output_tokens, billed)
            return _Reply(
                step.status,
                {"content-type": "application/json", **step.headers},
                [json.dumps(self._error(protocol, step)).encode()],
                None,
                step.delay,
            )
        billed = step.bill is not False
        self._bill(number, protocol, step.status, input_tokens, output_tokens, billed)
        tail = path.rsplit("/models/", maxsplit=1)[-1]
        model = request.get("model") or tail.split(":", maxsplit=1)[0]
        builder = getattr(self, "_" + protocol.replace(".", "_"))
        chunks: list[bytes] = builder(model, input_tokens, output_tokens, stream, step)
        content_type = "text/event-stream" if stream else "application/json"
        return _Reply(
            step.status,
            {"content-type": content_type, "x-request-id": f"req_{number}", **step.headers},
            chunks,
            step.cut_after,
            step.delay,
        )

    def _bill(self, number: int, protocol: str, status: int, i: int, o: int, billed: bool) -> None:
        with self._lock:
            self.billing.append(Billed(number, protocol, status, i, o, billed))

    @staticmethod
    def _error(protocol: str, step: Step) -> dict[str, Any]:
        kind = step.error_type or ("rate_limit_error" if step.status == 429 else "api_error")  # noqa: PLR2004
        if protocol.startswith("anthropic"):
            return {"type": "error", "error": {"type": kind, "message": "scripted"}}
        if protocol.startswith("gemini"):
            return {"error": {"code": step.status, "message": "scripted", "status": kind}}
        return {"error": {"message": "scripted", "type": kind, "code": None}}

    def _openai_chat(self, model: str, i: int, o: int, stream: bool, step: Step) -> list[bytes]:
        usage = None if step.omit_usage else {
            "prompt_tokens": i, "completion_tokens": o, "total_tokens": i + o,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": 0},
        }  # fmt: skip
        base: dict[str, Any] = {"id": "chatcmpl-fake", "created": 0, "model": model}
        if step.service_tier is not None:
            base["service_tier"] = step.service_tier
        message: dict[str, Any] = {"role": "assistant", "content": PLACEHOLDER}
        finish = "stop"
        if step.tool_calls:
            finish = "tool_calls"
            message = {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "index": n,
                        "id": f"call_{n}",
                        "type": "function",
                        "function": {"name": name, "arguments": arguments},
                    }
                    for n, (name, arguments) in enumerate(step.tool_calls)
                ],
            }
        if not stream:
            body = {
                **base,
                "object": "chat.completion",
                "choices": [{"index": 0, "message": message, "finish_reason": finish}],
                "usage": usage,
            }
            return [json.dumps(body).encode()]
        chunk = {**base, "object": "chat.completion.chunk"}
        events = [
            {**chunk, "choices": [{"index": 0, "delta": message}], "usage": None}
            for _ in range(1 if step.tool_calls else max(o, 1))
        ]
        events.append(
            {
                **chunk,
                "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                "usage": None,
            }
        )
        if usage is not None:
            events.append({**chunk, "choices": [], "usage": usage})
        return [_sse(e) for e in events] + [b"data: [DONE]\n\n"]

    def _openai_responses(
        self, model: str, i: int, o: int, stream: bool, step: Step
    ) -> list[bytes]:
        usage = None if step.omit_usage else {
            "input_tokens": i, "output_tokens": o, "total_tokens": i + o,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 0},
        }  # fmt: skip
        response = {
            "id": "resp_fake", "object": "response", "created_at": 0, "model": model,
            "status": "completed", "output": [{
                "type": "message", "id": "msg_fake", "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": PLACEHOLDER, "annotations": []}],
            }],
            "parallel_tool_calls": True, "tool_choice": "auto", "tools": [], "usage": usage,
        }  # fmt: skip
        if step.service_tier is not None:
            response["service_tier"] = step.service_tier
        if not stream:
            return [json.dumps(response).encode()]
        events = [
            {"type": "response.created", "sequence_number": 0,
             "response": {**response, "status": "in_progress", "usage": None}},
        ]  # fmt: skip
        events.extend(
            {
                "type": "response.output_text.delta", "sequence_number": n + 1,
                "item_id": "msg_fake", "output_index": 0, "content_index": 0,
                "delta": PLACEHOLDER, "logprobs": [],
            }
            for n in range(max(o, 1))
        )  # fmt: skip
        events.append(
            {"type": "response.completed", "sequence_number": len(events), "response": response}
        )
        return [_sse(e, str(e["type"])) for e in events]

    def _openai_embeddings(
        self, model: str, i: int, o: int, stream: bool, step: Step
    ) -> list[bytes]:
        del o, stream
        body = {
            "object": "list", "model": model,
            "data": [{"object": "embedding", "index": 0, "embedding": [0.0, 1.0]}],
            "usage": None if step.omit_usage else {"prompt_tokens": i, "total_tokens": i},
        }  # fmt: skip
        return [json.dumps(body).encode()]

    def _anthropic_messages(
        self, model: str, i: int, o: int, stream: bool, step: Step
    ) -> list[bytes]:
        usage = {"input_tokens": i, "output_tokens": o}
        message = {
            "id": "msg_fake", "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": PLACEHOLDER}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": None if step.omit_usage else usage,
        }  # fmt: skip
        if not stream:
            return [json.dumps(message).encode()]
        start = {**message, "content": [], "stop_reason": None,
                 "usage": {"input_tokens": i, "output_tokens": 1}}  # fmt: skip
        events: list[tuple[str, dict[str, Any]]] = [
            ("message_start", {"type": "message_start", "message": start}),
            ("content_block_start", {"type": "content_block_start", "index": 0,
                                     "content_block": {"type": "text", "text": ""}}),
        ]  # fmt: skip
        delta = {
            "type": "content_block_delta", "index": 0,
            "delta": {"type": "text_delta", "text": PLACEHOLDER},
        }  # fmt: skip
        events.extend(("content_block_delta", delta) for _ in range(max(o, 1)))
        events.append(("content_block_stop", {"type": "content_block_stop", "index": 0}))
        delta_usage = {} if step.omit_usage else {"output_tokens": o}
        events.append(("message_delta", {
            "type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": delta_usage,
        }))  # fmt: skip
        events.append(("message_stop", {"type": "message_stop"}))
        return [_sse(body, name) for name, body in events]

    def _gemini_generate(self, model: str, i: int, o: int, stream: bool, step: Step) -> list[bytes]:
        def chunk(text: str, final: bool, seen: int) -> dict[str, Any]:
            candidate: dict[str, Any] = {"content": {"parts": [{"text": text}], "role": "model"},
                                         "index": 0}  # fmt: skip
            if final:
                candidate["finishReason"] = "STOP"
            body: dict[str, Any] = {"candidates": [candidate], "modelVersion": model,
                                    "responseId": "resp_fake"}  # fmt: skip
            if not step.omit_usage:
                body["usageMetadata"] = {
                    "promptTokenCount": i, "candidatesTokenCount": seen,
                    "totalTokenCount": i + seen,
                }  # fmt: skip
            return body

        if not stream:
            return [json.dumps(chunk(PLACEHOLDER, final=True, seen=o)).encode()]
        count = max(o, 1)
        return [
            ("data: " + json.dumps(chunk(PLACEHOLDER, n == count - 1, n + 1)) + "\r\n\r\n").encode()
            for n in range(count)
        ]

    # ------------------------------------------------------------------ transports
    def transport(self, module: ModuleType) -> Any:
        """A sync MockTransport for ``httpx`` or ``httpx2`` (``module``)."""

        def handler(request: Any) -> Any:
            reply = self.reply(
                request.method, request.url.path, dict(request.headers), request.read()
            )
            if reply is None:
                raise module.ConnectError("scripted connect failure", request=request)
            if reply.delay:
                time.sleep(reply.delay)
            return module.Response(
                reply.status, headers=reply.headers, stream=_body(module, reply, request, aio=False)
            )

        return module.MockTransport(handler)

    def async_transport(self, module: ModuleType) -> Any:
        async def handler(request: Any) -> Any:
            body = await request.aread()
            reply = self.reply(request.method, request.url.path, dict(request.headers), body)
            if reply is None:
                raise module.ConnectError("scripted connect failure", request=request)
            if reply.delay:
                await asyncio.sleep(reply.delay)
            return module.Response(
                reply.status, headers=reply.headers, stream=_body(module, reply, request, aio=True)
            )

        return module.MockTransport(handler)

    async def asgi(self, scope: dict[str, Any], receive: Callable[[], Any], send: Any) -> None:
        """Minimal ASGI app (serve with uvicorn for over-the-network tests and benchmarks)."""
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        headers = {k.decode(): v.decode() for k, v in scope["headers"]}
        reply = self.reply(scope["method"], scope["path"], headers, body)
        if reply is None:  # a server cannot refuse a connection it accepted: drop it
            return
        if reply.delay:
            await asyncio.sleep(reply.delay)
        await send({
            "type": "http.response.start", "status": reply.status,
            "headers": [(k.encode(), v.encode()) for k, v in reply.headers.items()],
        })  # fmt: skip
        for n, piece in enumerate(reply.chunks):
            if reply.cut_after is not None and n >= reply.cut_after:
                return  # drop the connection mid-body
            await send({"type": "http.response.body", "body": piece, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})


_BODY_CLASSES: dict[tuple[str, bool], type] = {}


def _body(module: ModuleType, reply: _Reply, request: Any, *, aio: bool) -> Any:
    """A response stream subclassing the module's own byte-stream base (httpx asserts it)."""
    key = (module.__name__, aio)
    cls = _BODY_CLASSES.get(key)
    if cls is None:
        if aio:

            async def iterate(self: Any) -> AsyncIterator[bytes]:
                for n, piece in enumerate(self.reply.chunks):
                    if self.reply.cut_after is not None and n >= self.reply.cut_after:
                        raise self.module.ReadError("scripted cut", request=self.request)
                    yield piece

            cls = type("FakeAsyncBody", (module.AsyncByteStream,), {"__aiter__": iterate})
        else:

            def it(self: Any) -> Iterator[bytes]:
                for n, piece in enumerate(self.reply.chunks):
                    if self.reply.cut_after is not None and n >= self.reply.cut_after:
                        raise self.module.ReadError("scripted cut", request=self.request)
                    yield piece

            cls = type("FakeSyncBody", (module.SyncByteStream,), {"__iter__": it})
        _BODY_CLASSES[key] = cls
    body = cls()
    body.module, body.reply, body.request = module, reply, request
    return body
