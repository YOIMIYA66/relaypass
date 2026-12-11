"""Binary-fingerprint cache for successful backend probes."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .adapters import get_adapter, list_backends
from .core import RelayError, utc_now
from .process import file_lock
from .runner import probe_backends


def _read_entries(cache_path: Path) -> dict[str, Any]:
    try:
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        return {}
    entries = raw.get("entries")
    return dict(entries) if isinstance(entries, dict) else {}


def _same_path(left: Path, right: Path) -> bool:
    first, second = str(left.resolve()), str(right.resolve())
    if os.name == "nt" or sys.platform == "darwin":
        return first.casefold() == second.casefold()
    return first == second


def _cached_result(entry: Any, explicit: str | None) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    result = entry.get("result")
    binary = entry.get("binary")
    if not isinstance(result, dict) or result.get("available") is not True:
        return None
    if not isinstance(binary, str) or not binary:
        return None
    try:
        cached_binary = Path(binary).resolve()
        if not cached_binary.exists():
            return None
        if explicit is not None:
            if not _same_path(cached_binary, Path(explicit)):
                return None
        else:
            discovered = shutil.which(cached_binary.name)
            if discovered is None or not _same_path(cached_binary, Path(discovered)):
                return None
        stat = cached_binary.stat()
        if entry.get("size") != stat.st_size or entry.get("mtime_ns") != stat.st_mtime_ns:
            return None
    except (OSError, ValueError, TypeError):
        return None
    return result


def _new_entry(result: Any) -> dict[str, Any] | None:
    if not isinstance(result, dict) or result.get("available") is not True:
        return None
    binary = result.get("binary")
    if not isinstance(binary, str) or not binary:
        return None
    try:
        resolved = Path(binary).resolve()
        if not resolved.exists():
            return None
        stat = resolved.stat()
    except (OSError, ValueError, TypeError):
        return None
    return {
        "binary": str(resolved),
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "cached_at": utc_now(),
        "result": result,
    }


def _write_entries(cache_path: Path, updates: dict[str, dict[str, Any]]) -> None:
    temporary: Path | None = None
    try:
        lock_path = cache_path.with_name(cache_path.name + ".lock")
        with file_lock(lock_path, timeout=2.0):
            entries = _read_entries(cache_path)
            entries.update(updates)
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=cache_path.parent,
                prefix=cache_path.name + ".", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump({"schema_version": 1, "entries": entries}, stream, ensure_ascii=False)
            os.replace(temporary, cache_path)
            temporary = None
    except (OSError, ValueError, TypeError, RelayError):
        pass
    finally:
        if temporary is not None:
            with contextlib.suppress(OSError):
                temporary.unlink()


def probe_backends_cached(
    names: list[str] | None = None,
    *,
    binaries: dict[str, str] | None = None,
    cache_path: Path | None = None,
    use_cache: bool = True,
    probe_fn: Callable[..., dict[str, Any]] = probe_backends,
) -> dict[str, Any]:
    """Probe cache misses while validating every hit against its binary fingerprint."""
    targets = list(names) if names is not None else list_backends(include_fake=False)
    for name in targets:
        get_adapter(name)
    enabled = bool(use_cache and cache_path is not None)
    entries = _read_entries(cache_path) if enabled and cache_path is not None else {}
    explicit = binaries or {}
    cached: dict[str, dict[str, Any]] = {}
    misses: list[str] = []
    for name in targets:
        result = _cached_result(entries.get(name), explicit.get(name)) if enabled else None
        if result is None:
            misses.append(name)
        else:
            cached[name] = result
    live: dict[str, Any] = {}
    if misses:
        live = probe_fn(misses, binaries=binaries)["backends"]
    if enabled and cache_path is not None and misses:
        updates = {name: entry for name in misses if (entry := _new_entry(live[name])) is not None}
        if updates:
            _write_entries(cache_path, updates)
    ordered = {name: cached[name] if name in cached else live[name] for name in targets}
    return {
        "probed_at": utc_now(),
        "backends": ordered,
        "cache": {"enabled": enabled, "hits": sorted(cached), "misses": sorted(misses)},
    }
