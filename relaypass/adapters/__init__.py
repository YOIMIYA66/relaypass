"""Registry of supported official CLI backend adapters."""

from __future__ import annotations

from ..core import RelayError
from .agy import AgyAdapter
from .base import BackendAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .copilot import CopilotAdapter
from .dsh import DshAdapter
from .fake import FakeAdapter
from .qoder import QoderAdapter

ADAPTERS: dict[str, BackendAdapter] = {
    "agy": AgyAdapter(),
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    "copilot": CopilotAdapter(),
    "dsh": DshAdapter(),
    "qoder": QoderAdapter(),
    "fake": FakeAdapter(),
}

REAL_BACKENDS = ("agy", "claude", "codex", "copilot", "dsh", "qoder")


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
