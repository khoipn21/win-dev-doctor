"""Check explicit shell selection for completion output."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from win_dev_doctor.cli import app


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_completion_generates_powershell_script(shell) -> None:
    result = CliRunner().invoke(app, ["completion", shell])
    assert result.exit_code == 0
    assert "Register-ArgumentCompleter" in result.output
    assert "_WDD_COMPLETE" in result.output
    assert "wdd" in result.output


def test_completion_generates_bash_even_when_called_from_another_shell() -> None:
    result = CliRunner().invoke(app, ["completion", "bash"])
    assert result.exit_code == 0
    assert "_wdd_completion" in result.output
    assert "complete" in result.output
    assert "Register-ArgumentCompleter" not in result.output


def test_completion_rejects_unknown_shell() -> None:
    result = CliRunner().invoke(app, ["completion", "unknown"])
    assert result.exit_code == 2


@pytest.fixture
def completion_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.delenv("ZDOTDIR", raising=False)
    return home


def test_completion_generates_zsh_without_installing(completion_home) -> None:
    result = CliRunner().invoke(app, ["completion", "zsh"])

    assert result.exit_code == 0, result.output
    assert result.output.startswith("#compdef wdd")
    assert "_WDD_COMPLETE=complete_zsh" in result.output
    assert "compdef _wdd_completion wdd" in result.output
    assert not list(completion_home.iterdir())


def test_completion_install_zsh_uses_zdotdir_and_refreshes_only_script(
    monkeypatch, tmp_path, completion_home
) -> None:
    zsh_dir = tmp_path / "custom $zsh dir"
    zsh_dir.mkdir()
    monkeypatch.setenv("ZDOTDIR", str(zsh_dir))
    profile = zsh_dir / ".zshrc"
    profile.write_text("export A=1", encoding="utf-8")
    backup = zsh_dir / ".zshrc.bak"
    script = zsh_dir / ".config" / "wdd" / "completion.zsh"
    args = ["completion", "zsh", "--install"]

    result = CliRunner().invoke(app, args, input="y\n")

    assert result.exit_code == 0, result.output
    installed = profile.read_text(encoding="utf-8")
    assert installed.startswith("export A=1\n")
    assert "autoload -Uz compinit" in installed
    assert 'source "${ZDOTDIR:-$HOME}/.config/wdd/completion.zsh"' in installed
    assert "compdef _wdd_completion wdd" in script.read_text(encoding="utf-8")

    script.write_text("outdated", encoding="utf-8")
    again = CliRunner().invoke(app, args)

    assert again.exit_code == 0, again.output
    assert "already" in again.output
    assert profile.read_text(encoding="utf-8") == installed
    assert backup.read_text(encoding="utf-8") == "export A=1"
    assert "compdef _wdd_completion wdd" in script.read_text(encoding="utf-8")
    assert not list(completion_home.iterdir())


def test_completion_install_zsh_creates_profile_in_home(completion_home) -> None:
    result = CliRunner().invoke(app, ["completion", "zsh", "--install", "-y"])

    assert result.exit_code == 0, result.output
    assert "completion.zsh" in (completion_home / ".zshrc").read_text(encoding="utf-8")
    assert (completion_home / ".config" / "wdd" / "completion.zsh").is_file()
    assert not (completion_home / ".zshrc.bak").exists()


def test_completion_install_zsh_rejects_relative_zdotdir(monkeypatch, tmp_path, completion_home) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("ZDOTDIR", "relative")

    result = CliRunner().invoke(app, ["completion", "zsh", "--install", "--yes"])

    assert result.exit_code == 1
    assert "ZDOTDIR" in result.output
    assert not (tmp_path / "relative").exists()
    assert not list(completion_home.iterdir())


def test_completion_install_bash_appends_source_line_once_with_backup(completion_home) -> None:
    bashrc = completion_home / ".bashrc"
    bashrc.write_text("alias ll='ls -l'", encoding="utf-8")

    result = CliRunner().invoke(app, ["completion", "bash", "--install"], input="y\n")

    assert result.exit_code == 0, result.output
    assert bashrc.read_text(encoding="utf-8") == "alias ll='ls -l'\nsource ~/.config/wdd/completion.bash\n"
    assert (completion_home / ".bashrc.bak").read_text(encoding="utf-8") == "alias ll='ls -l'"
    script = completion_home / ".config" / "wdd" / "completion.bash"
    assert "_wdd_completion" in script.read_text(encoding="utf-8")

    again = CliRunner().invoke(app, ["completion", "bash", "--install", "--yes"])

    assert again.exit_code == 0, again.output
    assert "already" in again.output
    assert bashrc.read_text(encoding="utf-8").count("completion.bash") == 1


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_completion_install_declined_leaves_profile_untouched(completion_home, shell) -> None:
    profile = completion_home / f".{shell}rc"
    profile.write_text("export A=1\n", encoding="utf-8")

    result = CliRunner().invoke(app, ["completion", shell, "--install"], input="n\n")

    assert result.exit_code == 0, result.output
    assert "Aborted" in result.output
    assert profile.read_text(encoding="utf-8") == "export A=1\n"
    assert not profile.with_name(profile.name + ".bak").exists()
    assert not (completion_home / ".config").exists()


@pytest.mark.parametrize(("shell", "executable"), [("powershell", "powershell"), ("pwsh", "pwsh")])
def test_completion_install_powershell_uses_reported_profile(
    monkeypatch, tmp_path, completion_home, shell, executable
) -> None:
    profile = tmp_path / "Documents" / "PowerShell" / "Microsoft.PowerShell_profile.ps1"
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return SimpleNamespace(returncode=0, stdout=f"{profile}\r\n".encode())

    monkeypatch.setattr("win_dev_doctor.cli.subprocess.run", fake_run)

    result = CliRunner().invoke(app, ["completion", shell, "--install", "-y"])

    assert result.exit_code == 0, result.output
    assert calls[0][0] == executable
    assert "$PROFILE.CurrentUserCurrentHost" in calls[0][-1]
    assert profile.read_text(encoding="utf-8") == ". (Join-Path $env:LOCALAPPDATA 'wdd-completion.ps1')\n"
    assert not profile.with_name(profile.name + ".bak").exists()
    script = tmp_path / "localappdata" / "wdd-completion.ps1"
    assert "Register-ArgumentCompleter" in script.read_text(encoding="utf-8")


def test_completion_install_fails_when_powershell_profile_is_unknown(monkeypatch, completion_home) -> None:
    def fake_run(cmd, **kwargs):
        raise FileNotFoundError(cmd[0])

    monkeypatch.setattr("win_dev_doctor.cli.subprocess.run", fake_run)

    result = CliRunner().invoke(app, ["completion", "pwsh", "--install", "--yes"])

    assert result.exit_code == 1
    assert "$PROFILE" in result.output
