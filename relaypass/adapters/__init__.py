"""Registry of supported official CLI backend adapters."""

from __future__ import annotations

from ..core import RelayError
from .agy import AgyAdapter
from .base import BackendAdapter
from .claude import ClaudeAdapter
from .codex import CodexAdapter
from .copilot import CopilotAdapter
from .cursor import CursorAdapter
from .dsh import DshAdapter
from .fake import FakeAdapter
from .gemini import GeminiAdapter
from .grok import GrokAdapter
from .kiro import KiroAdapter
from .opencode import OpenCodeAdapter
from .qoder import QoderAdapter

ADAPTERS: dict[str, BackendAdapter] = {
    "agy": AgyAdapter(),
    "claude": ClaudeAdapter(),
    "codex": CodexAdapter(),
    "copilot": CopilotAdapter(),
    "cursor": CursorAdapter(),
    "dsh": DshAdapter(),
    "gemini": GeminiAdapter(),
    "grok": GrokAdapter(),
    "kiro": KiroAdapter(),
    "opencode": OpenCodeAdapter(),
    "qoder": QoderAdapter(),
    "fake": FakeAdapter(),
}

REAL_BACKENDS = (
    "agy",
    "claude",
    "codex",
    "copilot",
    "cursor",
    "dsh",
    "gemini",
    "grok",
    "kiro",
    "opencode",
    "qoder",
)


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
