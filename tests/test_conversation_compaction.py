from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from config.settings import settings
from db.models import MessageRole
from services.llm import context


@pytest.mark.asyncio
async def test_rolling_summary_uses_configured_inference_model(monkeypatch):
    messages = [
        {
            "id": "user-message",
            "role": MessageRole.USER,
            "content": "A user message.",
            "token_count": 2,
        },
        {
            "id": "assistant-message",
            "role": MessageRole.ASSISTANT,
            "content": "An assistant response.",
            "token_count": 2,
        },
    ]
    monkeypatch.setattr(
        context,
        "get_context_budget",
        AsyncMock(return_value=(8192, 3, 1)),
    )

    async def compact_conversation(_user_id, _channel_id, compact):
        return await compact({"summary": None}, messages)

    monkeypatch.setattr(context, "_compact_conversation", compact_conversation)
    create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content="Summary."))]
        )
    )
    ai_client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )

    await context.check_and_trigger_rolling_summary(
        user_id=123,
        ai_client=ai_client,
        channel_id=456,
    )

    assert create.await_args.kwargs["model"] == settings.LLM_MODEL_NAME


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content,reason",
    [
        ("", "stop"),
        ("  ", "stop"),
        (None, "stop"),
        (123, "stop"),
        ("Partial", "length"),
        ("Refused", "content_filter"),
    ],
)
async def test_unusable_summary_preserves_messages(monkeypatch, content, reason):
    monkeypatch.setattr(
        context, "get_context_budget", AsyncMock(return_value=(8192, 3, 1))
    )
    rows = [
        {"id": "u1", "role": "user", "content": "question", "token_count": 2},
        {"id": "a1", "role": "assistant", "content": "answer", "token_count": 2},
    ]
    results = []

    async def repository(_user, _channel, compact):
        results.append(await compact({"summary": "Previous"}, rows))
        return results[-1]

    monkeypatch.setattr(context, "_compact_conversation", repository)
    create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason=reason, message=SimpleNamespace(content=content)
                )
            ]
        )
    )
    end = AsyncMock()
    await context.check_and_trigger_rolling_summary(
        1,
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
        channel_id=2,
        on_compaction_end=end,
    )
    assert results == [None]
    end.assert_awaited_once_with(False)
