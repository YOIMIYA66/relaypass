"""Unit tests for bounded, redacted, read-only repository context MCP tools."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from relaypass.core import RelayError
from relaypass.mcp_repo_tools import redact_secrets, repo_diff, repo_read, repo_status, resolve_head

# Synthetic tokens assembled at runtime so static secret scanners never flag this file.
_AWS_KEY = "AKIA" + "ABCDEFGHIJKLMNOP"
_GITHUB_TOKEN = "ghp_" + "A" * 36
_OPENAI_KEY = "sk-" + "B" * 32
_PRIVATE_KEY = "-----BEGIN " + "PRIVATE KEY-----"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, encoding="utf-8"
    )


def _init_repo(repo: Path) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "config", "core.autocrlf", "false")
    return repo


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _commit_all(repo: Path, message: str = "commit") -> None:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)


def _paths(entries: list[dict[str, object]]) -> set[str]:
    return {str(entry["path"]) for entry in entries}


def test_redact_secrets_masks_known_patterns_without_leaking_raw_values() -> None:
    text = f"aws={_AWS_KEY}\ngithub={_GITHUB_TOKEN}\nopenai={_OPENAI_KEY}\n{_PRIVATE_KEY}\n"
    redacted, count, rules = redact_secrets(text)

    assert count == 4
    assert rules == ["aws_access_key", "github_token", "openai_key", "private_key"]
    for raw in (_AWS_KEY, _GITHUB_TOKEN, _OPENAI_KEY, _PRIVATE_KEY):
        assert raw not in redacted
    assert "[REDACTED:aws_access_key]" in redacted
    assert "[REDACTED:github_token]" in redacted
    assert "[REDACTED:openai_key]" in redacted
    assert "[REDACTED:private_key]" in redacted


def test_repo_status_clean_repo(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "a.txt", "hello\n")
    _commit_all(repo)

    status = repo_status(repo)

    assert status["clean"] is True
    assert status["total_entries"] == 0
    assert status["truncated"] is False
    assert status["staged"] == status["unstaged"] == status["untracked"] == status["conflicted"] == []
    assert status["cwd"] == str(repo.resolve())
    assert isinstance(status["head"], str) and len(status["head"]) >= 7
    assert status["branch"]


def test_repo_status_categorizes_staged_unstaged_and_untracked(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "tracked.txt", "one\n")
    _commit_all(repo)

    _write(repo / "staged.txt", "new\n")
    _git(repo, "add", "staged.txt")
    _write(repo / "tracked.txt", "one\ntwo\n")
    _write(repo / "untracked.txt", "loose\n")

    status = repo_status(repo)

    assert status["clean"] is False
    assert status["total_entries"] == 3
    assert "staged.txt" in _paths(status["staged"])
    assert "tracked.txt" in _paths(status["unstaged"])
    assert "untracked.txt" in _paths(status["untracked"])


def test_repo_status_caps_entries_with_truncation_flag(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "seed.txt", "seed\n")
    _commit_all(repo)
    for index in range(3):
        _write(repo / f"loose{index}.txt", "x\n")

    status = repo_status(repo, max_entries=2)

    assert status["total_entries"] == 3
    assert status["truncated"] is True
    assert len(status["untracked"]) == 2


def test_repo_status_non_git_directory_raises(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()

    with pytest.raises(RelayError) as excinfo:
        repo_status(plain)
    assert excinfo.value.code == "not_a_git_repo"


def test_repo_status_unborn_repo_without_commits(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "unborn")

    status = repo_status(repo)

    assert status["head"] is None
    assert status["clean"] is True
    assert status["total_entries"] == 0


def test_repo_diff_unstaged_change(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "hello\n")
    _commit_all(repo)
    _write(repo / "f.txt", "hello\nworld\n")

    result = repo_diff(repo)

    assert result["staged"] is False
    assert result["base_ref"] is None
    assert result["head_ref"] is None
    assert result["paths"] == []
    assert result["truncated"] is False
    assert result["redacted_count"] == 0
    assert "+world" in result["diff"]


def test_repo_diff_staged_change(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "alpha\n")
    _commit_all(repo)
    _write(repo / "f.txt", "beta\n")
    _git(repo, "add", "f.txt")

    result = repo_diff(repo, staged=True)

    assert result["staged"] is True
    assert "+beta" in result["diff"]
    assert repo_diff(repo)["diff"] == ""


def test_repo_diff_base_ref(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "one\n")
    _commit_all(repo)
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _write(repo / "f.txt", "one\ntwo\n")
    _commit_all(repo, "second")

    result = repo_diff(repo, base_ref=base)

    assert result["base_ref"] == base
    assert "+two" in result["diff"]


def test_repo_diff_path_filter(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "a.txt", "a\n")
    _write(repo / "b.txt", "b\n")
    _commit_all(repo)
    _write(repo / "a.txt", "a2\n")
    _write(repo / "b.txt", "b2\n")

    result = repo_diff(repo, paths=["a.txt"])

    assert result["paths"] == ["a.txt"]
    assert "a.txt" in result["diff"]
    assert "b.txt" not in result["diff"]


def test_repo_diff_commit_range_ignores_working_tree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "one\n")
    _commit_all(repo)
    rev_a = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _write(repo / "f.txt", "one\ntwo\n")
    _commit_all(repo, "second")
    rev_b = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _write(repo / "f.txt", "dirty working tree\n")

    result = repo_diff(repo, base_ref=f"{rev_a}..{rev_b}")

    assert result["base_ref"] == f"{rev_a}..{rev_b}"
    assert result["head_ref"] is None
    assert "+two" in result["diff"]
    assert "dirty" not in result["diff"]


def test_repo_diff_base_ref_plus_head_ref_ignores_working_tree_and_filters_paths(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "a.txt", "a1\n")
    _write(repo / "b.txt", "b1\n")
    _commit_all(repo)
    rev_a = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _write(repo / "a.txt", "a2\n")
    _write(repo / "b.txt", "b2\n")
    _commit_all(repo, "second")
    rev_b = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _write(repo / "a.txt", "dirty\n")
    _write(repo / "b.txt", "dirty\n")

    full = repo_diff(repo, base_ref=rev_a, head_ref=rev_b)
    assert full["base_ref"] == rev_a
    assert full["head_ref"] == rev_b
    assert "a2" in full["diff"] and "b2" in full["diff"]
    assert "dirty" not in full["diff"]

    filtered = repo_diff(repo, paths=["a.txt"], base_ref=rev_a, head_ref=rev_b)
    assert filtered["paths"] == ["a.txt"]
    assert "a2" in filtered["diff"]
    assert "b2" not in filtered["diff"]
    assert "dirty" not in filtered["diff"]


def test_repo_diff_dual_ref_preserves_forward_direction_and_ignores_working_tree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "sample.txt", "one\n")
    _commit_all(repo, "first")
    _write(repo / "sample.txt", "two\n")
    _commit_all(repo, "second")
    _write(repo / "sample.txt", "dirty\n")

    for kwargs in ({}, {"paths": ["sample.txt"]}):
        result = repo_diff(repo, base_ref="HEAD~1", head_ref="HEAD", **kwargs)
        assert "-one" in result["diff"]
        assert "+two" in result["diff"]
        assert "+one" not in result["diff"]
        assert "-two" not in result["diff"]
        assert "dirty" not in result["diff"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_ref": "HEAD~1", "head_ref": "^HEAD"},
        {"base_ref": "HEAD~1", "head_ref": "^HEAD", "paths": ["sample.txt"]},
        {"base_ref": "^HEAD~1", "head_ref": "HEAD"},
    ],
)
def test_repo_diff_dual_ref_rejects_negated_refs(tmp_path: Path, kwargs: dict[str, object]) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "sample.txt", "one\n")
    _commit_all(repo)
    _write(repo / "sample.txt", "two\n")
    _commit_all(repo, "second")

    with pytest.raises(RelayError) as excinfo:
        repo_diff(repo, **kwargs)  # type: ignore[arg-type]
    assert excinfo.value.code == "git_diff_failed"


def test_repo_diff_dual_ref_rejects_blob_path_refs(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "a^{commit}", "alpha\n")
    _write(repo / "b^{commit}", "beta\n")
    _commit_all(repo)

    with pytest.raises(RelayError) as excinfo:
        repo_diff(repo, base_ref="HEAD:a", head_ref="HEAD:b")
    assert excinfo.value.code == "git_diff_failed"


def test_repo_diff_dual_ref_accepts_head_caret_and_annotated_tag(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "sample.txt", "one\n")
    _commit_all(repo)
    _write(repo / "sample.txt", "two\n")
    _commit_all(repo, "second")
    _git(repo, "config", "tag.gpgsign", "false")
    _git(repo, "tag", "-a", "v1-test", "-m", "tag")

    caret = repo_diff(repo, base_ref="HEAD^", head_ref="HEAD")
    assert "-one" in caret["diff"]
    assert "+two" in caret["diff"]

    tagged = repo_diff(repo, base_ref="HEAD~1", head_ref="v1-test")
    assert "-one" in tagged["diff"]
    assert "+two" in tagged["diff"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"head_ref": "HEAD"},
        {"base_ref": "HEAD~1", "head_ref": "HEAD", "staged": True},
        {"base_ref": "HEAD~1..HEAD", "head_ref": "HEAD"},
        {"base_ref": "HEAD~1", "head_ref": "HEAD~1..HEAD"},
        {"base_ref": "HEAD~1", "head_ref": "--output=/tmp/pwn"},
        {"base_ref": "HEAD~1", "head_ref": "HEAD with space"},
        {"base_ref": "HEAD~1", "head_ref": ""},
        {"base_ref": "HEAD~1..HEAD", "staged": True},
    ],
)
def test_repo_diff_head_ref_fail_closed(tmp_path: Path, kwargs: dict[str, object]) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "one\n")
    _commit_all(repo)
    _write(repo / "f.txt", "two\n")
    _commit_all(repo, "second")

    with pytest.raises(RelayError) as excinfo:
        repo_diff(repo, **kwargs)  # type: ignore[arg-type]
    assert excinfo.value.code == "invalid_args"


def test_repo_diff_rejects_path_like_refs_without_leaking_working_tree(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "sample.txt", "committed\n")
    _commit_all(repo)
    _write(repo / "sample.txt", "dirty working tree\n")

    for kwargs in (
        {"base_ref": "HEAD", "head_ref": "sample.txt"},
        {"base_ref": "sample.txt", "head_ref": "HEAD"},
        {"base_ref": "sample.txt"},
    ):
        with pytest.raises(RelayError) as excinfo:
            repo_diff(repo, **kwargs)  # type: ignore[arg-type]
        assert excinfo.value.code == "git_diff_failed"


def test_repo_diff_single_base_ref_with_paths_separates_revision(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "sample.txt", "one\n")
    _write(repo / "other.txt", "one\n")
    _commit_all(repo)
    base = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _write(repo / "sample.txt", "two\n")
    _write(repo / "other.txt", "two\n")

    result = repo_diff(repo, base_ref=base, paths=["sample.txt"])

    assert result["base_ref"] == base
    assert "+two" in result["diff"]
    assert "other.txt" not in result["diff"]


def test_resolve_head_committed_and_unborn(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    assert resolve_head(repo) is None

    _write(repo / "f.txt", "one\n")
    _commit_all(repo)
    sha = resolve_head(repo)
    assert sha == _git(repo, "rev-parse", "HEAD").stdout.strip()
    assert isinstance(sha, str) and len(sha) == 40


def test_repo_diff_rejects_option_injection_in_base_ref(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "x\n")
    _commit_all(repo)

    with pytest.raises(RelayError) as excinfo:
        repo_diff(repo, base_ref="--output=/tmp/pwn")
    assert excinfo.value.code == "invalid_args"


def test_repo_diff_rejects_path_traversal(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "x\n")
    _commit_all(repo)

    with pytest.raises(RelayError) as excinfo:
        repo_diff(repo, paths=["../secret"])
    assert excinfo.value.code == "unsafe_path"


def test_repo_diff_redaction_toggle(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "clean\n")
    _commit_all(repo)
    _write(repo / "f.txt", f"token = {_AWS_KEY}\n")

    raw = repo_diff(repo, redact=False)
    assert _AWS_KEY in raw["diff"]
    assert raw["redacted_count"] == 0

    redacted = repo_diff(repo, redact=True)
    assert _AWS_KEY not in redacted["diff"]
    assert "[REDACTED:aws_access_key]" in redacted["diff"]
    assert redacted["redacted_count"] == 1
    assert redacted["redacted_rules"] == ["aws_access_key"]


def test_repo_diff_utf8_byte_cap_does_not_split_characters(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "f.txt", "ascii\n")
    _commit_all(repo)
    _write(repo / "f.txt", "\u00e9" * 200 + "\n")

    result = repo_diff(repo, max_bytes=80)

    assert result["truncated"] is True
    assert result["total_bytes"] > 80
    assert len(result["diff"].encode("utf-8")) <= 80
    assert "\ufffd" not in result["diff"]


def test_repo_read_full_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "notes.txt", "one\ntwo\nthree\n")

    result = repo_read(repo, path="notes.txt")

    assert result["path"] == "notes.txt"
    assert result["total_lines"] == 3
    assert result["start_line"] == 1
    assert result["end_line"] == 3
    assert result["content"] == "one\ntwo\nthree"
    assert result["truncated"] is False
    assert result["redacted_count"] == 0


def test_repo_read_line_slice(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "notes.txt", "one\ntwo\nthree\n")

    result = repo_read(repo, path="notes.txt", start_line=2, end_line=3)

    assert result["start_line"] == 2
    assert result["end_line"] == 3
    assert result["total_lines"] == 3
    assert result["content"] == "two\nthree"


def test_repo_read_rejects_traversal(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(tmp_path / "secret.txt", "nope\n")

    with pytest.raises(RelayError) as excinfo:
        repo_read(repo, path="../secret.txt")
    assert excinfo.value.code == "unsafe_path"


def test_repo_read_rejects_symlink_escape(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "inner.txt", "safe\n")
    outside = tmp_path / "outside.txt"
    _write(outside, "secret\n")
    link = repo / "link.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not permitted on this platform")

    with pytest.raises(RelayError) as excinfo:
        repo_read(repo, path="link.txt")
    assert excinfo.value.code == "unsafe_path"


def test_repo_read_missing_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")

    with pytest.raises(RelayError) as excinfo:
        repo_read(repo, path="missing.txt")
    assert excinfo.value.code == "file_not_found"


def test_repo_read_rejects_binary_file(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    (repo / "blob.bin").write_bytes(b"header\x00binary\x00payload")

    with pytest.raises(RelayError) as excinfo:
        repo_read(repo, path="blob.bin")
    assert excinfo.value.code == "binary_file"
    assert "blob.bin" in excinfo.value.message


def test_repo_read_redacts_and_truncates(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    _write(repo / "big.txt", f"intro\n{_OPENAI_KEY}\n" + "\u00e9" * 100 + "\n")

    result = repo_read(repo, path="big.txt", max_bytes=40)

    assert _OPENAI_KEY not in result["content"]
    assert "[REDACTED:openai_key]" in result["content"]
    assert result["redacted_count"] == 1
    assert result["redacted_rules"] == ["openai_key"]
    assert result["truncated"] is True
    assert len(result["content"].encode("utf-8")) <= 40
