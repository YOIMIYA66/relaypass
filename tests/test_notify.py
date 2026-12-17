"""Offline checks for desktop notifications. No real desktop tools are invoked."""

from __future__ import annotations

import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest

from relaypass import ui_server
from relaypass.cli import main
from relaypass.cli_parsers import build_parser
from relaypass.hub_store import HubStore
from relaypass.hub_workbench import build_handoff_prompt
from relaypass.notify import TicketNotifier, send_desktop_notification
from relaypass.store import JobStore


@pytest.mark.parametrize("platform,tool", [("linux", "notify-send"), ("darwin", "osascript"), ("win32", "powershell.exe")])
def test_commands_keep_data_out_of_script(platform: str, tool: str) -> None:
    title = '--arg "title" & <tag>'
    body = "';$(echo ignored); <tag> & text"
    with (
        patch("relaypass.notify.sys.platform", platform),
        patch("relaypass.notify.shutil.which", return_value=tool) as which,
        patch("relaypass.notify.subprocess.run") as run,
    ):
        result = send_desktop_notification(title, body)
    assert result["sent"] is True
    which.assert_called_once_with(tool)
    argv = run.call_args.args[0]
    options = run.call_args.kwargs
    assert argv[0] == tool
    assert options.get("shell", False) is False
    assert options["check"] and options["timeout"] > 0
    if platform == "win32":
        assert options["creationflags"] == 0x08000000
        assert title not in str(argv) and body not in str(argv)
        assert "Windows.UI.Notifications" in argv[-1]
        xml = ET.fromstring(options["env"]["RELAYPASS_TOAST_XML"])
        assert [item.text for item in xml.iter("text")] == [title, body]
    elif platform == "darwin":
        assert argv[-3:] == ["--", title, body]
        assert body not in argv[2] and title not in argv[2]
    else:
        assert argv[1:3] == ["--", title]
        assert "&lt;tag&gt; &amp; text" in argv[-1]


def test_headless_and_failed_delivery_do_not_disclose_input() -> None:
    with patch("relaypass.notify.shutil.which", return_value=None):
        result = send_desktop_notification("test", "body")
    assert not result["sent"] and result["backend"] == "none" and result["reason"]
    secret = "ghp_" + "A" * 40
    with (
        patch("relaypass.notify.sys.platform", "linux"),
        patch("relaypass.notify.shutil.which", return_value="notify-send"),
        patch("relaypass.notify.subprocess.run", side_effect=subprocess.TimeoutExpired(secret, 4)) as run,
    ):
        result = send_desktop_notification("token=private-value", secret)
    assert not result["sent"] and result["backend"] == "notify-send"
    for value in ("private-value", secret):
        assert value not in str(result)
        assert value not in str(run.call_args)


def test_ticket_startup_dedup_and_privacy(tmp_path: Path) -> None:
    hub = HubStore(tmp_path)
    tid = hub.create_thread(title="Test")["thread_id"]
    hub.request_decision(tid, question="Previous decision", requested_by="fixture")
    hub.request_approval(action="apply", summary="Previous approval")
    send = Mock(return_value={"sent": True})
    notifier = TicketNotifier(hub, sender=send)
    assert notifier.poll() == []
    send.assert_not_called()
    secret = "unstructured-private-value"
    decision = hub.request_decision(tid, question=secret, requested_by="fixture")
    approval = hub.request_approval(action="apply", summary=secret, payload={"detail": secret})
    assert len(notifier.poll()) == 2
    assert notifier.poll() == []
    calls = str(send.call_args_list)
    assert secret not in calls
    assert build_handoff_prompt("approval", approval["approval_id"]) in calls
    assert build_handoff_prompt("decision", decision["decision_id"], tid) in calls
    hub.request_approval(action="apply", summary="custom", approval_id=secret)
    assert len(notifier.poll()) == 1
    assert secret not in str(send.call_args_list)
    hub.submit_decision(decision["decision_id"], decision="done", decided_by="operator")
    assert notifier.poll() == []
    assert send.call_count == 3


def test_failed_poll_does_not_reset_seen_state(tmp_path: Path) -> None:
    hub = HubStore(tmp_path)
    hub.request_approval(action="apply", summary="Previous approval")
    send = Mock(side_effect=OSError("offline"))
    notifier = TicketNotifier(hub, sender=send)
    with patch.object(hub, "_fetch_all", side_effect=OSError("busy")):
        assert notifier.poll() == []
    hub.request_approval(action="apply", summary="New approval")
    assert notifier.poll()[0]["sent"] is False
    assert notifier.poll() == []
    send.assert_called_once()


def test_watch_cli_opt_in(tmp_path: Path) -> None:
    argv = ["watch", "--once", "--state-dir", str(tmp_path)]
    with patch("relaypass.watch.TicketNotifier") as notifier:
        assert main(argv) == 0
        notifier.assert_not_called()
        assert main([*argv, "--notify"]) == 0
        notifier.return_value.poll.assert_called_once_with()


def test_ui_cli_daemon_obeys_stop_event(tmp_path: Path) -> None:
    parser = build_parser()
    assert parser.parse_args(["ui"]).notify is False
    args = parser.parse_args(["ui", "--notify"])
    server = MagicMock(url="http://127.0.0.1")
    server.stopping.wait.side_effect = [False, True]
    with (
        patch.object(ui_server, "create_ui_server") as create,
        patch.object(ui_server, "TicketNotifier") as notifier,
        patch.object(ui_server.threading, "Thread") as thread,
    ):
        create.return_value.__enter__.return_value = server
        assert ui_server.run_ui_command(args, JobStore(tmp_path)) == 0
        thread.return_value.start.assert_called_once_with()
        options = thread.call_args.kwargs
        assert options["daemon"] is True
        options["target"](*options["args"])
        notifier.assert_called_once_with(server.hub)
        notifier.return_value.poll.assert_called_once_with()
        server.stopping.wait.assert_called_with(2.0)
