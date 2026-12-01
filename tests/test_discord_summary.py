import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.llm import discord_summary


def make_message(message_id: int, content: str, created_at: datetime):
    return SimpleNamespace(
        id=message_id,
        content=content,
        clean_content=content,
        author=SimpleNamespace(display_name=f"User {message_id}"),
        created_at=created_at,
        attachments=[],
    )


@pytest.mark.asyncio
async def test_build_summary_context_keeps_whole_recent_messages(monkeypatch):
    now = datetime.now(UTC)
    newest_first = [
        make_message(3, "newest bubble", now),
        make_message(2, "middle bubble", now - timedelta(minutes=1)),
        make_message(1, "oldest bubble", now - timedelta(minutes=2)),
    ]
    monkeypatch.setattr(
        discord_summary,
        "get_context_budget",
        AsyncMock(return_value=(1050, 30, 0)),
    )

    async def fake_count(messages):
        serialized = messages[-1]["content"]
        return 50 if "middle bubble" in serialized else 20

    monkeypatch.setattr(discord_summary, "count_chat_messages", fake_count)

    prompt, metadata = await discord_summary.build_summary_context(
        newest_first, requested_limit=None
    )

    assert metadata.scanned_count == 3
    assert metadata.included_count == 1
    assert metadata.excluded_from_scanned == 2
    assert "newest bubble" in prompt[-1]["content"]
    assert "middle bubble" not in prompt[-1]["content"]
    assert "up to 3 messages" in metadata.warning()
    assert "processed the 1 newest complete messages" in metadata.warning()
    assert metadata.requested_prompt_tokens == 50
    assert metadata.safe_input_budget == 26


@pytest.mark.asyncio
async def test_build_summary_context_orders_included_messages_chronologically(
    monkeypatch,
):
    now = datetime.now(UTC)
    newest_first = [
        make_message(3, "newest bubble", now),
        make_message(2, "middle bubble", now - timedelta(minutes=1)),
    ]
    monkeypatch.setattr(
        discord_summary,
        "get_context_budget",
        AsyncMock(return_value=(4096, 2048, 300)),
    )
    monkeypatch.setattr(
        discord_summary, "count_chat_messages", AsyncMock(return_value=100)
    )

    prompt, metadata = await discord_summary.build_summary_context(
        newest_first, requested_limit=2
    )

    assert metadata.included_count == 2
    assert prompt[-1]["content"].index("middle bubble") < prompt[-1]["content"].index(
        "newest bubble"
    )
    assert metadata.warning() is None


@pytest.mark.asyncio
async def test_summary_reports_requested_token_budget_and_whole_message_count(
    monkeypatch,
):
    now = datetime.now(UTC)
    newest_first = [
        make_message(
            message_id,
            f"message {message_id}",
            now - timedelta(minutes=message_id),
        )
        for message_id in range(1, 101)
    ]
    monkeypatch.setattr(
        discord_summary,
        "get_context_budget",
        AsyncMock(return_value=(2048, 1100, 0)),
    )

    async def fake_count(messages):
        scope = json.loads(messages[-1]["content"].split(":\n", 1)[1])
        return scope["message_count"] * 42

    monkeypatch.setattr(discord_summary, "count_chat_messages", fake_count)

    _, metadata = await discord_summary.build_summary_context(
        newest_first, requested_limit=100
    )

    assert metadata.requested_prompt_tokens == 4200
    assert metadata.safe_input_budget == 1024
    assert metadata.included_count == 24
    assert metadata.excluded_from_scanned == 76
    assert "up to 100 messages" in metadata.warning()
    assert "processed the 24 newest complete messages" in metadata.warning()


class FakeHistoryChannel:
    def __init__(self, messages):
        self.messages = messages
        self.requested_limits = []

    def history(self, *, limit):
        self.requested_limits.append(limit)

        async def iterate():
            for message in self.messages[:limit]:
                yield message

        return iterate()


@pytest.fixture
def summary_boundary(monkeypatch):
    """Fake only the external LLM and tokenizer/context-budget boundaries."""
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Ringkasan hasil"))],
        usage=SimpleNamespace(prompt_tokens=45, completion_tokens=12),
    )
    create = AsyncMock(return_value=response)
    monkeypatch.setattr(
        discord_summary,
        "ai_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    monkeypatch.setattr(discord_summary.settings, "SUMMARY_SCAN_LIMIT", 100)
    budget = SimpleNamespace(safe_input=500)

    async def fake_budget(**_kwargs):
        return (
            discord_summary.MAX_COMPLETION_TOKENS + budget.safe_input,
            budget.safe_input,
            0,
        )

    async def fake_count(messages):
        scope = json.loads(messages[-1]["content"].split(":\n", 1)[1])
        return sum(len(message["content"]) for message in scope["messages"])

    monkeypatch.setattr(discord_summary, "get_context_budget", fake_budget)
    monkeypatch.setattr(discord_summary, "count_chat_messages", fake_count)
    now = datetime(2026, 12, 1, tzinfo=UTC)
    messages = [
        make_message(3, "newest", now),
        make_message(2, "middle", now - timedelta(minutes=1)),
        make_message(1, "oldest", now - timedelta(minutes=2)),
    ]
    return SimpleNamespace(
        response=response, create=create, budget=budget, messages=messages
    )


@pytest.mark.asyncio
async def test_summarize_default_limit_returns_single_choice_and_usage(
    summary_boundary,
):
    channel = FakeHistoryChannel(summary_boundary.messages)
    reply, metadata, usage = await discord_summary.summarize_messages(channel)

    assert reply == "Ringkasan hasil"
    assert usage == {"prompt_tokens": 45, "completion_tokens": 12}
    assert channel.requested_limits == [100]
    assert metadata.requested_limit is None
    assert metadata.scanned_count == metadata.included_count == 3
    assert metadata.excluded_from_scanned == 0
    assert metadata.first_included_at == summary_boundary.messages[-1].created_at
    assert metadata.last_included_at == summary_boundary.messages[0].created_at
    assert metadata.warning() is None
    summary_boundary.create.assert_awaited_once()
    request = summary_boundary.create.await_args.kwargs
    scope = json.loads(request["messages"][-1]["content"].split(":\n", 1)[1])
    assert [record["message_id"] for record in scope["messages"]] == ["1", "2", "3"]
    assert scope["message_count"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_usage", "expected"),
    [
        (None, {"prompt_tokens": 0, "completion_tokens": 0}),
        (SimpleNamespace(), {"prompt_tokens": 0, "completion_tokens": 0}),
        (
            SimpleNamespace(prompt_tokens=None, completion_tokens=None),
            {"prompt_tokens": 0, "completion_tokens": 0},
        ),
        (
            SimpleNamespace(prompt_tokens=0, completion_tokens=0),
            {"prompt_tokens": 0, "completion_tokens": 0},
        ),
        (
            SimpleNamespace(prompt_tokens=31, completion_tokens=7),
            {"prompt_tokens": 31, "completion_tokens": 7},
        ),
    ],
    ids=["none", "missing-fields", "null-fields", "zero", "positive"],
)
async def test_summarize_normalizes_usage(summary_boundary, raw_usage, expected):
    summary_boundary.response.usage = raw_usage
    reply, _, usage = await discord_summary.summarize_messages(
        FakeHistoryChannel(summary_boundary.messages), requested_limit=3
    )
    assert reply == "Ringkasan hasil"
    assert usage == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(("requested", "expected_limit"), [(2, 2), (150, 100)])
async def test_summarize_respects_explicit_history_limit(
    summary_boundary, requested, expected_limit
):
    channel = FakeHistoryChannel(summary_boundary.messages)
    _, metadata, _ = await discord_summary.summarize_messages(
        channel, requested_limit=requested
    )
    assert channel.requested_limits == [expected_limit]
    assert metadata.requested_limit == requested
    assert metadata.included_count == min(3, expected_limit)
    assert metadata.scan_cap_reached is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("requested", "count", "reached"),
    [(None, 2, False), (None, 3, True), (3, 2, False), (3, 3, False)],
)
async def test_summary_scan_cap_flag_matches_automatic_scope(
    monkeypatch, summary_boundary, requested, count, reached
):
    monkeypatch.setattr(discord_summary.settings, "SUMMARY_SCAN_LIMIT", 3)
    _, metadata, _ = await discord_summary.summarize_messages(
        FakeHistoryChannel(summary_boundary.messages[:count]), requested_limit=requested
    )
    assert metadata.scan_cap_reached is reached
    assert metadata.scanned_count == metadata.included_count == count
    if reached:
        assert "automatic scan limit" in metadata.warning()
    else:
        assert metadata.warning() is None


@pytest.mark.asyncio
async def test_summarize_empty_channel_skips_llm(summary_boundary):
    with pytest.raises(ValueError, match="no messages available"):
        await discord_summary.summarize_messages(FakeHistoryChannel([]))
    summary_boundary.create.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "token_count", [20, 21], ids=["exact-budget", "one-over-budget"]
)
async def test_summarize_newest_complete_message_budget_boundary(
    summary_boundary, token_count
):
    summary_boundary.budget.safe_input = 20
    message = summary_boundary.messages[0]
    message.clean_content = message.content = "x" * token_count
    channel = FakeHistoryChannel([message])
    if token_count > 20:
        with pytest.raises(
            discord_summary.SummaryContextTooLarge, match="newest complete message"
        ):
            await discord_summary.summarize_messages(channel)
        summary_boundary.create.assert_not_awaited()
    else:
        _, metadata, _ = await discord_summary.summarize_messages(channel)
        assert metadata.prompt_tokens == metadata.safe_input_budget == 20
        assert metadata.included_count == 1
        assert metadata.excluded_from_scanned == 0
        scope = json.loads(
            summary_boundary.create.await_args.kwargs["messages"][-1]["content"].split(
                ":\n", 1
            )[1]
        )
        assert scope["messages"][0]["content"] == "x" * 20


@pytest.mark.asyncio
async def test_summarize_trims_oldest_whole_message_at_budget(summary_boundary):
    summary_boundary.budget.safe_input = 12
    _, metadata, _ = await discord_summary.summarize_messages(
        FakeHistoryChannel(summary_boundary.messages), requested_limit=3
    )
    assert metadata.requested_prompt_tokens == 18
    assert metadata.prompt_tokens == metadata.safe_input_budget == 12
    assert metadata.included_count == 2
    assert metadata.excluded_from_scanned == 1
    scope = json.loads(
        summary_boundary.create.await_args.kwargs["messages"][-1]["content"].split(
            ":\n", 1
        )[1]
    )
    assert [record["content"] for record in scope["messages"]] == ["middle", "newest"]


@pytest.mark.asyncio
async def test_summarize_propagates_llm_failure(summary_boundary):
    failure = TimeoutError("fake provider timeout")
    summary_boundary.create.side_effect = failure
    with pytest.raises(TimeoutError) as caught:
        await discord_summary.summarize_messages(
            FakeHistoryChannel(summary_boundary.messages)
        )
    assert caught.value is failure
    summary_boundary.create.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", [None, ""], ids=["null", "empty"])
async def test_summarize_empty_content_returns_fallback(summary_boundary, content):
    summary_boundary.response.choices[0].message.content = content
    reply, _, _ = await discord_summary.summarize_messages(
        FakeHistoryChannel(summary_boundary.messages)
    )
    assert reply == "I could not produce a summary."
