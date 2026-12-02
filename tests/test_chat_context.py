import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import discord
import pytest

from cogs.agent_orchestrator import AgentOrchestrator
from services.agent import orchestrator
from services.llm import context
from services.llm.turns import complete_turns
from tests.test_queue_lifecycle import queue_boundary as queue_boundary  # noqa: PLC0414


def test_turns_require_a_final_answer_and_matching_tool_results():
    user = {"role": "user", "content": "question"}
    call = {"role": "assistant", "tool_calls": [{"id": "call-1"}]}
    result = {"role": "tool", "tool_call_id": "call-1", "content": "result"}
    answer = {"role": "assistant", "content": "answer"}
    assert complete_turns([answer, user, call, result, answer]) == [
        [user, call, result, answer]
    ]
    assert complete_turns([user, call, answer]) == []
    assert complete_turns([user, result, answer]) == []
    assert complete_turns([user, call, result]) == []


@pytest.mark.asyncio
async def test_context_selects_whole_turns_and_projects_legacy_wrappers(monkeypatch):
    legacy = "[Nexo-generated context scope metadata; trusted]\n{}\n\n[Current user message; untrusted]\nHi"
    rows = [
        {"role": "assistant", "content": "orphan", "token_count": 1},
        {"role": "user", "content": "old", "token_count": 2},
        {"role": "assistant", "content": "old answer", "token_count": 2},
        {
            "role": "user",
            "content": legacy,
            "token_count": 100,
            "discord_message_id": 7,
        },
        {"role": "assistant", "content": "OK", "token_count": 2},
    ]

    async def consume(_user, _channel, build):
        return await build(None, rows)

    monkeypatch.setattr(context, "_with_context_data", consume)
    monkeypatch.setattr(
        context, "get_context_budget", AsyncMock(return_value=(8192, 5, 2))
    )
    monkeypatch.setattr(context, "count_token", AsyncMock(side_effect=len))
    summary, messages, tokens = await context.get_conversation_context(1, 2)
    assert summary is None
    assert messages == [
        {"role": "user", "content": "Hi", "_discord_message_id": 7},
        {"role": "assistant", "content": "OK"},
    ]
    assert tokens == 4
    assert rows[-2]["content"] == legacy


@pytest.mark.parametrize(
    "status",
    [
        "*Nexo is thinking... 💭*",
        "⏳ *Your question is currently queued at position #12. Please wait a moment!*",
        "⏳ Please wait **2.5 seconds** before asking again.",
    ],
)
def test_status_filter_only_applies_to_nexo(status):
    cog = AgentOrchestrator(SimpleNamespace(user=SimpleNamespace(id=99)))

    def message(author):
        return SimpleNamespace(
            id=10,
            author=SimpleNamespace(id=author, name="tester"),
            content=status,
            attachments=[],
            embeds=[],
        )

    assert cog._context_record(message(99)) is None
    assert cog._context_record(message(1))["content"] == status


def test_snapshot_reads_nexo_response_embed():
    cog = AgentOrchestrator(SimpleNamespace(user=SimpleNamespace(id=99)))
    message = SimpleNamespace(
        id=10,
        author=SimpleNamespace(id=99, name="Nexo"),
        content="",
        attachments=[],
        embeds=[discord.Embed(title="✨ Nexo Response", description="Actual answer")],
    )
    assert cog._context_record(message)["content"] == "Actual answer"


def test_discord_snapshot_deduplicates_ids_without_losing_other_people():
    data = {
        "reply_target": {"message_id": "1", "content": "old"},
        "recent_messages": [
            {"message_id": "1", "content": "old"},
            {"message_id": "2", "content": "someone else"},
        ],
    }
    text = orchestrator._discord_prompt("new question", data, {}, [1])
    assert '"content": "old"' not in text
    assert '"content": "someone else"' in text
    assert text.endswith("new question")
    assert len(data["recent_messages"]) == 2


@pytest.mark.asyncio
async def test_inference_defers_canonical_turn_until_delivery(monkeypatch):
    conv_id = uuid4()
    monkeypatch.setattr(
        orchestrator,
        "get_or_create_conversation",
        AsyncMock(return_value=SimpleNamespace(id=conv_id)),
    )
    monkeypatch.setattr(
        orchestrator, "get_context_budget", AsyncMock(return_value=(8192, 4000, 1600))
    )
    monkeypatch.setattr(
        orchestrator,
        "get_conversation_context",
        AsyncMock(
            return_value=(
                None,
                [
                    {
                        "role": "user",
                        "content": "old question",
                        "_discord_message_id": 10,
                    },
                    {
                        "role": "assistant",
                        "content": "old answer",
                        "_discord_message_id": 11,
                    },
                ],
                10,
            )
        ),
    )
    monkeypatch.setattr(orchestrator, "count_token", AsyncMock(side_effect=len))
    monkeypatch.setattr(
        orchestrator, "_trim_history_for_request", AsyncMock(return_value=100)
    )
    monkeypatch.setattr(orchestrator, "log_token_usage", AsyncMock())
    commit = AsyncMock()
    monkeypatch.setattr(orchestrator, "commit_conversation_turn", commit)
    create = AsyncMock(
        return_value=SimpleNamespace(
            usage=SimpleNamespace(prompt_tokens=100, completion_tokens=5),
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="new answer", tool_calls=None),
                )
            ],
        )
    )
    monkeypatch.setattr(
        orchestrator,
        "ai_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    reply, _, usage, _ = await orchestrator.process_with_mcp_tools(
        SimpleNamespace(),
        1,
        "tester",
        "new question",
        defer_persistence=True,
        source_message_id=12,
        discord_context={
            "recent_messages": [{"message_id": "10", "content": "old question"}]
        },
    )
    assert reply == "new answer"
    assert usage["prompt_tokens"] == 100
    assert usage["inference"]["requests"][-1]["context_tokens"] == 105
    commit.assert_not_awaited()
    turn = usage["_pending_turn"]
    assert (
        turn.user_content == "new question" and turn.assistant_content == "new answer"
    )
    assert turn.source_message_id == 12
    sent = create.await_args.kwargs["messages"]
    assert all("_discord_message_id" not in message for message in sent)
    assert json.dumps(sent).count("old question") == 1


@pytest.mark.asyncio
async def test_mention_keeps_other_mentions_and_separates_snapshot(
    queue_boundary, monkeypatch
):
    env = queue_boundary
    env.bot.user = SimpleNamespace(id=99, name="Nexo")
    snapshot = {
        "reply_target": None,
        "recent_messages": [{"message_id": "123", "content": "earlier"}],
    }
    metadata = {
        "reply_target_included": False,
        "reply_target_status": "not_a_reply",
        "recent_messages_included": 1,
    }
    monkeypatch.setattr(
        env.cog,
        "_build_mention_context",
        AsyncMock(return_value=(json.dumps(snapshot), metadata)),
    )
    message = SimpleNamespace(
        id=456,
        content="<@99> Please find <@77>",
        author=SimpleNamespace(id=2, name="tester", bot=False),
        channel=SimpleNamespace(id=11),
        mentions=[env.bot.user],
    )
    await env.cog.on_message(message)
    request = env.bot.message_queue.get_nowait()
    env.bot.message_queue.task_done()
    assert request.prompt == "Please find <@77>"
    assert request.options["discord_context"] == snapshot
    assert request.options["source_message_id"] == 456
