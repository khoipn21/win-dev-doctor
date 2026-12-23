"""CLI entrypoint for win-dev-doctor (`wdd`)."""

from __future__ import annotations

import codecs
import difflib
import json
import os
import platform
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from enum import Enum
from functools import partial
from pathlib import Path
from typing import Annotated

import typer
from rich import box
from rich.console import Console
from rich.live import Live
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from typer.completion import get_completion_script

from win_dev_doctor import __version__, admin_fixes
from win_dev_doctor.check_diff import read_statuses, status_change
from win_dev_doctor.checks.caches import (
    clean_cache_dir,
    format_bytes,
    scan_caches,
    summarize_caches_by_category,
)
from win_dev_doctor.checks.dev_tools import DevToolsCheck
from win_dev_doctor.checks.excluded_ports import ExcludedPortsCheck
from win_dev_doctor.checks.path_health import inspect_path
from win_dev_doctor.checks.ports import (
    DevPortsCheck,
    kill_port,
    list_listening_ports,
    list_named_processes,
    stop_named_processes,
)
from win_dev_doctor.command_output import decode_command_output
from win_dev_doctor.docker_ports import DockerBinding, containers_for_port, list_docker_bindings
from win_dev_doctor.fixer import apply_fixes, list_backups, restore_backup, rollback_last_fix
from win_dev_doctor.mcp_setup import CLIENTS, configure_client, detect_installed_clients, registration_status
from win_dev_doctor.models import BaseCheck, CheckResult, Status, check_tags
from win_dev_doctor.path_snapshot import collect_path_snapshot, diff_snapshot, export_snapshot
from win_dev_doctor.profile import detect_tool_versions, load_profile_file, render_profile_toml
from win_dev_doctor.project_config import ProjectConfig, load_project_config
from win_dev_doctor.registry import CheckConflict, discover_checks
from win_dev_doctor.reporter import (
    export_diagnostic_bundle,
    render_html_report,
    render_junit_report,
    render_markdown_report,
    render_sarif_report,
)
from win_dev_doctor.schemas import REPORT_SCHEMA
from win_dev_doctor.tool_lookup import normalize_process_path
from win_dev_doctor.workspace_bloat import remove_workspace_cache, scan_workspace

app = typer.Typer(
    name="wdd",
    help="Fast, modular CLI doctor for Windows developers.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)

console = Console()
NoColorOption = Annotated[
    bool,
    typer.Option("--no-color", help="Disable ANSI colors and styling for plain-text logs."),
]

STATUS_BADGE: dict[Status, str] = {
    Status.OK: "[bold green]OK[/bold green]",
    Status.INFO: "[bold cyan]INFO[/bold cyan]",
    Status.WARN: "[bold yellow]WARN[/bold yellow]",
    Status.FAIL: "[bold red]FAIL[/bold red]",
}

ASCII_STATUS_BADGE: dict[Status, str] = {s: f"[{s.value.upper()}]" for s in Status}

_ASCII_SYMBOL_MAP: tuple[tuple[str, str], ...] = (
    ("\u2705", "[OK]"),
    ("\u2713", "[OK]"),
    ("\u2714", "[OK]"),
    ("\u274c", "[FAIL]"),
    ("\u2717", "[FAIL]"),
    ("\u2718", "[FAIL]"),
    ("\u2716", "[FAIL]"),
    ("\u26a0\ufe0f", "[WARN]"),
    ("\u26a0", "[WARN]"),
    ("\u2139\ufe0f", "[INFO]"),
    ("\u2139", "[INFO]"),
    ("\u2192", "->"),
    ("\u2190", "<-"),
    ("\u2022", "*"),
    ("\u2014", "-"),
    ("\u2013", "-"),
    ("\u2026", "..."),
)


def _to_ascii(text: str) -> str:
    """Replace common Unicode symbols/emojis with ASCII equivalents and drop other non-ASCII."""
    out = text
    for src, dst in _ASCII_SYMBOL_MAP:
        out = out.replace(src, dst)
    return out.encode("ascii", "ignore").decode("ascii")

_STATUS_SORT_RANK: dict[Status, int] = {
    Status.FAIL: 0,
    Status.WARN: 1,
    Status.INFO: 2,
    Status.OK: 3,
}
_VALID_SORT_MODES = ("default", "status", "name")
_MAX_CHECK_TIMEOUT_SECONDS = 3600.0
_TIMEOUT_ENV_VAR = "WDD_CHECK_TIMEOUT"
_REG_TYPE_NAMES = {1: "REG_SZ", 2: "REG_EXPAND_SZ"}


def _no_color_requested(no_color: bool) -> bool:
    return no_color or bool(os.getenv("NO_COLOR"))


def _command_console(no_color: bool) -> Console:
    # Rich's NO_COLOR still permits styling such as bold and underline.
    if _no_color_requested(no_color):
        return Console(color_system=None, force_terminal=False)
    return console


def _resolve_check_timeout(value: float | None) -> float | None:
    """Resolve the per-check timeout from the CLI flag or ``WDD_CHECK_TIMEOUT``.

    A ``None`` result means checks run without a time limit, which keeps the
    historical behaviour for users who never ask for a timeout.
    """
    if value is None:
        raw = os.environ.get(_TIMEOUT_ENV_VAR, "").strip()
        if not raw:
            return None
        try:
            value = float(raw)
        except ValueError as exc:
            raise typer.BadParameter(
                f"Expected a number of seconds, got '{raw}'.", param_hint=_TIMEOUT_ENV_VAR
            ) from exc
        hint = _TIMEOUT_ENV_VAR
    else:
        hint = "--timeout"

    if not 0 < value <= _MAX_CHECK_TIMEOUT_SECONDS:
        raise typer.BadParameter(
            f"Timeout must be greater than 0 and at most {_MAX_CHECK_TIMEOUT_SECONDS:g} seconds.",
            param_hint=hint,
        )
    return value



def _project_settings() -> ProjectConfig:
    try:
        return load_project_config()
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(f"Invalid win-dev-doctor project configuration: {exc}") from exc


class CompletionShell(str, Enum):
    powershell = "powershell"
    pwsh = "pwsh"
    bash = "bash"
    zsh = "zsh"


def _powershell_profile(executable: str) -> Path | None:
    try:
        result = subprocess.run(
            [
                executable,
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $PROFILE.CurrentUserCurrentHost",
            ],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    output = decode_command_output(result.stdout).strip()
    if result.returncode != 0 or not output or not Path(output).is_absolute():
        return None
    return Path(output)


def _install_completion(shell: CompletionShell, script: str, *, yes: bool) -> None:
    if shell is CompletionShell.bash:
        script_path = Path.home() / ".config" / "wdd" / "completion.bash"
        line = "source ~/.config/wdd/completion.bash"
        profile: Path | None = Path.home() / ".bashrc"
    elif shell is CompletionShell.zsh:
        zsh_dir = Path(os.environ.get("ZDOTDIR") or Path.home())
        if not zsh_dir.is_absolute():
            console.print("[red]ZDOTDIR must be an absolute path; nothing was changed.[/red]")
            raise typer.Exit(code=1)
        profile = zsh_dir / ".zshrc"
        script_path = zsh_dir / ".config" / "wdd" / "completion.zsh"
        # Typer uses compdef. Initialize it only if the user's shell hasn't already done so.
        line = (
            "(( $+functions[compdef] )) || { autoload -Uz compinit && compinit; } "
            '&& source "${ZDOTDIR:-$HOME}/.config/wdd/completion.zsh"'
        )
    else:
        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            console.print("[red]LOCALAPPDATA is not set; nothing was changed.[/red]")
            raise typer.Exit(code=1)
        script_path = Path(local_app_data) / "wdd-completion.ps1"
        line = ". (Join-Path $env:LOCALAPPDATA 'wdd-completion.ps1')"
        profile = _powershell_profile(shell.value)
        if profile is None:
            console.print(f"[red]Could not read $PROFILE from `{shell.value}`; nothing was changed.[/red]")
            raise typer.Exit(code=1)

    existing = profile.read_text(encoding="utf-8-sig", errors="replace") if profile.is_file() else ""
    if line in (item.strip() for item in existing.splitlines()):
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text(script, encoding="utf-8", newline="\n")
        console.print(f"[green]Completion is already set up in[/green] {escape(str(profile))}")
        return

    backup = profile.with_name(profile.name + ".bak")
    console.print(f"Save the completion script to {escape(str(script_path))}")
    console.print(f"Append to {escape(str(profile))}: {escape(line)}")
    if profile.is_file():
        console.print(f"[dim]A backup will be saved to {escape(str(backup))}[/dim]")
    if not yes and not typer.confirm("Continue?", default=True):
        console.print("Aborted.")
        raise typer.Exit(code=0)

    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script, encoding="utf-8", newline="\n")
    if profile.is_file():
        shutil.copy2(profile, backup)
    profile.parent.mkdir(parents=True, exist_ok=True)
    separator = "\n" if existing and not existing.endswith("\n") else ""
    with profile.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{separator}{line}\n")
    console.print("[bold green]Completion installed.[/bold green] Open a new shell to use it.")


@app.command()
def completion(
    shell: Annotated[CompletionShell, typer.Argument(help="Shell to generate completion for.")],
    install: Annotated[
        bool,
        typer.Option("--install", help="Save the script and load it from .bashrc, .zshrc, or $PROFILE."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation prompt when using --install."),
    ] = False,
) -> None:
    """Print shell completion for Windows PowerShell, PowerShell 7, Git Bash, or Zsh."""
    template = "powershell" if shell is CompletionShell.pwsh else shell.value
    script = get_completion_script(prog_name="wdd", complete_var="_WDD_COMPLETE", shell=template)
    if install:
        _install_completion(shell, script, yes=yes)
        return
    typer.echo(script)


def _timed_check(
    check: BaseCheck,
    *,
    isolate_failure: bool = False,
    timeout: float | None = None,
    timed_out: dict[str, threading.Thread] | None = None,
) -> tuple[CheckResult, float]:
    started = time.perf_counter()
    finished: list[CheckResult] = []
    failures: list[Exception] = []

    def _run() -> None:
        try:
            finished.append(check.run())
        except Exception as error:
            failures.append(error)

    if timeout is None:
        _run()
    else:
        worker = threading.Thread(target=_run, name=f"wdd-check-{check.id}", daemon=True)
        worker.start()
        worker.join(timeout)
        if worker.is_alive():
            # The check is abandoned rather than killed: a stuck subprocess may
            # not be interruptible, so the report simply moves on without it.
            if timed_out is not None:
                timed_out[check.id] = worker
            return (
                CheckResult(
                    check.id,
                    check.name,
                    check.category,
                    Status.FAIL,
                    f"Timed out after {timeout:g}s",
                ),
                round((time.perf_counter() - started) * 1000, 2),
            )

    if failures:
        error = failures[0]
        if not isolate_failure:
            raise error
        result = CheckResult(
            check.id, check.name, check.category, Status.FAIL, f"Check raised {type(error).__name__}"
        )
    else:
        result = finished[0]
    return result, round((time.perf_counter() - started) * 1000, 2)


def _run_selected_checks(
    checks: list[BaseCheck],
    *,
    parallel: bool,
    timeout: float | None,
    watch_interval: float | None,
    failures: tuple[Status, ...],
    ascii_mode: bool,
) -> list[tuple[CheckResult, float]]:
    """Keep the latest result per selected check, in discovery order until the final sort."""
    watching = watch_interval is not None
    timed_out: dict[str, threading.Thread] | None = {} if watching and timeout is not None else None
    run = partial(_timed_check, isolate_failure=parallel or watching, timeout=timeout, timed_out=timed_out)

    def run_batch(batch: list[BaseCheck]) -> list[tuple[CheckResult, float]]:
        if not parallel:
            return [run(check) for check in batch]
        with ThreadPoolExecutor(max_workers=min(4, len(batch))) as executor:
            return list(executor.map(run, batch))

    if watch_interval is None:
        return run_batch(checks)

    try:
        pairs = run_batch(checks)
        pending = [i for i, (result, _) in enumerate(pairs) if result.status in failures]
        while pending:
            # Keep stdout a single complete report, even for JSON, SARIF and JUnit.
            for i in pending:
                result = pairs[i][0]
                line = f"{result.status.value.upper()} {result.check_id}: {result.summary}"
                typer.echo(_to_ascii(line) if ascii_mode else line, err=True)
            typer.echo(f"Retrying in {watch_interval:g}s (Ctrl+C to stop).", err=True)
            time.sleep(watch_interval)
            # A timeout leaves its daemon thread running. Never pile up workers for a stuck check.
            ready = pending
            if timed_out:
                ready = [
                    i for i in pending
                    if checks[i].id not in timed_out or not timed_out[checks[i].id].is_alive()
                ]
                if not ready:
                    continue
            retries = run_batch([checks[i] for i in ready])
            for i, pair in zip(ready, retries, strict=True):
                pairs[i] = pair
                if pair[0].status not in failures:
                    typer.echo(f"Resolved: {pair[0].check_id}", err=True)
            pending = [i for i in pending if pairs[i][0].status in failures]
        return pairs
    except KeyboardInterrupt:
        typer.echo("Check watch interrupted.", err=True)
        raise typer.Exit(code=130) from None


def _sort_check_pairs(
    pairs: list[tuple[CheckResult, float]],
    sort_by: str,
) -> list[tuple[CheckResult, float]]:
    if sort_by == "status":
        return sorted(pairs, key=lambda item: (_STATUS_SORT_RANK[item[0].status], item[0].name.lower()))
    if sort_by == "name":
        return sorted(pairs, key=lambda item: (item[0].name.lower(), item[0].check_id.lower()))
    return pairs


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"win-dev-doctor {__version__}")
        raise typer.Exit()


@app.callback()
def _root_callback(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            "-V",
            callback=_version_callback,
            is_eager=True,
            help="Show version and exit.",
        ),
    ] = False,
) -> None:
    """Fast, modular CLI doctor for Windows developers."""
    # A PATH entry that still carries its quotes (`"C:\Program Files\X"`) cannot be
    # matched by tool lookup or CreateProcess; drop the quotes from this process's copy.
    normalize_process_path()


@app.command()
def version(
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Show Python, platform, and discovered check count."),
    ] = False,
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit version, Python, platform, and check count as JSON."),
    ] = False,
    short: Annotated[
        bool,
        typer.Option("--short", help="Print only the bare semantic version string."),
    ] = False,
) -> None:
    """Show the win-dev-doctor version and optional diagnostic details."""
    if short:
        typer.echo(__version__)
        return
    if json_out:
        typer.echo(json.dumps({
            "version": __version__,
            "python": platform.python_version(),
            "platform": platform.platform(),
            "checks": len(discover_checks()),
        }, indent=2))
        return
    console.print(f"win-dev-doctor {__version__}")
    if verbose:
        console.print(f"Python: {platform.python_version()}")
        console.print(f"Platform: {platform.platform()}")
        console.print(f"Checks: {len(discover_checks())}")


@app.command()
def schema() -> None:
    """Print the JSON Schema for check --json and path --json reports."""
    typer.echo(json.dumps(REPORT_SCHEMA, indent=2))


def _collect_local_statuses(*, only: str | None = None, deep: bool = False) -> dict[str, Status]:
    """Run local health checks and map check IDs to their resulting statuses."""
    config = _project_settings()
    selected = only.split(",") if only else config.checks
    checks = discover_checks(selected, include_deep=True) if deep else discover_checks(selected)
    if not only and config.ignore:
        checks = [chk for chk in checks if chk.id.lower() not in config.ignore]
    for chk in checks:
        if config.dev_ports is not None and isinstance(chk, (DevPortsCheck, ExcludedPortsCheck)):
            chk.monitored_ports = config.dev_ports
        if config.tool_versions and isinstance(chk, DevToolsCheck):
            chk.expected_versions = config.tool_versions
    return {res.check_id: res.status for res, _ in (_timed_check(chk) for chk in checks)}


@app.command()
def diff(
    before: Annotated[
        Path | None,
        typer.Argument(help="Earlier `wdd check --json` report path."),
    ] = None,
    after: Annotated[
        Path | None,
        typer.Argument(help="Later `wdd check --json` report path."),
    ] = None,
    baseline: Annotated[
        Path | None,
        typer.Option(
            "--baseline",
            "-b",
            help="Compare live local `wdd check` results against a saved team baseline JSON report.",
        ),
    ] = None,
    only: Annotated[
        str | None,
        typer.Option(
            "--only",
            help="Comma-separated list of check IDs to run when using --baseline.",
        ),
    ] = None,
    deep: Annotated[
        bool,
        typer.Option("--deep", help="Include deep checks when running local checks for --baseline."),
    ] = False,
) -> None:
    """Compare check statuses in two saved reports or against a team baseline."""
    if baseline is not None:
        if before is not None or after is not None:
            raise typer.BadParameter(
                "Cannot combine --baseline with positional report paths.",
                param_hint="--baseline",
            )
        try:
            old = read_statuses(baseline)
        except ValueError as exc:
            raise typer.BadParameter(str(exc), param_hint="--baseline") from exc
        new = _collect_local_statuses(only=only, deep=deep)
        before_col, after_col = "Baseline", "Local"
    else:
        if only is not None:
            raise typer.BadParameter("--only requires --baseline.", param_hint="--only")
        if deep:
            raise typer.BadParameter("--deep requires --baseline.", param_hint="--deep")
        if before is None or after is None:
            raise typer.BadParameter(
                "Provide both <before> and <after> report paths, or use --baseline <file>."
            )
        try:
            old = read_statuses(before)
            new = read_statuses(after)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
        before_col, after_col = "Before", "After"

    table = Table("Check", before_col, after_col, "Change", title="Check status changes")
    for check_id in sorted(old.keys() | new.keys()):
        previous, current = old.get(check_id), new.get(check_id)
        if previous == current:
            continue
        table.add_row(
            Text(check_id),
            STATUS_BADGE[previous] if previous is not None else "-",
            STATUS_BADGE[current] if current is not None else "-",
            status_change(previous, current),
        )
    if table.row_count:
        console.print(table)
    else:
        console.print("No check status changes.")


@app.command()
def check(
    only: Annotated[
        str | None,
        typer.Option(
            "--only",
            help="Comma-separated list of check IDs to run (e.g. path,long-paths,git).",
        ),
    ] = None,
    exclude: Annotated[
        list[str] | None,
        typer.Option(
            "--exclude",
            "-x",
            help="Check ID(s) to skip (comma-separated or repeated, e.g. --exclude docker,wsl).",
        ),
    ] = None,
    category: Annotated[
        str | None,
        typer.Option("--category", "-c", help="Only run checks in this category (e.g. toolchain, windows)."),
    ] = None,
    tag: Annotated[
        list[str] | None,
        typer.Option(
            "--tag",
            "-t",
            help="Only run checks matching tag(s) (comma-separated or repeated, e.g. --tag python,docker).",
        ),
    ] = None,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Show detailed findings and fix hints."),
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option("--quiet", "-q", help="Show only warnings and failures."),
    ] = False,
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON output."),
    ] = False,
    report_format: Annotated[
        str,
        typer.Option("--format", help="Output format: table, sarif, or junit."),
    ] = "table",
    sarif_location: Annotated[
        str | None,
        typer.Option("--sarif-location", help="Repository-relative annotation file for SARIF results."),
    ] = None,
    strict: Annotated[
        bool,
        typer.Option(
            "--strict", "--fail-on-warn", help="Exit with code 1 if any check warns or fails."
        ),
    ] = False,
    deep: Annotated[
        bool,
        typer.Option("--deep", help="Include additional checks, such as the Windows application crash log."),
    ] = False,
    no_color: NoColorOption = False,
    plain: Annotated[
        bool,
        typer.Option("--plain", help="Use unstyled ASCII status tags and borders."),
    ] = False,
    ascii_mode: Annotated[
        bool,
        typer.Option(
            "--ascii",
            help=(
                "Replace box-drawing characters and Unicode/emoji symbols "
                "with plain ASCII ([OK], [FAIL], [WARN])."
            ),
        ),
    ] = False,
    benchmark: Annotated[
        bool,
        typer.Option("--benchmark", help="Measure and display per-check execution latency (ms)."),
    ] = False,
    sort_by: Annotated[
        str,
        typer.Option("--sort", help="Sort check results by 'default', 'status', or 'name'."),
    ] = "default",
    summary_only: Annotated[
        bool,
        typer.Option("--summary-only", help="Print only the final ok/info/warn/fail summary line."),
    ] = False,
    markdown: Annotated[
        bool,
        typer.Option("--markdown", help="Emit a compact Markdown report suitable for LLMs or issues."),
    ] = False,
    clipboard: Annotated[
        bool,
        typer.Option(
            "--clipboard",
            help=(
                "Copy the Markdown report to the clipboard (clip.exe on Windows, "
                "pbcopy/xclip/xsel/wl-copy elsewhere)."
            ),
        ),
    ] = False,
    parallel: Annotated[
        bool,
        typer.Option("--parallel", help="Run up to four checks concurrently; keep the same result order."),
    ] = False,
    timeout: Annotated[
        float | None,
        typer.Option(
            "--timeout",
            help=(
                "Mark a check as failed when it runs longer than this many seconds. "
                "Falls back to the WDD_CHECK_TIMEOUT environment variable."
            ),
        ),
    ] = None,
    watch: Annotated[
        bool,
        typer.Option("--watch", "-w", help="Retry failures until resolved (also warnings with --strict)."),
    ] = False,
    interval: Annotated[
        float | None,
        typer.Option("--interval", "-i", help="Seconds between --watch retries (0.2 to 3600, default 5)."),
    ] = None,
) -> None:
    """Run all Windows developer health checks."""
    if interval is not None:
        if not watch:
            raise typer.BadParameter("Requires --watch.", param_hint="--interval")
        if not 0.2 <= interval <= 3600:
            raise typer.BadParameter("Use an interval from 0.2 to 3600 seconds.", param_hint="--interval")
    format_mode = report_format.strip().lower()
    if format_mode not in ("table", "sarif", "junit"):
        raise typer.BadParameter("Choose table, sarif, or junit.", param_hint="--format")
    if format_mode != "table" and json_out:
        raise typer.BadParameter(f"Choose either --json or --format {format_mode}.", param_hint="--format")
    if clipboard and (json_out or format_mode != "table"):
        raise typer.BadParameter(
            "Copies the Markdown report only; drop --json or --format.",
            param_hint="--clipboard",
        )
    location = None
    if sarif_location is not None:
        if format_mode != "sarif":
            raise typer.BadParameter("Requires --format sarif.", param_hint="--sarif-location")
        location = Path(sarif_location.replace("\\", "/"))
        if location.is_absolute() or location.drive or ".." in location.parts or not location.is_file():
            raise typer.BadParameter(
                "Use an existing repository-relative file.", param_hint="--sarif-location"
            )

    sort_mode = sort_by.strip().lower()
    if sort_mode not in _VALID_SORT_MODES:
        raise typer.BadParameter(
            f"Invalid sort mode '{sort_by}'. Choose from: {', '.join(_VALID_SORT_MODES)}.",
            param_hint="--sort",
        )

    # Resolve codec aliases (including Windows cp65001) before choosing ASCII output.
    plain = plain or codecs.lookup(console.encoding).name != "utf-8"

    check_timeout = _resolve_check_timeout(timeout)
    output = _command_console(no_color or plain)
    config = _project_settings()
    selected = only.split(",") if only else config.checks
    checks = discover_checks(selected, include_deep=True) if deep else discover_checks(selected)
    if not only and config.ignore:
        checks = [check for check in checks if check.id.lower() not in config.ignore]
    if exclude:
        excluded_ids = {
            item.strip().lower()
            for raw in exclude
            for item in raw.split(",")
            if item.strip()
        }
        if excluded_ids:
            checks = [check for check in checks if check.id.lower() not in excluded_ids]
    if category is not None:
        wanted = category.strip().lower()
        checks = [chk for chk in checks if chk.category.lower() == wanted]
    if tag:
        wanted_tags = {
            item.strip().lower()
            for raw in tag
            for item in raw.split(",")
            if item.strip()
        }
        if wanted_tags:
            checks = [chk for chk in checks if check_tags(chk) & wanted_tags]
    for check in checks:
        if config.dev_ports is not None and isinstance(check, (DevPortsCheck, ExcludedPortsCheck)):
            check.monitored_ports = config.dev_ports
        if config.tool_versions and isinstance(check, DevToolsCheck):
            check.expected_versions = config.tool_versions
    if not checks:
        output.print("[red]No matching checks found.[/red] Run `wdd list` to see available IDs.")
        raise typer.Exit(code=1)

    failures = (Status.FAIL, Status.WARN) if strict else (Status.FAIL,)
    pairs = _run_selected_checks(
        checks,
        parallel=parallel,
        timeout=check_timeout,
        watch_interval=(interval or 5.0) if watch else None,
        failures=failures,
        ascii_mode=ascii_mode or plain,
    )

    pairs = _sort_check_pairs(pairs, sort_mode)
    results = [res for res, _ in pairs]
    timings_ms = [ms for _, ms in pairs]
    counts = {s: sum(1 for r in results if r.status == s) for s in Status}
    failed = any(counts[status] for status in failures)

    if format_mode == "sarif":
        typer.echo(render_sarif_report(results, location=location))
        if strict and failed:
            raise typer.Exit(code=1)
        return

    if format_mode == "junit":
        typer.echo(render_junit_report(results, timings_ms))
        if strict and failed:
            raise typer.Exit(code=1)
        return

    if markdown or clipboard:
        lines = ["| Status | Check | Summary |", "|---|---|---|"]
        for res in results:
            lines.append(f"| {res.status.value.upper()} | {res.name} (`{res.check_id}`) | {res.summary} |")
        text = "\n".join(lines)
        if clipboard:
            from win_dev_doctor.clipboard import ClipboardError, copy_to_clipboard

            try:
                copy_to_clipboard(text)
            except ClipboardError as exc:
                output.print(f"[red]{exc}[/red]")
                raise typer.Exit(code=2) from exc
            output.print(
                f"[green]Copied[/green] {len(lines)} lines ({len(text)} characters) to the clipboard."
            )
        if markdown:
            typer.echo(text)
        if strict and failed:
            raise typer.Exit(code=1)
        return

    if json_out:
        payload = []
        for res, ms in zip(results, timings_ms, strict=True):
            item = res.to_dict()
            if benchmark:
                item["duration_ms"] = ms
            payload.append(item)
        output.print_json(json.dumps(payload, indent=2))
        if strict and failed:
            raise typer.Exit(code=1)
        return

    summary_line = (
        f"Summary: [green]{counts[Status.OK]} ok[/green], "
        f"[cyan]{counts[Status.INFO]} info[/cyan], "
        f"[yellow]{counts[Status.WARN]} warn[/yellow], "
        f"[red]{counts[Status.FAIL]} fail[/red]"
    )
    if summary_only:
        output.print(summary_line)
        if failed:
            raise typer.Exit(code=1)
        return

    use_ascii = plain or ascii_mode
    badges = ASCII_STATUS_BADGE if use_ascii else STATUS_BADGE
    fmt_text = _to_ascii if ascii_mode else (lambda s: s)
    table = Table(
        title=f"win-dev-doctor v{__version__}",
        show_lines=False,
        expand=True,
        box=box.ASCII if use_ascii else box.HEAVY_HEAD,
    )
    table.add_column("Status", width=6, no_wrap=True)
    table.add_column("Check", style="bold", width=26, no_wrap=True)
    table.add_column("Summary")
    if benchmark:
        table.add_column("Time", justify="right", no_wrap=True)

    for res, ms in zip(results, timings_ms, strict=True):
        if quiet and res.status not in (Status.WARN, Status.FAIL):
            continue
        if benchmark:
            table.add_row(badges[res.status], fmt_text(res.name), fmt_text(res.summary), f"{ms:.1f} ms")
        else:
            table.add_row(badges[res.status], fmt_text(res.name), fmt_text(res.summary))

    output.print(table)

    actionable = [
        r
        for r in results
        if (verbose and (r.details or r.fix_hint)) or r.status in (Status.WARN, Status.FAIL)
    ]
    if actionable:
        output.print()
        for res in actionable:
            lines: list[str] = []
            for item in res.details:
                lines.append(f"  - {fmt_text(item)}")
            if res.fix_hint:
                lines.append(f"  [bold]Fix:[/bold] {fmt_text(res.fix_hint)}")
            if lines:
                output.print(
                    Panel(
                        "\n".join(lines),
                        title=f"{badges[res.status]} {fmt_text(res.name)} ({res.check_id})",
                        box=box.ASCII if use_ascii else box.ROUNDED,
                        border_style="yellow" if res.status == Status.WARN else "cyan",
                    )
                )

    output.print(f"\n{summary_line}")

    if failed:
        raise typer.Exit(code=1)


def build_watch_table(
    results: list[CheckResult],
    previous: dict[str, Status],
    *,
    frame: int = 0,
    interval: float = 5.0,
    ascii_mode: bool = False,
) -> Table:
    """Render one frame of `wdd watch`, marking rows whose status changed."""
    badges = ASCII_STATUS_BADGE if ascii_mode else STATUS_BADGE
    arrow = "->" if ascii_mode else "→"
    fmt_text = _to_ascii if ascii_mode else (lambda s: s)
    table = Table(
        title=f"win-dev-doctor watch (frame {frame}, every {interval:g}s)",
        show_lines=False,
        expand=True,
        box=box.ASCII if ascii_mode else box.HEAVY_HEAD,
    )
    table.add_column("Status", width=6, no_wrap=True)
    table.add_column("Check", style="bold", width=26, no_wrap=True)
    table.add_column("Summary")
    table.add_column("Change", width=12 if ascii_mode else 10, no_wrap=True)
    for res in results:
        before = previous.get(res.check_id)
        if before is None:
            change = Text("first run", style="dim")
        elif before != res.status:
            change = Text(f"{before.value.upper()} {arrow} {res.status.value.upper()}", style="bold")
        else:
            change = Text("")
        table.add_row(badges[res.status], fmt_text(res.name), fmt_text(res.summary), change)
    return table


def run_check_watch(
    checks: list,
    *,
    interval: float,
    frames: int | None,
    sort_mode: str,
    timeout: float | None,
    live: Live,
) -> None:
    """Drive the `wdd watch --only` loop; separated out so tests can fake the checks."""
    check_timeout = _resolve_check_timeout(timeout)
    previous: dict[str, Status] = {}
    frame = 0
    while True:
        frame += 1
        pairs = [_timed_check(chk, isolate_failure=True, timeout=check_timeout) for chk in checks]
        pairs = _sort_check_pairs(pairs, sort_mode)
        results = [res for res, _ in pairs]
        live.update(build_watch_table(results, previous, frame=frame, interval=interval))
        previous = {res.check_id: res.status for res in results}
        if frames is not None and frame >= frames:
            return
        time.sleep(max(0.2, interval))


@app.command("list")
def list_checks(
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit registered check metadata as JSON without running checks."),
    ] = False,
    category: Annotated[
        str | None,
        typer.Option("--category", help="Only list checks in this category (e.g. toolchain, windows)."),
    ] = None,
    count: Annotated[
        bool,
        typer.Option("--count", help="Print only the number of registered checks."),
    ] = False,
) -> None:
    """List all auto-discovered diagnostic checks."""
    conflicts: list[CheckConflict] = []
    checks = discover_checks(conflicts=conflicts)
    if category is not None:
        wanted = category.strip().lower()
        checks = [chk for chk in checks if chk.category.lower() == wanted]
    for conflict in conflicts:
        # Keep stdout machine-readable: --json and --count still work with plugins installed.
        typer.secho(f"Warning: {conflict.message()}", fg=typer.colors.YELLOW, err=True)
    if count:
        typer.echo(len(checks))
        return
    if json_out:
        typer.echo(json.dumps([
            {"id": chk.id, "category": chk.category, "name": chk.name, "description": chk.description}
            for chk in checks
        ], indent=2))
        return
    table = Table(title="Available Checks", expand=True)
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Category", style="magenta", no_wrap=True)
    table.add_column("Name", style="bold")
    table.add_column("Description")

    for chk in checks:
        table.add_row(chk.id, chk.category, chk.name, chk.description)

    console.print(table)


_CATEGORY_WHY_MATTERS: dict[str, str] = {
    "ai": "Ensures local AI runtimes and CLIs are reachable so agentic workflows run reliably.",
    "containers": "Catches container runtime and orchestration issues before builds or dev envs stall.",
    "environment": "Prevents broken PATH lookups, missing env vars, and shell startup surprises.",
    "git": "Prevents line-ending corruption, credential prompts, and slow repo operations in Git.",
    "network": "Surfaces proxy, TLS, DNS, and port conflicts that break package managers and servers.",
    "performance": "Identifies Defender, filesystem, and runtime bottlenecks that slow down builds.",
    "security": "Flags risky credential, SSH, or firewall settings before they leak secrets or block tools.",
    "storage": "Identifies disk bloat, cache buildup, and filesystem limits that degrade build speed.",
    "toolchain": "Verifies compilers, SDKs, and developer CLIs are installed and wired on PATH.",
    "windows": "Detects Windows-specific OS limits (paths, symlinks, WSL) that trip up dev tools.",
}

_AUTO_FIX_HINTS: dict[str, str] = {
    "path": "Run `wdd fix --path` to remove missing or duplicate PATH entries with a backup.",
    "git": "Run `wdd fix --git` to apply recommended Windows Git settings safely.",
    "wslconfig": "Run `wdd fix --wsl` to generate or update `.wslconfig` with sensible limits.",
    "long-paths": "Run `wdd admin-fix` in an elevated terminal to enable Win32 long paths.",
    "defender": "Run `wdd admin-fix` in an elevated terminal to add Defender workspace exclusions.",
    "symlinks": "Run `wdd admin-fix` in an elevated terminal to enable Developer Mode for symlinks.",
}


def _explain_payload(chk) -> dict[str, object]:
    description = (chk.description or "").strip() or (type(chk).__doc__ or "").strip() or chk.name
    why = (getattr(chk, "why", None) or "").strip() or _CATEGORY_WHY_MATTERS.get(
        chk.category.lower(),
        f"Validates the `{chk.category}` area of your dev environment to catch issues early.",
    )
    how_to_fix = (getattr(chk, "how_to_fix", None) or "").strip() or _AUTO_FIX_HINTS.get(
        chk.id.lower(),
        f"Run `wdd check --only {chk.id} --verbose` to inspect findings and follow the check's `fix_hint`.",
    )
    return {
        "id": chk.id,
        "name": chk.name,
        "category": chk.category,
        "deep": bool(chk.deep),
        "description": description,
        "why_it_matters": why,
        "how_to_fix": how_to_fix,
    }


@app.command("explain")
def explain_check(
    check_id: Annotated[
        str,
        typer.Argument(help="Check ID to explain (run `wdd list` to see available IDs)."),
    ],
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit check explanation as JSON."),
    ] = False,
) -> None:
    """Explain a check's description, why it matters, and how to fix issues it reports."""
    checks = discover_checks(include_deep=True)
    wanted = check_id.strip().lower()
    by_id = {chk.id.lower(): chk for chk in checks}
    chk = by_id.get(wanted)

    if chk is None:
        suggestions = difflib.get_close_matches(wanted, sorted(by_id.keys()), n=3, cutoff=0.5)
        msg = f"Unknown check ID: {check_id!r}."
        if suggestions:
            msg += f" Did you mean: {', '.join(suggestions)}?"
        msg += " Run `wdd list` to see all available check IDs."
        console.print(f"[red]{escape(msg)}[/red]")
        raise typer.Exit(code=1)

    payload = _explain_payload(chk)
    if json_out:
        typer.echo(json.dumps(payload, indent=2))
        return

    body = (
        f"[bold]Name:[/bold] {escape(str(payload['name']))}\n"
        f"[bold]Category:[/bold] {escape(str(payload['category']))}"
        f"{' (deep)' if payload['deep'] else ''}\n\n"
        f"[bold]Description:[/bold]\n{escape(str(payload['description']))}\n\n"
        f"[bold]Why it matters:[/bold]\n{escape(str(payload['why_it_matters']))}\n\n"
        f"[bold]How to fix:[/bold]\n{escape(str(payload['how_to_fix']))}"
    )
    console.print(Panel(body, title=f"Check: {escape(str(payload['id']))}", border_style="cyan"))


def _build_ports_table(
    entries: list,
    *,
    all_ports: bool,
    port: int | None,
    process: str | None = None,
    docker_bindings: list[DockerBinding] | None = None,
    verbose: bool = False,
) -> Table:
    title = (
        "Listening TCP Ports" if all_ports or port or process else "Listening Dev Ports (use --all for all)"
    )
    table = Table(title=title, expand=True)
    table.add_column("Port", style="bold cyan", justify="right", no_wrap=True)
    table.add_column("Bind", no_wrap=True)
    table.add_column("PID", justify="right", no_wrap=True)
    table.add_column("Process", style="bold")
    table.add_column("Executable", overflow="fold")
    if docker_bindings is not None:
        table.add_column("Docker container")
    if verbose:
        table.add_column("Command preview", overflow="fold")
    for e in entries:
        row: list[str | Text] = [str(e.port), e.address, str(e.pid), e.process_name, e.exe or "-"]
        if docker_bindings is not None:
            row.append(", ".join(containers_for_port(e, docker_bindings)) or "-")
        if verbose:
            row.append(Text(e.command_preview or "-"))
        table.add_row(*row)
    return table


@app.command()
def ports(
    all_ports: Annotated[
        bool,
        typer.Option("--all", "-a", help="Show all listening TCP ports, not just common dev ports."),
    ] = False,
    port: Annotated[
        int | None,
        typer.Option("--port", "-p", help="Filter by a specific port number."),
    ] = None,
    process: Annotated[
        str | None,
        typer.Option(
            "--process",
            help="Filter by listening process name (case-insensitive substring, e.g. node, python, docker).",
        ),
    ] = None,
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON output."),
    ] = False,
    watch: Annotated[
        bool,
        typer.Option("--watch", "-w", help="Live-refresh listening ports in the terminal."),
    ] = False,
    interval: Annotated[
        float,
        typer.Option("--interval", help="Refresh interval in seconds when using --watch."),
    ] = 2.0,
    count: Annotated[
        bool,
        typer.Option("--count", help="Print only the number of listening ports found."),
    ] = False,
    docker: Annotated[
        bool,
        typer.Option("--docker", help="Identify published TCP ports in the local Docker context."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Show a short command preview for the listening process."),
    ] = False,
    no_color: NoColorOption = False,
) -> None:
    """Inspect active listening TCP ports and owning processes."""
    console = _command_console(no_color)
    process_filter: str | None = None
    if process is not None:
        process_filter = process.strip()
        if not process_filter:
            raise typer.BadParameter("Process name filter must not be empty.", param_hint="--process")
    dev_only = not all_ports and port is None and process_filter is None
    monitored_ports = _project_settings().dev_ports if dev_only else None
    options: dict[str, object] = {}
    if monitored_ports is not None:
        options["dev_ports"] = monitored_ports
    if process_filter is not None:
        options["process_filter"] = process_filter

    def _scope_label() -> str:
        base = (
            f"port {port}"
            if port is not None
            else ("any port" if (all_ports or process_filter) else "common dev ports")
        )
        if process_filter:
            return f"{base} matching process '{process_filter}'"
        return base

    if watch:
        if json_out:
            console.print("[red]--watch cannot be combined with --json.[/red]")
            raise typer.Exit(code=2)
        if count:
            console.print("[red]--watch cannot be combined with --count.[/red]")
            raise typer.Exit(code=2)
        # Live can still emit cursor controls without colors. Print one snapshot per poll instead.
        display = (
            nullcontext() if _no_color_requested(no_color) else Live(console=console, refresh_per_second=2)
        )
        with display as live:
            update = console.print if live is None else live.update
            try:
                while True:
                    entries = list_listening_ports(dev_only=dev_only, port_filter=port, **options)
                    if entries:
                        bindings = list_docker_bindings() if docker else None
                        table = _build_ports_table(
                            entries,
                            all_ports=all_ports,
                            port=port,
                            process=process_filter,
                            docker_bindings=bindings,
                            verbose=verbose,
                        )
                        update(table)
                    else:
                        update(
                            Panel(
                                f"[green]No listening processes found on {escape(_scope_label())}.[/green]",
                                title="Port Monitor",
                            )
                        )
                    time.sleep(max(0.2, interval))
            except KeyboardInterrupt:
                return

    entries = list_listening_ports(dev_only=dev_only, port_filter=port, **options)

    if count:
        typer.echo(len(entries))
        return

    bindings = None
    if docker:
        bindings = list_docker_bindings() if entries else []
    if json_out:
        payload = [
            {
                "port": e.port,
                "address": e.address,
                "pid": e.pid,
                "process": e.process_name,
                "exe": e.exe,
                "cmdline": e.command_preview,
                **({"docker_containers": containers_for_port(e, bindings)} if bindings is not None else {}),
            }
            for e in entries
        ]
        console.print_json(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    if not entries:
        console.print(f"[green]No listening processes found on {escape(_scope_label())}.[/green]")
        if dev_only:
            console.print("Tip: pass `--all` to inspect every listening TCP port.")
        return

    console.print(
        _build_ports_table(
            entries,
            all_ports=all_ports,
            port=port,
            process=process_filter,
            docker_bindings=bindings,
            verbose=verbose,
        )
    )


@app.command()
def kill(
    port: Annotated[
        int | None,
        typer.Argument(help="TCP port number whose listening process should be terminated."),
    ] = None,
    name: Annotated[str | None, typer.Option("--name", help="Match an exact executable name.")] = None,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Force-kill immediately instead of graceful terminate."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation prompt."),
    ] = False,
    dry_run: Annotated[bool, typer.Option("--dry-run", help="List matches without stopping them.")] = False,
) -> None:
    """Terminate a process by TCP port or exact executable name."""
    if (port is None) == (name is None):
        raise typer.BadParameter("Choose exactly one TCP port or --name.")
    if name is not None:
        executable = name.strip()
        if not executable or any(char in executable for char in "\\/*?[]"):
            raise typer.BadParameter("Choose an exact executable name.", param_hint="--name")
        selected = list_named_processes(executable)
        if not selected:
            console.print("No matching processes found.")
            return
        preview = ", ".join(f"{item.name} (PID {item.pid})" for item in selected)
        if dry_run:
            console.print(Text(f"Would stop {preview}"))
            return
        if not yes and not typer.confirm(f"Stop {preview}?", default=False):
            console.print("Aborted.")
            return
        stopped, errors = stop_named_processes(selected, force=force)
        for item in stopped:
            console.print(Text(f"Stopped {item.name} (PID {item.pid})"))
        for error in errors:
            console.print(Text(f"Error: {error}", style="red"))
        if errors:
            raise typer.Exit(code=1)
        return

    matches = list_listening_ports(port_filter=port)
    if not matches:
        console.print(f"[yellow]Nothing is listening on port {port}.[/yellow]")
        raise typer.Exit(code=0)

    unique_procs = {(m.pid, m.process_name) for m in matches}
    proc_summary = ", ".join(f"{name} (PID {pid})" for pid, name in sorted(unique_procs))

    if dry_run:
        console.print(Text(f"Would stop {proc_summary} on port {port}"))
        return
    if not yes:
        confirmed = typer.confirm(f"Kill {proc_summary} on port {port}?", default=True)
        if not confirmed:
            console.print("Aborted.")
            raise typer.Exit(code=0)

    killed, errors = kill_port(port, force=force)
    for item in killed:
        console.print(f"[green]Killed[/green] {item.process_name} (PID {item.pid}) on port {item.port}")
    for err in errors:
        console.print(f"[red]Error:[/red] {err}")

    if errors:
        raise typer.Exit(code=1)


@app.command("path")
def path_cmd(
    show_all: Annotated[
        bool,
        typer.Option("--all", "-a", help="Print every PATH entry in order."),
    ] = False,
    fix: Annotated[
        bool,
        typer.Option("--fix", help="Back up and remove missing/duplicate entries from user PATH."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Skip confirmation prompt when using --fix."),
    ] = False,
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON output."),
    ] = False,
    no_color: NoColorOption = False,
    export: Annotated[
        Path | None, typer.Option("--export", help="Save user and system PATH to .json or .txt.")
    ] = None,
    diff: Annotated[
        Path | None, typer.Option("--diff", help="Compare current PATH to an exported snapshot.")
    ] = None,
) -> None:
    """Analyze Windows PATH for missing directories, duplicates, and shadowed binaries."""
    if export is not None or diff is not None:
        if (export is not None and diff is not None) or fix or show_all or json_out:
            raise typer.BadParameter("Use --export or --diff on its own.")
        try:
            snapshot = collect_path_snapshot()
            if export is not None:
                export_snapshot(export, snapshot)
                typer.echo(f"Saved PATH snapshot to {export}")
            elif diff is not None:
                typer.echo(diff_snapshot(diff, snapshot))
        except (OSError, ValueError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        return
    output = _command_console(no_color)
    if fix:
        _run_fix_flow(dry_run=False, yes=yes, fix_path=True, fix_git=False, output=output)
        return

    report = inspect_path()

    if json_out:
        output.print_json(
            json.dumps(
                {
                    "total_entries": len(report.entries),
                    "missing": report.missing,
                    "duplicates": report.duplicates,
                    "shadows": report.shadows,
                    "entries": report.entries if show_all else [],
                },
                indent=2,
            )
        )
        return

    output.print(f"[bold]PATH entries:[/bold] {len(report.entries)}")

    if report.missing:
        output.print(f"\n[bold yellow]Missing directories ({len(report.missing)}):[/bold yellow]")
        for item in report.missing:
            output.print(f"  - {item}")
    else:
        output.print("[green]No missing directories.[/green]")

    if report.duplicates:
        output.print(f"\n[bold yellow]Duplicate entries ({len(report.duplicates)}):[/bold yellow]")
        for item in report.duplicates:
            output.print(f"  - {item}")
    else:
        output.print("[green]No duplicate entries.[/green]")

    if report.shadows:
        output.print(f"\n[bold yellow]Shadowed binaries ({len(report.shadows)}):[/bold yellow]")
        for binary, locations in report.shadows.items():
            output.print(f"  - [bold]{binary}[/bold]:")
            for idx, loc in enumerate(locations):
                tag = "[green](active)[/green]" if idx == 0 else "[dim](shadowed)[/dim]"
                output.print(f"      {loc} {tag}")
    else:
        output.print("[green]No shadowed dev binaries detected.[/green]")

    if show_all:
        output.print("\n[bold]All PATH entries (in resolution order):[/bold]")
        for idx, entry in enumerate(report.entries, start=1):
            output.print(f"  {idx:>2}. {entry}")


@app.command()
def bloat(
    workspace: Annotated[
        Path, typer.Argument(help="Workspace root to scan.", file_okay=False, exists=True)
    ] = Path("."),
    older_than: Annotated[
        int | None, typer.Option("--older-than", min=0, help="Minimum age in days.")
    ] = None,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Preview matches without removing anything.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Remove matching directories.")] = False,
    json_out: Annotated[bool, typer.Option("--json", help="Emit JSON results.")] = False,
) -> None:
    """Find local build and dependency directories that use disk space."""
    try:
        caches = scan_workspace(workspace, older_than=older_than)
    except OSError as exc:
        raise typer.BadParameter(f"Unable to scan that workspace: {exc}") from exc

    rows = []
    for cache in caches:
        row = {
            "path": str(cache.path), "kind": cache.kind, "age_days": cache.age_days,
            "size_bytes": cache.size_bytes, "status": "preview",
        }
        if yes and not dry_run:
            try:
                remove_workspace_cache(workspace, cache)
                row["status"] = "removed"
            except (OSError, ValueError) as exc:
                row["status"] = "error"
                row["error"] = str(exc)
        rows.append(row)

    if json_out:
        typer.echo(json.dumps(rows, indent=2))
    else:
        table = Table("Directory", "Type", "Age", "Space", "Status", title="Workspace disk usage")
        for row in rows:
            table.add_row(
                Text(row["path"]), row["kind"], f"{row['age_days']} d", format_bytes(row["size_bytes"]),
                Text(row.get("error", row["status"])),
            )
        console.print(table if rows else "No matching workspace directories found.")
    if any(row["status"] == "error" for row in rows):
        raise typer.Exit(code=1)


@app.command()
def clean(
    target: Annotated[
        str | None,
        typer.Option("--target", "-t", help="Comma-separated cache IDs to clean (e.g. pip,uv,npm)."),
    ] = None,
    older_than: Annotated[
        int | None,
        typer.Option(
            "--older-than",
            min=0,
            help="Only clean cache files/directories not modified in the last N days.",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", "--list-only", help="Preview reclaimable space without deleting anything."),
    ] = False,
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Report cache sizes as JSON. Only clean if --yes is also given."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Delete without confirmation prompt."),
    ] = False,
    no_color: NoColorOption = False,
) -> None:
    """Measure and safely clean Windows developer package caches."""
    console = _command_console(no_color)
    caches = scan_caches(older_than_days=older_than)
    if target:
        wanted = {t.strip().lower() for t in target.split(",") if t.strip()}
        caches = [c for c in caches if c.id.lower() in wanted]

    if json_out:
        rows: list[dict[str, str | int]] = []
        for item in caches:
            row = {"id": item.id, "name": item.name, "path": str(item.path), "size_bytes": item.size_bytes}
            if yes and not dry_run:
                reclaimed, failed = clean_cache_dir(item.path, older_than_days=older_than)
                row.update(reclaimed_bytes=reclaimed, failed_items=failed)
            rows.append(row)
        typer.echo(json.dumps(rows, indent=2))
        return

    if not caches:
        console.print("[green]No matching non-empty developer caches found.[/green]")
        return

    table = Table(title="Developer Caches", expand=True)
    table.add_column("ID", style="bold cyan", no_wrap=True)
    table.add_column("Cache", style="bold")
    table.add_column("Size", justify="right", style="yellow", no_wrap=True)
    table.add_column("Path", overflow="fold")

    total_bytes = 0
    for item in caches:
        total_bytes += item.size_bytes
        table.add_row(item.id, item.name, format_bytes(item.size_bytes), str(item.path))

    console.print(table)
    console.print(f"\nTotal reclaimable: [bold yellow]{format_bytes(total_bytes)}[/bold yellow]")

    if dry_run:
        breakdown = Table(title="Size Breakdown by Category")
        breakdown.add_column("Category", style="bold cyan", no_wrap=True)
        breakdown.add_column("Caches", justify="right", no_wrap=True)
        breakdown.add_column("Size", justify="right", style="yellow", no_wrap=True)
        breakdown.add_column("Share", justify="right", no_wrap=True)
        for cat, count, cat_bytes in summarize_caches_by_category(caches):
            pct = (cat_bytes / total_bytes * 100.0) if total_bytes else 0.0
            breakdown.add_row(cat, str(count), format_bytes(cat_bytes), f"{pct:.1f}%")
        console.print()
        console.print(breakdown)
        console.print("[cyan]Dry run — no files were deleted.[/cyan]")
        return

    if not yes:
        prompt = f"Clean {len(caches)} cache folder(s) (~{format_bytes(total_bytes)})?"
        confirmed = typer.confirm(prompt, default=False)
        if not confirmed:
            console.print("Aborted.")
            raise typer.Exit(code=0)

    total_reclaimed = 0
    total_failed = 0
    for item in caches:
        reclaimed, failed = clean_cache_dir(item.path, older_than_days=older_than)
        total_reclaimed += reclaimed
        total_failed += failed
        note = f" ({failed} locked/skipped)" if failed else ""
        console.print(f"  [green]Cleaned[/green] {item.id}: freed {format_bytes(reclaimed)}{note}")

    console.print(f"\n[bold green]Done![/bold green] Reclaimed {format_bytes(total_reclaimed)}.")
    if total_failed:
        console.print(f"[yellow]{total_failed} item(s) were in use and safely skipped.[/yellow]")


@app.command()
def report(
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Write report to a file instead of stdout."),
    ] = None,
    fmt: Annotated[
        str | None,
        typer.Option("--format", "-f", help="Report format: md or html (auto-detected from -o extension)."),
    ] = None,
    redact: Annotated[
        bool,
        typer.Option("--redact/--no-redact", help="Mask local username in paths for safe sharing."),
    ] = True,
    only: Annotated[
        str | None,
        typer.Option(
            "--only",
            help="Comma-separated list of check IDs to run (e.g. path,long-paths,git).",
        ),
    ] = None,
    bundle: Annotated[
        Path | None,
        typer.Option(
            "--bundle",
            "-b",
            help="Write a zip bundle with redacted HTML, Markdown, checks JSON, and PATH dump.",
        ),
    ] = None,
    quiet: Annotated[
        bool,
        typer.Option("--quiet", "-q", help="Suppress status console output when writing to a file."),
    ] = False,
    share: Annotated[
        bool,
        typer.Option(
            "--share",
            help="Write a sanitized zip bundle (implies --redact, defaults to wdd-share.zip).",
        ),
    ] = False,
) -> None:
    """Generate a shareable Markdown or standalone HTML diagnostic report."""
    if share:
        redact = True
        if bundle is None:
            bundle = output.with_suffix(".zip") if output is not None else Path("wdd-share.zip")
    chosen = (fmt or "").strip().lower()
    if not chosen:
        is_html = output is not None and output.suffix.lower() in {".html", ".htm"}
        chosen = "html" if is_html else "md"

    if chosen not in {"md", "html"}:
        console.print(f"[red]Unsupported format '{chosen}'. Use 'md' or 'html'.[/red]")
        raise typer.Exit(code=2)

    checks = discover_checks(selected_ids=only.split(",") if only else None)
    if not checks:
        console.print("[red]No matching checks found.[/red] Run `wdd list` to see available IDs.")
        raise typer.Exit(code=1)
    results = [chk.run() for chk in checks]

    if bundle is not None:
        path_report = inspect_path()
        path_data = {
            "entries": path_report.entries,
            "missing": path_report.missing,
            "duplicates": path_report.duplicates,
            "shadows": path_report.shadows,
        }
        export_diagnostic_bundle(bundle, results, path_data, redact=redact)
        if not quiet:
            console.print(f"[green]Diagnostic bundle written to[/green] {bundle}")
        if output is None:
            return

    rendered = (
        render_html_report(results, redact=redact)
        if chosen == "html"
        else render_markdown_report(results, redact=redact)
    )

    if output is not None:
        try:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(rendered, encoding="utf-8")
        except OSError as exc:
            console.print(f"[red]Could not write {output}:[/red] {exc}")
            raise typer.Exit(code=2) from exc
        if not quiet:
            console.print(f"[green]Report written to[/green] {output}")
    else:
        typer.echo(rendered)


def _run_fix_flow(
    *, dry_run: bool, yes: bool, fix_path: bool, fix_git: bool, output: Console | None = None
) -> None:
    output = output if output is not None else console
    preview = apply_fixes(dry_run=True, fix_path=fix_path, fix_git=fix_git)
    path_plan = preview.path_plan
    git_plan = preview.git_plan

    has_path = bool(path_plan and path_plan.has_changes)
    has_git = bool(git_plan and git_plan.has_changes)
    if not has_path and not has_git:
        output.print("[green]Nothing to fix — user PATH and Git settings already look clean.[/green]")
        return

    if path_plan and path_plan.has_changes:
        output.print("[bold yellow]User PATH cleanup:[/bold yellow]")
        for item in path_plan.removed_missing:
            output.print(f"  - remove missing: {item}")
        for item in path_plan.removed_duplicates:
            output.print(f"  - remove duplicate: {item}")
        for item in path_plan.kept_unresolved:
            output.print(f"  - keep (variable not set in this shell): {escape(item)}")
        if path_plan.type_change:
            output.print(
                f"  - store as REG_EXPAND_SZ so the %VARIABLES% above still expand "
                f"(was {_REG_TYPE_NAMES.get(path_plan.reg_type_before, path_plan.reg_type_before)})"
            )

    if git_plan and git_plan.has_changes:
        output.print("[bold yellow]Git global config:[/bold yellow]")
        for key, (old_val, new_val) in git_plan.changes.items():
            output.print(f"  - {key}: `{old_val or 'unset'}` -> `{new_val}`")

    if dry_run:
        output.print("\n[cyan]Dry run — no changes were applied.[/cyan]")
        return

    if not yes:
        confirmed = typer.confirm("Apply these changes (a backup will be saved first)?", default=True)
        if not confirmed:
            output.print("Aborted.")
            raise typer.Exit(code=0)

    result = apply_fixes(dry_run=False, fix_path=fix_path, fix_git=fix_git)
    if result.backup_file:
        output.print(f"[dim]Backup saved:[/dim] {result.backup_file}")
    output.print("[bold green]Fixes applied.[/bold green] Run `wdd fix --rollback` to undo.")


def _run_wslconfig_flow(*, dry_run: bool, yes: bool, console: Console) -> None:
    preview = apply_fixes(dry_run=True, fix_path=False, fix_git=False, fix_wslconfig=True)
    plan = preview.wslconfig_plan
    if plan is None:
        console.print("[yellow]`--wslconfig` is Windows-only; nothing was changed.[/yellow]")
        return
    if plan.error:
        console.print(f"[red]Cannot update .wslconfig:[/red] {escape(plan.error)}")
        raise typer.Exit(code=1)

    console.print(f"[bold yellow]WSL settings ({escape(str(plan.path))}):[/bold yellow]")
    for section, key, value in plan.added:
        console.print(f"  + {escape(f'[{section}] {key}={value}')}")
    for section, key, value in plan.kept:
        console.print(f"  = {escape(f'[{section}] {key}')}: keep your value {escape(value)}")
    if not plan.has_changes:
        console.print("[green]Nothing to fix — .wslconfig already sets these keys.[/green]")
        return

    if dry_run:
        console.print("\n[cyan]Dry run — no changes were applied.[/cyan]")
        return

    if not yes:
        confirmed = typer.confirm("Apply these changes (a backup will be saved first)?", default=True)
        if not confirmed:
            console.print("Aborted.")
            raise typer.Exit(code=0)

    result = apply_fixes(dry_run=False, fix_path=False, fix_git=False, fix_wslconfig=True)
    if result.backup_file:
        console.print(f"[dim]Backup saved:[/dim] {result.backup_file}")
    console.print("[bold green].wslconfig updated.[/bold green] Run `wdd fix --rollback` to undo.")
    console.print("Run `wsl --shutdown` and restart your distros for WSL to pick up the new settings.")


def _run_long_paths_flow(*, dry_run: bool, yes: bool, console: Console) -> None:
    plan = admin_fixes.plan_long_paths()
    if plan.error:
        console.print(f"[yellow]{escape(plan.error)}; nothing was changed.[/yellow]")
        return
    console.print("[bold yellow]Windows long paths:[/bold yellow]")
    value_path = f"HKLM\\{admin_fixes.LONG_PATHS_KEY}\\{admin_fixes.LONG_PATHS_VALUE}"
    console.print(f"  {escape(value_path)}: {plan.current} -> 1")
    if not plan.has_changes:
        console.print("[green]Nothing to fix — LongPathsEnabled is already 1.[/green]")
        return
    if dry_run:
        console.print("\n[cyan]Dry run — no changes were applied.[/cyan]")
        console.print(f"Elevated PowerShell command:\n  {escape(plan.snippet)}")
        return
    if not plan.elevated:
        console.print("[red]Administrator rights are required.[/red] Run this in an elevated PowerShell:")
        console.print(f"  {escape(plan.snippet)}")
        raise typer.Exit(code=1)
    if not yes and not typer.confirm("Enable LongPathsEnabled=1 in HKLM?", default=True):
        console.print("Aborted.")
        raise typer.Exit(code=0)
    admin_fixes.apply_long_paths()
    console.print("[bold green]LongPathsEnabled set to 1.[/bold green] Restart your terminals to apply.")


def _run_defender_flow(*, dry_run: bool, yes: bool, console: Console) -> None:
    plan = admin_fixes.plan_defender_exclusions()
    if plan.error:
        console.print(f"[red]Cannot update Defender exclusions:[/red] {escape(plan.error)}")
        raise typer.Exit(code=1)
    if not plan.missing:
        console.print("[green]Nothing to fix — no unexcluded dev folders found.[/green]")
        return
    console.print("[bold yellow]Defender exclusions to add:[/bold yellow]")
    for command in plan.commands:
        console.print(f"  {escape(command)}")
    if dry_run:
        console.print("\n[cyan]Dry run — no changes were applied.[/cyan]")
        console.print("Paste the commands into an elevated PowerShell.")
        return
    if not plan.elevated:
        console.print("[red]Administrator rights are required.[/red]")
        console.print("Paste the commands above into an elevated PowerShell.")
        raise typer.Exit(code=1)
    if not yes and not typer.confirm("Add these Defender exclusions?", default=True):
        console.print("Aborted.")
        raise typer.Exit(code=0)
    admin_fixes.apply_defender_exclusions(plan)
    console.print("[bold green]Defender exclusions added.[/bold green]")


@app.command()
def fix(
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview PATH and Git fixes without applying them."),
    ] = False,
    rollback: Annotated[
        bool,
        typer.Option("--rollback", help="Restore the most recent PATH/Git/.wslconfig backup."),
    ] = False,
    list_backups_: Annotated[
        bool,
        typer.Option("--list-backups", help="List saved PATH/Git/.wslconfig backups, newest first."),
    ] = False,
    restore: Annotated[
        str | None,
        typer.Option("--restore", help="Restore the named backup from `--list-backups`.", metavar="NAME"),
    ] = None,
    no_path: Annotated[
        bool,
        typer.Option("--no-path", help="Skip user PATH cleanup."),
    ] = False,
    no_git: Annotated[
        bool,
        typer.Option("--no-git", help="Skip Git config updates."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option(
            "--yes",
            "-y",
            "--non-interactive",
            help="Apply fixes without confirmation prompt (suitable for CI or scripts).",
        ),
    ] = False,
    symlinks: Annotated[
        bool,
        typer.Option("--symlinks", help="Show guided steps to enable Windows Developer Mode for symlinks."),
    ] = False,
    interactive: Annotated[
        bool,
        typer.Option("--interactive", "-i", help="Interactively confirm each fix step."),
    ] = False,
    long_paths: Annotated[
        bool,
        typer.Option(
            "--long-paths",
            help="Enable Windows long paths (HKLM LongPathsEnabled=1). Needs an elevated terminal; "
            "otherwise prints the exact PowerShell command. Combine only with --dry-run or --yes.",
        ),
    ] = False,
    defender: Annotated[
        bool,
        typer.Option(
            "--defender",
            help="Add Windows Defender exclusions for common dev folders. Needs an elevated terminal; "
            "--dry-run prints copy-paste Add-MpPreference commands.",
        ),
    ] = False,
    wslconfig: Annotated[
        bool,
        typer.Option(
            "--wslconfig",
            help="Only add missing WSL2 memory, swap, autoMemoryReclaim and sparseVhd defaults to "
            "%USERPROFILE%\\.wslconfig, keeping keys you already set (Windows-only). "
            "Combine only with --dry-run or --yes.",
        ),
    ] = False,
    no_color: NoColorOption = False,
) -> None:
    """Safely fix user PATH and Git Windows settings with automatic backup and rollback."""
    console = _command_console(no_color)
    if wslconfig and (
        rollback or list_backups_ or restore is not None or symlinks or no_path or no_git or interactive
    ):
        raise typer.BadParameter(
            "Combine --wslconfig only with --dry-run or --yes.", param_hint="--wslconfig"
        )
    if long_paths or defender:
        if rollback or list_backups_ or restore is not None or symlinks or wslconfig or interactive:
            raise typer.BadParameter(
                "Combine --long-paths/--defender only with --dry-run or --yes.",
                param_hint="--long-paths" if long_paths else "--defender",
            )
        if long_paths:
            _run_long_paths_flow(dry_run=dry_run, yes=yes, console=console)
        if defender:
            _run_defender_flow(dry_run=dry_run, yes=yes, console=console)
        return
    if yes and interactive:
        raise typer.BadParameter(
            "Use --yes/--non-interactive and --interactive separately.",
            param_hint="--interactive",
        )
    if symlinks:
        console.print("[bold cyan]Windows Developer Mode / Symlinks Guide[/bold cyan]")
        console.print(
            "1. Open Settings -> System -> For developers: "
            "[bold]start ms-settings:developers[/bold]"
        )
        console.print("2. Turn ON [bold]Developer Mode[/bold] (allows unprivileged symlinks).")
        console.print(
            "3. Or run in elevated PowerShell:\n"
            '   [dim]reg add "HKLM\\SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\AppModelUnlock" '
            "/v AllowDevelopmentWithoutDevApps /t REG_DWORD /d 1 /f[/dim]"
        )
        return
    if sum((rollback, list_backups_, restore is not None)) > 1:
        raise typer.BadParameter("Use --rollback, --list-backups or --restore on its own.")
    if list_backups_:
        backups = list_backups()
        if not backups:
            console.print("[yellow]No backups found.[/yellow]")
            return
        console.print("[bold]Backups (newest first):[/bold]")
        for backup in backups:
            stamp = f"  {backup.created_at:%Y-%m-%d %H:%M:%S} UTC" if backup.created_at else ""
            console.print(f"  {escape(backup.name)}{stamp}")
        return
    if restore is not None:
        try:
            restored = restore_backup(restore)
        except ValueError as exc:
            console.print(f"[red]Cannot restore backup:[/red] {escape(str(exc))}")
            raise typer.Exit(code=1) from None
        console.print(f"[green]Restored backup:[/green] {restored}")
        return
    if rollback:
        restored = rollback_last_fix()
        if restored is None:
            console.print("[yellow]No backups found to roll back.[/yellow]")
            raise typer.Exit(code=1)
        console.print(f"[green]Restored backup:[/green] {restored}")
        return

    if wslconfig:
        _run_wslconfig_flow(dry_run=dry_run, yes=yes, console=console)
        return

    if interactive:
        do_path = not no_path and typer.confirm("Apply user PATH cleanup?", default=True)
        do_git = not no_git and typer.confirm("Apply Git Windows settings?", default=True)
        if not do_path and not do_git:
            console.print("[yellow]No fixes selected.[/yellow]")
            return
        _run_fix_flow(dry_run=dry_run, yes=True, fix_path=do_path, fix_git=do_git, output=console)
        return

    _run_fix_flow(dry_run=dry_run, yes=yes, fix_path=not no_path, fix_git=not no_git, output=console)


@app.command()
def setup(
    client: Annotated[
        str | None,
        typer.Option(
            "--client",
            "-c",
            help="Comma-separated clients (" + ", ".join(CLIENTS) + ") or 'all'.",
        ),
    ] = None,
    runner: Annotated[
        str,
        typer.Option("--runner", help="MCP launch command: 'uvx' (default) or 'wdd'."),
    ] = "uvx",
    remove: Annotated[
        bool,
        typer.Option("--remove", help="Remove win-dev-doctor from the selected client configs."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview config changes without writing files."),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("--yes", "-y", help="Apply changes without confirmation prompt."),
    ] = False,
    status: Annotated[
        bool, typer.Option("--status", help="Inspect client registrations without changing any files.")
    ] = False,
    list_clients: Annotated[
        bool,
        typer.Option(
            "--list",
            "-l",
            help="List all supported MCP clients and their registration status.",
        ),
    ] = False,
) -> None:
    """Register win-dev-doctor in a supported client's MCP configuration."""
    mode = runner.strip().lower()
    if mode not in {"uvx", "wdd"}:
        console.print(f"[red]Invalid runner '{runner}'. Choose 'uvx' or 'wdd'.[/red]")
        raise typer.Exit(code=2)
    use_uvx = mode == "uvx"
    if (status or list_clients) and remove:
        raise typer.BadParameter("Use --status/--list and --remove separately.")

    if client:
        raw = [c.strip().lower() for c in client.split(",") if c.strip()]
        if "all" in raw:
            targets = list(CLIENTS.keys())
        else:
            unknown = [c for c in raw if c not in CLIENTS]
            if unknown:
                console.print(
                    f"[red]Unknown client(s): {', '.join(unknown)}. "
                    f"Available: {', '.join(CLIENTS.keys())}[/red]"
                )
                raise typer.Exit(code=2)
            targets = raw
    elif status or list_clients:
        targets = list(CLIENTS)
    else:
        targets = detect_installed_clients()
        if not targets:
            console.print(
                "[yellow]No existing AI client configs detected.[/yellow] "
                "Specify one explicitly, e.g. `wdd setup --client claude-code` or `--client all`."
            )
            return

    if list_clients:
        table = Table("ID", "Client", "Status", "Details", title="Supported MCP Clients")
        has_error = False
        for cid in targets:
            state, detail = registration_status(cid)
            table.add_row(cid, CLIENTS[cid].name, state, Text(detail))
            if state == "error":
                has_error = True
        console.print(table)
        if has_error:
            raise typer.Exit(code=1)
        return

    if status:
        table = Table("Client", "Status", "Details", title="win-dev-doctor MCP registration")
        has_error = False
        for cid in targets:
            state, detail = registration_status(cid)
            table.add_row(CLIENTS[cid].name, state, Text(detail))
            if state == "error":
                has_error = True
        console.print(table)
        if has_error:
            raise typer.Exit(code=1)
        return

    previews = [configure_client(cid, use_uvx=use_uvx, remove=remove, dry_run=True) for cid in targets]
    pending = [p for p in previews if p.status in {"added", "updated", "removed"}]
    errors = [p for p in previews if p.status == "error"]

    for item in previews:
        console.print(f"  [cyan]{item.status}[/cyan]: {item.client_name} -> {item.config_path}")
        if item.error:
            console.print(f"    [red]{item.error}[/red]")

    if errors and not pending:
        raise typer.Exit(code=1)

    if not pending:
        console.print("[green]All selected MCP configs are already up to date.[/green]")
        return

    if dry_run:
        console.print("\n[cyan]Dry run — no files were modified.[/cyan]")
        return

    if not yes:
        confirmed = typer.confirm(f"Update {len(pending)} MCP config file(s)?", default=True)
        if not confirmed:
            console.print("Aborted.")
            raise typer.Exit(code=0)

    for item in pending:
        applied = configure_client(item.client_id, use_uvx=use_uvx, remove=remove, dry_run=False)
        note = f" (backup: {applied.backup_path.name})" if applied.backup_path else ""
        console.print(f"[green]{applied.status.title()}[/green] {applied.client_name}{note}")

    if errors:
        raise typer.Exit(code=1)


@app.command()
def config(
    json_out: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON output."),
    ] = False,
) -> None:
    """Show detected AI MCP clients, registration status, and config paths."""
    rows = []
    for cid in CLIENTS:
        preview = configure_client(cid, dry_run=True)
        exists = preview.config_path.exists()
        registered = exists and preview.status == "unchanged"
        status_text = (
            "error"
            if preview.status == "error"
            else ("registered" if registered else ("not registered" if exists else "not found"))
        )
        rows.append(
            {
                "id": cid,
                "name": preview.client_name,
                "exists": exists,
                "registered": registered,
                "status": status_text,
                "path": str(preview.config_path),
                "error": preview.error,
            }
        )

    if json_out:
        typer.echo(json.dumps(rows, indent=2))
        return

    table = Table(title="MCP Client Configs", expand=True)
    table.add_column("Client", style="bold cyan", no_wrap=True)
    table.add_column("Exists", no_wrap=True)
    table.add_column("win-dev-doctor", no_wrap=True)
    table.add_column("Config Path", overflow="fold")
    for r in rows:
        reg_label = (
            "[red]error[/red]"
            if r["error"]
            else ("[green]registered[/green]" if r["registered"] else "[yellow]not registered[/yellow]")
        )
        table.add_row(r["name"], "yes" if r["exists"] else "no", reg_label, r["path"])
    console.print(table)


@app.command()
def watch(
    interval: Annotated[
        float,
        typer.Option("--interval", "-i", help="Polling interval in seconds."),
    ] = 10.0,
    min_free_gb: Annotated[
        float,
        typer.Option("--min-free-gb", help="Warn when free disk space drops below this threshold (GB)."),
    ] = 10.0,
    once: Annotated[
        bool,
        typer.Option("--once", help="Run a single check pass and exit."),
    ] = False,
    only: Annotated[
        str | None,
        typer.Option(
            "--only",
            help="Comma-separated check IDs to re-run on the interval (e.g. path,ports); "
            "without it the port and disk monitor runs instead.",
        ),
    ] = None,
    frames: Annotated[
        int | None,
        typer.Option("--frames", help="Stop after this many frames (with --only)."),
    ] = None,
    sort_by: Annotated[
        str,
        typer.Option("--sort", help="Sort --only rows by 'default', 'status', or 'name'."),
    ] = "default",
    timeout: Annotated[
        float | None,
        typer.Option("--timeout", help="Mark a check as failed when it runs longer than this many seconds."),
    ] = None,
) -> None:
    """Monitor dev ports and free disk space, or re-run selected checks on an interval."""
    if frames is not None and frames < 1:
        raise typer.BadParameter("Run at least one frame.", param_hint="--frames")
    sort_mode = sort_by.strip().lower()
    if sort_mode not in _VALID_SORT_MODES:
        raise typer.BadParameter(
            f"Invalid sort mode '{sort_by}'. Choose from: {', '.join(_VALID_SORT_MODES)}.",
            param_hint="--sort",
        )
    if only is not None:
        checks = discover_checks(only.split(","))
        if not checks:
            console.print("[red]No matching checks found.[/red] Run `wdd list` to see available IDs.")
            raise typer.Exit(code=1)
        if once and frames is None:
            frames = 1
        try:
            with Live(console=console, refresh_per_second=2) as live:
                run_check_watch(
                    checks,
                    interval=interval,
                    frames=frames,
                    sort_mode=sort_mode,
                    timeout=timeout,
                    live=live,
                )
        except KeyboardInterrupt:
            return
        return

    seen_ports: set[int] = set()
    warned_low_disk = False
    frame = 0
    while True:
        frame += 1
        entries = list_listening_ports(dev_only=True)
        current_ports = {e.port for e in entries}
        for e in entries:
            if e.port not in seen_ports:
                console.print(f"[yellow]Port {e.port}[/yellow] occupied by {e.process_name} (PID {e.pid})")
        seen_ports = current_ports

        free_gb = shutil.disk_usage(Path.cwd()).free / (1024**3)
        if free_gb < min_free_gb and not warned_low_disk:
            console.print(f"[red]Low disk space:[/red] {free_gb:.1f} GB free (< {min_free_gb:.1f} GB)")
            warned_low_disk = True
        elif free_gb >= min_free_gb:
            warned_low_disk = False

        if once or (frames is not None and frame >= frames):
            return
        try:
            time.sleep(max(0.5, interval))
        except KeyboardInterrupt:
            return


@app.command()
def mcp(
    transport: Annotated[
        str,
        typer.Option("--transport", help="MCP transport: 'stdio' (default) or 'http'."),
    ] = "stdio",
    port: Annotated[
        int,
        typer.Option("--port", help="Port for HTTP MCP transport (default: 8765)."),
    ] = 8765,
    host: Annotated[
        str,
        typer.Option(
            "--host",
            help=(
                "Bind address for HTTP MCP transport (default: 127.0.0.1, loopback only). "
                "Any other value exposes the server to the network."
            ),
        ),
    ] = "127.0.0.1",
) -> None:
    """Start an MCP (Model Context Protocol) server for Claude Code / Cursor / AI agents."""
    from win_dev_doctor.mcp_server import exposure_warning, serve_http, serve_stdio

    mode = transport.strip().lower()
    if mode == "http":
        warning = exposure_warning(host, port)
        if warning is not None:
            console.print(f"[bold yellow]WARNING:[/bold yellow] {warning}")
        console.print(f"[green]Starting HTTP MCP server on http://{host}:{port}/mcp[/green]")
        serve_http(host=host, port=port)
        return
    if mode != "stdio":
        console.print(f"[red]Unknown transport '{transport}'. Use 'stdio' or 'http'.[/red]")
        raise typer.Exit(code=2)
    serve_stdio()


@app.command()
def tui() -> None:
    """Interactive terminal menu for browsing health checks, ports, and caches."""
    while True:
        console.print("\n[bold cyan]win-dev-doctor TUI[/bold cyan]")
        console.print("[1] Run health check   [2] List dev ports   [3] Scan caches   [q] Quit")
        choice = typer.prompt("Select action", default="q").strip().lower()
        if choice in ("q", "quit", "exit"):
            break
        if choice == "1":
            check()
        elif choice == "2":
            ports()
        elif choice == "3":
            clean(yes=False)
        else:
            console.print("[yellow]Unknown option. Choose 1, 2, 3, or q.[/yellow]")


@app.command()
def init(
    output: Annotated[
        Path,
        typer.Option("--output", "-o", help="Path to write the .wdd.toml config file."),
    ] = Path(".wdd.toml"),
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite existing .wdd.toml if it exists."),
    ] = False,
    no_color: NoColorOption = False,
) -> None:
    """Generate a .wdd.toml project configuration file."""
    console = _command_console(no_color)
    if output.exists() and not force:
        console.print(f"[yellow]{output} already exists. Use --force to overwrite.[/yellow]")
        raise typer.Exit(code=1)

    checks = ["path", "env", "git", "ports"]
    if Path("pyproject.toml").exists():
        checks.extend(["python_launcher", "ruff_tool"])
    if Path("package.json").exists():
        checks.extend(["node_managers", "js_global_path"])
    if Path("Cargo.toml").exists():
        checks.append("rust")
    if Path("go.mod").exists():
        checks.append("golang")
    if Path("Dockerfile").exists():
        checks.append("docker")

    checks_toml = ", ".join(f'"{c}"' for c in checks)
    content = (
        "# win-dev-doctor project configuration\n"
        "[wdd]\n"
        f"checks = [{checks_toml}]\n"
    )
    output.write_text(content, encoding="utf-8")
    console.print(f"[green]Created {output}[/green] ({len(checks)} checks configured)")


profile_app = typer.Typer(
    name="profile",
    help="Export or import shareable .wdd.toml environment baseline profiles.",
    no_args_is_help=True,
)
app.add_typer(profile_app, name="profile")


@profile_app.command("export")
def profile_export(
    output: Annotated[
        Path,
        typer.Option("--output", "-o", help="Path to write the exported .wdd.toml profile."),
    ] = Path(".wdd.toml"),
    only: Annotated[
        str | None,
        typer.Option("--only", help="Comma-separated list of expected check IDs to include."),
    ] = None,
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite existing output file if it exists."),
    ] = False,
    no_color: NoColorOption = False,
) -> None:
    """Export current environment baseline (tool versions and expected checks) to a .wdd.toml file."""
    out = _command_console(no_color)
    if output.exists() and not force:
        out.print(f"[yellow]{output} already exists. Use --force to overwrite.[/yellow]")
        raise typer.Exit(code=1)

    settings = _project_settings()
    selected = [item.strip() for item in only.split(",") if item.strip()] if only else settings.checks
    checks = tuple(chk.id for chk in discover_checks(selected))
    tool_versions = {**settings.tool_versions, **detect_tool_versions()}
    exported = ProjectConfig(
        checks=checks,
        ignore=settings.ignore,
        dev_ports=settings.dev_ports,
        tool_versions=tool_versions,
    )
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_profile_toml(exported), encoding="utf-8")
    out.print(
        f"[green]Exported profile to {output}[/green] "
        f"({len(checks)} checks, {len(tool_versions)} tool versions)"
    )


@profile_app.command("import")
def profile_import(
    source: Annotated[
        Path,
        typer.Argument(help="Path to the .wdd.toml profile file to import."),
    ],
    output: Annotated[
        Path,
        typer.Option("--output", "-o", help="Destination path for the imported .wdd.toml profile."),
    ] = Path(".wdd.toml"),
    force: Annotated[
        bool,
        typer.Option("--force", "-f", help="Overwrite existing destination file if it exists."),
    ] = False,
    no_color: NoColorOption = False,
) -> None:
    """Validate and import a shared .wdd.toml environment profile."""
    out = _command_console(no_color)
    try:
        loaded = load_profile_file(source)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="source") from exc

    if output.exists() and not force:
        out.print(f"[yellow]{output} already exists. Use --force to overwrite.[/yellow]")
        raise typer.Exit(code=1)

    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_profile_toml(loaded), encoding="utf-8")
    checks_count = len(loaded.checks) if loaded.checks is not None else 0
    out.print(
        f"[green]Imported profile to {output}[/green] "
        f"({checks_count} checks, {len(loaded.tool_versions)} tool versions)"
    )


def main() -> None:
    app()
