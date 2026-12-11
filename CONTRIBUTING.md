# Contributing

Thanks for improving relaypass. Keep changes focused, cross-platform, and compatible with Python 3.11 or newer. Runtime dependencies must remain empty.

## Development setup

```sh
python -m venv .venv
# Activate .venv using your platform's standard command.
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
```

Run the same local gates as CI before opening a pull request:

```sh
python -B -X utf8 scripts/check_limits.py
ruff check relaypass tests scripts
python -X utf8 -m pytest -q --tb=line
python -m build
```

Tests must be deterministic and offline. Do not require credentials, network access, a particular hostname, or a local directory layout.

## Adding an official headless CLI adapter

1. Confirm that the vendor provides an official, documented, non-interactive headless protocol. Interactive terminal scraping, unofficial APIs, and private extensions are not supported.
2. Review existing implementations in `relaypass/adapters/` and implement the `BackendAdapter` contract in a focused module. Preserve structured output validation, native session handling, timeout behavior, environment scrubbing, and the backend's read-only or permission boundaries.
3. Register the adapter in `relaypass/adapters/__init__.py` and expose only capabilities the official CLI actually supports.
4. Never hardcode model catalogs. Accept user-selected models or discover them through an official CLI interface; model availability belongs to the installed backend.
5. Add offline contract tests for command construction, output parsing, failures, and resume behavior. Replace executable calls with fakes or mocks; tests must never invoke a real provider.
6. Update user-facing documentation when backend capabilities or commands change.

## Pull requests

- Explain the problem, the change, and any compatibility impact.
- Include regression tests for bug fixes and behavior changes.
- Keep unrelated refactors and generated distribution files out of the change.
- List the checks you ran and their results.
- Do not include credentials, private paths, hostnames, or provider transcripts containing sensitive data.
