import json
from pathlib import Path

import pytest
from openai.types.chat import ChatCompletionMessage

from services.agent import orchestrator


@pytest.fixture
def diagnostic_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(
        orchestrator, "__file__", str(tmp_path / "services/agent/orchestrator.py")
    )
    return {
        "captured_at": "2026-12-02T16:44:28+07:00",
        "channel_id": 123,
        "conversation_id": "test-conversation",
        "iteration": 2,
        "messages": [],
    }


def test_diagnostic_preserves_sdk_tool_call_and_result(diagnostic_payload, tmp_path):
    assistant = ChatCompletionMessage.model_validate(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call-roles",
                    "type": "function",
                    "function": {"name": "get_server_roles", "arguments": "{}"},
                }
            ],
        }
    )
    result = {
        "role": "tool",
        "tool_call_id": "call-roles",
        "content": '[{"name": "Staff"}]',
    }
    diagnostic_payload["messages"] = [assistant, result]

    orchestrator._write_context_diagnostic(diagnostic_payload)

    files = list((tmp_path / "audit/llm-context").glob("*.txt"))
    assert len(files) == 1
    messages = json.loads(files[0].read_text(encoding="utf-8"))["messages"]
    assert messages == [assistant.model_dump(exclude_none=True), result]
    assert diagnostic_payload["messages"][0] is assistant


@pytest.mark.parametrize("failure", ["serialization", "filesystem"])
def test_diagnostic_failure_does_not_interrupt_caller(
    diagnostic_payload, monkeypatch, caplog, failure
):
    if failure == "serialization":
        diagnostic_payload["messages"] = [{"role": "user", "content": object()}]
    else:

        def deny_write(*args, **kwargs):
            raise PermissionError("diagnostic directory is read-only")

        monkeypatch.setattr(Path, "write_text", deny_write)

    orchestrator._write_context_diagnostic(diagnostic_payload)

    assert "Could not save inference context diagnostic" in caplog.text
