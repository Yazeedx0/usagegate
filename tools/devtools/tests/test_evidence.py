import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from usagegate_devtools.cli import EXIT_OK, EXIT_VIOLATIONS, main
from usagegate_devtools.evidence import DATA, EVIDENCE, check

NOW = datetime(2026, 12, 22, tzinfo=UTC)
CONTENT = b'{"format": "usagegate.e4-evidence/1"}\n'
ID = f"X2-openai-2026-12-01-{hashlib.sha256(CONTENT).hexdigest()[:12]}"


def _repo(root: Path, experiment: str = ID, content: bytes = CONTENT) -> Path:
    data, evidence = root / DATA, root / EVIDENCE
    data.mkdir(parents=True)
    evidence.mkdir(parents=True)
    dates = {
        "experiment_ids": [experiment],
        "verified_at": "2026-12-01T00:00:00+00:00",
        "expires_at": "2027-03-01T00:00:00+00:00",
    }
    profile = {
        "profile_id": "p",
        "provider": "openai",
        "api": "chat.completions",
        "aspect": "output_cap",
        "status": "verified",
        "method": "cap",
        "doc_refs": ["https://example.com"],
        **dates,
    }
    entry = {
        "provider": "openai",
        "api": "chat.completions",
        "http_status": 429,
        "error_type": "rate_limit_error",
        **dates,
    }
    (data / "bound_profiles.json").write_text(json.dumps({"profiles": [profile]}))
    (data / "non_billable_registry.json").write_text(
        json.dumps({"format": "usagegate.non-billable-registry/1", "entries": [entry]})
    )
    (evidence / f"{ID}.json").write_bytes(content)
    return root


def test_unchanged_evidence_supports_its_claims(tmp_path: Path) -> None:
    report = check(_repo(tmp_path), at=NOW, renew_within=timedelta(days=30))
    assert (report.claims, report.errors) == (2, ())


@pytest.mark.parametrize(
    ("experiment", "content", "expected"),
    [
        (ID, CONTENT + b" ", "changed after"),
        ("X2-openai-2026-12-01-000000000000", CONTENT, "is missing"),
        ("X2 was run by hand", CONTENT, "not an evidence id"),
    ],
)
def test_a_claim_without_its_evidence_fails(
    tmp_path: Path, experiment: str, content: bytes, expected: str
) -> None:
    errors = check(_repo(tmp_path, experiment, content), at=NOW).errors
    assert len(errors) == 2
    assert all(expected in error for error in errors)


def test_expiry_is_reported_only_when_asked(tmp_path: Path) -> None:
    root, soon = _repo(tmp_path), datetime(2027, 2, 15, tzinfo=UTC)
    assert not check(root, at=soon).errors
    assert "expires 2027-03-01" in check(root, at=soon, renew_within=timedelta(days=30)).errors[0]
    late = soon + timedelta(days=30)
    assert "expired" in check(root, at=late, renew_within=timedelta()).errors[0]


def test_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pyproject = Path(__file__).resolve().parents[3] / "pyproject.toml"
    root = _repo(tmp_path)
    (root / "pyproject.toml").write_text(pyproject.read_text("utf-8"))
    assert main(["--root", str(root), "evidence"]) == EXIT_OK
    assert "2 verified claims, 0 problems" in capsys.readouterr().out
    assert main(["--root", str(root), "evidence", "--renew-within", "36500"]) == EXIT_VIOLATIONS
