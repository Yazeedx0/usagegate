import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx2
import openai

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.environ.setdefault("no_proxy", "*")

from testing.fake_provider import FakeProvider, Step  # noqa: E402

import usagegate  # noqa: E402

# Drives the public SDK against a deployed stack so that restore drills can be verified end to end.
# The provider is the in-process fake (no paid call). `session` is one long-lived SDK process,
# controlled by lines on standard input, so that one spool instance can span a backup and a
# restore. `block` partitions ingestion only: admissions still reach the server, but facts stay
# in the local spool, as if the server had been unreachable for ingestion. `crash` ends the
# process without closing the spool; `ship` lets a new process adopt a spool and deliver it.

REQUEST: dict[str, Any] = {
    "model": "gpt-4o-mini",
    "messages": [{"role": "user", "content": "hello"}],
    "max_tokens": 64,
}


class Gate:
    def __init__(self) -> None:
        self.block_ingest = False


def _forwarder(target: str, gate: Gate) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def _forward(self) -> None:
            length = int(self.headers.get("content-length", "0") or 0)
            body = self.rfile.read(length) if length else None
            if gate.block_ingest and self.path.startswith("/v1/ingest"):
                self.send_response(503)
                self.send_header("content-length", "0")
                self.end_headers()
                return
            request = urllib.request.Request(  # noqa: S310 - fixed http target from the CLI
                target + self.path, data=body, method=self.command
            )
            for name, value in self.headers.items():
                if name.lower() not in {"host", "content-length", "connection"}:
                    request.add_header(name, value)
            try:
                response = urllib.request.urlopen(request, timeout=30)  # noqa: S310
            except urllib.error.HTTPError as error:
                response = error
            payload = response.read()
            self.send_response(response.status)
            for name, value in response.headers.items():
                if name.lower() not in {"transfer-encoding", "connection", "content-length"}:
                    self.send_header(name, value)
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_DELETE = _forward  # noqa: N815

        def log_message(self, *_args: object) -> None:
            return

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


def _provider() -> openai.OpenAI:
    fake = FakeProvider(default=Step(output_tokens=40))
    return openai.OpenAI(
        api_key="unused",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
        max_retries=0,
    )


def _reply(**fields: object) -> None:
    sys.stdout.write(json.dumps(fields) + "\n")
    sys.stdout.flush()


def session(args: argparse.Namespace) -> int:
    key = Path(args.key_file).read_text().strip()
    gate = Gate()
    server = _forwarder(args.url.rstrip("/"), gate)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    sdk = _provider()
    with usagegate.Client(server_url=url, api_key=key, spool_dir=Path(args.spool)) as ug:
        _reply(event="ready")
        for line in sys.stdin:
            command, *rest = line.split()
            if command == "calls":
                admitted = denied = 0
                for _ in range(int(rest[0])):
                    try:
                        ug.openai.chat(sdk, tags={"project": args.project}, **REQUEST)
                        admitted += 1
                    except usagegate.errors.BudgetExceeded:
                        denied += 1
                _reply(event="calls", admitted=admitted, denied=denied)
            elif command in {"block", "unblock"}:
                gate.block_ingest = command == "block"
                _reply(event=command)
            elif command == "flush":
                _reply(event="flush", flushed=ug.flush(float(rest[0]) if rest else 30.0))
            elif command == "crash":
                _reply(event="crash")
                os._exit(0)
            elif command == "quit":
                break
            else:
                _reply(event="error", command=command)
    server.shutdown()
    _reply(event="closed")
    return 0


def ship(args: argparse.Namespace) -> int:
    key = Path(args.key_file).read_text().strip()
    spool = Path(args.spool)
    with usagegate.Client(server_url=args.url.rstrip("/"), api_key=key, spool_dir=spool) as ug:
        # The client starts lazily: touching the spool creates this process's own file and starts
        # the shipper, which adopts the backlogs of earlier processes. Their files are removed once
        # they are empty.
        ug.runtime.spool  # noqa: B018
        deadline = time.monotonic() + args.timeout
        while len(list(spool.glob("*.spool.sqlite3"))) > 1 and time.monotonic() < deadline:
            time.sleep(0.2)
        shipped = len(list(spool.glob("*.spool.sqlite3"))) <= 1 and ug.flush(5.0)
    _reply(event="ship", flushed=shipped)
    return 0 if shipped else 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SDK session driver for restore drills")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, handler in (("session", session), ("ship", ship)):
        item = sub.add_parser(name)
        item.add_argument("--url", required=True)
        item.add_argument("--key-file", required=True)
        item.add_argument("--spool", required=True)
        item.set_defaults(handler=handler)
        if name == "session":
            item.add_argument("--project", default="replay")
        else:
            item.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)
    return int(args.handler(args))


if __name__ == "__main__":
    raise SystemExit(main())
