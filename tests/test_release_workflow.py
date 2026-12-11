from pathlib import Path
import re
import tomllib


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8")


def job_block(name: str) -> str:
    lines = WORKFLOW.splitlines()
    marker = f"  {name}:"
    try:
        start = lines.index(marker)
    except ValueError as error:
        raise AssertionError(f"Missing {name} job") from error

    end = len(lines)
    for index in range(start + 1, len(lines)):
        if re.match(r"^  [A-Za-z0-9_-]+:\s*$", lines[index]):
            end = index
            break
    return "\n".join(lines[start:end])


def test_publish_pypi_uses_oidc_and_safe_rollout_gate() -> None:
    job = job_block("publish-pypi")
    for expected in (
        "environment:",
        "name: pypi",
        "url: https://pypi.org/p/relaypass",
        "id-token: write",
        "pypa/gh-action-pypi-publish@release/v1",
        "packages-dir: dist/",
        "verify-metadata: true",
        "skip-existing: false",
        "attestations: ${{ github.event_name == 'push' || inputs.attestations }}",
        "!cancelled()",
        "needs.verify.result == 'success'",
        "needs.build.result == 'success'",
        "needs.release.result == 'success'",
        "inputs.draft != 'true'",
        "vars.PYPI_PUBLISH_ENABLED == 'true'",
        "github.event_name == 'workflow_dispatch' && inputs.publish_pypi == true",
        "rm dist/SHA256SUMS.txt",
    ):
        assert expected in job


def test_verify_and_build_have_read_only_permissions() -> None:
    for name in ("verify", "build"):
        job = job_block(name)
        assert re.search(r"^    permissions:\n      contents: read$", job, re.MULTILINE)
        assert "contents: write" not in job
        assert "id-token: write" not in job
        assert 'git checkout --detach "refs/tags/$INPUT_TAG"' in job
    assert "inputs.publish_pypi == true" in job_block("verify")
    assert "id-token: write" not in job_block("release")


def test_build_verifies_and_uploads_signed_release_assets() -> None:
    job = job_block("build")
    for expected in (
        "python -m build",
        'git checkout --detach "refs/tags/$INPUT_TAG"',
        "python -m twine check --strict dist/*",
        "SHA256SUMS.txt",
        "relaypass/py.typed",
        "relaypass/__main__.py",
        "sha256sum *.tar.gz *.whl | sort -k2",
        "actions/upload-artifact@v5",
        "name: release-dist",
        "retention-days: 7",
    ):
        assert expected in job


def test_release_and_publish_are_not_run_after_cancellation() -> None:
    release = job_block("release")
    assert "!cancelled()" in release
    assert "needs.build.result == 'success' || needs.build.result == 'skipped'" in release
    assert "actions/download-artifact@v5" in release
    assert '"gh", "release", "upload", tag, *assets, "--clobber"' in release
    assert "!cancelled()" in job_block("publish-pypi")


def test_artifact_actions_are_v5_everywhere() -> None:
    assert "actions/upload-artifact@v5" in WORKFLOW
    assert WORKFLOW.count("actions/download-artifact@v5") == 2
    assert "actions/download-artifact@v5" in job_block("publish-pypi")
    assert "@v4" not in WORKFLOW


def test_pypi_readme_has_no_broken_relative_assets_or_links() -> None:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        project = tomllib.load(stream)["project"]
    assert project["readme"] == "docs/PYPI.md"

    description = (ROOT / "docs/PYPI.md").read_text(encoding="utf-8")
    assert description.strip()
    assert "pip install relaypass" in description
    assert "<img" not in description.lower()
    assert "<picture" not in description.lower()
    assert "docs/assets/" not in description
    targets = re.findall(r"\]\(([^)]*)\)", description)
    assert targets
    for target in targets:
        assert target.startswith(("https://", "#")), target


def test_publishing_guide_covers_oidc_rollout_and_installation() -> None:
    guide_path = ROOT / "docs/PUBLISHING.md"
    assert guide_path.is_file()
    guide = guide_path.read_text(encoding="utf-8")
    for expected in (
        "release.yml",
        "pypi",
        "PYPI_PUBLISH_ENABLED",
        "publish_pypi=true",
        "edit_existing=true",
        "pip install relaypass",
    ):
        assert expected in guide
