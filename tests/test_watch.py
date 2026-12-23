"""Tests for `wdd watch` and its change highlighting."""

from __future__ import annotations

import json
import re
from threading import Event, current_thread

import pytest
from typer.testing import CliRunner

from win_dev_doctor import cli
from win_dev_doctor.cli import app, build_watch_table
from win_dev_doctor.models import CheckResult, Status

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

runner = CliRunner()


class _FakeCheck:
    tags: tuple[str, ...] = ()

    def __init__(self, check_id: str, statuses: list[Status]) -> None:
        self.id = check_id
        self.name = check_id.title()
        self.category = "test"
        self._statuses = statuses
        self.calls = 0

    def run(self) -> CheckResult:
        status = self._statuses[min(self.calls, len(self._statuses) - 1)]
        self.calls += 1
        return CheckResult(self.id, self.name, self.category, status, f"{self.id} summary")


def _result(check_id: str, status: Status) -> CheckResult:
    return CheckResult(check_id, check_id.title(), "test", status, "summary")


def test_first_frame_marks_every_row_as_first_run() -> None:
    table = build_watch_table([_result("path", Status.WARN)], {}, frame=1, interval=10)
    assert table.row_count == 1
    assert table.title == "win-dev-doctor watch (frame 1, every 10s)"
    assert str(table.columns[-1]._cells[0]) == "first run"


def test_changed_status_is_highlighted() -> None:
    table = build_watch_table(
        [_result("path", Status.OK), _result("ports", Status.WARN)],
        {"path": Status.WARN, "ports": Status.WARN},
        frame=2,
        interval=5,
    )
    changes = [str(cell) for cell in table.columns[-1]._cells]
    assert changes == ["WARN → OK", ""]


def test_watch_frames_limit_and_sleep(monkeypatch) -> None:
    fake = _FakeCheck("path", [Status.WARN, Status.OK])
    monkeypatch.setattr(cli, "discover_checks", lambda selected=None: [fake])
    slept: list[float] = []
    monkeypatch.setattr(cli.time, "sleep", lambda seconds: slept.append(seconds))

    outcome = runner.invoke(app, ["watch", "--only", "path", "--frames", "2", "--interval", "1"])
    assert outcome.exit_code == 0, outcome.output
    assert fake.calls == 2
    assert slept == [1.0]
    assert "WARN → OK" in outcome.output


def test_watch_rejects_zero_frames() -> None:
    outcome = runner.invoke(app, ["watch", "--frames", "0"])
    assert outcome.exit_code == 2
    assert "frames" in _ANSI.sub("", outcome.output)


def test_watch_rejects_unknown_sort_mode() -> None:
    outcome = runner.invoke(app, ["watch", "--sort", "bogus"])
    assert outcome.exit_code == 2
    assert "sort" in _ANSI.sub("", outcome.output)


def test_watch_without_matching_checks_exits_1(monkeypatch) -> None:
    monkeypatch.setattr(cli, "discover_checks", lambda selected=None: [])
    outcome = runner.invoke(app, ["watch", "--only", "nope", "--frames", "1"])
    assert outcome.exit_code == 1
    assert "No matching checks" in outcome.output


def test_watch_is_registered() -> None:
    names = {cmd.name or cmd.callback.__name__ for cmd in app.registered_commands}
    assert "watch" in names


@pytest.mark.parametrize("extra", [[], ["--parallel", "--timeout", "10"]])
def test_check_watch_retries_only_remaining_failures(monkeypatch, extra) -> None:
    checks = [
        _FakeCheck("slow", [Status.FAIL, Status.FAIL, Status.OK]),
        _FakeCheck("healthy", [Status.OK]),
        _FakeCheck("fast", [Status.FAIL, Status.WARN]),
        _FakeCheck("optional", [Status.INFO]),
        _FakeCheck("warning", [Status.WARN]),
    ]
    monkeypatch.setattr(cli, "discover_checks", lambda selected: checks)
    sleeps: list[float] = []

    def wait(seconds: float) -> None:
        assert len(sleeps) < 2, "watch should have stopped after recovery"
        sleeps.append(seconds)

    monkeypatch.setattr(cli.time, "sleep", wait)
    outcome = runner.invoke(
        app, ["check", "--watch", "--interval", "0.2", "--json", "--sort", "name", *extra]
    )

    assert outcome.exit_code == 0, outcome.output
    assert sleeps == [0.2, 0.2]
    assert [chk.calls for chk in checks] == [3, 1, 2, 1, 1]
    assert [(row["id"], row["status"]) for row in json.loads(outcome.stdout)] == [
        ("fast", "warn"), ("healthy", "ok"), ("optional", "info"), ("slow", "ok"), ("warning", "warn")
    ]
    assert "FAIL fast: fast summary" in outcome.stderr
    assert "Resolved: fast" in outcome.stderr


def test_check_watch_uses_filtered_selection_and_strict_failures(monkeypatch) -> None:
    wanted = _FakeCheck("wanted", [Status.WARN, Status.OK])
    excluded = _FakeCheck("excluded", [Status.FAIL])
    other = _FakeCheck("other", [Status.FAIL])
    other.category = "other"
    untagged = _FakeCheck("untagged", [Status.FAIL])
    wanted.tags = excluded.tags = other.tags = ("chosen",)

    def discover(selected):
        assert selected == ["wanted", "excluded", "other", "untagged"]
        return [wanted, excluded, other, untagged]

    monkeypatch.setattr(cli, "discover_checks", discover)

    def wait(seconds: float) -> None:
        assert seconds == 5
        assert wanted.calls == 1

    monkeypatch.setattr(cli.time, "sleep", wait)
    outcome = runner.invoke(app, [
        "check", "--watch", "--strict", "--summary-only", "--no-color",
        "--only", "wanted,excluded,other,untagged", "--exclude", "excluded",
        "--category", "test", "--tag", "chosen",
    ])

    assert outcome.exit_code == 0, outcome.output
    assert outcome.stdout == "Summary: 1 ok, 0 info, 0 warn, 0 fail\n"
    assert [chk.calls for chk in (wanted, excluded, other, untagged)] == [2, 0, 0, 0]


def test_check_watch_no_failures_returns_immediately(monkeypatch) -> None:
    check = _FakeCheck("warning", [Status.WARN])
    monkeypatch.setattr(cli, "discover_checks", lambda selected: [check])
    monkeypatch.setattr(cli.time, "sleep", lambda _: pytest.fail("no retry needed"))
    outcome = runner.invoke(app, ["check", "--watch", "--no-color"])
    assert outcome.exit_code == 0, outcome.output
    assert check.calls == 1
    assert "Summary: 0 ok, 0 info, 1 warn, 0 fail" in outcome.stdout


def test_check_watch_empty_selection_does_not_wait(monkeypatch) -> None:
    monkeypatch.setattr(cli, "discover_checks", lambda selected: [])
    monkeypatch.setattr(cli.time, "sleep", lambda _: pytest.fail("no checks to retry"))
    outcome = runner.invoke(app, ["check", "--watch", "--only", "unknown"])
    assert outcome.exit_code == 1
    assert "No matching checks found" in outcome.output


def test_check_watch_does_not_overlap_timed_out_checks(monkeypatch) -> None:
    release = Event()
    workers = []

    class SlowCheck(_FakeCheck):
        def run(self) -> CheckResult:
            workers.append(current_thread())
            release.wait(timeout=5)
            return super().run()

    check = SlowCheck("slow", [Status.OK])
    monkeypatch.setattr(cli, "discover_checks", lambda selected: [check])
    ticks = 0

    def wait(seconds: float) -> None:
        nonlocal ticks
        ticks += 1
        assert ticks <= 2
        if ticks == 2:
            assert len(workers) == 1
            release.set()
            workers[0].join(timeout=1)

    monkeypatch.setattr(cli.time, "sleep", wait)
    try:
        outcome = runner.invoke(app, ["check", "--watch", "--timeout", "0.1", "--json"])
    finally:
        release.set()
    assert outcome.exit_code == 0, outcome.output
    assert "Timed out" in outcome.stderr
    assert json.loads(outcome.stdout)[0]["status"] == "ok"
    assert len(workers) == 2


def test_check_watch_interrupt_does_not_report_success(monkeypatch) -> None:
    check = _FakeCheck("broken", [Status.FAIL])
    monkeypatch.setattr(cli, "discover_checks", lambda selected: [check])

    def interrupt(seconds: float) -> None:
        assert seconds == 3600
        raise KeyboardInterrupt

    monkeypatch.setattr(cli.time, "sleep", interrupt)
    outcome = runner.invoke(app, ["check", "--watch", "--interval", "3600", "--json"])
    assert outcome.exit_code == 130
    assert "interrupted" in outcome.stderr
    assert outcome.stdout == ""
    assert check.calls == 1


@pytest.mark.parametrize("value", ["0", "-1", "0.19", "3601", "nan", "inf", "invalid"])
def test_check_watch_rejects_invalid_interval(value: str) -> None:
    outcome = runner.invoke(app, ["check", "--watch", "--interval", value])
    assert outcome.exit_code == 2
    assert "interval" in _ANSI.sub("", outcome.output)


def test_check_interval_requires_watch() -> None:
    outcome = runner.invoke(app, ["check", "--interval", "1"])
    assert outcome.exit_code == 2
    assert "--watch" in _ANSI.sub("", outcome.output)
