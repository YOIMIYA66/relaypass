"""Abstract adapter seam isolating provider-specific CLI flags, parsing, and verification."""

from __future__ import annotations

from abc import ABC, abstractmethod
import os
from pathlib import Path
import re
from typing import Any, Mapping

from ..core import RoundResult


SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$")


def scrub_env(
    env: Mapping[str, str] | None = None,
    *,
    names: Any = (),
    prefixes: Any = (),
) -> dict[str, str]:
    source = os.environ if env is None else env
    normalized_names = {name.upper() for name in names}
    normalized_prefixes = tuple(prefix.upper() for prefix in prefixes)
    return {
        key: value
        for key, value in source.items()
        if key.upper() not in normalized_names
        and not key.upper().startswith(normalized_prefixes)
    }


def validate_session_id(raw_sid: Any, *, pattern: re.Pattern[str] = SAFE_SESSION_ID_RE) -> str | None:
    if not isinstance(raw_sid, str):
        return None
    sid = raw_sid.strip()
    if not sid or ".." in sid or not pattern.fullmatch(sid):
        return None
    return sid


def resolve_resumable_sid(
    raw_sid: Any,
    *,
    initialized: bool,
    resume_session_id: str | None = None,
    pattern: re.Pattern[str] = SAFE_SESSION_ID_RE,
) -> str | None:
    valid_sid = validate_session_id(raw_sid, pattern=pattern)
    if not initialized or valid_sid is None:
        return None
    if resume_session_id is not None and valid_sid != resume_session_id:
        return None
    return valid_sid


def is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class BackendAdapter(ABC):
    name: str = ""
    supports_resume: bool = True
    # Only set True once `role="readonly"/"reviewer"` + `--resume` is verified to preserve tool isolation.
    supports_reviewer_resume: bool = False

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
