from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openai.types.chat import ChatCompletion

from services.llm.inference_usage import InferenceUsage
from utils.discord_responses import build_response
from utils.inference_details import (
    InferenceDetailsView,
    inference_footer,
    token_details,
)


def provider_response(prompt, output, cached=None, **extra):
    return SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=prompt,
            completion_tokens=output,
            prompt_tokens_details=SimpleNamespace(cached_tokens=cached),
        ),
        **extra,
    )


def tool_turn_usage():
    counts = InferenceUsage(8192)
    counts.record(
        provider_response(1515, 13, 1220), estimated_input=1700, estimated_output=0
    )
    counts.record(
        provider_response(1601, 45, 1512), estimated_input=1800, estimated_output=0
    )
    return {
        "prompt_tokens": counts.prompt_tokens,
        "completion_tokens": counts.completion_tokens,
        "inference": counts.snapshot(),
    }


def test_tool_usage_is_cumulative_but_context_uses_only_final_request():
    usage = tool_turn_usage()
    assert usage["prompt_tokens"] == 3116
    assert usage["completion_tokens"] == 58
    footer = inference_footer(usage, 3.2)
    assert "Context ≈1,646/8,192 (20%)" in footer
    assert "Output 58" in footer and "Requests 2" in footer
    assert "3,116" not in footer
    details = token_details(usage).to_dict()
    assert "Input: 1,601" in details["fields"][0]["value"]
    assert "Input dari cache: 1,512" in details["fields"][0]["value"]
    assert "Input tanpa cache: 89" in details["fields"][0]["value"]
    assert "Total input: 3,116" in details["fields"][1]["value"]
    assert details["fields"][2]["value"] == "1. 1,515 / 13\n2. 1,601 / 45"


def test_llama_timings_survive_sdk_and_report_context_without_estimate_marker():
    response = ChatCompletion.model_validate(
        {
            "id": "example",
            "object": "chat.completion",
            "created": 0,
            "model": "dummy",
            "choices": [],
            "usage": {
                "prompt_tokens": 1072,
                "completion_tokens": 35,
                "total_tokens": 1107,
            },
            "timings": {"prompt_n": 48, "cache_n": 1024, "predicted_n": 35},
        }
    )
    counts = InferenceUsage(8192)
    counts.record(response, estimated_input=1200, estimated_output=50)
    last = counts.snapshot()["requests"][-1]
    assert last["context_tokens"] == 1107 and not last["context_estimated"]
    assert last["cached_tokens"] == 1024
    assert "Context 1,107/8,192 (14%)" in inference_footer(
        {"inference": counts.snapshot()}, 1
    )


def test_missing_usage_is_estimated_per_request_without_losing_tool_iteration():
    counts = InferenceUsage(8192)
    counts.record(
        SimpleNamespace(usage=None), estimated_input=2000, estimated_output=15
    )
    counts.record(provider_response(2200, 40), estimated_input=2500, estimated_output=0)
    usage = {
        "prompt_tokens": counts.prompt_tokens,
        "completion_tokens": counts.completion_tokens,
        "inference": counts.snapshot(),
    }
    assert usage["prompt_tokens"] == 4200 and usage["completion_tokens"] == 55
    assert counts.requests[0]["cached_tokens"] is None
    assert "Total input: ≈4,200" in token_details(usage).fields[1].value
    assert "Context ≈2,240" in inference_footer(usage, 1)


@pytest.mark.parametrize(
    "timings",
    [
        {"prompt_n": 1, "cache_n": -1, "predicted_n": 3},
        {"prompt_n": 1, "cache_n": 2},
        {"prompt_n": True, "cache_n": 2, "predicted_n": 3},
    ],
)
def test_invalid_or_incomplete_timings_do_not_claim_measured_context(timings):
    counts = InferenceUsage(8192)
    counts.record(
        provider_response(100, 20, 101, timings=timings),
        estimated_input=200,
        estimated_output=30,
    )
    last = counts.requests[-1]
    assert last["context_tokens"] == 120 and last["context_estimated"]
    assert last["cached_tokens"] is None


def test_missing_cache_is_not_displayed_as_zero_and_zero_usage_is_preserved():
    counts = InferenceUsage(8192)
    counts.record(provider_response(0, 0), estimated_input=200, estimated_output=30)
    assert counts.prompt_tokens == counts.completion_tokens == 0
    assert not counts.requests[0]["input_estimated"]
    details = token_details({"inference": counts.snapshot()})
    assert "Input dari cache: Unavailable" in details.fields[0].value
    assert "Context unavailable" in inference_footer({}, 1)


@pytest.mark.asyncio
async def test_button_shows_private_snapshot_and_timeout_only_changes_components():
    usage = tool_turn_usage()
    view = InferenceDetailsView(usage)
    usage["inference"]["requests"][-1]["context_tokens"] = 9999
    interaction = SimpleNamespace(response=SimpleNamespace(send_message=AsyncMock()))
    await view.children[0].callback(interaction)
    kwargs = interaction.response.send_message.await_args.kwargs
    assert kwargs["ephemeral"] is True
    assert "1,646" in kwargs["embed"].fields[0].value
    view.message = SimpleNamespace(edit=AsyncMock())
    await view.on_timeout()
    assert view.children[0].disabled
    assert view.message.edit.await_args.kwargs == {"view": view}
    view.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [100, 4614, 6000])
async def test_detail_button_is_in_send_and_edit_payload_without_losing_full_answer(
    length,
):
    response = build_response("x" * length, "footer")
    response.view = InferenceDetailsView(tool_turn_usage())
    for edit in (False, True):
        with response.payload(edit=edit) as payload:
            assert payload["view"] is response.view
            if length > 5000:
                file = payload["attachments"][0] if edit else payload["file"]
                assert file.fp.read().decode() == "x" * length
            else:
                assert sum(len(e.description) for e in response.embeds) == length
    response.view.stop()
