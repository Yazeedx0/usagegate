import argparse
import json
import os
import sys
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final

import httpx
from evidence import (
    APIS,
    Evidence,
    Observation,
    Tokens,
    conclude,
    error_type,
    project_ref,
    tokens,
)

from usagegate_core.bounds import (
    UnboundedRequestError,
    builtin_profiles,
    measure_request,
    quote_bound,
)
from usagegate_core.pricing.builtin import builtin_catalog
from usagegate_core.pricing.engine import CatalogStack

# E4 controlled provider experiments X1-X7. X7 runs offline. X1-X6 make
# PAID requests and therefore refuse to run unless the operator explicitly authorizes them:
#
#   USAGEGATE_E4_AUTHORIZED=spend-money-on-isolated-project \
#   USAGEGATE_E4_ISOLATED_PROJECT=<provider project/workspace id that carries no other traffic> \
#   OPENAI_API_KEY=... ANTHROPIC_API_KEY=... GEMINI_API_KEY=... \
#   uv run python packages/usagegate/experiments/e4.py X3 --provider openai --out x3.json
#
# The output is an evidence file; evidence.py says what follows from it. X1, X2 and X5 also need
# the provider's usage report for the isolated project, read at least a day later.

AUTHORIZATION: Final = "spend-money-on-isolated-project"
EXPERIMENTS: Final = ("X1", "X2", "X3", "X4", "X5", "X6", "X7")
# 403 and 422 cannot be provoked on demand with a working key, so they stay unverified.
X1_STATUSES: Final = (400, 401, 404, 413)
SAMPLES: Final = {"X1": 80, "X2": 200, "X3": 24, "X4": 42, "X5": 20, "X6": 20}
CAPS: Final = {"X3": 256, "X5": 1024}
_BURST: Final = 32
_DISCONNECT_AFTER: Final = 5
_NANO: Final = 10**9

STRESS_PROMPT: Final = "Think step by step at length, then answer: how many primes are below 10000?"
# X4: scripts with many tokens per character, and texts so short that framing dominates.
TEXTS: Final = (
    "a",
    "Say ok.",
    "قل نعم من فضلك",
    "请回答好的",
    "\N{WOMAN}\N{ZERO WIDTH JOINER}\N{GIRL}\N{PILE OF POO}",
    "0x7f != {[(;)]} \t\n",
    "e\N{COMBINING ACUTE ACCENT}\N{COMBINING CEDILLA}" * 4,
)


class NotAuthorized(SystemExit):
    pass


@dataclass(frozen=True, slots=True, kw_only=True)
class Case:
    """One request, independent of the provider."""

    texts: tuple[str, ...] = ("Say ok.",)
    """An odd number of turns, the user's first."""
    tools: int = 0
    cap: int = 64
    stream: bool = False
    provoke: int | None = None


@dataclass(frozen=True)
class Probe:
    """One provider's raw HTTP request, so that no SDK retries or rewrites it."""

    url: Callable[[str, bool], str]
    headers: Callable[[str], dict[str, str]]
    body: Callable[[str, Case], dict[str, Any]]
    key_env: str
    model: str


def _turns(case: Case, assistant: str) -> list[tuple[str, str]]:
    return [("user" if i % 2 == 0 else assistant, text) for i, text in enumerate(case.texts)]


def _tools(case: Case, schema: str) -> list[dict[str, Any]]:
    return [
        {
            "name": f"lookup_{i}",
            "description": "Look up a value.",
            schema: {"type": "object", "properties": {"key": {"type": "string"}}},
        }
        for i in range(case.tools)
    ]


def _openai(model: str, case: Case) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": r, "content": t} for r, t in _turns(case, "assistant")],
        "max_completion_tokens": case.cap,
        "stream": case.stream,
    }
    if case.stream:
        body["stream_options"] = {"include_usage": True}
    if case.tools:
        body["tools"] = [{"type": "function", "function": f} for f in _tools(case, "parameters")]
    return body


def _anthropic(model: str, case: Case) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": model,
        "messages": [{"role": r, "content": t} for r, t in _turns(case, "assistant")],
        "max_tokens": case.cap,
        "stream": case.stream,
    }
    if case.tools:
        body["tools"] = _tools(case, "input_schema")
    return body


def _google(_model: str, case: Case) -> dict[str, Any]:
    body: dict[str, Any] = {
        "contents": [{"role": r, "parts": [{"text": t}]} for r, t in _turns(case, "model")],
        "generationConfig": {"maxOutputTokens": case.cap},
    }
    if case.tools:
        body["tools"] = [{"functionDeclarations": _tools(case, "parameters")}]
    return body


def _google_url(model: str, stream: bool) -> str:  # noqa: FBT001 - Probe.url
    method = "streamGenerateContent?alt=sse" if stream else "generateContent"
    return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:{method}"


PROBES: Final = {
    "openai": Probe(
        url=lambda _model, _stream: "https://api.openai.com/v1/chat/completions",
        headers=lambda key: {"Authorization": f"Bearer {key}"},
        body=_openai,
        key_env="OPENAI_API_KEY",
        model="gpt-5.4-mini",
    ),
    "anthropic": Probe(
        url=lambda _model, _stream: "https://api.anthropic.com/v1/messages",
        headers=lambda key: {"x-api-key": key, "anthropic-version": "2023-06-01"},
        body=_anthropic,
        key_env="ANTHROPIC_API_KEY",
        model="claude-haiku-5-5",
    ),
    "google": Probe(
        url=_google_url,
        headers=lambda key: {"x-goog-api-key": key},
        body=_google,
        key_env="GEMINI_API_KEY",
        model="gemini-3.8-flash",
    ),
}


def cases(experiment: str, n: int, cap: int) -> list[Case]:
    if experiment == "X1":
        return [Case(cap=cap, provoke=X1_STATUSES[i % len(X1_STATUSES)]) for i in range(n)]
    if experiment == "X4":
        return [
            Case(
                texts=tuple(TEXTS[(i + k) % len(TEXTS)] for k in range(1 + 2 * (i % 3))),
                tools=i % 4 // 2 * (1 + i % 2),
                cap=cap,
            )
            for i in range(n)
        ]
    prompt = STRESS_PROMPT if experiment in {"X3", "X5"} else "Say ok."
    return [Case(texts=(prompt,), cap=cap, stream=experiment in {"X5", "X6"})] * n


# --------------------------------------------------------------------------- limits


def _require_authorization() -> str:
    if os.environ.get("USAGEGATE_E4_AUTHORIZED") != AUTHORIZATION:
        raise NotAuthorized(
            "E4 X1-X6 send paid requests. Set USAGEGATE_E4_AUTHORIZED="
            f"{AUTHORIZATION} and USAGEGATE_E4_ISOLATED_PROJECT to proceed."
        )
    project = os.environ.get("USAGEGATE_E4_ISOLATED_PROJECT", "").strip()
    if not project:
        raise NotAuthorized("USAGEGATE_E4_ISOLATED_PROJECT is required (billing isolation)")
    return project


def _as_sdk_request(provider: str, model: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """The same request as SDK arguments, which is what the bound engine reads."""
    if provider != "google":
        return dict(body)
    config = {"max_output_tokens": body["generationConfig"]["maxOutputTokens"]}
    if "tools" in body:
        config["tools"] = body["tools"]
    return {"model": model, "contents": body["contents"], "config": config}


def _require_affordable(provider: str, model: str, planned: list[Case], max_nano: int) -> None:
    """Refuse the run if its requests could cost more than the operator allowed.

    The output cap is assumed to hold. X3 tests exactly that, so a run stops at the first
    response that exceeds its cap.
    """
    stack = CatalogStack(builtin_catalog())
    total = 0
    for case in planned:
        request = _as_sdk_request(provider, model, PROBES[provider].body(model, case))
        try:
            quote = quote_bound(
                request,
                provider=provider,
                api=APIS[provider],
                stack=stack,
                profiles=builtin_profiles(),
                at=datetime.now(UTC),
                strict=False,
            )
        except UnboundedRequestError as error:
            raise NotAuthorized(f"the cost of {model} is unknown: {error}") from error
        total += quote.hold.nanos
    if total > max_nano:
        raise NotAuthorized(
            f"the run could cost {Decimal(total) / _NANO} USD, above --max-usd "
            f"{Decimal(max_nano) / _NANO}"
        )


def _usd(text: str) -> int:
    try:
        nano = Decimal(text) * _NANO
    except InvalidOperation as error:
        raise argparse.ArgumentTypeError(f"not an amount: {text!r}") from error
    if not nano.is_finite() or nano <= 0 or nano != nano.to_integral_value():
        raise argparse.ArgumentTypeError(f"not a positive amount in USD: {text!r}")
    return int(nano)


# --------------------------------------------------------------------------- requests


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class _Sender:
    http: httpx.Client
    provider: str
    model: str
    key: str
    disconnect: bool

    def __call__(self, case: Case) -> Observation:
        probe = PROBES[self.provider]
        body = probe.body(self.model, case)
        shape = measure_request(
            self.provider, APIS[self.provider], _as_sdk_request(self.provider, self.model, body)
        )
        blank = Observation(
            sent_at=_now(),
            status=None,
            cap=case.cap,
            text_bytes=shape.text_bytes,
            messages=shape.messages,
            tools=shape.tools,
        )
        url, headers = probe.url(self.model, case.stream), probe.headers(self.key)
        if case.provoke is not None:
            url, headers, body = self._provoke(case.provoke, url, headers, body)
        try:
            if case.stream:
                return self._stream(blank, url, headers, body)
            response = self.http.post(url, headers=headers, json=body)
        except httpx.HTTPError:
            return blank
        payload = _json(response.text)
        return replace(
            blank,
            status=response.status_code,
            error_type=error_type(payload),
            usage=tokens(self.provider, payload),
        )

    def _provoke(
        self, status: int, url: str, headers: dict[str, str], body: dict[str, Any]
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        """A request meant to be refused with ``status``. The observed status is recorded."""
        if status == 401:  # noqa: PLR2004
            return url, PROBES[self.provider].headers("invalid-e4-credential"), body
        if status == 404:  # noqa: PLR2004
            missing = "usagegate-e4-no-such-model"
            return url.replace(self.model, missing), headers, (
                {**body, "model": missing} if "model" in body else body
            )  # fmt: skip
        if status == 413:  # noqa: PLR2004
            return url, headers, {**body, "padding": "x" * (40 << 20)}
        return url, headers, {**body, "usagegate_e4_unknown_field": True}

    def _stream(
        self, blank: Observation, url: str, headers: dict[str, str], body: dict[str, Any]
    ) -> Observation:
        usage: list[Tokens] = []
        events = delivered = 0
        content_after_usage = False
        with self.http.stream("POST", url, headers=headers, json=body) as response:
            if response.status_code != httpx.codes.OK:
                payload = _json(response.read().decode(errors="replace"))
                return replace(blank, status=response.status_code, error_type=error_type(payload))
            for line in response.iter_lines():
                payload = _json(line.removeprefix("data:")) if line.startswith("data:") else None
                if not isinstance(payload, dict):
                    continue
                events += 1
                text = _delta_bytes(payload)
                delivered += text
                content_after_usage = content_after_usage or bool(usage and text)
                found = tokens(self.provider, payload)
                if found is not None:
                    usage.append(found)
                if self.disconnect and events >= _DISCONNECT_AFTER:
                    break
        return replace(
            blank,
            status=response.status_code,
            events=events,
            delivered_bytes=delivered,
            usage_events=tuple(usage),
            usage=usage[-1] if usage and not self.disconnect else None,
            content_after_usage=content_after_usage,
        )


def _json(text: str) -> Any:
    try:
        return json.loads(text)
    except ValueError:
        return None


def _delta_bytes(event: object) -> int:
    """Size of the text an event delivers. Only the size is kept."""
    if isinstance(event, dict):
        return sum(
            len(value.encode())
            if key in {"text", "content", "thinking", "partial_json", "arguments"}
            and isinstance(value, str)
            else _delta_bytes(value)
            for key, value in event.items()
        )
    return sum(_delta_bytes(item) for item in event) if isinstance(event, list) else 0


def live(
    experiment: str,
    provider: str,
    *,
    model: str,
    n: int,
    cap: int,
    max_nano: int,
    transport: httpx.BaseTransport | None = None,
) -> Evidence:
    project = _require_authorization()
    key = os.environ.get(PROBES[provider].key_env, "")
    if not key:
        raise NotAuthorized(f"{PROBES[provider].key_env} is not set")
    planned = cases(experiment, n, cap)
    _require_affordable(provider, model, planned, max_nano)
    evidence = Evidence(
        experiment=experiment,
        provider=provider,
        model=model,
        started_at=_now(),
        project_ref=project_ref(project),
        sdk_versions=_versions(),
    )
    with httpx.Client(timeout=120, transport=transport) as http:
        send = _Sender(http, provider, model, key, disconnect=experiment == "X5")
        if experiment == "X2":  # a burst: the 429 responses among the answers are the samples
            with ThreadPoolExecutor(_BURST) as pool:
                evidence.observations.extend(pool.map(send, planned))
            return evidence
        for case in planned:
            seen = send(case)
            evidence.observations.append(seen)
            if seen.usage is not None and seen.usage.output > case.cap:
                break  # the cap does not hold, so the spending limit does not either
    return evidence


# --------------------------------------------------------------------------- X7 (offline)


def x7() -> Evidence:
    """google-genai retry defaults, from the installed SDK (no network)."""
    from google.genai import _api_client, types  # noqa: PLC0415

    default = _api_client.retry_args(None)["stop"]
    explicit = _api_client.retry_args(types.HttpRetryOptions())
    wait = explicit["wait"]
    return Evidence(
        experiment="X7",
        provider="google",
        model="",
        started_at=_now(),
        project_ref=None,
        sdk_versions=_versions(),
        findings={
            "default_attempts": getattr(default, "max_attempt_number", None),
            "http_retry_options_attempts": explicit["stop"].max_attempt_number,
            "http_retry_options_wait": {
                k: getattr(wait, k) for k in ("initial", "max", "exp_base", "jitter")
            },
        },
    )


def _versions() -> dict[str, str]:
    from importlib.metadata import PackageNotFoundError, version  # noqa: PLC0415

    found = {}
    for name in ("openai", "anthropic", "google-genai", "usagegate"):
        try:
            found[name] = version(name)
        except PackageNotFoundError:
            continue
    return found


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(description="E4 controlled provider experiments")
    parser.add_argument("experiment", choices=EXPERIMENTS)
    parser.add_argument("--provider", choices=sorted(PROBES), default="openai")
    parser.add_argument("--model", help="default: a small current model of the provider")
    parser.add_argument("--n", type=int, help="requests (default: enough for a conclusion)")
    parser.add_argument("--cap", type=int, help="output tokens allowed per request")
    parser.add_argument("--max-usd", type=_usd, default=_usd("1"), help="most the run may cost")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    try:
        evidence = (
            x7()
            if args.experiment == "X7"
            else live(
                args.experiment,
                args.provider,
                model=args.model or PROBES[args.provider].model,
                n=args.n or SAMPLES[args.experiment],
                cap=args.cap or CAPS.get(args.experiment, 64),
                max_nano=args.max_usd,
                transport=transport,
            )
        )
    except NotAuthorized as refused:
        print(f"refused: {refused}", file=sys.stderr)
        return 2
    if args.out:
        args.out.write_text(evidence.dumps(), "utf-8")
    else:
        print(evidence.dumps(), end="")
    conclusion = conclude(evidence)
    print(f"{conclusion.outcome.value}: {conclusion.statement}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
