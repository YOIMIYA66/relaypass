"""Registry of supported official CLI backend adapters."""

from __future__ import annotations

import importlib
import threading
from collections.abc import Mapping

from ..core import RelayError
from .base import BackendAdapter

# backend name -> (adapter submodule, adapter class); submodules import lazily on first use
_ADAPTER_SPECS: dict[str, tuple[str, str]] = {
    "agy": ("agy", "AgyAdapter"),
    "claude": ("claude", "ClaudeAdapter"),
    "codex": ("codex", "CodexAdapter"),
    "copilot": ("copilot", "CopilotAdapter"),
    "cursor": ("cursor", "CursorAdapter"),
    "dsh": ("dsh", "DshAdapter"),
    "gemini": ("gemini", "GeminiAdapter"),
    "grok": ("grok", "GrokAdapter"),
    "kiro": ("kiro", "KiroAdapter"),
    "opencode": ("opencode", "OpenCodeAdapter"),
    "qoder": ("qoder", "QoderAdapter"),
    "fake": ("fake", "FakeAdapter"),
}

REAL_BACKENDS = tuple(name for name in _ADAPTER_SPECS if name != "fake")


class _LazyAdapters(Mapping[str, BackendAdapter]):
    """Lazy adapter registry: each adapter module is imported and instantiated only once requested."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._instances: dict[str, BackendAdapter] = {}

    def __getitem__(self, name: str) -> BackendAdapter:
        with self._lock:
            if name not in self._instances:
                if name not in _ADAPTER_SPECS:
                    raise KeyError(name)
                submodule, class_name = _ADAPTER_SPECS[name]
                self._instances[name] = getattr(importlib.import_module(f"{__name__}.{submodule}"), class_name)()
            return self._instances[name]

    def __contains__(self, name: object) -> bool:
        return name in _ADAPTER_SPECS

    def __iter__(self):
        return iter(_ADAPTER_SPECS)

    def __len__(self) -> int:
        return len(_ADAPTER_SPECS)


ADAPTERS = _LazyAdapters()


def get_adapter(name: str) -> BackendAdapter:
    key = (name or "").strip().lower()
    if key not in ADAPTERS:
        raise RelayError(
            "unknown_backend",
            f"Unknown backend {name!r}; supported: {', '.join(sorted(ADAPTERS))}",
        )
    return ADAPTERS[key]


def list_backends(*, include_fake: bool = False) -> list[str]:
    return list(ADAPTERS.keys()) if include_fake else list(REAL_BACKENDS)
