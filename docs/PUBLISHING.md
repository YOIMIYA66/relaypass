# Publishing relaypass

## 1. Register the PyPI Trusted Publisher

On PyPI, add a trusted publisher (or a pending publisher before the first upload) with these values:

| Field | Value |
| --- | --- |
| PyPI Project Name | `relaypass` |
| Owner | `YOIMIYA66` |
| Repository | `relaypass` |
| Workflow | `release.yml` |
| Environment | `pypi` |

No PyPI API token is required. The `publish-pypi` job authenticates with GitHub OIDC.

## 2. Configure GitHub

1. Create a repository environment named `pypi`. Optionally restrict deployment to tags matching `v*.*.*`.
2. Create the repository variable `PYPI_PUBLISH_ENABLED` with the value `true` after the Trusted Publisher is linked.

Until that variable is enabled, tag releases still build and attach their distribution assets without publishing to PyPI. A manual workflow run can instead set `publish_pypi=true` for a one-off publish.

## 3. Release a version

1. Add a themed changelog heading: `## [X.Y.Z] - YYYY-MM-DD — <Theme>`.
2. Set `__version__ = "X.Y.Z"` in `relaypass/__init__.py`.
3. Merge the release PR, then create and push an annotated tag from the release commit:

   ```bash
   git tag -a vX.Y.Z -m "Release vX.Y.Z"
   git push origin vX.Y.Z
   ```

The `release.yml` workflow verifies the tag and version, runs the tests, builds the sdist and wheel, checks their metadata, generates `SHA256SUMS.txt`, and attaches all three assets to the GitHub Release. Non-draft releases publish through PyPI OIDC when enabled.

For manual releases or publishing, run **Release** with `workflow_dispatch`; set `publish_pypi=true` to publish regardless of `PYPI_PUBLISH_ENABLED` (combine with `edit_existing=true` to backfill-publish an already-existing GitHub Release tag to PyPI). To edit only an existing release's title, notes, draft state, or prerelease state without building or publishing, set `edit_existing=true` and leave `publish_pypi=false`.

## Install the published package

```bash
pip install relaypass
pipx install relaypass
uvx relaypass --version
```
