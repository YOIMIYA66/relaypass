"""Best-effort local desktop alerts for new collaboration tickets."""

from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import sys
from typing import Any, Callable

from .hub_store import HubStore
from .hub_workbench import build_handoff_prompt
from .mcp_repo_tools import redact_secrets
from .validate import _is_link_or_junction

_TOAST = """
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml($env:RELAYPASS_TOAST_XML)
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('relaypass').Show($toast)
"""
_APPLE = """on run argv
display notification (item 2 of argv) with title (item 1 of argv)
end run"""
_SENSITIVE = re.compile(r"(?i)bearer\s+|(?:token|secret|password|api[_-]?key)\s*[:=]|BEGIN .*PRIVATE KEY")
_Result = dict[str, Any]


def _clean(text: str, limit: int) -> str:
    if _SENSITIVE.search(text):
        return "[REDACTED]"
    return " ".join(redact_secrets(text)[0].split())[:limit]


def send_desktop_notification(title: str, body: str) -> _Result:
    """Submit a local notification without embedding message text in executable code."""
    backend = "none"
    try:
        title, body = _clean(title, 100), _clean(body, 400)
        env = None
        flags = 0
        if sys.platform == "win32" and (binary := shutil.which("powershell.exe")):
            backend = "powershell"
            xml = (
                '<toast><visual><binding template="ToastGeneric">'
                f"<text>{html.escape(title)}</text><text>{html.escape(body)}</text>"
                "</binding></visual></toast>"
            )
            env = dict(os.environ, RELAYPASS_TOAST_XML=xml)
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            argv = [binary, "-NoProfile", "-NonInteractive", "-Command", _TOAST]
        elif sys.platform == "darwin" and (binary := shutil.which("osascript")):
            backend = "osascript"
            argv = [binary, "-e", _APPLE, "--", title, body]
        elif sys.platform.startswith("linux") and (binary := shutil.which("notify-send")):
            backend = "notify-send"
            argv = [binary, "--", title, html.escape(body, quote=False)]
        else:
            return {"sent": False, "backend": backend, "reason": "desktop tool unavailable"}
        subprocess.run(
            argv, check=True, timeout=4, creationflags=flags, env=env, stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return {"sent": False, "backend": backend, "reason": "notification failed"}
    return {"sent": True, "backend": backend, "reason": ""}


def _display_id(value: str, prefix: str) -> str:
    # IDs may be supplied by callers. Only show the standard Hub-generated form on a lock screen.
    return value if re.fullmatch(rf"{prefix}-[0-9]{{8}}T[0-9]{{6}}-[a-f0-9]{{12}}", value) else "[redacted]"


class TicketNotifier:
    """Seed existing pending tickets once, then attempt delivery once per new ticket."""

    def __init__(self, hub: HubStore, *, sender: Callable[[str, str], Any] = send_desktop_notification):
        self.hub = hub
        self.sender = sender
        self._seen: set[tuple[str, str]] | None = None
        self.poll()

    def _pending(self) -> dict[tuple[str, str], str | None]:
        # Project only IDs. Free-form questions, summaries, context and diffs stay off the desktop.
        if _is_link_or_junction(self.hub.db_path):
            raise ValueError("linked hub database")
        rows = self.hub._fetch_all(
            "SELECT 'decision', decision_id, thread_id FROM decisions WHERE status='pending' "
            "UNION ALL SELECT 'approval', approval_id, thread_id FROM approvals WHERE status='pending'", ()
        )
        return {(kind, ident): thread for kind, ident, thread in rows}

    def poll(self) -> list[_Result]:
        try:
            pending = self._pending()
        except Exception:  # A busy, unavailable or damaged Hub must not stop watch or the UI.
            return []
        seen, self._seen = self._seen, set(pending)
        if seen is None:
            return []
        results = []
        for (kind, ident), thread in pending.items():
            if (kind, ident) in seen:
                continue
            ticket = _display_id(ident, "dec" if kind == "decision" else "apr")
            prompt = build_handoff_prompt(kind, ticket, _display_id(thread, "thr") if thread else None)
            summary = "Decision requested" if kind == "decision" else "Local approval requested"
            try:
                results.append(self.sender("relaypass", f"{summary}. {prompt}"))
            except Exception:
                results.append({"sent": False, "backend": "none", "reason": "sender failed"})
        return results
