"""Abstract adapter seam isolating provider-specific CLI flags, parsing, and verification."""

from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from ..core import RoundResult


class BackendAdapter(ABC):
    name: str = ""
    supports_resume: bool = True

    @abstractmethod
    def probe(self, *, binary: str | None = None) -> dict[str, Any]:
        """Return availability, binary path, version, resume capability, and listed models (if any)."""

    @abstractmethod
    def resolve_model(
        self,
        model: str | None,
        effort: str | None,
        *,
        role: str,
        allow_opaque: bool = False,
        binary: str | None = None,
    ) -> tuple[str, str | None]:
        """Validate and resolve (model, reasoning_effort) without silent downgrades."""

    @abstractmethod
    def run_round(
        self,
        *,
        prompt: str,
        cwd: Path,
        role: str,
        model: str,
        effort: str | None,
        resume_session_id: str | None,
        round_dir: Path,
        timeout: int,
        binary: str | None = None,
        extra_tools: list[str] | None = None,
        max_output_tokens: int | None = None,
        max_model_request_retries: int | None = None,
    ) -> RoundResult:
        """Execute one non-interactive round (fresh or resumed) and verify native output."""
