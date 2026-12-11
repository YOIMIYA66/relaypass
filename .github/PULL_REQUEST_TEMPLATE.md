# Pull Request

## Summary

<!-- State the problem and the user-visible outcome. -->

## What changed

<!-- List the focused implementation and test changes. -->

## Validation

<!-- List commands run and their results. -->

## Checklist

- [ ] `python -B -X utf8 scripts/check_limits.py` passes.
- [ ] `python -X utf8 -m pytest -q --tb=line` passes.
- [ ] New or changed behavior has offline regression coverage.
- [ ] No hardcoded model catalogs or unofficial provider protocols were added.
- [ ] No credentials, private/local paths, usernames, or hostnames were added.
- [ ] Documentation is updated where behavior or usage changed.
