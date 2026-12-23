import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from usagegate.cli import (
    CliError,
    _build_parser,
    _load_env,
    _transaction,
    _usd_to_nano,
    _verify_manifest,
    _write_env,
    main,
)
from usagegate_server.metrics import ApiMetrics
from usagegate_server.worker_health import Progress

# CLI deployment configuration tests (no Docker daemon required).


ROOT = Path(__file__).resolve().parents[3]


def _env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text().splitlines():
        if "=" in raw and not raw.strip().startswith("#"):
            key, value = raw.split("=", 1)
            values[key] = value
    return values


def test_packaged_templates_match_root_assets() -> None:
    templates = ROOT / "packages/usagegate/src/usagegate/templates"
    pairs = {
        "compose.yaml": ROOT / "compose.yaml",
        "compose.demo.yaml": ROOT / "compose.demo.yaml",
        "compose.external-db.yaml": ROOT / "compose.external-db.yaml",
        "env.example": ROOT / ".env.example",
    }
    for name, root_asset in pairs.items():
        assert (templates / name).read_text() == root_asset.read_text(), name
    assert (ROOT / "npm/usagegate/assets/compose.demo.yaml").read_text() == (
        ROOT / "compose.demo.yaml"
    ).read_text()


def test_init_single_generates_strong_secrets_0600_and_renders_checkout_context(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "install"
    assert (
        main(
            ["init", "--dir", str(target), "--mode", "single", "--non-interactive", "--skip-start"]
        )
        == 0
    )
    env_path = target / ".env"
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    env = _env(env_path)
    for key in ("POSTGRES_PASSWORD", "USAGEGATE_OWNER_PASSWORD", "USAGEGATE_APP_PASSWORD"):
        assert len(env[key]) == 48
        assert env[key] not in capsys.readouterr().out
    assert len(env["USAGEGATE_API_KEY_PEPPER"]) == 64
    assert env["USAGEGATE_OWNER_PASSWORD"] != env["USAGEGATE_APP_PASSWORD"]
    compose = (target / "compose.yaml").read_text()
    assert f"context: {ROOT}" in compose
    assert "postgres:17-alpine" in compose


def test_init_demo_uses_isolated_project_and_skips_db_secrets(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    assert (
        main(
            [
                "init",
                "--dir",
                str(target),
                "--mode",
                "demo",
                "--non-interactive",
                "--skip-start",
                "--port",
                "8599",
            ]
        )
        == 0
    )
    env = _env(target / ".env")
    assert env["USAGEGATE_PROJECT"] == "usagegate-demo"
    assert env["USAGEGATE_PORT"] == "8599"
    assert env["USAGEGATE_MODE"] == "demo"
    assert "POSTGRES_PASSWORD" in env
    assert env["POSTGRES_PASSWORD"] == ""


def test_init_external_requires_dsns_and_does_not_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "external"
    assert (
        main(
            [
                "init",
                "--dir",
                str(target),
                "--mode",
                "external",
                "--non-interactive",
                "--skip-start",
            ]
        )
        == 1
    )
    assert not (target / ".env").exists()
    assert (
        main(["init", "--dir", str(target), "--mode", "demo", "--non-interactive", "--skip-start"])
        == 0
    )
    before = (target / ".env").read_text()
    assert (
        main(["init", "--dir", str(target), "--mode", "demo", "--non-interactive", "--skip-start"])
        == 1
    )
    assert (target / ".env").read_text() == before


def test_manifest_checksum_verification_detects_tampering(tmp_path: Path) -> None:
    dump = tmp_path / "backup.dump"
    payload = b"PGDMP-test-backup"
    dump.write_bytes(payload)
    manifest = {
        "sha256": hashlib.sha256(payload).hexdigest(),
        "bytes": len(payload),
    }
    path = tmp_path / "backup.json"
    path.write_text(json.dumps(manifest))
    assert _verify_manifest(path)["bytes"] == len(payload)
    dump.write_bytes(payload + b"tampered")
    with pytest.raises(CliError, match="checksum"):
        _verify_manifest(path)


def test_write_env_never_leaves_non_owner_readable_file(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    _write_env(path, {"USAGEGATE_MODE": "demo", "CUSTOM": "value"})
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert "CUSTOM=value" in path.read_text()


def test_version_command(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["version"]) == 0
    assert "usagegate" in capsys.readouterr().out


def _install_sh(
    tmp_path: Path, *args: str, piped: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run install.sh with stand-ins for docker and curl, so nothing real is started."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name in ("docker", "curl"):
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    script = ROOT / "install.sh"
    command = ["bash", "-s", "--", *args] if piped else ["bash", str(script), *args]
    return subprocess.run(  # noqa: S603 - repository script and fixed arguments
        command,
        input=script.read_text() if piped else "",
        env={"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "HOME": str(home)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )


def test_installer_rerun_keeps_secrets_and_port(tmp_path: Path) -> None:
    target = tmp_path / "install"
    first = _install_sh(tmp_path, "--non-interactive", "--dir", str(target), "--port", "8600")
    assert first.returncode == 0, first.stderr
    before = (target / ".env").read_text()
    again = _install_sh(tmp_path, "--non-interactive", "--dir", str(target))
    assert again.returncode == 0, again.stderr
    assert (target / ".env").read_text() == before
    assert "http://localhost:8600" in again.stdout


def test_installer_uninstall_refuses_directories_it_did_not_create(tmp_path: Path) -> None:
    other = tmp_path / "documents"
    other.mkdir()
    (other / "keep.txt").write_text("mine")
    refused = _install_sh(tmp_path, "--uninstall", "--dir", str(other))
    assert refused.returncode == 1
    assert (other / "keep.txt").exists()
    # A home directory is refused even when an install was once placed directly in it.
    home = tmp_path / "home"
    (home / ".env").write_text("USAGEGATE_PROJECT=usagegate\n")
    assert _install_sh(tmp_path, "--uninstall", "--dir", str(home)).returncode == 1
    assert home.exists()


def test_installer_uninstall_removes_its_own_install(tmp_path: Path) -> None:
    target = tmp_path / "install"
    assert _install_sh(tmp_path, "--non-interactive", "--dir", str(target)).returncode == 0
    refused = _install_sh(tmp_path, "--uninstall", "--dir", str(target))
    assert refused.returncode == 1
    assert "--yes" in refused.stderr
    assert (target / ".env").exists()
    assert _install_sh(tmp_path, "--uninstall", "--yes", "--dir", str(target)).returncode == 0
    assert not target.exists()


def test_installer_uninstall_keeps_backups(tmp_path: Path) -> None:
    target = tmp_path / "install"
    assert _install_sh(tmp_path, "--non-interactive", "--dir", str(target)).returncode == 0
    (target / "backups").mkdir()
    (target / "backups" / "usagegate-1.dump").write_text("data")
    assert _install_sh(tmp_path, "--uninstall", "--yes", "--dir", str(target)).returncode == 0
    assert [p.name for p in target.iterdir()] == ["backups"]
    assert (target / "backups" / "usagegate-1.dump").read_text() == "data"


def test_installer_accepts_an_isolated_project_name(tmp_path: Path) -> None:
    target = tmp_path / "install"
    result = _install_sh(
        tmp_path, "--non-interactive", "--dir", str(target), "--project", "drill-two"
    )
    assert result.returncode == 0, result.stderr
    assert _env(target / ".env")["USAGEGATE_PROJECT"] == "drill-two"
    assert _install_sh(tmp_path, "--project", "Bad Name").returncode == 1


def test_installer_works_when_piped(tmp_path: Path) -> None:
    result = _install_sh(
        tmp_path, "--dry-run", "--non-interactive", "--dir", str(tmp_path / "new"), piped=True
    )
    assert result.returncode == 0, result.stderr
    assert "would download" in result.stdout
    assert not (tmp_path / "new").exists()


def test_demo_traffic_keeps_stdout_machine_readable(tmp_path: Path) -> None:
    target = tmp_path / "demo"
    args = ["init", "--dir", str(target), "--mode", "demo", "--non-interactive", "--skip-start"]
    assert main(args) == 0
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text("#!/bin/sh\necho '{\"allowed\": 10}'\n")
    docker.chmod(0o755)
    result = subprocess.run(  # noqa: S603 - this CLI with a stand-in docker
        [sys.executable, "-m", "usagegate.cli", "demo", "traffic", "--dir", str(target)],
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {"allowed": 10}
    assert "finished" in result.stderr


def test_cli_sql_always_commits() -> None:
    """`RETURNING x COMMIT` parses COMMIT as an alias and silently rolls the restore pause back."""
    unterminated = _transaction("UPDATE t SET a=1 RETURNING a")
    assert unterminated.endswith("RETURNING a;\nCOMMIT;\n")
    assert _transaction("UPDATE t SET a=1;\n").endswith("a=1;\nCOMMIT;\n")


def test_usd_amounts_become_exact_nano_usd() -> None:
    assert _usd_to_nano("10") == 10_000_000_000
    assert _usd_to_nano("0.000000001") == 1
    assert _usd_to_nano("12345678901234567.123456789") == 12_345_678_901_234_567_123_456_789
    for bad in ("-1", "0.0000000001", "abc", "NaN", "Infinity"):
        with pytest.raises(CliError):
            _usd_to_nano(bad)


def test_env_values_survive_a_round_trip_through_compose_quoting(tmp_path: Path) -> None:
    values = {
        "USAGEGATE_HEADLESS_PROJECT_SELECTOR": '{"project":"replay"}',
        "USAGEGATE_HEADLESS_ORG_NAME": "Org with spaces # and $dollar",
        "POSTGRES_PASSWORD": "abc123",
    }
    target = tmp_path / ".env"
    _write_env(target, values)
    text = target.read_text()
    assert "USAGEGATE_HEADLESS_ORG_NAME='Org with spaces # and $dollar'" in text
    assert "POSTGRES_PASSWORD=abc123\n" in text
    assert {k: v for k, v in _load_env(target).items() if k in values} == values
    with pytest.raises(CliError):
        _write_env(target, {"USAGEGATE_HEADLESS_ORG_NAME": "it's"})


def test_init_headless_keeps_the_admin_password_out_of_the_env_file(tmp_path: Path) -> None:
    target = tmp_path / "install"
    password = tmp_path / "pw"
    password.write_text("correct-horse-battery-staple\n")
    args = [
        "init",
        *("--dir", str(target)),
        *("--mode", "single", "--non-interactive", "--skip-start"),
        *("--project", "drill-one", "--cpuset", "0-2", "--image", "example/app:1"),
        *("--org-name", "Drill Org", "--admin-login", "admin@example.test"),
        *("--admin-password-file", str(password)),
        *("--project-limit-usd", "10.5", "--root-limit-usd", "20"),
        *("--project-selector", '{"app": "x"}'),
    ]
    assert main(args) == 0
    text = (target / ".env").read_text()
    env = _env(target / ".env")
    assert "correct-horse" not in text
    assert env["USAGEGATE_PROJECT"] == "drill-one"
    assert env["USAGEGATE_CPUSET"] == "0-2"
    assert env["USAGEGATE_HEADLESS_PROJECT_LIMIT_NANO"] == "10500000000"
    assert env["USAGEGATE_HEADLESS_ROOT_LIMIT_NANO"] == "20000000000"
    assert env["USAGEGATE_HEADLESS_PROJECT_SELECTOR"] == '\'{"app":"x"}\''
    assert len(env["USAGEGATE_HEADLESS_ORG_ID"]) == 36


def test_init_headless_refuses_missing_budget_and_short_password(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    common = ["--mode", "single", "--non-interactive", "--skip-start"]
    who = ["--org-name", "O", "--admin-login", "a@example.test"]
    short = tmp_path / "short"
    short.write_text("too-short")
    assert (
        main(
            [
                "init",
                "--dir",
                str(tmp_path / "a"),
                *common,
                *who,
                "--admin-password-file",
                str(short),
                "--project-limit-usd",
                "1",
            ]
        )
        == 1
    )
    assert "at least 14" in capsys.readouterr().err
    longer = tmp_path / "long"
    longer.write_text("a-long-enough-password")
    assert (
        main(
            [
                "init",
                "--dir",
                str(tmp_path / "b"),
                *common,
                *who,
                "--admin-password-file",
                str(longer),
            ]
        )
        == 1
    )
    assert "--project-limit-usd" in capsys.readouterr().err
    assert not (tmp_path / "a" / ".env").exists()
    assert not (tmp_path / "b" / ".env").exists()


def test_init_rejects_a_bad_project_name_and_force_needs_confirmation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "install"
    base = ["init", "--dir", str(target), "--mode", "single", "--non-interactive", "--skip-start"]
    assert main([*base, "--project", "Bad Name"]) == 1
    assert main(base) == 0
    secrets_before = (target / ".env").read_text()
    assert main([*base, "--force"]) == 1  # not a terminal: no prompt, so it must refuse
    assert "--yes" in capsys.readouterr().err
    assert (target / ".env").read_text() == secrets_before
    assert main([*base, "--force", "--yes"]) == 0
    assert (target / ".env").read_text() != secrets_before


def _docker_stub(tmp_path: Path, script: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    stub = bin_dir / "docker"
    stub.write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/docker.log\n{script}\n')
    stub.chmod(0o755)
    return {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}


def _cli(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - this CLI with a stand-in docker
        [sys.executable, "-m", "usagegate.cli", *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def test_destructive_commands_refuse_without_confirmation_before_touching_docker(
    tmp_path: Path,
) -> None:
    target = tmp_path / "install"
    assert (
        main(
            ["init", "--dir", str(target), "--mode", "single", "--non-interactive", "--skip-start"]
        )
        == 0
    )
    manifest = target / "backups" / "usagegate-x.json"
    manifest.parent.mkdir()
    dump = manifest.with_suffix(".dump")
    dump.write_bytes(b"dump")
    manifest.write_text(
        json.dumps({"sha256": hashlib.sha256(b"dump").hexdigest(), "bytes": 4, "backup_id": "x"})
    )
    env = _docker_stub(tmp_path, "exit 1")
    down = _cli(env, "down", "-v", "--dir", str(target))
    restore = _cli(env, "restore", str(manifest), "--dir", str(target))
    rollback = _cli(env, "rollback", "--dir", str(target), "--image", "example/app:0")
    for result in (down, restore):
        assert result.returncode == 1
        assert "--yes" in result.stderr
    assert rollback.returncode == 1
    # The down and restore refusals happen before any docker call; rollback may only inspect.
    log = (tmp_path / "docker.log").read_text() if (tmp_path / "docker.log").exists() else ""
    assert "compose" not in log


def test_rollback_without_a_recorded_image_says_so(tmp_path: Path) -> None:
    target = tmp_path / "install"
    assert (
        main(
            ["init", "--dir", str(target), "--mode", "single", "--non-interactive", "--skip-start"]
        )
        == 0
    )
    result = _cli(_docker_stub(tmp_path, "exit 1"), "rollback", "--dir", str(target))
    assert result.returncode == 1
    assert "no previous image" in result.stderr


def test_command_set_covers_the_operations_contract() -> None:
    parser = _build_parser()
    action = next(a for a in parser._actions if a.dest == "command")
    choices = action.choices or {}
    for name in (
        "init",
        "up",
        "down",
        "restart",
        "status",
        "logs",
        "doctor",
        "backup",
        "restore",
        "upgrade",
        "rollback",
        "demo",
        "headless-init",
        "key",
        "version",
    ):
        assert name in choices


def test_chart_observability_files_match_the_observability_assets() -> None:
    chart = ROOT / "charts/usagegate/files"
    observability = ROOT / "deploy/observability"
    assert (chart / "usagegate.rules.yml").read_text() == (
        observability / "prometheus/usagegate.rules.yml"
    ).read_text()
    assert (chart / "usagegate-overview.json").read_text() == (
        observability / "grafana/usagegate-overview.json"
    ).read_text()


def test_observability_assets_reference_only_metrics_the_server_exports() -> None:
    exported = set(
        re.findall(
            r"^# TYPE (usagegate_[a-z0-9_]+)",
            ApiMetrics().render({"idle": 0}) + Progress("settlement", 60).render(),
            re.MULTILINE,
        )
    )
    texts = [
        (ROOT / "deploy/observability/prometheus/usagegate.rules.yml").read_text(),
        (ROOT / "deploy/observability/grafana/usagegate-overview.json").read_text(),
    ]
    used = set()
    for text in texts:
        used.update(re.findall(r"\busagegate_[a-z0-9_]+", text))
    assert used <= exported, sorted(used - exported)


def test_chart_has_no_default_secret_values() -> None:
    values = (ROOT / "charts/usagegate/values.yaml").read_text()
    assert "CHANGE_ME" not in values
    assert "000000000000" not in values
