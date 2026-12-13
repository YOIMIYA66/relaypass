"""End-to-end CLI wiring and cross-track integration tests for v1.6.0."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

from relaypass.cli import main as cli_main
from relaypass.schemas import get_schema, validate_against_schema
from relaypass.store import JobStore


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    (repo / "app.py").write_text("value = 1\n", encoding="utf-8", newline="\n")
    (repo / "other.py").write_text("other = 1\n", encoding="utf-8", newline="\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)


def test_cli_validate_config_flow_job_and_strict(tmp_path: Path, capsys) -> None:
    cfg = tmp_path / ".relaypass.toml"
    cfg.write_text(
        "[defaults]\nbackend = \"fake\"\nmax_files_changed = 5\nmax_diff_lines = 200\nblock_secrets = true\n",
        encoding="utf-8",
        newline="\n",
    )
    assert cli_main(["validate", str(cfg)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["valid"] is True
    assert payload["target"] == "config"

    # Raw text output mode
    assert cli_main(["validate", str(cfg), "--raw"]) == 0
    assert "VALID config:" in capsys.readouterr().out

    # Unknown plugin backend warns; strict turns warning into exit 1
    warn_cfg = tmp_path / "custom.relaypass.toml"
    warn_cfg.write_text('[defaults]\nbackend = "my-custom-plugin"\n', encoding="utf-8", newline="\n")
    assert cli_main(["validate", str(warn_cfg), "--target", "config"]) == 0
    warn_out = json.loads(capsys.readouterr().out)
    assert warn_out["valid"] is True
    assert warn_out["summary"]["warning_count"] == 1

    assert cli_main(["validate", str(warn_cfg), "--target", "config", "--strict"]) == 1
    strict_out = json.loads(capsys.readouterr().out)
    assert strict_out["valid"] is False

    # Bundled flow example validates cleanly
    example_flow = Path(__file__).resolve().parents[1] / "examples" / "flow_pipeline.toml"
    assert cli_main(["validate", str(example_flow)]) == 0
    flow_out = json.loads(capsys.readouterr().out)
    assert flow_out["valid"] is True
    assert flow_out["target"] == "flow"


def test_cli_flows_graph_ascii_mermaid_and_json(capsys) -> None:
    example_flow = Path(__file__).resolve().parents[1] / "examples" / "flow_pipeline.toml"
    assert cli_main(["flows", "graph", str(example_flow), "--format", "ascii", "--raw"]) == 0
    ascii_out = capsys.readouterr().out
    assert "Flow:" in ascii_out
    assert "Layer 0" in ascii_out

    assert cli_main(["flows", "graph", str(example_flow), "--format", "mermaid", "--raw"]) == 0
    mermaid_out = capsys.readouterr().out
    assert mermaid_out.startswith("flowchart TD\n")

    assert cli_main(["flows", "graph", str(example_flow), "--format", "json"]) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["format"] == "json"
    assert envelope["graph"]["step_count"] >= 2


def test_cli_cycle_events_log_watch_job_and_content_gate_sarif(tmp_path: Path, monkeypatch, capsys) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    state_dir = tmp_path / "state"
    synthetic_aws = "AKIA" + "0123456789ABCDEF"
    script_file = tmp_path / "fake_script.json"
    script_file.write_text(
        json.dumps([
            {
                "writes": {"app.py": f'value = 1\ntoken = "{synthetic_aws}"\n'},
                "response": "RELAY_STATUS: DONE\nRELAY_SUMMARY: added token",
            }
        ]),
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv("RELAYPASS_FAKE_SCRIPT", str(script_file))

    # 1. Secret content gate fails cleanly via CLI and records schema-valid job + events.jsonl
    rc = cli_main([
        "cycle",
        "--state-dir", str(state_dir),
        "--cwd", str(repo),
        "--backend", "fake",
        "--model", "fake-model",
        "--allow", "app.py",
        "--max-files-changed", "2",
        "--max-diff-lines", "50",
        "--block-secrets",
        "--no-review",
        "--job-id", "v160-secret-job",
        "--brief", "Update app.py",
    ])
    assert rc == 5
    out = json.loads(capsys.readouterr().out)
    assert out["state"] == "gate_failed"
    assert synthetic_aws not in json.dumps(out)

    store = JobStore(state_dir)
    job = store.load_job("v160-secret-job")
    assert validate_against_schema(job, get_schema("job")) == []
    assert job["max_files_changed"] == 2
    assert job["max_diff_lines"] == 50
    assert job["block_secrets"] is True

    # events.jsonl persisted automatically with zero duplicate events and single terminal completed
    events_file = store.job_dir("v160-secret-job") / "events.jsonl"
    assert events_file.is_file()
    events = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
    names = [e["event"] for e in events]
    assert names == ["worker_started", "gate_checked", "completed"]

    # 2. watch --job renders phase timeline from persisted events.jsonl
    assert cli_main(["watch", "--state-dir", str(state_dir), "--job", "v160-secret-job", "--once", "--no-color"]) == 0
    watch_text = capsys.readouterr().out
    assert "relaypass watch --job v160-secret-job" in watch_text
    assert "worker_started" in watch_text
    assert "gate_checked" in watch_text

    # 3. SARIF 2.1.0 report maps the secret-gate violation to exact file & line without leaking secret
    sarif_path = tmp_path / "audit.sarif"
    assert cli_main([
        "report",
        "--state-dir", str(state_dir),
        "v160-secret-job",
        "--format", "sarif",
        "--output", str(sarif_path),
    ]) == 0
    rep_meta = json.loads(capsys.readouterr().out)
    assert rep_meta["format"] == "sarif"
    sarif_text = sarif_path.read_text(encoding="utf-8")
    assert synthetic_aws not in sarif_text
    sarif = json.loads(sarif_text)
    assert sarif["version"] == "2.1.0"
    results = sarif["runs"][0]["results"]
    assert any(
        r["ruleId"] == "RLP001"
        and r.get("locations", [{}])[0].get("physicalLocation", {}).get("artifactLocation", {}).get("uri") == "app.py"
        and r.get("locations", [{}])[0].get("physicalLocation", {}).get("region", {}).get("startLine") == 2
        for r in results
    )


def test_completions_auto_discover_v160_commands_and_flags(capsys) -> None:
    for shell in ("bash", "zsh", "powershell"):
        assert cli_main(["completions", shell]) == 0
        script = capsys.readouterr().out
        for token in ("validate", "graph", "--max-files-changed", "--max-diff-lines", "--block-secrets", "--job", "sarif"):
            assert token in script, f"missing {token!r} in {shell} completions"
