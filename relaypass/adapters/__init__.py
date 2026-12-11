"""Registry of supported official CLI backend adapters."""

from __future__ import annotations

import importlib
import importlib.metadata
import threading
from collections.abc import Iterator, Mapping
from typing import Any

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
        self._lock = threading.RLock()
        self._instances: dict[str, BackendAdapter] = {}
        self._plugins: dict[str, Any] | None = None

    def _plugin_map(self) -> dict[str, Any]:
        with self._lock:
            if self._plugins is None:
                plugins: dict[str, Any] = {}
                discovered = importlib.metadata.entry_points(group="relaypass.adapters")
                for entry_point in discovered:
                    name = entry_point.name.strip().lower()
                    if name and name not in _ADAPTER_SPECS and name not in plugins:
                        plugins[name] = entry_point
                self._plugins = plugins
            return self._plugins

    @staticmethod
    def _load_plugin(name: str, entry_point: Any) -> BackendAdapter:
        try:
            loaded = entry_point.load()
            if isinstance(loaded, type) and issubclass(loaded, BackendAdapter):
                loaded = loaded()
        except Exception as exc:
            raise RelayError("invalid_adapter_plugin", f"Could not load adapter plugin {name!r}: {exc}") from exc
        if not isinstance(loaded, BackendAdapter):
            raise RelayError("invalid_adapter_plugin", f"Entry point {name!r} is not a BackendAdapter")
        return loaded

    def __getitem__(self, name: str) -> BackendAdapter:
        with self._lock:
            if name not in self._instances:
                if name in _ADAPTER_SPECS:
                    submodule, class_name = _ADAPTER_SPECS[name]
                    module = importlib.import_module(f"{__name__}.{submodule}")
                    self._instances[name] = getattr(module, class_name)()
                else:
                    entry_point = self._plugin_map().get(name)
                    if entry_point is None:
                        raise KeyError(name)
                    self._instances[name] = self._load_plugin(name, entry_point)
            return self._instances[name]

    def __contains__(self, name: object) -> bool:
        return name in _ADAPTER_SPECS or name in self._plugin_map()

    def __iter__(self) -> Iterator[str]:
        return iter([*_ADAPTER_SPECS, *sorted(self._plugin_map())])

    def __len__(self) -> int:
        return len(_ADAPTER_SPECS) + len(self._plugin_map())

    def reload_plugins(self) -> None:
        with self._lock:
            self._plugins = None
            self._instances = {name: value for name, value in self._instances.items() if name in _ADAPTER_SPECS}


ADAPTERS = _LazyAdapters()


def get_adapter(name: str) -> BackendAdapter:
    key = (name or "").strip().lower()
    if key not in ADAPTERS:
        raise RelayError(
            "unknown_backend",
            f"Unknown backend {name!r}; supported: {', '.join(sorted(ADAPTERS))}",
        )
    return ADAPTERS[key]


def reload_plugins() -> None:
    ADAPTERS.reload_plugins()


def list_backends(*, include_fake: bool = False) -> list[str]:
    names = list(ADAPTERS)
    return names if include_fake else [name for name in names if name != "fake"]
