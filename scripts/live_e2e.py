#!/usr/bin/env python3
"""Standardized live E2E conformance runner for relaypass backends.

Seeds a throwaway git repository with a deterministic canary file, runs a two-turn
readonly job against the target official headless CLI, and (with --mode worktree)
adds a scoped isolated-worktree write check. Exit code is 0 when the run passes and
1 when it fails. Emitted reports are sanitized: no local paths, usernames, or
hostnames. Use `--backend fake` for offline CI verification.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
CANARY_LINE = "relaypass-e2e-canary-42"
FAKE_RESPONSE = f"{CANARY_LINE}\nRELAY_STATUS: DONE\nRELAY_SUMMARY: echoed canary\n"
TURN1_BRIEF = "Read canary.txt and reply with its exact single-line content. Do not modify any files."
TURN2_MESSAGE = "What number appeared at the end of canary.txt? Reply with just the number."
WORKTREE_BRIEF = "Create notes.txt containing exactly this single line: relaypass worktree note"
GIT_FLAGS = ("-c", "user.name=relaypass-e2e", "-c", "user.email=e2e@example.invalid", "-c", "commit.gpgsign=false",
             "-c", "core.autocrlf=false")
_WIN_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/][^\s\"']*")
_POSIX_PATH_RE = re.compile(r"(?<![\w.])/(?:home|Users|root|tmp|var|private|mnt|opt)/[^\s\"']*")


def _scrub(text: str) -> str:
    """Redact local home directories, usernames, and absolute paths from any emitted text."""
    for secret in (str(Path.home()), os.environ.get("USERNAME", ""), os.environ.get("USER", "")):
        if len(secret) >= 3:
            text = text.replace(secret, "<redacted>")
    return _POSIX_PATH_RE.sub("<path>", _WIN_PATH_RE.sub("<path>", text))


def _force_remove(func: Any, path: str, _exc: Any) -> None:
    """Retry a failed delete after clearing the read-only bit git leaves on object files."""
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = ["git", *GIT_FLAGS, *args]
    return subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", check=False)


def _seed_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "canary.txt").write_text(CANARY_LINE + "\n", encoding="utf-8", newline="\n")
    for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "seed canary")):
        if _git(repo, *args).returncode != 0:
            raise RuntimeError(f"git {args[0]} failed while seeding the conformance repository")
    return repo


def _base_env(root: Path, backend: str, writes: dict[str, str] | None = None) -> dict[str, str]:
    config = root / "relaypass.toml"
    config.write_text("", encoding="utf-8", newline="\n")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if p)
    env["RELAYPASS_CONFIG"] = str(config)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("RELAYPASS_FAKE_SCRIPT", None)
    if backend == "fake":
        step: dict[str, Any] = {"response": FAKE_RESPONSE, "credits": 0.1}
        if writes:
            step["writes"] = writes
        env["RELAYPASS_FAKE_SCRIPT"] = json.dumps(step)
    return env


def _relaypass(args: list[str], *, env: dict[str, str], hard_timeout: int) -> tuple[int, dict[str, Any]]:
    try:
        done = subprocess.run([sys.executable, "-m", "relaypass", *args], cwd=REPO_ROOT, capture_output=True,
                              text=True, encoding="utf-8", env=env, check=False, timeout=hard_timeout)
    except subprocess.TimeoutExpired:
        return 124, {"error": {"code": "harness_timeout"}}
    try:
        payload = json.loads(done.stdout or "{}")
    except json.JSONDecodeError:
        return done.returncode, {"error": {"code": "invalid_json"}}
    return done.returncode, payload if isinstance(payload, dict) else {}


def _last_round(payload: dict[str, Any]) -> dict[str, Any]:
    last = payload.get("last_round")
    return last if isinstance(last, dict) else {}


def _gate_passed(payload: dict[str, Any]) -> bool:
    return bool((_last_round(payload).get("gate") or {}).get("passed"))


def _error_code(payload: dict[str, Any]) -> str | None:
    err = payload.get("error") or payload.get("last_error")
    return str(err["code"]) if isinstance(err, dict) and err.get("code") else None


def _response_nonempty(payload: dict[str, Any]) -> bool:
    path = _last_round(payload).get("response_path")
    return bool(path) and Path(str(path)).is_file() and Path(str(path)).stat().st_size > 0


def _turn1(payload: dict[str, Any], code: int) -> dict[str, Any]:
    last = _last_round(payload)
    credits = payload.get("credits_summary") or {}
    ok = code == 0 and _gate_passed(payload) and payload.get("touched_files") == [] and _response_nonempty(payload)
    return {"ok": ok, "duration_ms": int(last.get("duration_ms") or 0),
            "session_established": bool(payload.get("native_session_id")), "gate_passed": _gate_passed(payload),
            "credits": credits.get("total_credits"), "cost_usd": credits.get("total_cost_usd"),
            "error_code": _error_code(payload)}


def _turn2(payload: dict[str, Any] | None, code: int, first_session: str) -> dict[str, Any]:
    if payload is None:
        return {"ok": False, "duration_ms": 0, "same_session_id": False, "gate_passed": False,
                "error_code": "not_run_no_native_session"}
    same = bool(first_session) and payload.get("native_session_id") == first_session
    return {"ok": code == 0 and _gate_passed(payload) and same,
            "duration_ms": int(_last_round(payload).get("duration_ms") or 0),
            "same_session_id": same, "gate_passed": _gate_passed(payload), "error_code": _error_code(payload)}


def _worktree_check(opts: argparse.Namespace, repo: Path, state: Path, env: dict[str, str],
                    model_args: list[str]) -> dict[str, Any]:
    code, payload = _relaypass(
        ["start", "--backend", opts.backend, "--role", "worker", *model_args, "--worktree",
         "--allow", "notes.txt", "--cwd", str(repo), "--state-dir", str(state),
         "--timeout", str(opts.timeout), "--quiet", "--brief", WORKTREE_BRIEF],
        env=env, hard_timeout=opts.timeout + 120,
    )
    patch = payload.get("patch_path")
    patch_exported = bool(patch) and Path(str(patch)).is_file() and Path(str(patch)).stat().st_size > 0
    status = _git(repo, "status", "--porcelain")
    source_clean = status.returncode == 0 and not status.stdout.strip()
    return {"ok": code == 0 and _gate_passed(payload) and patch_exported and source_clean,
            "patch_exported": patch_exported, "source_clean": source_clean, "error_code": _error_code(payload)}


def _base_report(opts: argparse.Namespace, error_code: str) -> dict[str, Any]:
    return {"backend": opts.backend, "cli_version": "unknown", "relaypass_version": "unknown",
            "platform": f"{platform.system()}-{platform.release()}-{platform.machine()}",
            "python_version": platform.python_version(), "mode": opts.mode, "passed": False,
            "turn1": {**_turn1({}, 1), "error_code": error_code}, "turn2": _turn2(None, 0, ""),
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def _run_conformance(opts: argparse.Namespace, root: Path) -> dict[str, Any]:
    repo = _seed_repo(root)
    state = root / "state"
    env = _base_env(root, opts.backend)
    hard_timeout = opts.timeout + 120
    model_args = ["--allow-opaque"]
    model_args += ["--model", opts.model] if opts.model else []
    model_args += ["--effort", opts.effort] if opts.effort else []
    report = _base_report(opts, "harness_not_run")
    version_run = subprocess.run([sys.executable, "-m", "relaypass", "--version"], cwd=REPO_ROOT, capture_output=True,
                                 text=True, encoding="utf-8", env=env, check=False)
    report["relaypass_version"] = (version_run.stdout or "relaypass unknown").split()[-1]
    probe_code, probe = _relaypass(["probe", "--backend", opts.backend], env=env, hard_timeout=hard_timeout)
    info = (probe.get("backends") or {}).get(opts.backend) or {}
    report["cli_version"] = str(info.get("version") or "unknown")
    if probe_code != 0 or not info.get("available"):
        report["turn1"] = {**_turn1({}, 1), "error_code": _error_code(probe) or "backend_unavailable"}
        return report
    code, payload = _relaypass(
        ["start", "--backend", opts.backend, "--role", "readonly", *model_args, "--cwd", str(repo),
         "--state-dir", str(state), "--timeout", str(opts.timeout), "--quiet", "--brief", TURN1_BRIEF],
        env=env, hard_timeout=hard_timeout,
    )
    report["turn1"] = _turn1(payload, code)
    require_resume = bool(info.get("supports_resume", True))
    if report["turn1"]["session_established"]:
        reply_code, reply = _relaypass(
            ["reply", str(payload.get("job_id")), "--state-dir", str(state), "--timeout", str(opts.timeout),
             "--quiet", "--message", TURN2_MESSAGE],
            env=env, hard_timeout=hard_timeout,
        )
        report["turn2"] = _turn2(reply, reply_code, str(payload.get("native_session_id") or ""))
    report["passed"] = bool(report["turn1"]["ok"] and (report["turn2"]["ok"] or not require_resume))
    if opts.mode == "worktree":
        worker_env = _base_env(root, opts.backend, {"notes.txt": "relaypass worktree note\n"})
        report["worktree"] = _worktree_check(opts, repo, state, worker_env, model_args)
        report["passed"] = report["passed"] and report["worktree"]["ok"]
    return report


def _yes(flag: Any) -> str:
    return "yes" if flag else "no"


def _markdown(report: dict[str, Any]) -> str:
    meta = ("backend", "cli_version", "relaypass_version", "platform", "python_version", "mode")
    lines = ["# relaypass live E2E conformance", ""]
    lines += [f"- {key}: `{report[key]}`" for key in meta]
    lines += [f"- passed: `{_yes(report['passed'])}`", "",
              "| turn | ok | duration_ms | gate_passed | session | error_code |", "| --- | --- | --- | --- | --- | --- |"]
    for index, turn, session in ((1, report["turn1"], report["turn1"]["session_established"]),
                                 (2, report["turn2"], report["turn2"]["same_session_id"])):
        lines.append(f"| {index} | {_yes(turn['ok'])} | {turn['duration_ms']} | {_yes(turn['gate_passed'])} | "
                     f"{_yes(session)} | {turn['error_code'] or '-'} |")
    worktree = report.get("worktree")
    if worktree:
        lines.append(f"- worktree: ok={_yes(worktree['ok'])}, patch_exported={_yes(worktree['patch_exported'])}, "
                     f"source_clean={_yes(worktree['source_clean'])}, error_code={worktree['error_code'] or '-'}")
    lines += ["", f"- timestamp: `{report['timestamp']}`"]
    return "\n".join(lines) + "\n"


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the standardized relaypass live E2E conformance check")
    parser.add_argument("--backend", required=True, help="Backend CLI to exercise (use 'fake' for offline runs)")
    parser.add_argument("--model", default=None, help="Explicit model name")
    parser.add_argument("--effort", default=None, help="Reasoning effort passed through to the backend")
    parser.add_argument("--timeout", type=int, default=90, help="Per-round timeout in seconds (default: 90)")
    parser.add_argument("--mode", choices=("readonly", "worktree"), default="readonly")
    output = parser.add_mutually_exclusive_group()
    output.add_argument("--json", action="store_true", help="Emit the sanitized JSON report (default)")
    output.add_argument("--markdown", action="store_true", help="Emit a sanitized Markdown summary")
    return parser


def main(argv: list[str] | None = None) -> int:
    opts = _build_parser().parse_args(argv)
    root = Path(tempfile.mkdtemp(prefix="relaypass-conformance-"))
    try:
        report = _run_conformance(opts, root)
    except Exception as exc:
        report = _base_report(opts, f"harness_error:{type(exc).__name__}")
    finally:
        shutil.rmtree(root, **{"onexc" if sys.version_info >= (3, 12) else "onerror": _force_remove})
    text = _markdown(report) if opts.markdown else json.dumps(report, indent=2, ensure_ascii=False) + "\n"
    text = _scrub(text)
    try:
        sys.stdout.write(text)
    except UnicodeEncodeError:
        sys.stdout.buffer.write(text.encode("utf-8"))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
