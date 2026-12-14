"""Guards for the MCP and flow user guides plus their ready-to-copy examples."""

from __future__ import annotations

import importlib.util
import json
import os
import re
from pathlib import Path
from types import ModuleType

from relaypass import flow as flow_mod
from relaypass.mcp_tools import MCP_TOOLS

REPO = Path(__file__).resolve().parents[1]
DOCS = REPO / "docs"
EXAMPLES = REPO / "examples"
MCP_DOC = DOCS / "MCP.md"
FLOW_DOC = DOCS / "FLOW.md"
STDIO_DOC = EXAMPLES / "mcp" / "generic_stdio.md"
JSON_EXAMPLES = (
    EXAMPLES / "mcp" / "claude_desktop_config.json",
    EXAMPLES / "mcp" / "cursor_mcp.json",
)
FLOW_EXAMPLE = EXAMPLES / "flow_resume.py"
TEXT_FILES = (MCP_DOC, FLOW_DOC, STDIO_DOC, *JSON_EXAMPLES, FLOW_EXAMPLE)

EXPECTED_ARGS = ["mcp", "--state-dir", "<path-to-state-dir>"]
EXPECTED_EVENTS = {
    "flow_started",
    "step_started",
    "step_skipped_resumed",
    "step_completed",
    "step_failed",
    "flow_completed",
}

TOOL_ROW_RE = re.compile(r"^\|\s*`(relaypass_[a-z_]+)`\s*\|", re.MULTILINE)
EVENT_SECTION_RE = re.compile(r"### Event names(.*?)(?=\n#{2,3} |\Z)", re.DOTALL)
EVENT_ROW_RE = re.compile(r"^\|\s*`((?:flow|step)_[a-z0-9_]+)`\s*\|", re.MULTILINE)
ABSOLUTE_PATH_RE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/]|/home/|/Users/")


def _load_example() -> ModuleType:
    spec = importlib.util.spec_from_file_location("relaypass_flow_resume_example", FLOW_EXAMPLE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_mcp_json_examples_register_the_stdio_server() -> None:
    for path in JSON_EXAMPLES:
        config = json.loads(path.read_text(encoding="utf-8"))
        server = config["mcpServers"]["relaypass"]
        assert server["command"] == "relaypass", path.name
        assert server["args"] == EXPECTED_ARGS, path.name


def test_mcp_doc_tool_table_matches_the_registry() -> None:
    documented = set(TOOL_ROW_RE.findall(MCP_DOC.read_text(encoding="utf-8")))
    assert documented == {tool["name"] for tool in MCP_TOOLS}
    assert len(documented) == len(MCP_TOOLS) == 23


def test_flow_doc_event_names_exist_in_flow_module() -> None:
    source = Path(flow_mod.__file__).read_text(encoding="utf-8")
    section = EVENT_SECTION_RE.search(FLOW_DOC.read_text(encoding="utf-8"))
    assert section is not None
    documented = set(EVENT_ROW_RE.findall(section.group(1)))
    assert EXPECTED_EVENTS <= documented
    assert sorted(name for name in documented if f'"{name}"' not in source) == []


def test_flow_example_imports_without_side_effects(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", "")
    module = _load_example()
    assert callable(module.main)
    assert os.environ["RELAYPASS_FAKE_SCRIPT"] == ""


def test_flow_example_runs_offline_and_resumes(tmp_path: Path, monkeypatch, capsys) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", "")
    module = _load_example()

    assert module.main() == 0

    out = capsys.readouterr().out
    assert "summarize failed as scripted" in out
    assert "completed_stages=['inspect']" in out
    assert "completed_stages=['inspect', 'summarize']" in out
    assert out.count('"event":"step_skipped_resumed"') == 1


def test_new_text_files_have_no_images_or_absolute_local_paths() -> None:
    for path in TEXT_FILES:
        text = path.read_text(encoding="utf-8")
        assert "<img" not in text, path.name
        assert ABSOLUTE_PATH_RE.search(text) is None, path.name
