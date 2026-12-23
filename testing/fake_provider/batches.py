import itertools
import json
from dataclasses import dataclass, field
from types import ModuleType
from typing import Any


@dataclass
class FakeBatches:
    """In-memory batch APIs of OpenAI, Anthropic and Gemini, driven by their real SDKs.

    ``script`` maps a custom_id to an ending other than success: ``error``, ``expired``,
    ``cancelled`` or ``missing`` (no result at all). Results are returned in reverse order.
    """

    script: dict[str, str] = field(default_factory=dict)
    create_status: int = 200
    """Status of the creation request. The batch exists anyway if it is 500 or higher."""
    connect_error: bool = False
    state: str = "running"
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    creations: int = 0
    billed: list[tuple[str, int, int]] = field(default_factory=list)
    """(custom_id, input tokens, output tokens) of every request the provider charges."""
    numbers: "itertools.count[int]" = field(default_factory=lambda: itertools.count(1))

    # ------------------------------------------------------------------ transport
    def transport(self, module: ModuleType, *, aio: bool = False) -> Any:
        def answer(request: Any, body: bytes) -> Any:
            creating = request.method == "POST" and request.url.path.endswith(
                ("/batches", ":batchGenerateContent")
            )
            if creating and self.connect_error:
                raise module.ConnectError("scripted", request=request)
            status, payload = self.reply(request.method, request.url.path, body)
            if creating and self.create_status != 200:  # noqa: PLR2004
                status, payload = self.create_status, {"error": {"type": "scripted"}}
            if isinstance(payload, bytes):
                return module.Response(status, content=payload)
            return module.Response(status, json=payload)

        def handler(request: Any) -> Any:
            return answer(request, request.read())

        async def async_handler(request: Any) -> Any:
            return answer(request, await request.aread())

        return module.MockTransport(async_handler if aio else handler)

    def reply(self, method: str, path: str, body: bytes) -> tuple[int, Any]:
        if path.endswith("/files"):
            name = f"file-{next(self.numbers)}"
            start = body.index(b'{"custom_id"')
            self.files[name] = body[start : body.index(b"\r\n--", start)]
            return 200, {"id": name, "object": "file", "purpose": "batch"}
        if path.endswith("/content"):
            return 200, self.files[path.split("/")[-2]]
        if "/messages/batches" in path:
            return self._anthropic(method, path, body)
        if "batchGenerateContent" in path or any(j.startswith("batches/") for j in self.jobs):
            return self._gemini(method, path, body)
        return self._openai(method, path, body)

    def _new(self, prefix: str, body: dict[str, Any], requests: list[Any]) -> dict[str, Any]:
        job: dict[str, Any] = {
            "id": f"{prefix}{next(self.numbers)}",
            "body": body,
            "requests": requests,
        }
        if self.create_status == 200 or self.create_status >= 500:  # noqa: PLR2004
            self.creations += 1
            self.jobs[job["id"]] = job
        return job

    def _bill(self, custom_id: str) -> tuple[int, int]:
        entry = (custom_id, 20, 7)
        if entry not in self.billed:
            self.billed.append(entry)
        return entry[1], entry[2]

    # --------------------------------------------------------------------- OpenAI
    def _openai(self, method: str, path: str, body: bytes) -> tuple[int, Any]:
        if method == "GET" and path.endswith("/batches"):
            data = [self._openai_job(j) for j in self.jobs.values()]
            return 200, {"object": "list", "data": data, "has_more": False}
        if method == "POST" and path.endswith("/batches"):
            settings = json.loads(body)
            lines = self.files[settings["input_file_id"]].splitlines()
            return 200, self._openai_job(
                self._new("batch_", settings, [json.loads(line) for line in lines])
            )
        if path.endswith("/cancel"):
            self.state = "cancelled"
        job = self.jobs[path.removesuffix("/cancel").rsplit("/", 1)[-1]]
        return 200, self._openai_job(job)

    def _openai_job(self, job: dict[str, Any]) -> dict[str, Any]:
        status = {"running": "in_progress", "done": "completed"}.get(self.state, self.state)
        found: dict[str, Any] = {
            "id": job["id"],
            "object": "batch",
            "endpoint": job["body"]["endpoint"],
            "completion_window": "24h",
            "created_at": 1,
            "input_file_id": job["body"]["input_file_id"],
            "metadata": job["body"].get("metadata"),
            "status": status,
        }
        if status in ("completed", "expired", "cancelled"):
            good, bad = self._openai_results(job)
            self.files[job["id"] + "-out"], self.files[job["id"] + "-err"] = good, bad
            found["output_file_id"] = job["id"] + "-out" if good else None
            found["error_file_id"] = job["id"] + "-err" if bad else None
        return found

    def _openai_results(self, job: dict[str, Any]) -> tuple[bytes, bytes]:
        good, bad = [], []
        for request in reversed(job["requests"]):
            name = request["custom_id"]
            end = self.script.get(name, "ok")
            row: dict[str, Any] = {"id": "r", "custom_id": name, "response": None, "error": None}
            if end == "ok":
                i, o = self._bill(name)
                body = {
                    "id": "c",
                    "object": "chat.completion",
                    "model": request["body"]["model"],
                    "service_tier": "default",
                    "usage": {
                        "prompt_tokens": i,
                        "completion_tokens": o,
                        "total_tokens": i + o,
                        "prompt_tokens_details": {"cached_tokens": 0, "audio_tokens": 0},
                        "completion_tokens_details": {"reasoning_tokens": 0, "audio_tokens": 0},
                    },
                }
                row["response"] = {"status_code": 200, "request_id": "q", "body": body}
                good.append(json.dumps(row))
            elif end == "error":
                error = {"error": {"type": "invalid_request_error", "code": None}}
                row["response"] = {"status_code": 400, "request_id": "q", "body": error}
                bad.append(json.dumps(row))
            elif end != "missing":
                row["error"] = {"code": f"batch_{end}", "message": "not executed"}
                bad.append(json.dumps(row))
        return "\n".join(good).encode(), "\n".join(bad).encode()

    # ------------------------------------------------------------------ Anthropic
    def _anthropic(self, method: str, path: str, body: bytes) -> tuple[int, Any]:
        if method == "POST" and path.endswith("/batches"):
            settings = json.loads(body)
            return 200, self._anthropic_job(self._new("msgbatch_", {}, settings["requests"]))
        if path.endswith("/cancel"):
            self.state = "cancelled"
        parts = path.split("/")
        job = self.jobs[parts[parts.index("batches") + 1]]
        if not path.endswith("/results"):
            return 200, self._anthropic_job(job)
        rows = []
        for request in reversed(job["requests"]):
            name = request["custom_id"]
            end = self.script.get(name, "ok")
            if end == "missing":
                continue
            result: dict[str, Any] = {"type": {"cancelled": "canceled"}.get(end, end)}
            if end == "ok":
                i, o = self._bill(name)
                usage = {
                    "input_tokens": i,
                    "output_tokens": o,
                    "cache_read_input_tokens": 0,
                    "cache_creation_input_tokens": 0,
                    "service_tier": "batch",
                }
                message = {
                    "id": "msg",
                    "type": "message",
                    "role": "assistant",
                    "model": request["params"]["model"],
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": usage,
                }
                result = {"type": "succeeded", "message": message}
            elif end == "error":
                error = {"type": "invalid_request_error", "message": "bad"}
                result = {"type": "errored", "error": {"type": "error", "error": error}}
            rows.append(json.dumps({"custom_id": name, "result": result}))
        return 200, "\n".join(rows).encode()

    def _anthropic_job(self, job: dict[str, Any]) -> dict[str, Any]:
        ended = self.state != "running"
        counts = ("processing", "succeeded", "errored", "canceled", "expired")
        return {
            "id": job["id"],
            "type": "message_batch",
            "processing_status": "ended" if ended else "in_progress",
            "request_counts": dict.fromkeys(counts, 0),
            "created_at": "2026-12-22T00:00:00Z",
            "expires_at": "2026-12-23T00:00:00Z",
            "ended_at": None,
            "archived_at": None,
            "cancel_initiated_at": None,
            "results_url": f"http://fake/v1/messages/batches/{job['id']}/results",
        }

    # --------------------------------------------------------------------- Gemini
    def _gemini(self, method: str, path: str, body: bytes) -> tuple[int, Any]:
        if path.endswith(":batchGenerateContent"):
            settings = json.loads(body)["batch"]
            requests = settings["inputConfig"]["requests"]["requests"]
            settings["model"] = path.rsplit("/", 1)[-1].partition(":")[0]
            return 200, self._gemini_job(self._new("batches/", settings, requests))
        if method == "GET" and path.endswith("/batches"):
            return 200, {"operations": [self._gemini_job(j) for j in self.jobs.values()]}
        if path.endswith(":cancel"):
            self.state = "cancelled"
            return 200, {}
        return 200, self._gemini_job(self.jobs["batches/" + path.rsplit("/", 1)[-1]])

    def _gemini_job(self, job: dict[str, Any]) -> dict[str, Any]:
        state = {"done": "SUCCEEDED"}.get(self.state, self.state.upper())
        metadata = {
            "displayName": job["body"].get("displayName"),
            "state": f"BATCH_STATE_{state}",
            "model": "models/" + job["body"]["model"],
        }
        if state == "SUCCEEDED":
            rows = []
            for request in reversed(job["requests"]):
                name = request["metadata"]["key"]
                end = self.script.get(name, "ok")
                row: dict[str, Any] = {"metadata": request["metadata"]}
                if end == "ok":
                    i, o = self._bill(name)
                    row["response"] = {
                        "modelVersion": job["body"]["model"],
                        "candidates": [
                            {
                                "content": {"role": "model", "parts": [{"text": "ok"}]},
                                "finishReason": "STOP",
                            }
                        ],
                        "usageMetadata": {
                            "promptTokenCount": i,
                            "candidatesTokenCount": o,
                            "totalTokenCount": i + o,
                        },
                    }
                elif end == "missing":
                    continue
                else:
                    row["error"] = {"code": 3, "message": "bad"}
                rows.append(row)
            metadata["output"] = {"inlinedResponses": {"inlinedResponses": rows}}
        return {"name": job["id"], "metadata": metadata}
