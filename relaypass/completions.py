"""Dynamic shell completion scripts generated from the live CLI parser (standard library only)."""

from __future__ import annotations

import argparse
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .adapters import list_backends
from .cli_parsers import build_parser
from .core import RelayError

SUPPORTED_SHELLS = ("bash", "zsh", "powershell")
_SHELL_ALIASES = {"pwsh": "powershell"}
_BACKEND_FLAGS = ("--backend", "--reviewer-backend")
_SAFE_PROG = re.compile(r"^[A-Za-z0-9._-]+$")

_INSTALL_HINTS = {
    "bash": 'eval "$({prog} completions bash)"  # add to ~/.bashrc, then restart bash',
    "zsh": '{prog} completions zsh > "${{fpath[1]}}/_{prog}"  # restart zsh (or run compinit) to register',
    "powershell": "{prog} completions powershell | Out-String | Invoke-Expression  # add to $PROFILE",
}


def _option_spec(action: argparse.Action) -> dict[str, Any]:
    takes_value = action.nargs != 0
    return {
        "name": action.dest,
        "flags": sorted(action.option_strings, key=lambda flag: (len(flag) > 2, flag)),
        "help": action.help or "",
        "takes_value": takes_value,
        "is_path": action.type is Path,
        "choices": [str(choice) for choice in action.choices or []] if takes_value else [],
    }


def _command_spec(parser: argparse.ArgumentParser, help_text: str) -> dict[str, Any]:
    spec: dict[str, Any] = {"help": help_text, "options": [], "subcommands": {}}
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            subparsers: dict[str, argparse.ArgumentParser] = dict(getattr(action, "choices", {}))
            helps = {choice.metavar: choice.help or "" for choice in getattr(action, "_choices_actions", [])}
            for name, subparser in subparsers.items():
                spec["subcommands"][name] = _command_spec(subparser, helps.get(name, ""))
        elif action.option_strings:
            spec["options"].append(_option_spec(action))
    return spec


def extract_cli_spec(parser: argparse.ArgumentParser | None = None) -> dict[str, Any]:
    root = build_parser() if parser is None else parser
    spec = _command_spec(root, root.description or "")
    spec["backends"] = sorted(list_backends())
    return spec


def _walk_commands(spec: dict[str, Any], prefix: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    if prefix:
        yield prefix, spec
    for name, command in spec["subcommands"].items():
        yield from _walk_commands(command, f"{prefix} {name}".strip())


def _flags(command: dict[str, Any]) -> list[str]:
    return [flag for option in command["options"] for flag in option["flags"]]


def _value_flags(command: dict[str, Any]) -> list[str]:
    return [flag for option in command["options"] if option["takes_value"] for flag in option["flags"]]


def _choices(command: dict[str, Any]) -> dict[str, list[str]]:
    return {flag: option["choices"] for option in command["options"] if option["choices"] for flag in option["flags"]}


def _resolve_shell(shell: str) -> str:
    resolved = _SHELL_ALIASES.get(shell, shell)
    if resolved not in SUPPORTED_SHELLS:
        raise RelayError("invalid_args", f"unsupported shell {shell!r}; expected one of: {', '.join(SUPPORTED_SHELLS)}")
    return resolved


def _identifier(prog: str) -> str:
    if not _SAFE_PROG.fullmatch(prog):
        raise RelayError("invalid_args", f"unsafe program name {prog!r}; must match {_SAFE_PROG.pattern}")
    return re.sub(r"[^A-Za-z0-9]", "_", prog)


_BASH_TEMPLATE = """__FN_COMPLETIONS__()
{
  local commands="__COMMANDS__"
  local backends="__BACKENDS__"
  local backend_flags=" __BACKEND_FLAGS__ "
  local value_flags=" __VALUE_FLAGS__ "
  local cur prev cmd sub context candidates w skip i
  cur="${COMP_WORDS[COMP_CWORD]}"
  prev="${COMP_WORDS[COMP_CWORD-1]}"
  cmd=""; sub=""; skip=0
  for ((i=1; i<COMP_CWORD; i++)); do
    w="${COMP_WORDS[i]}"
    if (( skip )); then skip=0; continue; fi
    case "$w" in
      -*) case "$value_flags" in *" $w "*) skip=1 ;; esac ;;
      *) if [ -z "$cmd" ]; then cmd="$w"; elif [ -z "$sub" ]; then sub="$w"; fi ;;
    esac
  done
  context="$cmd"
  [ -n "$sub" ] && context="$cmd $sub"
  candidates=""
  case "$backend_flags" in *" $prev "*) candidates="$backends" ;; esac
  if [ -z "$candidates" ]; then
    candidates="$(__FN_VALUES__ "$context" "$prev")"
  fi
  if [ -z "$candidates" ] && [[ "$cur" == -* ]]; then
    candidates="$(__FN_FLAGS__ "$context")"
  fi
  if [ -z "$candidates" ]; then
    candidates="$(__FN_COMMANDS__ "$context")"
  fi
  if [ -n "$candidates" ]; then
    COMPREPLY=( $(compgen -W "$candidates" -- "$cur") )
  fi
  return 0
}
__FN_COMMANDS__()
{
  case "$1" in
__COMMAND_CASES__
  esac
}
__FN_FLAGS__()
{
  case "$1" in
__FLAG_CASES__
  esac
}
__FN_VALUES__()
{
  case "$1 $2" in
__VALUE_CASES__
  esac
}
complete -F __FN_COMPLETIONS__ -o bashdefault -o default __PROG__
"""


def _bash_case(pattern: str, words: list[str]) -> str:
    return f'    "{pattern}") echo "{" ".join(words)}" ;;'


def _render_bash(spec: dict[str, Any], prog: str, ident: str) -> str:
    contexts = list(_walk_commands(spec))
    command_cases = [_bash_case("", list(spec["subcommands"]))]
    command_cases += [_bash_case(ctx, list(cmd["subcommands"])) for ctx, cmd in contexts if cmd["subcommands"]]
    flag_cases = [_bash_case(ctx, _flags(cmd)) for ctx, cmd in contexts]
    value_cases = [
        _bash_case(f"{ctx} {flag}".strip(), values) for ctx, cmd in contexts for flag, values in _choices(cmd).items()
    ]
    value_flags = sorted({flag for _, cmd in contexts for flag in _value_flags(cmd)})
    script = _BASH_TEMPLATE.replace("__PROG__", prog)
    for placeholder, lines in (
        ("__FN_COMPLETIONS__", f"_{ident}_completions"),
        ("__FN_COMMANDS__", f"_{ident}_commands"),
        ("__FN_FLAGS__", f"_{ident}_flags"),
        ("__FN_VALUES__", f"_{ident}_values"),
        ("__COMMANDS__", " ".join(spec["subcommands"])),
        ("__BACKENDS__", " ".join(spec["backends"])),
        ("__BACKEND_FLAGS__", " ".join(_BACKEND_FLAGS)),
        ("__VALUE_FLAGS__", " ".join(value_flags)),
        ("__COMMAND_CASES__", "\n".join(command_cases)),
        ("__FLAG_CASES__", "\n".join(flag_cases)),
        ("__VALUE_CASES__", "\n".join(value_cases)),
    ):
        script = script.replace(placeholder, lines)
    return script


def _zsh_quote(text: str) -> str:
    return " ".join(text.split()).replace("\\", "\\\\").replace("'", "'\\''").replace(":", "\\:")


def _zsh_option_specs(command: dict[str, Any], backends: list[str]) -> list[str]:
    specs: list[str] = []
    for option in command["options"]:
        flags = option["flags"]
        description = _zsh_quote(option["help"] or flags[-1].lstrip("-")).replace("]", "\\]")
        suffix = ""
        if option["takes_value"]:
            if option["choices"]:
                action = "(" + " ".join(option["choices"]) + ")"
            elif any(flag in _BACKEND_FLAGS for flag in flags):
                action = "(" + " ".join(backends) + ")"
            elif option["is_path"]:
                action = "_files"
            else:
                action = ""
            suffix = f":{option['name']}:{action}"
        if len(flags) == 2:
            specs.append(f"'({' '.join(flags)})'{{{','.join(flags)}}}'[{description}]{suffix}'")
        else:
            specs.append(f"'{flags[0]}[{description}]{suffix}'")
    return specs


def _zsh_arguments(option_specs: list[str], indent: str = "    ", trailing: bool = False) -> str:
    lines = [f"{indent}{spec}" for spec in option_specs] or [f"{indent}:"]
    if trailing:
        lines = [f"{line} \\" for line in lines]
    return "\n".join(lines)


def _zsh_dispatch(name: str, command: dict[str, Any], ident: str) -> list[str]:
    lines = [f"        {name})"]
    if command["subcommands"]:
        entries = [f"              '{sub}:{_zsh_quote(cmd['help'])}'" for sub, cmd in command["subcommands"].items()]
        lines += [
            "          if (( CURRENT == 2 )); then",
            f"            local -a {name}_commands",
            f"            {name}_commands=(",
            *entries,
            "            )",
            f"            _describe -t commands '{name} command' {name}_commands",
            "          else",
            "            case $words[2] in",
        ]
        lines += [f"              {sub}) _{ident}_{name}_{sub} ;;" for sub in command["subcommands"]]
        lines += ["            esac", "          fi"]
    else:
        lines += [f"          _{ident}_{name}"]
    lines.append("          ;;")
    return lines


def _render_zsh(spec: dict[str, Any], prog: str, ident: str) -> str:
    backends = spec["backends"]
    functions: list[str] = []
    for ctx, cmd in _walk_commands(spec):
        name = ctx.replace(" ", "_")
        functions.append(f"_{ident}_{name}()\n{{\n  _arguments \\\n{_zsh_arguments(_zsh_option_specs(cmd, backends))}\n}}\n")
    lines = [
        f"#compdef {prog}",
        "",
        f"_{ident}()",
        "{",
        "  local -a commands",
        "  local state",
        "  commands=(",
        *[f"    '{name}:{_zsh_quote(cmd['help'])}'" for name, cmd in spec["subcommands"].items()],
        "  )",
        "  _arguments -C \\",
        _zsh_arguments(_zsh_option_specs(spec, backends), trailing=True),
        f"    '1:{prog} command:->command' \\",
        "    '*:: :->args'",
        "  case $state in",
        "    command)",
        f"      _describe -t commands '{prog} command' commands",
        "      ;;",
        "    args)",
        "      case $words[1] in",
    ]
    for name, cmd in spec["subcommands"].items():
        lines += _zsh_dispatch(name, cmd, ident)
    lines += ["      esac", "      ;;", "  esac", "}", "", *functions, f"(( $+functions[compdef] )) && compdef _{ident} {prog}", ""]
    return "\n".join(lines)


def _ps_quote(text: str) -> str:
    return "'" + " ".join(text.split()).replace("'", "''") + "'"


def _ps_list(values: list[str]) -> str:
    return "@(" + ", ".join(_ps_quote(value) for value in values) + ")"


def _ps_hash(entries: list[tuple[str, str]], indent: int = 4, ordered: bool = False) -> str:
    if not entries:
        return "@{}"
    opener = "[ordered]@{" if ordered else "@{"
    pad = " " * indent
    return opener + "\n" + "\n".join(f"{pad}    {_ps_quote(key)} = {value}" for key, value in entries) + f"\n{pad}}}"


_POWERSHELL_TEMPLATE = """Register-ArgumentCompleter -Native -CommandName __PROG__ -ScriptBlock {
    param($wordToComplete, $commandAst, $cursorPosition)

    $commands = [ordered]@{
__COMMANDS__
    }
    $subcommands = __SUBCOMMANDS__
    $flags = __FLAGS__
    $choices = __CHOICES__
    $backends = __BACKENDS__
    $backendFlags = @('__BACKEND_FLAGS__')
    $valueFlags = __VALUE_FLAGS__

    $tokens = @()
    $elements = $commandAst.CommandElements
    for ($i = 1; $i -lt $elements.Count; $i++) {
        $element = $elements[$i]
        if ($element.Extent.EndOffset -ge $cursorPosition) { continue }
        if ($element -is [System.Management.Automation.Language.StringConstantExpressionAst]) {
            $tokens += $element.Value
        } else {
            $tokens += $element.Extent.Text
        }
    }
    $positionals = @()
    $skipNext = $false
    foreach ($token in $tokens) {
        if ($skipNext) { $skipNext = $false; continue }
        if ($token.StartsWith('-')) {
            if ($valueFlags -contains $token) { $skipNext = $true }
            continue
        }
        $positionals += $token
    }
    $command = if ($positionals.Count -gt 0) { $positionals[0] } else { '' }
    $sub = if ($positionals.Count -gt 1) { $positionals[1] } else { '' }
    $context = if ($sub) { "$command $sub" } else { $command }
    $previous = if ($tokens.Count -gt 0) { $tokens[-1] } else { '' }

    $resultType = 'ParameterValue'
    $candidates = @()
    $tooltips = $null
    if ($backendFlags -contains $previous) {
        $candidates = $backends
    } elseif ($choices.ContainsKey($context) -and $choices[$context].ContainsKey($previous)) {
        $candidates = $choices[$context][$previous]
    } elseif ($wordToComplete.StartsWith('-')) {
        $resultType = 'ParameterName'
        $tooltips = $flags[$context]
        if (-not $tooltips) { $tooltips = $flags[$command] }
        $candidates = @($tooltips.Keys)
    } elseif ($subcommands.ContainsKey($command) -and -not $sub) {
        $resultType = 'Command'
        $candidates = $subcommands[$command]
    } elseif (-not $command) {
        $resultType = 'Command'
        $candidates = @($commands.Keys)
    }
    foreach ($candidate in $candidates) {
        if ($candidate.StartsWith($wordToComplete, [System.StringComparison]::OrdinalIgnoreCase)) {
            $tooltip = $candidate
            if ($resultType -eq 'Command' -and $commands.Contains($candidate)) { $tooltip = $commands[$candidate] }
            if ($tooltips) { $tooltip = $tooltips[$candidate] }
            if (-not $tooltip) { $tooltip = $candidate }
            [System.Management.Automation.CompletionResult]::new($candidate, $candidate, $resultType, $tooltip)
        }
    }
}
"""


def _render_powershell(spec: dict[str, Any], prog: str) -> str:
    contexts = list(_walk_commands(spec))
    script = _POWERSHELL_TEMPLATE.replace("__PROG__", prog)
    script = script.replace("__BACKEND_FLAGS__", "', '".join(_BACKEND_FLAGS))
    script = script.replace("__BACKENDS__", _ps_list(spec["backends"]))
    script = script.replace("__VALUE_FLAGS__", _ps_list(sorted({flag for _, cmd in contexts for flag in _value_flags(cmd)})))
    script = script.replace(
        "__COMMANDS__", "\n".join(f"        {_ps_quote(name)} = {_ps_quote(cmd['help'])}" for name, cmd in spec["subcommands"].items())
    )
    script = script.replace(
        "__SUBCOMMANDS__",
        _ps_hash([(ctx, _ps_list(list(cmd["subcommands"]))) for ctx, cmd in contexts if cmd["subcommands"]]),
    )
    script = script.replace(
        "__FLAGS__",
        _ps_hash(
            [
                (ctx, _ps_hash([(flag, _ps_quote(option["help"])) for option in cmd["options"] for flag in option["flags"]], 8, ordered=True))
                for ctx, cmd in contexts
            ]
        ),
    )
    choice_entries = []
    for ctx, cmd in contexts:
        inner = _ps_hash([(flag, _ps_list(values)) for flag, values in _choices(cmd).items()], indent=8)
        if inner != "@{}":
            choice_entries.append((ctx, inner))
    script = script.replace("__CHOICES__", _ps_hash(choice_entries))
    return script


def generate_completion(shell: str, *, prog: str = "relaypass", parser: argparse.ArgumentParser | None = None) -> str:
    resolved = _resolve_shell(shell)
    ident = _identifier(prog)
    spec = extract_cli_spec(parser)
    if resolved == "bash":
        return _render_bash(spec, prog, ident)
    if resolved == "zsh":
        return _render_zsh(spec, prog, ident)
    return _render_powershell(spec, prog)


def completion_install_hint(shell: str) -> str:
    resolved = _resolve_shell(shell)
    return _INSTALL_HINTS[resolved].format(prog="relaypass")
