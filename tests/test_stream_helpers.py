"""Focused unit tests for shared stream-JSON adapter helpers."""

from __future__ import annotations

import json

import pytest

from relaypass.adapters._stream import (
    as_dict,
    numeric_values,
    parse_stream,
    read_jsonl,
    validate_model,
    validate_resume,
)
from relaypass.core import RelayError


def _parse(*events: object) -> dict:
    text = "\n".join(json.dumps(event) for event in events)
    return parse_stream(
        text,
        session_keys=("session_id",),
        terminal_types=("result",),
        init_event_types=("result",),
        nested_session=True,
    )


def test_read_jsonl_skips_blank_lines_and_separates_malformed_from_non_dict():
    events, malformed, non_dict = read_jsonl('\n {"ok": true} \nnot-json\n[1, 2]\n"text"\n')
    assert events == [{"ok": True}]
    assert (malformed, non_dict) == (1, 2)


def test_parse_stream_counts_malformed_and_non_dict_lines():
    text = 'not-json\n[]\n{"type":"result","result":"done"}\nnull'
    parsed = parse_stream(
        text,
        session_keys=("session_id",),
        terminal_types=("result",),
        init_event_types=("result",),
        nested_session=False,
    )
    assert parsed["response_text"] == "done"
    assert parsed["malformed_lines"] == 3


@pytest.mark.parametrize("error", [None, "", False])
def test_parse_stream_allows_explicit_empty_error_values(error):
    parsed = _parse({"type": "result", "error": error, "result": "ok"})
    assert parsed["errors"] == []
    assert parsed["response_text"] == "ok"


def test_parse_stream_treats_empty_error_object_as_failure():
    parsed = _parse({"type": "result", "error": {}, "message": "boom"})
    assert parsed["errors"] == ["boom"]


def test_parse_stream_filters_booleans_from_all_numeric_fields():
    parsed = _parse({
        "type": "result",
        "result": "done",
        "cost_usd": True,
        "num_turns": False,
        "usage": "not-a-mapping",
    })
    assert parsed["cost_usd"] is None
    assert parsed["num_turns"] is None
    assert parsed["usage"] == {}


def test_numeric_values_keeps_ints_and_floats_but_not_bools():
    assert numeric_values({"int": 2, "float": 1.5, "true": True, "false": False}) == {
        "int": 2,
        "float": 1.5,
    }
    assert numeric_values(None) == {}


def test_as_dict_narrows_only_mappings():
    assert as_dict({"nested": 1}) == {"nested": 1}
    assert as_dict(None) == {}
    assert as_dict([]) == {}


@pytest.mark.parametrize("model,expected", [(None, "default"), (" default ", "default"), (" vendor/model ", "vendor/model")])
def test_validate_model_defaults_and_trims(model, expected):
    assert validate_model(model, "grok") == expected


@pytest.mark.parametrize("model", ["", "  ", "-x", "bad\nmodel", "bad\x7fmodel", 123])
def test_validate_model_rejects_empty_flag_like_and_control_values(model):
    with pytest.raises(RelayError) as exc:
        validate_model(model, "grok")
    assert exc.value.code == "grok_invalid_model"


def test_validate_resume_preserves_backend_error_contract():
    assert validate_resume(None, "kiro", "kiro-cli") is None
    assert validate_resume(" session-1 ", "kiro", "kiro-cli") == "session-1"
    with pytest.raises(RelayError) as exc:
        validate_resume("../bad", "kiro", "kiro-cli")
    assert exc.value.code == "kiro_invalid_session_id"
    assert exc.value.details == {"native_session_id": None, "resumable": False}
