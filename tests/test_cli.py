"""Tests for CLI commands using Typer CliRunner."""

from __future__ import annotations

import json
import sys
from functools import partial
from types import SimpleNamespace

import pytest
from rich.console import Console
from typer.testing import CliRunner

from win_dev_doctor import __version__
from win_dev_doctor.cli import app
from win_dev_doctor.models import CheckResult, Status
from win_dev_doctor.project_config import load_project_config

runner = CliRunner()


def test_list_json_metadata_without_running_checks(monkeypatch) -> None:
    check = SimpleNamespace(
        id="example", category="toolchain", name="Example Check",
        description='A "quoted" description with [brackets].',
        run=lambda: pytest.fail("Listing must not run diagnostics"),
    )
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda **_kwargs: [check])

    result = runner.invoke(app, ["list", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == [{
        "id": "example", "category": "toolchain", "name": "Example Check",
        "description": 'A "quoted" description with [brackets].',
    }]


def test_list_json_empty_registry(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda **_kwargs: [])

    result = runner.invoke(app, ["list", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == []


def _two_category_checks(**_kwargs) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(id="rust", category="toolchain", name="Rust Check", description="Rust"),
        SimpleNamespace(id="long-paths", category="windows", name="Long Paths", description="Paths"),
    ]


@pytest.mark.parametrize("value", ["toolchain", "Toolchain"])
def test_list_category_filters_json(monkeypatch, value: str) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", _two_category_checks)

    result = runner.invoke(app, ["list", "--category", value, "--json"])

    assert result.exit_code == 0
    assert [item["id"] for item in json.loads(result.stdout)] == ["rust"]


def test_list_category_filters_table(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", _two_category_checks)

    result = runner.invoke(app, ["list", "--category", "windows"])

    assert result.exit_code == 0
    assert "long-paths" in result.stdout
    assert "rust" not in result.stdout


def test_list_count_prints_only_the_number(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", _two_category_checks)

    result = runner.invoke(app, ["list", "--count"])

    assert result.exit_code == 0
    assert result.stdout.strip() == "2"


@pytest.mark.parametrize(("value", "expected"), [("windows", "1"), ("nope", "0")])
def test_list_count_respects_category(monkeypatch, value: str, expected: str) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", _two_category_checks)

    result = runner.invoke(app, ["list", "--category", value, "--count"])

    assert result.exit_code == 0
    assert result.stdout.strip() == expected


def test_list_count_wins_over_json(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", _two_category_checks)

    result = runner.invoke(app, ["list", "--count", "--json"])

    assert result.exit_code == 0
    assert result.stdout.strip() == "2"


def test_list_unknown_category_is_empty(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", _two_category_checks)

    result = runner.invoke(app, ["list", "--category", "nope", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == []


@pytest.mark.parametrize("command", ["check", "path"])
def test_no_color_disables_forced_ansi_without_changing_default(monkeypatch, command) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.console", Console(force_terminal=True, width=80))
    monkeypatch.setenv("FORCE_COLOR", "1")
    finding = CheckResult(
        check_id="stub", name="Stub", category="test", status=Status.WARN,
        summary="Example warning", details=["Some detail"], fix_hint="Example fix",
    )
    monkeypatch.setattr(
        "win_dev_doctor.cli.discover_checks", lambda selected: [SimpleNamespace(run=lambda: finding)]
    )
    monkeypatch.setattr(
        "win_dev_doctor.cli.inspect_path",
        lambda: SimpleNamespace(
            entries=["missing", "duplicate"], missing=["missing"], duplicates=["duplicate"],
            shadows={"python.exe": ["first", "second"]},
        ),
    )
    args = [command, "--verbose", "--strict"] if command == "check" else [command, "--all"]

    colored = runner.invoke(app, args, color=True)
    plain = runner.invoke(app, [*args, "--no-color"], color=True)
    colored_again = runner.invoke(app, args, color=True)

    assert colored.exit_code == plain.exit_code == colored_again.exit_code == int(command == "check")
    assert "\x1b[" in colored.stdout
    assert "\x1b[" not in plain.stdout
    assert "\x1b[" in colored_again.stdout
    assert ("Example warning" if command == "check" else "Missing directories") in plain.stdout
    assert ("Example fix" if command == "check" else "Shadowed binaries") in plain.stdout


def test_check_no_color_no_matching_checks(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: [])
    result = runner.invoke(app, ["check", "--no-color"], color=True)
    assert result.exit_code == 1
    assert "No matching checks found" in result.stdout
    assert "\x1b[" not in result.stdout


@pytest.mark.parametrize("command", ["check", "path"])
def test_no_color_json_remains_parseable(monkeypatch, command) -> None:
    monkeypatch.setenv("FORCE_COLOR", "1")
    result = runner.invoke(app, [command, "--no-color", "--json"], color=True)
    assert result.exit_code == 0
    assert "\x1b[" not in result.stdout
    assert isinstance(json.loads(result.stdout), list if command == "check" else dict)


def test_path_no_color_fix_output(monkeypatch) -> None:
    calls = []

    def fake_apply_fixes(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(path_plan=None, git_plan=None)

    monkeypatch.setattr("win_dev_doctor.cli.apply_fixes", fake_apply_fixes)
    monkeypatch.setenv("FORCE_COLOR", "1")
    result = runner.invoke(app, ["path", "--fix", "--yes", "--no-color"], color=True)
    assert result.exit_code == 0
    assert "Nothing to fix" in result.stdout
    assert "\x1b[" not in result.stdout
    assert calls == [{"dry_run": True, "fix_path": True, "fix_git": False}]


def test_version_flag() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert "win-dev-doctor" in result.stdout


def test_version_command() -> None:
    result = runner.invoke(app, ["version"])
    assert result.exit_code == 0
    assert result.stdout.strip() == f"win-dev-doctor {__version__}"


def test_version_verbose_shows_diagnostic_details(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda: [object(), object()])
    result = runner.invoke(app, ["version", "--verbose"])
    assert result.exit_code == 0
    assert "Python:" in result.stdout
    assert "Platform:" in result.stdout
    assert "Checks: 2" in result.stdout


def test_version_json(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda: [object(), object(), object()])
    monkeypatch.setattr("win_dev_doctor.cli.platform.python_version", lambda: "3.12.1")
    monkeypatch.setattr("win_dev_doctor.cli.platform.platform", lambda: "Windows-11-10.0.26100-SP0")

    result = runner.invoke(app, ["version", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "version": __version__,
        "python": "3.12.1",
        "platform": "Windows-11-10.0.26100-SP0",
        "checks": 3,
    }


def test_version_json_ignores_verbose(monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda: [])

    result = runner.invoke(app, ["version", "--json", "--verbose"])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["checks"] == 0


def test_version_short() -> None:
    result = runner.invoke(app, ["version", "--short"])

    assert result.exit_code == 0
    assert result.stdout == f"{__version__}\n"


@pytest.mark.parametrize("extra_flag", ["--verbose", "--json"])
def test_version_short_takes_precedence(monkeypatch, extra_flag: str) -> None:
    monkeypatch.setattr(
        "win_dev_doctor.cli.discover_checks",
        lambda: pytest.fail("--short must not discover checks"),
    )

    result = runner.invoke(app, ["version", "--short", extra_flag])

    assert result.exit_code == 0
    assert result.stdout == f"{__version__}\n"


def test_list_command() -> None:
    result = runner.invoke(app, ["list"])
    assert result.exit_code == 0
    assert "path" in result.stdout
    assert "ports" in result.stdout
    assert "caches" in result.stdout


def test_check_json_subset() -> None:
    result = runner.invoke(app, ["check", "--only", "path,long-paths", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert isinstance(data, list)
    assert [item["id"] for item in data] == ["path", "long-paths"]


def test_diff_compares_check_statuses_by_id(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.console", Console(width=100, color_system=None))
    before = tmp_path / "before.json"
    after = tmp_path / "after.json"
    old = {"stable": "ok", "fixed": "fail", "regression": "info", "worse": "warn", "absent": "warn"}
    new = {"new-check": "fail", "regression": "warn", "worse": "fail", "fixed": "ok", "stable": "ok"}
    for path, statuses in [(before, old), (after, new)]:
        path.write_text(json.dumps([{"id": k, "status": v} for k, v in statuses.items()]), encoding="utf-16")

    result = runner.invoke(app, ["diff", str(before), str(after)])

    assert result.exit_code == 0
    assert "stable" not in result.stdout
    for check_id, expected in [
        ("fixed", ("FAIL", "OK", "Resolved")),
        ("regression", ("INFO", "WARN", "New issue")),
        ("worse", ("WARN", "FAIL", "Changed")),
        ("new-check", ("-", "FAIL", "New issue")),
        ("absent", ("WARN", "-", "Not in after")),
    ]:
        row = next(line for line in result.stdout.splitlines() if check_id in line)
        assert all(value in row for value in expected)


def test_diff_ignores_timing_and_detail_changes(tmp_path) -> None:
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    for path, duration in [(a, 1), (b, 3)]:
        row = {"id": "path", "status": "ok", "duration_ms": duration, "summary": f"took {duration} ms"}
        path.write_text(json.dumps([row]), encoding="utf-8")
    result = runner.invoke(app, ["diff", str(a), str(b)])
    assert result.exit_code == 0
    assert "No check status changes" in result.stdout


@pytest.mark.parametrize(("report", "error"), [
    ({"entries": []}, "expected a JSON array"),
    ([{"id": "git", "status": "unknown"}], "invalid status"),
    ([{"id": "git", "status": "ok"}] * 2, "duplicate check ID"),
])
def test_diff_rejects_invalid_report(tmp_path, monkeypatch, report, error) -> None:
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    result = runner.invoke(app, ["diff", path.name, path.name])
    assert result.exit_code == 2
    assert error in result.output


def test_schema_describes_check_and_path_reports() -> None:
    result = runner.invoke(app, ["schema"])
    assert result.exit_code == 0
    schema = json.loads(result.stdout)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    branches = {branch["type"]: branch for branch in schema["oneOf"]}

    check = branches["array"]["items"]
    finding = CheckResult(check_id="demo", name="Demo", category="test", status=Status.OK, summary="OK")
    assert set(check["required"]) == finding.to_dict().keys()
    assert set(check["properties"]["status"]["enum"]) == {status.value for status in Status}
    assert check["properties"]["duration_ms"]["type"] == "number"

    path = runner.invoke(app, ["path", "--json"])
    assert path.exit_code == 0
    assert set(branches["object"]["required"]) == json.loads(path.stdout).keys()


@pytest.mark.parametrize("flag", ["--strict", "--fail-on-warn"])
@pytest.mark.parametrize("json_out", [False, True])
@pytest.mark.parametrize(
    "status, expected", [(Status.OK, 0), (Status.INFO, 0), (Status.WARN, 1), (Status.FAIL, 1)]
)
def test_check_strict_exit_code(
    monkeypatch, flag: str, json_out: bool, status: Status, expected: int
) -> None:
    finding = CheckResult(
        check_id="stub", name="Stub", category="test", status=status, summary="Example finding"
    )
    check = SimpleNamespace(run=lambda: finding)
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: [check])

    output_args = ["--json"] if json_out else []
    strict_result = runner.invoke(app, ["check", flag, *output_args])
    default_result = runner.invoke(app, ["check", *output_args])

    assert strict_result.exit_code == expected
    assert default_result.exit_code == int(not json_out and status == Status.FAIL)
    if json_out:
        assert json.loads(strict_result.stdout) == [finding.to_dict()]


def _summary_only_checks(statuses: list[Status]) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            run=lambda status=status, i=i: CheckResult(
                check_id=f"stub-{i}", name=f"Stub {i}", category="test", status=status,
                summary=f"Finding {i}", details=["detail line"], fix_hint="Do something",
            )
        )
        for i, status in enumerate(statuses)
    ]


def test_check_plain_renders_unstyled_ascii_tags_in_table_and_details(monkeypatch) -> None:
    checks = _summary_only_checks(list(Status))
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: checks)
    monkeypatch.setenv("FORCE_COLOR", "1")

    result = runner.invoke(app, ["check", "--plain", "--verbose", "--benchmark"], color=True)

    assert result.exit_code == 1  # The failing check still determines the exit code.
    assert result.stdout.isascii()
    assert "\x1b[" not in result.stdout
    for status in Status:
        assert result.stdout.count(f"[{status.value.upper()}]") == 2
    assert "Do something" in result.stdout
    assert "Time" in result.stdout


def test_check_plain_json_preserves_findings(monkeypatch) -> None:
    checks = _summary_only_checks([Status.WARN])
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: checks)
    monkeypatch.setenv("FORCE_COLOR", "1")

    result = runner.invoke(app, ["check", "--plain", "--json", "--strict"], color=True)

    assert result.exit_code == 1
    assert json.loads(result.stdout) == [checks[0].run().to_dict()]


@pytest.mark.parametrize("encoding", ["cp866", "cp1251", "ascii"])
@pytest.mark.parametrize("extra_args", [[], ["--no-color"]])
def test_check_legacy_encoding_matches_plain_output(monkeypatch, encoding, extra_args) -> None:
    checks = _summary_only_checks(list(Status))
    observed_encodings = []

    def discover(selected):
        observed_encodings.append(sys.stdout.encoding)
        return checks

    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", discover)
    monkeypatch.setattr("win_dev_doctor.cli.console", Console(force_terminal=True, width=80))
    monkeypatch.setenv("FORCE_COLOR", "1")
    # CliRunner replaces sys.stdout with a text stream using this encoding.
    legacy_runner = CliRunner(charset=encoding)

    automatic = legacy_runner.invoke(app, ["check", "--verbose", *extra_args], color=True)
    explicit = legacy_runner.invoke(app, ["check", "--verbose", "--plain", *extra_args], color=True)

    assert observed_encodings == [encoding, encoding]
    assert automatic.exit_code == explicit.exit_code == 1
    assert automatic.stdout == explicit.stdout
    assert automatic.stdout.isascii()
    assert "\x1b[" not in automatic.stdout
    for status in Status:
        assert automatic.stdout.count(f"[{status.value.upper()}]") == 2


@pytest.mark.parametrize("encoding", ["utf-8", "UTF8", "cp65001"])
def test_check_utf8_encoding_keeps_rich_status_badges(monkeypatch, encoding) -> None:
    checks = _summary_only_checks([Status.OK])
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: checks)
    monkeypatch.setattr("win_dev_doctor.cli.console", Console(force_terminal=True, width=80))

    result = CliRunner(charset=encoding).invoke(app, ["check"], color=True)

    assert result.exit_code == 0
    assert "Stub 0" in result.stdout
    if encoding != "cp65001":
        assert not result.stdout.isascii()
    assert "[OK]" not in result.stdout


def test_check_legacy_encoding_json_preserves_findings(monkeypatch) -> None:
    checks = _summary_only_checks([Status.WARN])
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: checks)
    monkeypatch.setattr("win_dev_doctor.cli.console", Console(force_terminal=True, width=80))

    result = CliRunner(charset="cp1251").invoke(app, ["check", "--json", "--strict"], color=True)

    assert result.exit_code == 1
    assert "\x1b[" not in result.stdout
    assert json.loads(result.stdout) == [checks[0].run().to_dict()]


def test_check_summary_only_prints_just_the_summary_line(monkeypatch) -> None:
    checks = _summary_only_checks([Status.OK, Status.OK, Status.INFO, Status.WARN])
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: checks)

    result = runner.invoke(app, ["check", "--summary-only", "--no-color", "--verbose"])

    assert result.exit_code == 0
    assert result.stdout == "Summary: 2 ok, 1 info, 1 warn, 0 fail\n"


@pytest.mark.parametrize(
    ("args", "statuses", "expected"),
    [
        ([], [Status.OK, Status.FAIL], 1),
        ([], [Status.WARN], 0),
        (["--strict"], [Status.WARN], 1),
        (["--strict"], [Status.OK, Status.INFO], 0),
    ],
)
def test_check_summary_only_keeps_exit_code(
    monkeypatch, args: list[str], statuses: list[Status], expected: int
) -> None:
    checks = _summary_only_checks(statuses)
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: checks)

    result = runner.invoke(app, ["check", "--summary-only", "--no-color", *args])

    assert result.exit_code == expected
    assert result.stdout.startswith("Summary: ")
    assert len(result.stdout.splitlines()) == 1


@pytest.mark.parametrize("flag", ["--quiet", "-q"])
def test_check_quiet(monkeypatch, flag: str) -> None:
    python = CheckResult(
        check_id="python",
        name="Python Check",
        category="test",
        status=Status.OK,
        summary="Python is installed",
    )

    git = CheckResult(
        check_id="git",
        name="Git Check",
        category="test",
        status=Status.WARN,
        summary="Git configuration needs attention",
    )

    node = CheckResult(
        check_id="node",
        name="Node Check",
        category="test",
        status=Status.INFO,
        summary="No version manager found",
    )

    docker = CheckResult(
        check_id="docker",
        name="Docker Check",
        category="test",
        status=Status.FAIL,
        summary="Docker is unavailable",
    )

    checks = [
        SimpleNamespace(run=lambda: python),
        SimpleNamespace(run=lambda: git),
        SimpleNamespace(run=lambda: node),
        SimpleNamespace(run=lambda: docker),
    ]

    monkeypatch.setattr(
        "win_dev_doctor.cli.discover_checks",
        lambda selected: checks,
    )

    result = runner.invoke(app, ["check", flag])

    assert result.exit_code == 1
    assert "Python Check" not in result.stdout
    assert "Node Check" not in result.stdout
    assert "Git Check" in result.stdout
    assert "Docker Check" in result.stdout

    assert "Summary: 1 ok, 1 info, 1 warn, 1 fail" in result.stdout
    normal_result = runner.invoke(app, ["check"])

    assert normal_result.exit_code == 1
    assert "Python Check" in normal_result.stdout
    assert "Node Check" in normal_result.stdout
    assert "Git Check" in normal_result.stdout
    assert "Docker Check" in normal_result.stdout


def test_path_json() -> None:
    result = runner.invoke(app, ["path", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert "total_entries" in data
    assert "missing" in data
    assert "duplicates" in data


def test_ports_json() -> None:
    result = runner.invoke(app, ["ports", "--json"])
    assert result.exit_code == 0
    data = json.loads(result.stdout)
    assert isinstance(data, list)


def test_report_markdown(tmp_path) -> None:
    out_file = tmp_path / "doctor.md"
    result = runner.invoke(app, ["report", "--output", str(out_file)])
    assert result.exit_code == 0
    content = out_file.read_text(encoding="utf-8")
    assert "# win-dev-doctor Report" in content
    assert "| Status | Check | Summary |" in content


def test_report_only_subset(tmp_path) -> None:
    out_file = tmp_path / "doctor.md"
    result = runner.invoke(app, ["report", "--output", str(out_file), "--only", "path,git"])
    assert result.exit_code == 0
    content = out_file.read_text(encoding="utf-8")
    assert "# win-dev-doctor Report" in content
    assert "| Status | Check | Summary |" in content
    assert "PATH Health" in content
    assert "Git Windows Config" in content
    assert "Active Dev Ports" not in content


def test_report_only_invalid() -> None:
    result = runner.invoke(app, ["report", "--only", "nonexistent"])
    assert result.exit_code == 1
    assert "No matching checks found" in result.stdout


def test_report_html_autodetect(tmp_path) -> None:
    out_file = tmp_path / "doctor.html"
    result = runner.invoke(app, ["report", "--output", str(out_file)])
    assert result.exit_code == 0
    content = out_file.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in content
    assert "win-dev-<span>doctor</span> report" in content


def test_report_html_subset(tmp_path) -> None:
    out_file = tmp_path / "doctor.html"
    result = runner.invoke(app, ["report", "--output", str(out_file), "--only", "path,git"])
    assert result.exit_code == 0
    content = out_file.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in content
    assert "win-dev-<span>doctor</span> report" in content
    assert "PATH Health" in content
    assert "Git Windows Config" in content
    assert "Active Dev Ports" not in content


@pytest.mark.parametrize("flag", ["--quiet", "-q"])
def test_report_quiet_suppresses_output_message(tmp_path, monkeypatch, flag: str) -> None:
    finding = CheckResult(
        check_id="stub", name="Stub Check", category="test", status=Status.OK, summary="All good"
    )
    monkeypatch.setattr(
        "win_dev_doctor.cli.discover_checks",
        lambda selected_ids=None: [SimpleNamespace(run=lambda: finding)],
    )
    out_file = tmp_path / "doctor.md"

    quiet_result = runner.invoke(app, ["report", "--output", str(out_file), flag])
    assert quiet_result.exit_code == 0
    assert quiet_result.stdout == ""
    content = out_file.read_text(encoding="utf-8")
    assert "# win-dev-doctor Report" in content
    assert "Stub Check" in content

    normal_result = runner.invoke(app, ["report", "--output", str(out_file)])
    assert normal_result.exit_code == 0
    assert "Report written to" in normal_result.stdout


@pytest.mark.parametrize("flag", ["--quiet", "-q"])
def test_report_quiet_suppresses_bundle_message(tmp_path, monkeypatch, flag: str) -> None:
    finding = CheckResult(
        check_id="stub", name="Stub Check", category="test", status=Status.OK, summary="All good"
    )
    monkeypatch.setattr(
        "win_dev_doctor.cli.discover_checks",
        lambda selected_ids=None: [SimpleNamespace(run=lambda: finding)],
    )
    monkeypatch.setattr(
        "win_dev_doctor.cli.inspect_path",
        lambda: SimpleNamespace(entries=[], missing=[], duplicates=[], shadows={}),
    )
    bundle_path = tmp_path / "diag.zip"

    result = runner.invoke(app, ["report", "--bundle", str(bundle_path), flag])
    assert result.exit_code == 0
    assert result.stdout == ""
    assert bundle_path.exists()


def test_report_quiet_keeps_stdout_report_without_output(monkeypatch) -> None:
    finding = CheckResult(
        check_id="stub", name="Stub Check", category="test", status=Status.OK, summary="All good"
    )
    monkeypatch.setattr(
        "win_dev_doctor.cli.discover_checks",
        lambda selected_ids=None: [SimpleNamespace(run=lambda: finding)],
    )

    result = runner.invoke(app, ["report", "--quiet"])
    assert result.exit_code == 0
    assert "# win-dev-doctor Report" in result.stdout
    assert "Stub Check" in result.stdout


def test_setup_status_inspects_all_clients_without_writing(tmp_path, monkeypatch) -> None:
    clients = (
        "claude-code", "claude-desktop", "cursor", "vscode", "windsurf",
        "zed", "cline", "roo-code", "gemini-cli",
    )
    paths = {cid: tmp_path / cid / "config.json" for cid in clients}
    monkeypatch.setattr("win_dev_doctor.mcp_setup.resolve_client_path", paths.__getitem__)
    monkeypatch.setattr("win_dev_doctor.cli.console", Console(width=180, color_system=None))
    fixtures = {
        "claude-code": {"mcpServers": {"other": {"command": "other"}}},
        "cursor": {"mcpServers": {"win-dev-doctor": {"command": "missing-wdd-launcher"}}},
        "vscode": {"servers": {"win-dev-doctor": {"command": sys.executable}}},
    }
    for cid, config in fixtures.items():
        paths[cid].parent.mkdir()
        paths[cid].write_text(json.dumps(config), encoding="utf-8-sig")
    originals = {p: p.read_bytes() for p in paths.values() if p.exists()}

    result = runner.invoke(app, ["setup", "--status"])

    assert result.exit_code == 0
    expected = {
        "Claude Desktop": "missing", "Claude Code": "missing", "Cursor": "stale", "VS Code": "registered",
        "Windsurf": "missing", "Zed": "missing", "Cline for VS Code": "missing",
        "Roo Code for VS Code": "missing", "Gemini CLI": "missing",
    }
    for client, status in expected.items():
        assert any(client in line and status in line for line in result.stdout.splitlines())
    assert not paths["claude-desktop"].parent.exists()
    assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == originals


def test_setup_status_reports_invalid_config_for_selected_client(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".mcp.json").write_text("{invalid", encoding="utf-8")
    result = runner.invoke(app, ["setup", "--status", "--client", "claude-code"])
    assert result.exit_code == 1
    assert "error" in result.stdout
    assert "Cursor" not in result.stdout
    assert (tmp_path / ".mcp.json").read_text(encoding="utf-8") == "{invalid"


def test_setup_dry_run_explicit_client(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["setup", "--client", "claude-code", "--dry-run"])
    assert result.exit_code == 0
    assert "added" in result.stdout
    assert not (tmp_path / ".mcp.json").exists()


def test_config_json_lists_supported_clients(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(app, ["config", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    ids = {item["id"] for item in payload}
    assert {"claude-desktop", "claude-code", "cursor", "vscode"}.issubset(ids)


def test_ports_watch_runs_one_cycle(monkeypatch) -> None:
    def _stop(_secs: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("win_dev_doctor.cli.list_listening_ports", lambda **kwargs: [])
    monkeypatch.setattr("win_dev_doctor.cli.time.sleep", _stop)
    result = runner.invoke(app, ["ports", "--watch", "--interval", "0.2"])
    assert result.exit_code == 0


def _fake_listening_ports(monkeypatch, entries: list) -> list[dict]:
    calls: list[dict] = []

    def _list(**kwargs):
        calls.append(kwargs)
        return entries

    monkeypatch.setattr("win_dev_doctor.cli.list_listening_ports", _list)
    return calls


def test_ports_count_prints_only_the_number(monkeypatch) -> None:
    entries = [
        SimpleNamespace(port=3000, address="127.0.0.1", pid=10, process_name="node.exe", exe=None),
        SimpleNamespace(port=5432, address="0.0.0.0", pid=20, process_name="postgres.exe", exe=None),
    ]
    calls = _fake_listening_ports(monkeypatch, entries)
    result = runner.invoke(app, ["ports", "--count"])
    assert result.exit_code == 0
    assert result.stdout == "2\n"
    assert calls == [{"dev_only": True, "port_filter": None}]


def test_ports_count_is_zero_when_nothing_listens(monkeypatch) -> None:
    _fake_listening_ports(monkeypatch, [])
    result = runner.invoke(app, ["ports", "--count"])
    assert result.exit_code == 0
    assert result.stdout == "0\n"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--all"], {"dev_only": False, "port_filter": None}),
        (["--port", "8080"], {"dev_only": False, "port_filter": 8080}),
    ],
)
def test_ports_count_respects_filters(monkeypatch, args: list[str], expected: dict) -> None:
    calls = _fake_listening_ports(monkeypatch, [])
    result = runner.invoke(app, ["ports", "--count", *args])
    assert result.exit_code == 0
    assert calls == [expected]


def test_ports_count_wins_over_json(monkeypatch) -> None:
    entries = [SimpleNamespace(port=3000, address="127.0.0.1", pid=10, process_name="node.exe", exe=None)]
    _fake_listening_ports(monkeypatch, entries)
    result = runner.invoke(app, ["ports", "--count", "--json"])
    assert result.exit_code == 0
    assert result.stdout == "1\n"


def test_ports_count_cannot_be_combined_with_watch(monkeypatch) -> None:
    _fake_listening_ports(monkeypatch, [])
    result = runner.invoke(app, ["ports", "--watch", "--count"])
    assert result.exit_code == 2
    assert "--watch cannot be combined with --count" in result.output


def test_report_bundle_creates_redacted_zip(tmp_path) -> None:
    import zipfile

    bundle_path = tmp_path / "diag.zip"
    result = runner.invoke(app, ["report", "--only", "path,git", "--bundle", str(bundle_path)])
    assert result.exit_code == 0
    assert bundle_path.exists()
    with zipfile.ZipFile(bundle_path, "r") as zf:
        names = set(zf.namelist())
        assert {"report.html", "report.md", "checks.json", "path.json"}.issubset(names)
        assert "<!DOCTYPE html>" in zf.read("report.html").decode("utf-8")
        checks_data = json.loads(zf.read("checks.json").decode("utf-8"))
        assert len(checks_data) == 2


def test_check_benchmark_json_includes_duration_ms() -> None:
    result = runner.invoke(app, ["check", "--only", "path", "--benchmark", "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert len(payload) == 1
    assert isinstance(payload[0]["duration_ms"], float)
    assert payload[0]["duration_ms"] >= 0


def _make_stub_checks() -> list[SimpleNamespace]:
    items = [
        CheckResult(check_id="alpha-ok", name="Alpha OK", category="test", status=Status.OK, summary="ok"),
        CheckResult(
            check_id="zeta-warn", name="Zeta Warn", category="test", status=Status.WARN, summary="warn"
        ),
        CheckResult(
            check_id="mid-fail", name="Mid Fail", category="test", status=Status.FAIL, summary="fail"
        ),
        CheckResult(
            check_id="beta-info", name="Beta Info", category="test", status=Status.INFO, summary="info"
        ),
    ]
    return [SimpleNamespace(run=lambda r=res: r) for res in items]


@pytest.mark.parametrize(
    ("sort_arg", "expected_ids"),
    [
        ("default", ["alpha-ok", "zeta-warn", "mid-fail", "beta-info"]),
        ("status", ["mid-fail", "zeta-warn", "beta-info", "alpha-ok"]),
        ("name", ["alpha-ok", "beta-info", "mid-fail", "zeta-warn"]),
    ],
)
def test_check_sort_orders_json_and_table(monkeypatch, sort_arg: str, expected_ids: list[str]) -> None:
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: _make_stub_checks())

    json_res = runner.invoke(app, ["check", "--sort", sort_arg, "--json"])
    assert json_res.exit_code == 0
    assert [item["id"] for item in json.loads(json_res.stdout)] == expected_ids

    table_res = runner.invoke(app, ["check", "--sort", sort_arg, "--no-color"])
    assert table_res.exit_code == 1  # mid-fail is Status.FAIL
    names_in_order = {
        "alpha-ok": "Alpha OK",
        "zeta-warn": "Zeta Warn",
        "mid-fail": "Mid Fail",
        "beta-info": "Beta Info",
    }
    positions = [table_res.stdout.index(names_in_order[cid]) for cid in expected_ids]
    assert positions == sorted(positions)


def test_check_sort_rejects_invalid_mode() -> None:
    result = runner.invoke(app, ["check", "--sort", "bogus"])
    assert result.exit_code != 0
    assert "Invalid sort mode" in result.output


def test_watch_once_alerts_on_port_and_low_disk(monkeypatch) -> None:
    monkeypatch.setattr(
        "win_dev_doctor.cli.list_listening_ports",
        lambda **kwargs: [SimpleNamespace(port=3000, pid=999, process_name="node.exe")],
    )
    monkeypatch.setattr(
        "win_dev_doctor.cli.shutil.disk_usage",
        lambda _p: SimpleNamespace(total=100 * 1024**3, used=95 * 1024**3, free=5 * 1024**3),
    )
    result = runner.invoke(app, ["watch", "--once", "--min-free-gb", "10"])
    assert result.exit_code == 0
    assert "Port 3000" in result.stdout
    assert "Low disk space" in result.stdout


def test_fix_symlinks_prints_developer_mode_guide() -> None:
    result = runner.invoke(app, ["fix", "--symlinks"])
    assert result.exit_code == 0
    assert "Developer Mode" in result.output


def _make_backups(backup_dir) -> None:
    backup_dir.mkdir()
    for stamp, user_path in (("20261201T080000Z", "old-path"), ("20261210T093000Z", "new-path")):
        (backup_dir / f"backup-{stamp}.json").write_text(
            json.dumps({"created_at": stamp, "user_path": user_path, "git_prev": {}}),
            encoding="utf-8",
        )


def _use_backup_dir(monkeypatch, backup_dir) -> list[str]:
    from win_dev_doctor import fixer

    written: list[str] = []
    monkeypatch.setattr(fixer, "write_user_path", lambda val, _t=None: written.append(val))
    monkeypatch.setattr("win_dev_doctor.cli.list_backups", partial(fixer.list_backups, backup_dir=backup_dir))
    monkeypatch.setattr(
        "win_dev_doctor.cli.restore_backup", partial(fixer.restore_backup, backup_dir=backup_dir)
    )
    return written


def test_fix_list_backups_newest_first(monkeypatch, tmp_path) -> None:
    backup_dir = tmp_path / "backups"
    _make_backups(backup_dir)
    _use_backup_dir(monkeypatch, backup_dir)

    result = runner.invoke(app, ["fix", "--list-backups"])

    assert result.exit_code == 0
    newer = result.output.index("backup-20261210T093000Z.json")
    assert newer < result.output.index("backup-20261201T080000Z.json")
    assert "2026-12-10 09:30:00 UTC" in result.output


def test_fix_list_backups_when_none(monkeypatch, tmp_path) -> None:
    _use_backup_dir(monkeypatch, tmp_path / "missing")

    result = runner.invoke(app, ["fix", "--list-backups"])

    assert result.exit_code == 0
    assert "No backups found" in result.output


def test_fix_restore_named_backup(monkeypatch, tmp_path) -> None:
    backup_dir = tmp_path / "backups"
    _make_backups(backup_dir)
    written = _use_backup_dir(monkeypatch, backup_dir)

    result = runner.invoke(app, ["fix", "--restore", "backup-20261201T080000Z.json"])

    assert result.exit_code == 0
    assert "Restored backup" in result.output
    assert written == ["old-path"]


@pytest.mark.parametrize("name", ["backup-20990101T000000Z.json", "../backup-20261201T080000Z.json"])
def test_fix_restore_rejects_unknown_or_path_like_name(monkeypatch, tmp_path, name) -> None:
    backup_dir = tmp_path / "backups"
    _make_backups(backup_dir)
    written = _use_backup_dir(monkeypatch, backup_dir)

    result = runner.invoke(app, ["fix", "--restore", name])

    assert result.exit_code == 1
    assert "Cannot restore" in result.output
    assert written == []


def test_fix_restore_conflicts_with_rollback(monkeypatch, tmp_path) -> None:
    backup_dir = tmp_path / "backups"
    _make_backups(backup_dir)
    written = _use_backup_dir(monkeypatch, backup_dir)

    result = runner.invoke(app, ["fix", "--rollback", "--restore", "backup-20261201T080000Z.json"])

    assert result.exit_code == 2
    assert written == []


@pytest.fixture
def wsl_fix_env(monkeypatch, tmp_path):
    """Run `wdd fix --wslconfig` as on Windows with USERPROFILE and backups under tmp_path."""
    from win_dev_doctor import fixer

    home = tmp_path / "home"
    home.mkdir()
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(fixer.sys, "platform", "win32")
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(fixer, "_total_memory_bytes", lambda: 32 * 1024**3)
    calls: list[dict] = []

    def apply(**kwargs):
        calls.append(kwargs)
        return fixer.apply_fixes(**kwargs, backup_dir=backup_dir)

    monkeypatch.setattr("win_dev_doctor.cli.apply_fixes", apply)
    monkeypatch.setattr("win_dev_doctor.cli.rollback_last_fix", partial(fixer.rollback_last_fix, backup_dir))
    return SimpleNamespace(home=home, target=home / ".wslconfig", backup_dir=backup_dir, calls=calls)


def test_fix_wslconfig_dry_run_previews_without_writing(wsl_fix_env) -> None:
    wsl_fix_env.target.write_text("[wsl2]\nmemory=12GB\n", encoding="utf-8")

    result = runner.invoke(app, ["fix", "--wslconfig", "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "[wsl2] swap=2GB" in result.output
    assert "[experimental] autoMemoryReclaim=gradual" in result.output
    assert "[experimental] sparseVhd=true" in result.output
    assert "keep your value 12GB" in result.output
    assert "Dry run" in result.output
    assert wsl_fix_env.target.read_text(encoding="utf-8") == "[wsl2]\nmemory=12GB\n"
    assert not wsl_fix_env.backup_dir.exists()
    assert all(c["fix_path"] is False and c["fix_git"] is False for c in wsl_fix_env.calls)


def test_fix_wslconfig_apply_then_rollback_removes_created_file(wsl_fix_env) -> None:
    result = runner.invoke(app, ["fix", "--wslconfig", "--yes"])

    assert result.exit_code == 0, result.output
    assert "Backup saved" in result.output
    assert "wsl --shutdown" in result.output
    assert "memory=8GB" in wsl_fix_env.target.read_text(encoding="utf-8")
    assert len(list(wsl_fix_env.backup_dir.glob("backup-*.json"))) == 1

    rolled = runner.invoke(app, ["fix", "--rollback"])

    assert rolled.exit_code == 0, rolled.output
    assert not wsl_fix_env.target.exists()


def test_fix_wslconfig_asks_before_writing(wsl_fix_env) -> None:
    result = runner.invoke(app, ["fix", "--wslconfig"], input="n\n")

    assert result.exit_code == 0
    assert "Aborted" in result.output
    assert not wsl_fix_env.target.exists()
    assert not wsl_fix_env.backup_dir.exists()


def test_fix_wslconfig_nothing_to_change(wsl_fix_env) -> None:
    original = "[wsl2]\nmemory=4GB\nswap=0\n[experimental]\nautoMemoryReclaim=disabled\nsparseVhd=false\n"
    wsl_fix_env.target.write_text(original, encoding="utf-8")

    result = runner.invoke(app, ["fix", "--wslconfig", "--yes"])

    assert result.exit_code == 0, result.output
    assert "already sets" in result.output
    assert wsl_fix_env.target.read_text(encoding="utf-8") == original
    assert not wsl_fix_env.backup_dir.exists()


def test_fix_wslconfig_reports_unreadable_file(wsl_fix_env) -> None:
    wsl_fix_env.target.write_bytes("[wsl2]\n".encode("utf-16"))

    result = runner.invoke(app, ["fix", "--wslconfig", "--yes"])

    assert result.exit_code == 1
    assert "Cannot update" in result.output
    assert not wsl_fix_env.backup_dir.exists()


def test_fix_wslconfig_is_windows_only(monkeypatch, wsl_fix_env) -> None:
    from win_dev_doctor import fixer

    monkeypatch.setattr(fixer.sys, "platform", "linux")

    result = runner.invoke(app, ["fix", "--wslconfig", "--yes"])

    assert result.exit_code == 0
    assert "Windows-only" in result.output
    assert not wsl_fix_env.target.exists()


@pytest.mark.parametrize(
    "extra",
    [
        ["--rollback"],
        ["--list-backups"],
        ["--restore", "backup-20261201T080000Z.json"],
        ["--symlinks"],
        ["--no-path"],
        ["--no-git"],
        ["--interactive"],
    ],
)
def test_fix_wslconfig_rejects_other_fix_options(monkeypatch, wsl_fix_env, extra) -> None:
    from win_dev_doctor import fixer

    # The check runs before any platform check; a faked win32 breaks click's lazy imports on error output.
    monkeypatch.setattr(fixer.sys, "platform", "linux")
    wsl_fix_env.target.write_text("[wsl2]\nmemory=4GB\n", encoding="utf-8")

    result = runner.invoke(app, ["fix", "--wslconfig", "--yes", *extra])

    import re

    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    import re

    assert result.exit_code == 2, result.output
    assert "--wslconfig" in plain_output
    assert wsl_fix_env.calls == []
    assert wsl_fix_env.target.read_text(encoding="utf-8") == "[wsl2]\nmemory=4GB\n"
    assert not wsl_fix_env.backup_dir.exists()


def test_tui_quits_on_q() -> None:
    result = runner.invoke(app, ["tui"], input="q\n")
    assert result.exit_code == 0
    assert "win-dev-doctor TUI" in result.output


def test_mcp_invalid_transport_exits_2() -> None:
    result = runner.invoke(app, ["mcp", "--transport", "grpc"])
    assert result.exit_code == 2


@pytest.mark.parametrize("option", ["--category", "-c"])
def test_check_filters_category_before_running_checks(monkeypatch, option) -> None:
    def skipped():
        pytest.fail("check from a different category was run")

    checks = [
        SimpleNamespace(category="runtime", run=skipped),
        SimpleNamespace(
            category="toolchain",
            run=lambda: CheckResult("supported", "Supported", "toolchain", Status.OK, "ready"),
        ),
    ]

    def discover(selected):
        assert selected == ["supported", "other"]
        return checks

    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", discover)
    result = runner.invoke(app, ["check", option, " Toolchain ", "--only", "supported,other", "--json"])
    assert result.exit_code == 0, result.output
    assert [item["id"] for item in json.loads(result.output)] == ["supported"]


def test_check_missing_category_matches_no_checks_error(monkeypatch) -> None:
    monkeypatch.setattr(
        "win_dev_doctor.cli.discover_checks", lambda selected: [SimpleNamespace(category="runtime")]
    )
    result = runner.invoke(app, ["check", "--category", "absent"])
    assert result.exit_code == 1
    assert "No matching checks" in result.output


@pytest.mark.parametrize("args", [[], ["--force"], ["-f"]])
def test_init_writes_default_checks(tmp_path, monkeypatch, args) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("WDD_CONFIG", str(tmp_path / "absent.toml"))
    if args:
        (tmp_path / ".wdd.toml").write_text('[wdd]\nchecks = ["docker"]\n', encoding="utf-8")

    result = runner.invoke(app, ["init", *args])

    assert result.exit_code == 0, result.output
    assert "Created .wdd.toml" in result.output
    assert load_project_config().checks == ("path", "env", "git", "ports")


def test_init_creates_wdd_toml(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    result = runner.invoke(app, ["init"])
    assert result.exit_code == 0, result.output
    content = (tmp_path / ".wdd.toml").read_text(encoding="utf-8")
    assert "python_launcher" in content
    assert "ruff_tool" in content


def test_init_refuses_overwrite_without_force(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    config = tmp_path / ".wdd.toml"
    original = b"# Keep my settings\r\n[wdd]\r\nchecks = []\r\n"
    config.write_bytes(original)

    result = runner.invoke(app, ["init"])

    assert result.exit_code == 1
    assert "already exists" in result.output
    assert "--force" in result.output
    assert config.read_bytes() == original


@pytest.mark.parametrize("flag", ["--overwrite", "--output"])
def test_init_rejects_invalid_options_without_writing(tmp_path, monkeypatch, flag) -> None:
    monkeypatch.chdir(tmp_path)

    result = runner.invoke(app, ["init", flag])

    import re

    assert result.exit_code == 2, result.output
    plain_output = re.sub(r"\x1b\[[0-9;]*m", "", result.output)
    assert flag in plain_output
    assert not (tmp_path / ".wdd.toml").exists()


def test_fix_interactive_declines_all(monkeypatch) -> None:
    called = []
    monkeypatch.setattr("win_dev_doctor.cli._run_fix_flow", lambda **kw: called.append(kw))
    result = runner.invoke(app, ["fix", "--interactive"], input="n\nn\n")
    assert result.exit_code == 0, result.output
    assert "No fixes selected" in result.output
    assert called == []


def test_list_category_json() -> None:
    result = runner.invoke(app, ["list", "--category", "toolchain", "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert len(data) > 0
    assert all(item["category"].lower() == "toolchain" for item in data)


def test_check_markdown(monkeypatch) -> None:
    check = SimpleNamespace(
        id="sample",
        name="Sample",
        category="test",
        run=lambda: CheckResult("sample", "Sample", "test", Status.OK, "all good"),
    )
    monkeypatch.setattr("win_dev_doctor.cli.discover_checks", lambda selected: [check])
    result = runner.invoke(app, ["check", "--markdown"])
    assert result.exit_code == 0, result.output
    assert "| Status | Check | Summary |" in result.output
    assert "| OK | Sample (`sample`) | all good |" in result.output
