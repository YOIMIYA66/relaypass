"""Privacy and round-level behavior of the read-only failure exporter."""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pytest

from relaypass.cli import main
from relaypass.core import RelayError, utc_now
from relaypass.eval_export import export_failure_cases, sanitize_export_text, write_failure_cases
from relaypass.hub_store import HubStore
from relaypass.store import JobStore
from relaypass.ui_api import action_annotations

OLD = "2001-01-01T00:00:00Z"


@pytest.fixture
def state(tmp_path):
    store = JobStore(tmp_path / "state")
    hub = HubStore(store.root)
    store.create_job({
        "job_id": "alpha", "state": "awaiting_review", "created_at": OLD, "cwd": r"D:\Work\Repo",
        "backend": "fixture", "model": "/home/hidden_user/model", "effort": "normal",
        "brief": "look in d:/WORK/repo/code\nTOKEN=hidden_value", "storage_relpath": "private/blob",
        "allow_globs": ["src/*", "/Users/hidden_user/code"], "deny_globs": [str(store.root / "foo")],
        "forbid_commit": True, "block_secrets": True, "max_files_changed": 5, "max_diff_lines": 100,
        "rounds": [
            {"round_index": 1, "timestamp": OLD, "gate": {"passed": False, "violations": [
                "Modified forbidden path: /home/hidden_user/data", "Modified path outside --allow whitelist: a",
                "Potential secret detected (mock)", "Unauthorized git commit/HEAD change",
                "Git config file (.git/config) changed during run", "Protected audit log changed during run",
                "Touched file count 3 exceeds --max-files-changed 2", "Changed diff lines 6 exceeds --max-diff-lines 5",
            ]}},
            {"round_index": 2, "timestamp": utc_now(), "gate": {"passed": True}},
        ],
        "last_verify": {"passed": False, "failed_commands": ["run --password hidden_value"]},
    })
    (store.round_dir("alpha", 2) / "verify.json").write_text(json.dumps({
        "passed": False, "results": [{"passed": False, "command": "run --password hidden_value"}],
    }), encoding="utf-8")
    (store.job_dir("alpha") / "changes.patch").write_text(
        "+Authorization: Bearer hidden_value\n+/opt/private/x\n+ok\n", encoding="utf-8")
    hub.create_diff_annotation("alpha", path="src/demo.py", line=3, side="old", severity="P0",
                               behavior_tag="scope_creep", comment="guard /Users/hidden_user/x",
                               line_excerpt="api_key = hidden_value")
    action_annotations(store, hub, "alpha", "annotations/submit-rework", {})
    return store, hub


def test_four_sources_deterministic_and_private(state):
    store, hub = state
    before = {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}
    report = export_failure_cases(store, hub)
    assert report == export_failure_cases(store)
    assert before == {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}
    assert report["count"] == 4
    assert report["by_kind"] == {"gate": 1, "review": 1, "annotation": 1, "verify": 1}
    assert report["by_tag"]["scope_creep"] == 2
    assert len({r["case_id"] for r in report["cases"]}) == 4
    for r in report["cases"]:
        assert re.fullmatch(r"fc-[0-9a-f]{16}", r["case_id"])
        assert r["schema_version"] == "relaypass.failure_case.v1"
        assert r["mechanical_constraints"]["max_diff_lines"] == 100
        assert r["behavior_tags"] == sorted(set(r["behavior_tags"]))
        assert "+ok" in r["diff_excerpt"]
    by = {r["source_kind"]: r for r in report["cases"]}
    assert set(by["gate"]["behavior_tags"]) == {"out_of_scope", "deny_glob", "secret_leak", "forbid_commit",
                                               "git_config_drift", "max_files_changed", "max_diff_lines", "audit_log_drift"}
    assert by["review"]["severity"] == "P0" and by["annotation"]["side"] == "old"
    assert by["annotation"]["line"] == 3 and by["annotation"]["path"] == "src/demo.py"
    raw = json.dumps(report).lower()
    for leak in ("hidden_user", "hidden_value", "storage_relpath", "private/blob", "/opt/private", str(store.root).lower(),
                 "d:/work", "d:\\\\work"):
        assert leak not in raw
    assert "<workspace>" in raw and "<home>" in raw
    assert export_failure_cases(store, since_days=1)["count"] == 3
    assert export_failure_cases(store, kinds=("gate",), since_days=1)["count"] == 0
    assert export_failure_cases(store, limit=1)["cases"] == report["cases"][:1]


def test_history_and_hub_only(tmp_path):
    store, hub = JobStore(tmp_path), HubStore(tmp_path)
    store.create_job({"job_id": "a", "gate_passed": False, "rounds": [
        {"round_index": 1, "verify": {"passed": False, "failed_commands": ["one"]}},
        {"round_index": 2, "verify": {"results": [{"exit_code": 2, "command": "two"}]}},
        {"round_index": 3, "kind": "review"},
        {"round_index": 4, "blocking_findings": ["[P2] bad [tag:bad_input] [tag:bad_input]"]},
    ]})
    (store.round_dir("a", 3) / "response.md").write_text("## Findings\n- [P1] check\n- [P3] optional\n")
    hub.record_external_review(job_id="missing", verdict="CHANGES_REQUESTED", reviewer="r", summary="fix",
                               findings=[], blocking_findings=[])
    hub.create_diff_annotation("a", line=1, path="a", comment="text")
    data = export_failure_cases(store)
    assert data["by_kind"] == {"review": 3, "gate": 1, "verify": 2, "annotation": 1}
    assert data["by_tag"]["human_annotation"] == data["by_tag"]["gate_violation"] == data["by_tag"]["bad_input"] == 1
    assert "optional" not in json.dumps(data)


def test_sanitizer():
    text = "\n".join([r"D:\TEAM\Project\a.py", "d:/team/project/b", "/home/person/a", "/Users/person/b",
                      r"C:\Users\person\c", "C:/Users/person/d", "/var/tmp/internal", "docs/user guide.md",
                      "-----BEGIN RSA PRIVATE KEY-----", "private_material", "-----END RSA PRIVATE KEY-----",
                      "-----BEGIN PRIVATE KEY-----", "private_material"])
    safe = sanitize_export_text(text, cwd="d:/team/project")
    assert safe.count("<WORKSPACE>") == 2 and safe.count("<HOME>") == 4
    assert "person" not in safe and "private_material" not in safe and "/var/tmp" not in safe
    assert "docs/user guide.md" in safe
    for key in ("Bearer ", "api_key=", '"Password":', "access_token = ", "SECRET=", "--token ", "storage_relpath="):
        assert "private_material" not in sanitize_export_text(key + "private_material")
    assert "x"*40 not in sanitize_export_text("ghp_" + "x"*40)
    assert len(sanitize_export_text("a"*8000)) <= 2000


def test_cli_formats_filters_and_bounds(state, capsys, tmp_path):
    args = ["eval", "export", "--state-dir", str(state[0].root)]
    assert main(args + ["--kind", "gate", "--kind", "verify"]) == 0
    assert {json.loads(s)["source_kind"] for s in capsys.readouterr().out.splitlines()} == {"gate", "verify"}
    out = tmp_path / "out dir" / "result.json"
    assert main(args + ["--format", "json", "--output", str(out), "--limit", "2"]) == 0
    assert not capsys.readouterr().out and json.loads(out.read_text(encoding="utf-8"))["count"] == 2
    for opt in (["--limit", "0"], ["--limit", "5001"], ["--since-days", "0"], ["--kind", "invalid"]):
        assert main(args + opt) == 1


def test_cli_no_state_creation_or_migration(tmp_path, capsys):
    root = tmp_path / "empty"
    args = ["eval", "export", "--state-dir", str(root), "--format", "json"]
    assert main(args) == 0 and not root.exists()
    assert json.loads(capsys.readouterr().out)["count"] == 0
    root.mkdir()
    with sqlite3.connect(root / "hub.db") as conn:
        conn.execute("CREATE TABLE legacy(x)")
    before = (root / "hub.db").read_bytes()
    assert main(args) == 0 and before == (root / "hub.db").read_bytes()
    assert list(root.iterdir()) == [root / "hub.db"]


def test_atomic_output_and_links(tmp_path, monkeypatch):
    data = {"cases": [{"field": "test"}]}
    target = tmp_path / "out"
    write_failure_cases(data, target)
    expected = target.read_bytes()
    assert json.loads(expected) == data["cases"][0]

    def fail(*args):
        raise OSError("replace failed")

    with monkeypatch.context() as m:
        m.setattr(Path, "replace", fail)
        with pytest.raises(RelayError):
            write_failure_cases({"cases": []}, target)
    assert target.read_bytes() == expected and list(tmp_path.iterdir()) == [target]
    try:
        (tmp_path / "link").symlink_to(target)
        (tmp_path / "dir").symlink_to(tmp_path, target_is_directory=True)
    except OSError:
        pytest.skip("Cannot create links")
    for path in (tmp_path / "link", tmp_path / "dir" / "nested" / "out"):
        with pytest.raises(RelayError, match="unsafe_path"):
            write_failure_cases(data, path)
    assert not (tmp_path / "nested").exists()


def test_live_wal_and_sensitive_slug(tmp_path):
    store, hub = JobStore(tmp_path), HubStore(tmp_path)
    slug = "ghp_" + "a"*36
    with hub._connect() as reader:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM diff_annotations").fetchall()
        hub.create_diff_annotation("a", path="x", line=1, comment="check", behavior_tag=slug)
        report = export_failure_cases(store, hub, kinds=("annotation",))
        assert report["count"] == 1 and slug not in json.dumps(report)
    output = tmp_path / "report.json"
    write_failure_cases(report["cases"], output, "json")
    assert json.loads(output.read_text(encoding="utf-8")) == report


def test_linked_input_and_state_collision(tmp_path):
    store = JobStore(tmp_path)
    store.create_job({"job_id": "a", "gate_passed": False})
    assert main(["eval", "export", "--state-dir", str(tmp_path), "--output", str(tmp_path / "hub.db")]) == 1
    assert not (tmp_path / "hub.db").exists()
    try:
        (store.job_dir("a") / "changes.patch").symlink_to(store.job_file("a"))
    except OSError:
        pytest.skip("Cannot create links")
    with pytest.raises(RelayError, match="unsafe_path"):
        export_failure_cases(store)


def test_multiline_block_scalar_credentials_are_redacted():
    payloads = [
        "password: |\n  SAMPLE_ONLY\n  DEMO_ONLY",
        "+password: |-\n+  SAMPLE_ONLY\n+\n+  DEMO_ONLY",
        "secret: >\n  SAMPLE_ONLY",
        "password: |2-\n  SAMPLE_ONLY\n  DEMO_ONLY",
        "+password: >+\n+  SAMPLE_ONLY\n+\n+  DEMO_ONLY",
        "password: | # comment\n  SAMPLE_ONLY",
        "password:\n  SAMPLE_ONLY\n  DEMO_ONLY",
    ]
    for payload in payloads:
        safe = sanitize_export_text(payload)
        assert "SAMPLE_ONLY" not in safe and "DEMO_ONLY" not in safe
        assert "[REDACTED]" in safe
    bounded = sanitize_export_text("password: |\n  SAMPLE_ONLY\nnext: ok")
    assert "SAMPLE_ONLY" not in bounded and "next: ok" in bounded
    ambiguous = sanitize_export_text("password: |2\n SAMPLE_ONLY\nDEMO_ONLY")
    assert "SAMPLE_ONLY" not in ambiguous and "DEMO_ONLY" not in ambiguous


def test_export_failure_cases_redacts_multiline_credentials_end_to_end(tmp_path):
    store = JobStore(tmp_path / "state")
    store.create_job({
        "job_id": "multiline", "state": "gate_failed", "gate_passed": False,
        "brief": "password: |\n  SAMPLE_ONLY\n  DEMO_ONLY",
        "rounds": [{"round_index": 1, "gate": {"passed": False, "violations": [
            "Potential secret detected (mock) in password: |\n  SAMPLE_ONLY\n  DEMO_ONLY",
        ]}}],
    })
    (store.job_dir("multiline") / "changes.patch").write_text(
        "+password: |-\n+  SAMPLE_ONLY\n+\n+  DEMO_ONLY\n", encoding="utf-8")
    report = export_failure_cases(store)
    assert report["count"] == 1
    output = tmp_path / "export.jsonl"
    write_failure_cases(report, output, "jsonl")
    for raw in (json.dumps(report), output.read_text(encoding="utf-8")):
        assert "SAMPLE_ONLY" not in raw and "DEMO_ONLY" not in raw


def test_sanitizer_redacts_space_and_quoted_paths_without_leaking_tail():
    assert sanitize_export_text("/opt/Shared Team/Finance/private.txt") == "<PATH>"
    assert sanitize_export_text('"/opt/Shared Team/Finance/private.txt"') == '"<PATH>"'
    assert sanitize_export_text("C:/Program Files/My App/file.txt") == "<PATH>"
    assert sanitize_export_text('"C:/Program Files/My App/file.txt"') == '"<PATH>"'
    quoted_home = sanitize_export_text('"C:/Users/Alice/My Docs/secret.txt"')
    assert "<HOME>" in quoted_home and "My Docs" not in quoted_home and "secret.txt" not in quoted_home
    workspace = sanitize_export_text("/opt/Shared Team/Finance/private.txt", cwd="/opt/Shared Team")
    assert workspace == "<WORKSPACE>"
    prose = sanitize_export_text("failed at /opt/Shared Team/Finance/private.txt: permission denied.")
    assert prose == "failed at <PATH>: permission denied."
    comma = sanitize_export_text("see /opt/Shared Team/Finance/private.txt, then retry")
    assert comma == "see <PATH>, then retry"
    multiword = sanitize_export_text("/opt/Shared Team Alpha/Finance/private.txt")
    assert multiword == "<PATH>"
    multiword_prose = sanitize_export_text(
        "failed at /opt/Shared Team Alpha/Finance/private.txt: permission denied."
    )
    assert multiword_prose == "failed at <PATH>: permission denied."
    multiword_comma = sanitize_export_text("see /opt/Shared Team Alpha/Finance/private.txt, then retry")
    assert multiword_comma == "see <PATH>, then retry"
    assert sanitize_export_text("error in /opt/a/b.py when loading") == "error in <PATH> when loading"


def test_yaml_list_does_not_enable_diff_stripping_and_inline_continuations_redact():
    yaml_list = "items:\n- demo\npassword: |\n SAMPLE_ONLY"
    safe = sanitize_export_text(yaml_list)
    assert "SAMPLE_ONLY" not in safe and "[REDACTED]" in safe
    assert "- demo" in safe
    yaml_list_cred = "items:\n- password: |\n  SAMPLE_ONLY"
    safe_cred = sanitize_export_text(yaml_list_cred)
    assert "SAMPLE_ONLY" not in safe_cred and "[REDACTED]" in safe_cred
    inline = "password: FIRST_ONLY\n  SECOND_ONLY\n  THIRD_ONLY\nnext: ok"
    inline_safe = sanitize_export_text(inline)
    for leak in ("FIRST_ONLY", "SECOND_ONLY", "THIRD_ONLY"):
        assert leak not in inline_safe
    assert "[REDACTED]" in inline_safe and "next: ok" in inline_safe
    for payload in ("password:\n  SAMPLE_ONLY\n  DEMO_ONLY", "password:\nSAMPLE_ONLY"):
        safe_empty = sanitize_export_text(payload)
        assert "SAMPLE_ONLY" not in safe_empty and "DEMO_ONLY" not in safe_empty


def test_export_failure_cases_redacts_residual_patterns_end_to_end(tmp_path):
    store = JobStore(tmp_path / "state")
    store.create_job({
        "job_id": "residual", "state": "gate_failed", "gate_passed": False,
        "brief": "items:\n- demo\npassword: |\n SAMPLE_ONLY",
        "rounds": [{"round_index": 1, "gate": {"passed": False, "violations": [
            "password: FIRST_ONLY\n  SECOND_ONLY\n  THIRD_ONLY",
            "leaked /opt/Shared Team Alpha/Finance/private.txt",
        ]}}],
    })
    (store.job_dir("residual") / "changes.patch").write_text(
        "+items:\n+- demo\n+password: |\n+ SAMPLE_ONLY\n+password: FIRST_ONLY\n+  SECOND_ONLY\n"
        "+leaked /opt/Shared Team Alpha/Finance/private.txt\n",
        encoding="utf-8",
    )
    report = export_failure_cases(store)
    assert report["count"] == 1
    output = tmp_path / "residual.jsonl"
    write_failure_cases(report, output, "jsonl")
    for raw in (json.dumps(report), output.read_text(encoding="utf-8")):
        for leak in ("SAMPLE_ONLY", "FIRST_ONLY", "SECOND_ONLY", "THIRD_ONLY", "Team Alpha", "private.txt"):
            assert leak not in raw
