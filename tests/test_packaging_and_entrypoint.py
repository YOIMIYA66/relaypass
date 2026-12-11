from __future__ import annotations

import subprocess
import sys
import tomllib
from pathlib import Path

import relaypass

ROOT = Path(__file__).resolve().parents[1]


def test_module_entrypoint_reports_package_version():
    result = subprocess.run(
        [sys.executable, "-m", "relaypass", "--version"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == f"relaypass {relaypass.__version__}"


def test_installed_package_contains_typed_marker():
    package_dir = Path(relaypass.__file__).resolve().parent
    assert (package_dir / "py.typed").is_file()


def test_pyproject_declares_pypi_metadata_and_package_data():
    with (ROOT / "pyproject.toml").open("rb") as stream:
        data = tomllib.load(stream)

    project = data["project"]
    assert project["dependencies"] == []
    assert "Typing :: Typed" in project["classifiers"]
    assert {"Homepage", "Repository", "Issues", "Changelog"} <= project["urls"].keys()
    assert "py.typed" in data["tool"]["setuptools"]["package-data"]["relaypass"]


def test_gitattributes_pins_python_to_lf():
    lines = (ROOT / ".gitattributes").read_text(encoding="utf-8").splitlines()
    assert "*.py text eol=lf" in lines


def test_community_health_files_exist_and_are_non_empty():
    paths = (
        "CONTRIBUTING.md",
        "SECURITY.md",
        ".github/PULL_REQUEST_TEMPLATE.md",
        ".github/ISSUE_TEMPLATE/bug_report.yml",
        ".github/ISSUE_TEMPLATE/new_adapter.yml",
        ".github/ISSUE_TEMPLATE/config.yml",
    )
    for relative in paths:
        path = ROOT / relative
        assert path.is_file(), relative
        assert path.read_text(encoding="utf-8").strip(), relative
