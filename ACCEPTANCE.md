# Acceptance & Empirical Smoke-Test Report

## Historical Baseline Snapshot: `v0.1.0`–`v0.4.x` (4-CLI, 2026-12-02)

The sections in this part are the original, unmodified snapshot for the four-CLI baseline (`claude`, `codex`, `copilot`, `qoder`). These numbers are historical records and are not re-measured for later releases; later acceptance records are appended as separate sections below (see [v0.5.0 Acceptance: `agy` Adapter](#v050-acceptance-agy-adapter-2026-12-07)).

**Date**: 2026-12-02  
**Platform**: Windows 11, PowerShell 7+, Python 3.11.7 (`pytest 8.3.5`)  
**Target CLIs detected**: `qodercli 1.1.103`, `codex-cli 0.171.0`, `claude 2.1.285`, `copilot 1.0.114`

### Summary Matrix

| ID | Scope / Verification Target | Method | Result | Key Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **U01** | Core parser, glob overlap, git delta/cache filter, no-commit, audit-log & reviewer zero-diff gates, atomic locks & bounded slots, adapter argv/parsers, full CLI lifecycle (`FakeAdapter`) | `python -X utf8 -m pytest -q --tb=line` | **PASS** | `14 passed in 8.79s` (includes Windows `bin\relaypass.cmd` subprocess smoke) |
| **T01** | Official CLI auto-discovery & flag/model probe | Live `relaypass.cmd probe` | **PASS** | All 4 official CLIs detected (`qoder` 1.1.103 with 0 missing flags and 18 models; `codex` 0.171.0; `claude` 2.1.285; `copilot` 1.0.114); `rc=0` in `4.57s` |
| **T02** | Opaque model guard (`Ultimate` without `--allow-opaque`) | Live `relaypass.cmd start --backend qoder --model Ultimate` | **PASS** | Refused pre-flight with `rc=1`, `error.code=qoder_opaque_model` in `0.20s` (0 credits spent) |
| **T03** | Live Qoder Worker edit + test execution (`GLM-5.4`, `high`) | Isolated temp git sandbox via `cycle` | **PASS** | Fixed `clamp()` + added `ValueError` edge test; verified `gmodel_latest` + `reasoningEffort=high` from native transcript; `26.4s`, `1.681 credits`, `warnings=[]`; independent `pytest` `2 passed` |
| **T04** | Live bidirectional multi-turn session resume (`DeepSeek-Flash`, `high`) | Live `start` (`NEED_INPUT`) -> `reply` (`DONE`) | **PASS** | Round 1 paused with `rc=2` (`need_input`, `8.04s`, `0.091 credits`, `dfmodel`, `high`); Round 2 resumed exact same UUID session (`same_session=True`), recalled round-1 token verbatim (`remembered_token=True`), `rc=0` (`6.59s`, `0.113 credits`) |
| **T05** | Allowlist boundary & hard-gate blocking (`DeepSeek-Flash`, `high`) + mechanical enforcement | Live sandbox + offline `FakeAdapter` rogue-worker test | **PASS** | Live `DeepSeek-Flash` refused out-of-whitelist file creation with `rc=3` (`state=blocked`, 0 unauthorized files created, `10.41s`); offline `FakeAdapter` proved external mechanical gate returns `rc=5` (`gate_failed`) even when a worker ignores prompt rules, commits illegally, tampers with protected audit logs, or a reviewer edits any file |
| **T06** | Full automated `cycle`: `GLM-5.4` Worker -> Mechanical Gate -> `Kimi-K3.1-Pro` fresh zero-context Reviewer -> `accept` | Isolated temp git sandbox (deliberately without `.gitignore`) | **PASS** | End-to-end `rc=0`, `state=ready_for_final_review`, `61.14s`, `3.310 credits` total (`GLM-5.4`: `1.681`, `Kimi-K3.1-Pro`: `1.630`); Reviewer verified `kmodel_latest` + `high`, independently ran `pytest`, returned `REVIEW_VERDICT: PASS` with zero workspace edits (`touched_files=[]`, `gate_passed=True`); `accept` transitioned job to `accepted` |
| **T07** | Bounded multi-open parallelism (`max_concurrent=4`) | 2 concurrent live `DeepSeek-Flash` readonly jobs + unit tests for disjoint vs overlapping writes | **PASS** | Both concurrent live jobs completed in `9.50s` total wall time (`p1`: `rc=0`, `0.047 credits`; `p2`: `rc=0`, `0.104 credits`); unit tests verified disjoint write globs run concurrently while overlapping write globs raise `write_overlap` |
| **T08** | Sandbox cleanup & zero cross-workspace side effects | Post-run cleanup check | **PASS** | Temp sandbox removed (`sandbox_cleaned=True`); zero files written outside temp dir |
| **T09** | Real-world multi-file production trial (LaTeX + verification scripts, pre-existing dirty file in repo, protected audit log) | Live `relaypass cycle` (`GLM-5.4` Worker -> `Kimi-K3.1-Pro` Reviewer) | **PASS** | `rc=0`, `ready_for_final_review=True`, pre-existing unrelated dirty file isolated from `touched_files`; `GLM-5.4` Worker (`245.9s`, `74.72 credits`) + `Kimi-K3.1-Pro` Reviewer (`160.4s`, `22.83 credits`, `0` edits, surfaced 2 genuine P2 wording/line-number issues); Coordinator 2nd review verified builds and marked job `accepted` |
| **T10** | Live end-to-end execution on `codex`, `claude`, `copilot` adapters | Probe + unit tests only | **NOT RUN (live)** | `probe` verified binary discovery/version and unit tests verified argv/JSONL parsing; live paid-turn calls on `codex`/`claude`/`copilot` deferred until used in production workflows |

### Real-World Issue Found & Fixed During Smoke Testing

- **Finding**: During the first live `T03+T06` run in a bare temp repo without `.gitignore`, `python -m pytest` generated untracked `__pycache__/*.pyc` files that triggered a false-positive `gate_failed` on the worker allowlist check.
- **Fix**: Updated `relaypass/policy.py` to exclude untracked (`??`) standard Python bytecode/test-runner cache paths (`__pycache__/**`, `*.pyc`, `.pytest_cache/**`, `.mypy_cache/**`, `.ruff_cache/**`) while continuing to track all source/data/tracked files strictly. Added regression unit test `test_untracked_python_caches_do_not_fail_reviewer_or_worker_gates` and verified the re-run passed end-to-end (`T03+T06`, `rc=0`) even with no `.gitignore` in the sandbox repo.

### Observed Live Qoder Credit Benchmarks (qodercli 1.1.103)

| Model | Verified Native Key | Verified Effort | Task Type | Wall Time | Real Credits |
| :--- | :--- | :--- | :--- | ---: | ---: |
| `DeepSeek-Flash` | `dfmodel` | `high` | Short read-only / multi-turn reply | `6.6s–8.0s` | `0.047–0.113` |
| `GLM-5.4` | `gmodel_latest` | `high` | Scoped bugfix + unit test + pytest | `26.4s` | `1.681` |
| `Kimi-K3.1-Pro` | `kmodel_latest` | `high` | Independent zero-context diff review + pytest | `28.9s` | `1.630` |

---

## v0.5.0 Acceptance: `agy` Adapter (2026-12-07)

**Scope**: the Antigravity CLI (`agy`) backend adapter added in `0.5.0` (`--backend agy`). The historical baseline above is left unchanged, and its four CLIs were not re-measured for this release.

**Date**: 2026-12-07 — **Platform**: Windows 11, Python 3.11.7 (`pytest 8.3.5`) — **Target CLI detected**: `agy 1.5.25`

| ID | Scope / Verification Target | Method | Result | Key Evidence |
| :--- | :--- | :--- | :--- | :--- |
| **A01** | Full offline suite (all adapters, mechanical gates, CLI lifecycle), including the 78 new `agy` unit/fake-CLI tests | `python -B -X utf8 -m pytest -q` (no live CLI calls) | **PASS** | `227 passed, 2 skipped in 85.75s` |
| **A02** | Live end-to-end on `agy 1.5.25`: headless `stream-json` stdin transport, native `--conversation` resume, per-round `--settings` isolation (global `agy` settings untouched), model-neutral model resolution, and fail-closed output parsing | Live `relaypass` run with `--backend agy` | **PASS** | Verified end-to-end as recorded in `CHANGELOG.md` (`0.5.0`) |
