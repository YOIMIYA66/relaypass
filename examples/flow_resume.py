"""Offline flow example: checkpoint resume against the built-in fake backend.

Run with `python examples/flow_resume.py`. Importing this module has no side effects.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

from relaypass.core import RelayError
from relaypass.flow import agent, flow

FLOW_ID = "example-resume"
INSPECT_PROMPT = "Inspect the workspace and report its layout"
SUMMARIZE_PROMPT = "Summarize the workspace in one paragraph"


def _script(directory: Path, name: str, step: dict[str, object]) -> Path:
    path = directory / f"{name}.json"
    path.write_text(json.dumps(step), encoding="utf-8")
    return path


def _use(path: Path) -> None:
    """Point the fake adapter at one scripted round for the next step."""
    os.environ["RELAYPASS_FAKE_SCRIPT"] = str(path)


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="relaypass-flow-example-") as tmp:
        root = Path(tmp)
        workspace = root / "workspace"
        workspace.mkdir()
        state = root / "state"

        ok = _script(
            root,
            "ok",
            {"response": "Done.\nRELAY_STATUS: DONE\nRELAY_SUMMARY: scripted fake response\n"},
        )
        crash = _script(
            root,
            "crash",
            {"raise_error": ["backend_failed", "simulated backend crash"]},
        )

        # The workspace is not a git repository, so the read-only gate needs allow_non_git.
        reader = agent("fake", role="readonly", allow_non_git=True)

        print("== first run ==")
        try:
            with flow(workspace, state_dir=state, flow_id=FLOW_ID, event_stream=sys.stdout) as ctx:
                _use(ok)
                inspect = ctx.run(reader, INSPECT_PROMPT, stage="inspect")
                print(f"inspect: job={inspect.job_id} ok={inspect.ok} state={inspect.state}")

                _use(crash)
                ctx.run(reader, SUMMARIZE_PROMPT, stage="summarize")
        except RelayError as exc:
            print(f"summarize failed as scripted: [{exc.code}] {exc.message}")

        checkpoint = state / "flows" / FLOW_ID / "flow.json"
        recorded = json.loads(checkpoint.read_text(encoding="utf-8"))["completed_stages"]
        print(f"checkpoint: {checkpoint.name} completed_stages={sorted(recorded)}")

        print("== resume ==")
        _use(ok)
        with flow(workspace, state_dir=state, resume_from=FLOW_ID, event_stream=sys.stdout) as ctx:
            resumed = ctx.run(reader, INSPECT_PROMPT, stage="inspect")
            retried = ctx.run(reader, SUMMARIZE_PROMPT, stage="summarize")
            print(f"inspect resumed from checkpoint: job={resumed.job_id} ok={resumed.ok}")
            print(f"summarize re-run: job={retried.job_id} ok={retried.ok}")
            print(f"resumed stage reused the original job: {resumed.job_id == inspect.job_id}")

        recorded = json.loads(checkpoint.read_text(encoding="utf-8"))["completed_stages"]
        print(f"checkpoint after resume: completed_stages={sorted(recorded)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
