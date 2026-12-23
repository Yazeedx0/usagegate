import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx2
import openai

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
os.environ.setdefault("no_proxy", "*")

from testing.fake_provider import FakeProvider, Step  # noqa: E402

import usagegate  # noqa: E402
from usagegate.cli import main  # noqa: E402

# Measures the time from an empty directory to the first budget denial on a stack that this script
# creates with the public command line tool: init, start, first organization, service key, then
# SDK calls against the in-process fake provider until the server denies one. It reports each stage
# so that the cost of the image build (not included: the image must exist) is not hidden.

PROJECT_LIMIT_USD = "0.0001"
MAX_CALLS = 50


def run(args: argparse.Namespace) -> int:
    target = Path(args.dir)
    if target.exists():
        sys.stderr.write(
            f"{target} must not exist: the measurement starts from an empty directory\n"
        )
        return 2
    secrets_dir = Path(tempfile.mkdtemp(prefix="ug-first-denial-"))
    password = secrets_dir / "admin-password"
    password.write_text("first-denial-measurement-password\n")
    password.chmod(0o600)
    key_file = secrets_dir / "service-key"
    stages: dict[str, float] = {}
    started = time.monotonic()

    code = main(
        [
            "init",
            *("--dir", str(target)),
            *("--mode", "single", "--non-interactive", "--yes"),
            *("--project", args.project, "--port", str(args.port), "--image", args.image),
            *(("--cpuset", args.cpuset) if args.cpuset else ()),
            *("--org-name", "Measurement", "--admin-login", "admin@example.test"),
            *("--admin-password-file", str(password)),
            *("--project-selector", '{"project":"measure"}'),
            *("--project-limit-usd", PROJECT_LIMIT_USD, "--root-limit-usd", "1"),
        ]
    )
    stages["init_start_and_first_organization_s"] = round(time.monotonic() - started, 2)
    if code != 0:
        return code
    mark = time.monotonic()
    if main(["key", "--dir", str(target), "--output", str(key_file)]) != 0:
        return 1
    stages["service_key_s"] = round(time.monotonic() - mark, 2)

    fake = FakeProvider(default=Step(output_tokens=40))
    sdk = openai.OpenAI(
        api_key="unused",
        base_url="http://fake/v1",
        http_client=httpx2.Client(transport=fake.transport(httpx2)),
        max_retries=0,
    )
    request: dict[str, Any] = {
        "model": "gpt-4o-mini",
        "messages": [{"role": "user", "content": "hello"}],
        "max_tokens": 64,
    }
    admitted = 0
    denied_after = None
    mark = time.monotonic()
    with usagegate.Client(
        server_url=f"http://127.0.0.1:{args.port}",
        api_key=key_file.read_text().strip(),
        spool_dir=secrets_dir / "spool",
    ) as ug:
        for attempt in range(1, MAX_CALLS + 1):
            call = time.monotonic()
            try:
                ug.openai.chat(sdk, tags={"project": "measure"}, **request)
                admitted += 1
                if admitted == 1:
                    stages["first_admitted_call_s"] = round(time.monotonic() - call, 3)
            except usagegate.errors.BudgetExceeded:
                denied_after = attempt
                stages["first_denied_call_s"] = round(time.monotonic() - call, 3)
                break
        ug.flush(30.0)
    stages["sdk_calls_until_denial_s"] = round(time.monotonic() - mark, 2)
    stages["total_from_empty_directory_s"] = round(time.monotonic() - started, 2)
    sys.stdout.write(
        json.dumps(
            {
                "admitted_before_denial": admitted,
                "denied_on_call": denied_after,
                "project_limit_usd": PROJECT_LIMIT_USD,
                **stages,
            },
            indent=2,
        )
        + "\n"
    )
    return 0 if denied_after else 1


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", required=True, help="installation directory; must not exist")
    parser.add_argument("--project", default="ug08m")
    parser.add_argument("--port", type=int, default=18495)
    parser.add_argument("--image", required=True)
    parser.add_argument("--cpuset", default="")
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(run(parse()))
