"""Tests for zero-dependency dynamic shell completion generation."""

from __future__ import annotations

import argparse
import base64
import re
import shlex
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from relaypass.adapters import list_backends
from relaypass.completions import (
    SUPPORTED_SHELLS,
    completion_install_hint,
    extract_cli_spec,
    generate_completion,
)
from relaypass.cli_parsers import build_parser
from relaypass.core import RelayError

TOP_COMMANDS = (
    "probe",
    "doctor",
    "config",
    "start",
    "reply",
    "review",
    "cycle",
    "apply",
    "status",
    "jobs",
    "accept",
    "cancel",
    "revert",
    "prune",
    "mcp",
    "report",
    "flows",
    "bench",
    "init",
    "watch",
)
KEY_FLAGS = ("--worktree", "--format", "--dry-run", "--no-cache")
ALL_SHELLS = ("bash", "zsh", "powershell", "pwsh")


def _flags(command: dict[str, Any]) -> set[str]:
    return {flag for option in command["options"] for flag in option["flags"]}


def _choices(command: dict[str, Any]) -> dict[str, list[str]]:
    return {flag: option["choices"] for option in command["options"] if option["choices"] for flag in option["flags"]}


def _assert_balanced(script: str) -> None:
    assert script.count("{") == script.count("}")
    for line in script.splitlines():
        if not line.lstrip().startswith("#"):
            # `'\''` is the POSIX way to embed a single quote inside a single-quoted string.
            assert line.replace("'\\''", "").count("'") % 2 == 0, line


def test_extract_cli_spec_discovers_live_parser_structure() -> None:
    spec = extract_cli_spec()
    commands = spec["subcommands"]

    assert set(TOP_COMMANDS) <= set(commands)
    assert all(commands[name]["help"] for name in TOP_COMMANDS)
    assert set(commands["flows"]["subcommands"]) == {"list", "show", "prune", "run", "graph"}
    assert set(commands["config"]["subcommands"]) == {"show"}
    assert commands["flows"]["subcommands"]["run"]["help"].startswith("Run a declarative TOML DAG")

    assert {"-h", "--help", "--version"} <= _flags(spec)
    assert "--worktree" in _flags(commands["start"])
    assert "--worktree" in _flags(commands["cycle"])
    assert "--worktree" not in _flags(commands["status"])
    assert "--no-cache" in _flags(commands["probe"])
    assert "--no-cache" in _flags(commands["init"])
    assert "--dry-run" in _flags(commands["prune"])
    assert "--dry-run" in _flags(commands["flows"]["subcommands"]["run"])

    assert _choices(commands["report"])["--format"] == ["markdown", "md", "html", "sarif"]
    assert _choices(commands["init"])["--mcp"] == ["claude-desktop", "cursor", "generic"]
    assert _choices(commands["start"])["--role"] == ["worker", "readonly"]
    assert _choices(commands["flows"]["subcommands"]["run"]) == {}

    assert spec["backends"] == sorted(list_backends())
    assert "fake" not in spec["backends"]

    for option in commands["start"]["options"]:
        assert option["flags"] == sorted(option["flags"], key=lambda flag: (len(flag) > 2, flag))


def test_extract_cli_spec_reflects_explicit_parser() -> None:
    parser = argparse.ArgumentParser(prog="custom")
    parser.add_argument("--verbose", action="store_true", help="Be loud")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("alpha", help="First")
    nested = sub.add_parser("outer", help="Outer")
    nested_sub = nested.add_subparsers(dest="outer_command", required=True)
    inner = nested_sub.add_parser("inner", help="Inner")
    inner.add_argument("--mode", choices=("fast", "slow"), help="Mode")

    spec = extract_cli_spec(parser)

    assert set(spec["subcommands"]) == {"alpha", "outer"}
    assert spec["subcommands"]["outer"]["subcommands"]["inner"]["help"] == "Inner"
    assert _choices(spec["subcommands"]["outer"]["subcommands"]["inner"]) == {"--mode": ["fast", "slow"]}
    verbose = next(option for option in spec["options"] if option["name"] == "verbose")
    assert verbose == {
        "name": "verbose",
        "flags": ["--verbose"],
        "help": "Be loud",
        "takes_value": False,
        "is_path": False,
        "choices": [],
    }


def test_extract_cli_spec_path_options_are_flagged() -> None:
    spec = extract_cli_spec()
    start = spec["subcommands"]["start"]
    cwd = next(option for option in start["options"] if option["name"] == "cwd")
    assert cwd["is_path"] is True
    assert cwd["takes_value"] is True
    pretty = next(option for option in start["options"] if option["name"] == "pretty")
    assert pretty["takes_value"] is False


@pytest.mark.parametrize("shell", ALL_SHELLS)
def test_generate_completion_covers_commands_subcommands_and_flags(shell: str) -> None:
    script = generate_completion(shell)

    assert script.strip()
    for command in TOP_COMMANDS:
        assert re.search(rf"(?<![A-Za-z0-9_-]){command}(?![A-Za-z0-9_-])", script), command
    for nested in ("list", "show", "prune", "run"):
        assert nested in script
    for flag in KEY_FLAGS:
        assert flag in script
    for backend in list_backends():
        assert re.search(rf"(?<![A-Za-z0-9_-]){re.escape(backend)}(?![A-Za-z0-9_-])", script), backend
    for choice in ("markdown", "html", "claude-desktop", "readonly"):
        assert choice in script
    _assert_balanced(script)


def test_pwsh_alias_matches_powershell_output() -> None:
    assert generate_completion("pwsh") == generate_completion("powershell")
    assert SUPPORTED_SHELLS == ("bash", "zsh", "powershell")


def test_bash_script_registers_prog_completion() -> None:
    script = generate_completion("bash")
    assert "_relaypass_completions()" in script
    assert "complete -F _relaypass_completions -o bashdefault -o default relaypass" in script
    assert '"start --role") echo "worker readonly" ;;' in script
    assert '"init --mcp") echo "claude-desktop cursor generic" ;;' in script
    assert '"config") echo "show" ;;' in script


def test_zsh_script_uses_describe_and_arguments() -> None:
    script = generate_completion("zsh")
    assert script.startswith("#compdef relaypass\n")
    assert "_relaypass()" in script
    assert "_describe -t commands 'relaypass command' commands" in script
    assert "_describe -t commands 'flows command' flows_commands" in script
    assert "'(-h --help)'{-h,--help}'[show this help message and exit]'" in script
    assert "_relaypass_flows_run()" in script
    assert "run) _relaypass_flows_run ;;" in script
    assert ":format:(markdown md html sarif)" in script
    assert ":backend:(" in script
    assert ":cwd:_files" in script
    assert "(( $+functions[compdef] )) && compdef _relaypass relaypass" in script


def test_powershell_script_registers_native_completer() -> None:
    script = generate_completion("powershell")
    assert script.startswith("Register-ArgumentCompleter -Native -CommandName relaypass -ScriptBlock {\n")
    assert script.rstrip().endswith("}")
    assert "[System.Management.Automation.Language.Parser]" not in script
    assert "Register-ArgumentCompleter -Native" in script
    assert "'--format' = @('markdown', 'md', 'html', 'sarif')" in script
    assert "'flows' = @('list', 'show', 'run', 'graph', 'prune')" in script
    assert "'--role' = @('worker', 'readonly')" in script


@pytest.mark.parametrize(
    ("prog", "ident"),
    [("relaypass", "relaypass"), ("relay-pass", "relay_pass"), ("my.tool_1", "my_tool_1")],
)
def test_generate_completion_accepts_safe_program_names(prog: str, ident: str) -> None:
    bash = generate_completion("bash", prog=prog)
    assert bash.rstrip().endswith(f"complete -F _{ident}_completions -o bashdefault -o default {prog}")
    assert f"#compdef {prog}\n" in generate_completion("zsh", prog=prog)
    assert f"_{ident}()" in generate_completion("zsh", prog=prog)
    assert f"-CommandName {prog} -ScriptBlock" in generate_completion("powershell", prog=prog)


@pytest.mark.parametrize("shell", ["fish", "", "BASH", "sh", "powershell "])
def test_generate_completion_rejects_unknown_shells(shell: str) -> None:
    with pytest.raises(RelayError) as excinfo:
        generate_completion(shell)
    assert excinfo.value.code == "invalid_args"


@pytest.mark.parametrize("prog", ["relaypass; rm -rf /", "", "relay pass", "$(whoami)", "a`b", "x\ny"])
def test_generate_completion_rejects_unsafe_program_names(prog: str) -> None:
    with pytest.raises(RelayError) as excinfo:
        generate_completion("bash", prog=prog)
    assert excinfo.value.code == "invalid_args"


@pytest.mark.parametrize("shell", ["fish", ""])
def test_completion_install_hint_rejects_unknown_shells(shell: str) -> None:
    with pytest.raises(RelayError) as excinfo:
        completion_install_hint(shell)
    assert excinfo.value.code == "invalid_args"


@pytest.mark.parametrize(
    ("shell", "fragment"),
    [
        ("bash", 'eval "$(relaypass completions bash)"'),
        ("zsh", 'relaypass completions zsh > "${fpath[1]}/_relaypass"'),
        ("powershell", "relaypass completions powershell | Out-String | Invoke-Expression"),
        ("pwsh", "relaypass completions powershell | Out-String | Invoke-Expression"),
    ],
)
def test_completion_install_hint(shell: str, fragment: str) -> None:
    hint = completion_install_hint(shell)
    assert fragment in hint
    assert "\n" not in hint


def _find_working_bash() -> str | None:
    candidates: list[str] = []
    which_bash = shutil.which("bash")
    if which_bash:
        candidates.append(which_bash)
    git_exe = shutil.which("git")
    if git_exe:
        git_root = Path(git_exe).resolve().parents[1]
        for rel in ("bin/bash.exe", "usr/bin/bash.exe"):
            cand = git_root / rel
            if cand.is_file() and str(cand) not in candidates:
                candidates.append(str(cand))
    for exe in candidates:
        try:
            probe = subprocess.run([exe, "-c", "exit 0"], capture_output=True, timeout=10)
        except OSError:
            continue
        if probe.returncode == 0:
            return exe
    return None


_WORKING_BASH = _find_working_bash()


@pytest.fixture
def bash_runner() -> Callable[[list[str]], list[str]] | None:
    if _WORKING_BASH is None:
        return None
    script = generate_completion("bash").encode("utf-8")
    check = subprocess.run([_WORKING_BASH, "-n"], input=script, capture_output=True)
    assert check.returncode == 0, check.stderr.decode("utf-8", "replace")

    def run(words: list[str]) -> list[str]:
        runner = (
            "\nCOMPREPLY=()\nCOMP_WORDS=(relaypass"
            + "".join(" " + shlex.quote(word) for word in words)
            + f")\nCOMP_CWORD={len(words)}\n"
            + '_relaypass_completions\nprintf \'%s\\n\' "${COMPREPLY[@]}"\n'
        )
        result = subprocess.run([_WORKING_BASH], input=script + runner.encode("utf-8"), capture_output=True)
        assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
        return [line for line in result.stdout.decode("utf-8", "replace").splitlines() if line]

    return run


@pytest.mark.skipif(_WORKING_BASH is None, reason="working bash is not installed")
def test_bash_completion_behavior(bash_runner: Callable[[list[str]], list[str]]) -> None:
    assert bash_runner(["fl"]) == ["flows"]
    assert set(bash_runner(["flows", ""])) == {"list", "show", "prune", "run", "graph"}
    assert bash_runner(["config", ""]) == ["show"]
    assert bash_runner(["report", "--format", ""]) == ["markdown", "md", "html", "sarif"]
    assert bash_runner(["init", "--mcp", ""]) == ["claude-desktop", "cursor", "generic"]
    assert bash_runner(["start", "--role", ""]) == ["worker", "readonly"]
    assert bash_runner(["probe", "--backend", ""]) == sorted(list_backends())
    assert bash_runner(["cycle", "--reviewer-backend", ""]) == sorted(list_backends())
    assert "--worktree" in bash_runner(["start", "--work"])
    assert "--dry-run" in bash_runner(["flows", "run", "--dry"])
    assert "--no-cache" in bash_runner(["probe", "--"])
    # A flag value must not be mistaken for a subcommand.
    assert "--worktree" in bash_runner(["start", "--cwd", "D:/repo", "--"])
    assert bash_runner(["status", "job-1", "--"]) == []


@pytest.fixture
def powershell_runner(tmp_path: Path) -> Callable[[list[str]], list[str]] | None:
    exe = shutil.which("powershell") or shutil.which("pwsh")
    if not exe:
        return None
    workdir = tmp_path
    (workdir / "completer.ps1").write_text(generate_completion("powershell"), encoding="utf-8", newline="\n")
    harness = r'''
param([string]$Script)
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($Script, [ref]$tokens, [ref]$errors)
if ($errors.Count) { $errors | ForEach-Object { Write-Output ("PARSE-ERROR: " + $_.Message) }; exit 1 }
$global:captured = $null
function Register-ArgumentCompleter { param([switch]$Native, $CommandName, $ScriptBlock) $global:captured = $ScriptBlock }
. $Script
foreach ($line in Get-Content -LiteralPath (Join-Path (Split-Path $Script) 'cases.txt') -Encoding UTF8) {
    $t = $null; $e = $null
    $lineAst = [System.Management.Automation.Language.Parser]::ParseInput($line, [ref]$t, [ref]$e)
    $commandAst = $lineAst.Find({ param($n) $n -is [System.Management.Automation.Language.CommandAst] }, $true)
    $word = if ($line.EndsWith(' ')) { '' } else { ($line -split ' +')[-1] }
    $results = & $global:captured $word $commandAst $line.Length
    Write-Output (($results | ForEach-Object { $_.CompletionText }) -join ' ')
}
'''
    (workdir / "harness.ps1").write_text(harness, encoding="utf-8-sig")
    (workdir / "cases.txt").write_text("", encoding="utf-8")

    def run(lines: list[str]) -> list[str]:
        (workdir / "cases.txt").write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
        command = f"[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; & '{workdir / 'harness.ps1'}' '{workdir / 'completer.ps1'}'"
        encoded = base64.b64encode(command.encode("utf-16-le")).decode()
        result = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "PARSE-ERROR" not in result.stdout
        return result.stdout.splitlines()

    return run


@pytest.mark.skipif(
    shutil.which("powershell") is None and shutil.which("pwsh") is None,
    reason="PowerShell is not installed",
)
def test_powershell_completion_behavior(powershell_runner: Callable[[list[str]], list[str]]) -> None:
    outputs = powershell_runner(
        [
            "relaypass fl",
            "relaypass flows ",
            "relaypass config ",
            "relaypass report --format ",
            "relaypass probe --backend co",
            "relaypass start --cwd D:/repo --wor",
            "relaypass cycle --worker",
            "relaypass status job-1 --st",
            "relaypass watch --format ",
        ]
    )
    assert outputs[0] == "flows"
    assert outputs[1].split() == ["list", "show", "run", "graph", "prune"]
    assert outputs[2] == "show"
    assert outputs[3].split() == ["markdown", "md", "html", "sarif"]
    assert set(outputs[4].split()) == {name for name in list_backends() if name.startswith("co")}
    assert outputs[5].split() == ["--worktree", "--worktree-mode"]
    assert outputs[6] == "--worker-binary"
    assert outputs[7] == "--state-dir"
    assert outputs[8].split() == ["table", "json"]


def test_spec_matches_parser_subparsers_exactly() -> None:
    parser = build_parser()
    spec = extract_cli_spec(parser)
    subparsers = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    assert list(spec["subcommands"]) == list(subparsers.choices)
