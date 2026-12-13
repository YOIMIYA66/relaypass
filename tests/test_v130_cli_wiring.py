"""Regression coverage for v1.3.0 CLI wiring and documentation-site polish."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from relaypass import init_cmd
from relaypass.cli import main as cli_main
from relaypass.core import RelayError
from relaypass.init_cmd import run_init
from relaypass.store import JobStore

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "build_docs_site.py"
SPEC = importlib.util.spec_from_file_location("build_docs_site_v130", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
BUILDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILDER)


@pytest.fixture(autouse=True)
def _fast_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    def probe(names: list[str] | None = None, *, binaries: dict[str, str] | None = None) -> dict[str, Any]:
        targets = names or ["fake"]
        return {"backends": {name: {"available": True} for name in targets}}

    monkeypatch.setattr(init_cmd, "probe_backends", probe)


def _init_args(tmp_path: Path, *extra: str) -> list[str]:
    return [
        "init",
        "--cwd",
        str(tmp_path / "project"),
        "--state-dir",
        str(tmp_path / "state"),
        *extra,
    ]


def _watch_args(tmp_path: Path, *extra: str) -> list[str]:
    return ["watch", "--state-dir", str(tmp_path / "state"), *extra]


def test_cli_init_dry_run_is_default_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "project"
    project.mkdir()

    rc = cli_main(_init_args(tmp_path))

    result = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert result["dry_run"] is True
    assert result["profile_toml"]
    assert result["written_files"] == []
    assert result["would_write"] == [str(project / ".relaypass.toml")]
    assert list(project.iterdir()) == []


def test_cli_init_cursor_write_force_and_conflict_behavior(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    args = _init_args(tmp_path, "--mcp", "cursor", "--write")

    assert cli_main(args) == 0
    created = json.loads(capsys.readouterr().out)
    assert created["dry_run"] is False
    assert (project / ".relaypass.toml").is_file()
    assert (project / ".cursor" / "mcp.json").is_file()

    assert cli_main(args) == 1
    conflict = json.loads(capsys.readouterr().out)["error"]
    assert conflict["code"] == "file_exists"

    assert cli_main([*args, "--force"]) == 0
    replaced = json.loads(capsys.readouterr().out)
    assert replaced["dry_run"] is False
    assert (project / ".relaypass.toml").read_text(encoding="utf-8") == replaced["profile_toml"]


def test_cli_init_rejects_mcp_out_without_client(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "project").mkdir()

    rc = cli_main(_init_args(tmp_path, "--mcp-out", "custom.json"))

    error = json.loads(capsys.readouterr().out)["error"]
    assert rc == 1
    assert error["code"] == "invalid_args"
    assert error["message"] == "--mcp-out requires --mcp"


def test_init_rejects_identical_profile_and_mcp_targets(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    shared = project / "shared.json"

    with pytest.raises(RelayError) as exc_info:
        run_init(
            JobStore(tmp_path / "state"),
            cwd=project,
            profile_out=shared,
            mcp_client="generic",
            mcp_out=shared,
            write=True,
            use_cache=False,
        )

    assert exc_info.value.code == "invalid_args"
    assert not shared.exists()


def test_init_rejects_linked_parent_before_any_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "project"
    linked = project / ".cursor"
    linked.mkdir(parents=True)
    monkeypatch.setattr(Path, "is_junction", lambda path: path == linked, raising=False)

    with pytest.raises(RelayError) as exc_info:
        run_init(
            JobStore(tmp_path / "state"),
            cwd=project,
            mcp_client="cursor",
            write=True,
            use_cache=False,
        )

    assert exc_info.value.code == "unsafe_path"
    assert not (project / ".relaypass.toml").exists()
    assert not (linked / "mcp.json").exists()


def test_cli_watch_once_table_is_plain_stdout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli_main(_watch_args(tmp_path, "--once", "--no-color"))

    captured = capsys.readouterr()
    assert rc == 0
    assert "relaypass watch" in captured.out
    assert "RECENT JOBS" in captured.out
    assert "\x1b[" not in captured.out
    assert not captured.out.lstrip().startswith("{")


def test_cli_watch_once_json_is_one_ndjson_snapshot(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli_main(_watch_args(tmp_path, "--once", "--format", "json"))

    lines = capsys.readouterr().out.splitlines()
    assert rc == 0
    assert len(lines) == 1
    snapshot = json.loads(lines[0])
    assert snapshot["state_dir"] == str(tmp_path / "state")
    assert snapshot["jobs"] == []
    assert snapshot["flows"] == []


def test_cli_watch_rejects_zero_interval(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = cli_main(_watch_args(tmp_path, "--once", "--interval", "0"))

    error = json.loads(capsys.readouterr().out)["error"]
    assert rc == 1
    assert error["code"] == "invalid_args"


def test_docs_builder_rewrites_existing_unmapped_repo_links() -> None:
    markdown = (
        "[License](LICENSE)\n\n"
        "[Chinese](README.zh-CN.md#relaypass)\n\n"
        "[Skill](skills/relaypass/SKILL.md)\n\n"
        "[Example](examples/flow_resume.py)\n"
    )

    body, _, _ = BUILDER.render_markdown(markdown, "README.md", REPO)

    for relative in (
        "LICENSE",
        "README.zh-CN.md#relaypass",
        "skills/relaypass/SKILL.md",
        "examples/flow_resume.py",
    ):
        assert f'href="{BUILDER.REPO_BLOB_ROOT}/{relative}"' in body


def test_docs_builder_duplicate_heading_suffix_matches_github() -> None:
    body, headings, _ = BUILDER.render_markdown("## Repeat\n\n## Repeat\n\n## Repeat\n", "README.md")

    assert [heading["id"] for heading in headings] == ["repeat", "repeat-1", "repeat-2"]
    assert '<h2 id="repeat-1">' in body
    assert '<h2 id="repeat-2">' in body
