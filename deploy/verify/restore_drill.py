import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from usagegate.cli import Workspace, _sql_text, main

# End-to-end restore drill for a running bundled stack (disposable data only: it writes spend and
# restores a backup over the database). It checks what the documentation promises for facts that
# reach the server after a restore:
#
#   S1  A spool whose server-side history is entirely newer than the backup delivers its facts.
#       They are accounted exactly once (as orphan settlements), also when delivered twice.
#   S2  A spool that continues across the backup (acknowledged facts were lost with the restore)
#       delivers its remaining facts.
#
# Prerequisites: `usagegate init ... --org-name ... --project-selector '{"project":"replay"}'`
# with a project budget large enough for ten calls, and the key from `usagegate key`.

CALLS_BEFORE_RESTORE = 10  # A 3 + B 2 + unshipped 2 and 3
CALLS_FROM_LATE_SPOOL = 3
CALLS_FROM_CONTINUING_SPOOL = 2
HERE = Path(__file__).resolve().parent
DRIVER = HERE / "spool_replay.py"
STATE_SQL = """SELECT json_build_object(
  'reservations', count(*),
  'charged', coalesce(sum(charged_nano), 0)::text,
  'orphans', count(*) FILTER (WHERE 'orphan' = ANY (flags)),
  'inbox', (SELECT count(*) FROM usagegate.event_inbox),
  'unposted', (SELECT count(*) FROM usagegate.event_inbox WHERE posted_at IS NULL),
  'paused', (SELECT count(*) FROM usagegate.orgs WHERE admission_paused)
)::text FROM usagegate.reservations"""


class Session:
    """One long-lived SDK process, driven by lines on its standard input."""

    def __init__(self, url: str, key_file: str, spool: Path, log: Path) -> None:
        self.process = subprocess.Popen(  # noqa: S603 - fixed local driver script
            [
                sys.executable,
                str(DRIVER),
                "session",
                *("--url", url, "--key-file", key_file, "--spool", str(spool)),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=log.open("ab"),
            text=True,
        )
        assert self.process.stdout is not None  # noqa: S101
        assert json.loads(self.process.stdout.readline())["event"] == "ready"  # noqa: S101

    def send(self, line: str) -> dict[str, Any]:
        assert self.process.stdin is not None  # noqa: S101
        assert self.process.stdout is not None  # noqa: S101
        self.process.stdin.write(line + "\n")
        self.process.stdin.flush()
        reply: dict[str, Any] = json.loads(self.process.stdout.readline())
        return reply

    def crash(self) -> None:
        self.send("crash")
        self.process.wait(timeout=10)


def state(workspace: Workspace) -> dict[str, Any]:
    loaded: dict[str, Any] = json.loads(_sql_text(workspace, STATE_SQL))
    return loaded


def settled(workspace: Workspace, timeout: float = 60.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        current = state(workspace)
        if current["unposted"] == 0 or time.monotonic() > deadline:
            return current
        time.sleep(1)


def ship(url: str, key_file: str, spool: Path, *, timeout: float, log: Path) -> bool:
    done = subprocess.run(  # noqa: S603 - fixed local driver script
        [
            sys.executable,
            str(DRIVER),
            "ship",
            *("--url", url, "--key-file", key_file, "--spool", str(spool)),
            *("--timeout", str(timeout)),
        ],
        stdout=subprocess.PIPE,
        stderr=log.open("ab"),
        text=True,
        check=False,
    )
    return done.returncode == 0


class Report:
    def __init__(self) -> None:
        self.results: list[tuple[str, bool, str]] = []

    def check(self, name: str, ok: object, detail: str = "") -> None:
        passed = bool(ok)
        self.results.append((name, passed, detail))
        mark = "PASS" if passed else "FAIL"
        sys.stdout.write(f"{mark}  {name}{' - ' + detail if detail else ''}\n")
        sys.stdout.flush()

    @property
    def failed(self) -> list[str]:
        return [name for name, ok, _ in self.results if not ok]


def write_history(
    args: argparse.Namespace, work: Path, report: Report
) -> tuple[Path, dict[str, Any]]:
    """Spend before the backup, after it, and in spools that never reach the server in time."""
    workspace = Workspace(Path(args.dir))
    log = work / "sdk.log"
    base = state(workspace)
    x = Session(args.url, args.key_file, work / "spool-x", log)
    x.send("calls 3")
    report.check("A: three calls shipped before the backup", x.send("flush 30")["flushed"])
    settled(workspace)
    assert main(["backup", "--dir", args.dir, "--create"]) == 0  # noqa: S101
    manifest = max((workspace.dir / "backups").glob("usagegate-*.json"), key=lambda p: p.name)
    at_backup = settled(workspace)
    x.send("calls 2")
    report.check("B: two calls shipped after the backup", x.send("flush 30")["flushed"])
    x.send("block")
    x.send("calls 2")
    x.crash()
    y = Session(args.url, args.key_file, work / "spool-y", log)
    y.send("block")
    y.send("calls 3")
    y.crash()
    admitted = settled(workspace)["reservations"] - base["reservations"]
    report.check(
        "ten calls admitted before the restore",
        admitted == CALLS_BEFORE_RESTORE,
        f"{admitted} new reservations",
    )
    shutil.copytree(work / "spool-y", work / "spool-y-copy")
    return manifest, at_backup


def restore_and_replay(
    args: argparse.Namespace, work: Path, report: Report, manifest: Path, at_backup: dict[str, Any]
) -> None:
    workspace = Workspace(Path(args.dir))
    log = work / "sdk.log"
    code = main(
        ["restore", str(manifest), "--dir", args.dir, "--allow-rewind", "--yes", "--actor", "drill"]
    )
    report.check("restore finished, audit passed, admissions paused", code == 0)
    after = state(workspace)
    report.check(
        "database is back at the backup",
        after["reservations"] == at_backup["reservations"]
        and after["charged"] == at_backup["charged"],
        f"{after['reservations']} reservations",
    )
    report.check("every organization is paused", after["paused"] >= 1)
    delivered_y = ship(args.url, args.key_file, work / "spool-y", timeout=30, log=log)
    report.check("S1: delivering a spool newer than the backup", delivered_y)
    one = settled(workspace)
    report.check(
        "S1: its three calls are accounted as orphan settlements",
        one["reservations"] == at_backup["reservations"] + CALLS_FROM_LATE_SPOOL
        and one["orphans"] == CALLS_FROM_LATE_SPOOL,
        f"{one['reservations']} reservations, {one['orphans']} orphans",
    )
    ship(args.url, args.key_file, work / "spool-y-copy", timeout=30, log=log)
    twice = settled(workspace)
    report.check(
        "S1: a second delivery of the same facts changes nothing",
        (twice["reservations"], twice["charged"], twice["inbox"])
        == (one["reservations"], one["charged"], one["inbox"]),
    )
    delivered_x = ship(args.url, args.key_file, work / "spool-x", timeout=args.timeout, log=log)
    report.check(
        "S2: delivering a spool that continues across the backup",
        delivered_x,
        ""
        if delivered_x
        else "the server answers HTTP 409 for the gap left by lost acknowledgements",
    )
    final = settled(workspace)
    expected = at_backup["reservations"] + CALLS_FROM_LATE_SPOOL + CALLS_FROM_CONTINUING_SPOOL
    report.check(
        "S2: the remaining calls are accounted",
        final["reservations"] == expected,
        f"{final['reservations']} of {expected} reservations",
    )
    resumed = main(
        ["restore", "--dir", args.dir, "--resume", "--actor", "drill", "--note", "drill"]
    )
    report.check("resume after the audited restore", resumed == 0)


def drill(args: argparse.Namespace) -> int:
    work = Path(tempfile.mkdtemp(prefix="usagegate-drill-", dir=args.work_dir))
    report = Report()
    manifest, at_backup = write_history(args, work, report)
    restore_and_replay(args, work, report, manifest, at_backup)
    sys.stdout.write(
        f"\n{len(report.results) - len(report.failed)} passed, {len(report.failed)} failed; "
        f"working files: {work}\n"
    )
    return 1 if report.failed else 0


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", required=True, help="installation directory of a running stack")
    parser.add_argument("--url", required=True)
    parser.add_argument("--key-file", required=True)
    parser.add_argument("--work-dir", default=tempfile.gettempdir())
    parser.add_argument("--timeout", type=float, default=20.0)
    return parser.parse_args(argv)


if __name__ == "__main__":
    raise SystemExit(drill(parse()))
