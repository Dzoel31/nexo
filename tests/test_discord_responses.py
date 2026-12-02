import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import agent_orchestrator as module
from cogs.agent_orchestrator import _compaction_callbacks
from tests.test_queue_lifecycle import queue_boundary as queue_boundary  # noqa: PLC0414
from utils.discord_responses import build_response
from utils.inference_details import InferenceDetailsView


@pytest.mark.parametrize(
    "length,embeds,file",
    [(4096, 1, False), (4097, 2, False), (5000, 2, False), (5001, 1, True)],
)
def test_response_boundaries_preserve_full_text(length, embeds, file):
    text = "x" * length
    response = build_response(text, "usage")
    assert len(response.embeds) == embeds
    assert bool(response.full_text) is file
    assert all(len(embed.description) <= 4096 for embed in response.embeds)
    assert sum(map(len, response.embeds)) + 100 <= 6000
    if file:
        assert response.full_text == text
    else:
        assert "".join(embed.description for embed in response.embeds) == text


def test_splitting_closes_and_reopens_code_fences():
    text = "```python\n" + "print('hello')\n" * 310 + "```"
    assert 4096 < len(text) <= 5000
    response = build_response(text, "usage")
    first, second = [embed.description for embed in response.embeds]
    assert first.startswith("```python\n") and first.endswith("```")
    assert second.startswith("```python\n") and second.endswith("```")
    assert (first + second).count("print('hello')") == 310


@pytest.mark.parametrize("failure", [False, True])
@pytest.mark.parametrize("edit", [False, True])
def test_markdown_upload_is_complete_and_buffer_closes(failure, edit):
    text = "Penjelasan 🌱\n" * 500
    response = build_response(
        text, "usage", now=datetime(2026, 12, 2, 10, 30, 45, tzinfo=UTC)
    )
    assert response.filename == "nexo-response-20261202-173045.md"
    buffer = None
    try:
        with response.payload(edit=edit) as payload:
            attachment = payload["attachments"][0] if edit else payload["file"]
            buffer = attachment.fp
            assert buffer.read().decode("utf-8") == text
            assert not buffer.closed
            if failure:
                raise RuntimeError("synthetic send failure")
    except RuntimeError:
        assert failure
    assert buffer.closed
    # A fallback send receives a fresh stream even after the previous one failed.
    with response.payload() as payload:
        assert payload["file"].fp.read().decode("utf-8") == text


@pytest.mark.asyncio
async def test_footer_update_preserves_continuation_embeds_and_attachment():
    for text in ("x" * 4614, "x" * 6000):
        response = build_response(text, "usage")
        response.view = InferenceDetailsView({})
        message = SimpleNamespace(edit=AsyncMock())
        start, end = _compaction_callbacks(
            ctx_obj=None,
            sent_msg=message,
            embeds=response.embeds,
            base_footer="usage",
            is_interaction=False,
        )
        await start()
        await end(True)
        kwargs = message.edit.await_args.kwargs
        embeds = kwargs.get("embeds", [kwargs.get("embed")])
        assert len(embeds) == len(response.embeds)
        assert [e.description for e in embeds] == [
            e.description for e in response.embeds
        ]
        assert "Conversation history summarized" in embeds[0].footer.text
        assert "view" not in kwargs
        response.view.stop()
        assert "attachments" not in kwargs  # omission retains Discord attachments


@pytest.mark.asyncio
async def test_worker_retries_attachment_with_fresh_stream_then_persists(
    queue_boundary, monkeypatch
):
    env = queue_boundary
    ctx = env.interaction()
    pending = object()
    text = "Isi jawaban 🌱\n" * 600
    env.provider.return_value = (text, False, {"_pending_turn": pending}, 0)
    commit = AsyncMock()
    monkeypatch.setattr(module, "commit_conversation_turn", commit)
    streams = []
    target = SimpleNamespace(id=22, edit=AsyncMock())

    async def edit_original(**kwargs):
        if "attachments" in kwargs:
            assert isinstance(kwargs["view"], InferenceDetailsView)
            streams.append(kwargs["attachments"][0].fp)
            assert streams[-1].read().decode("utf-8") == text
            raise discord.NotFound(
                SimpleNamespace(status=404, reason="expired"), "expired"
            )

    async def fallback(**kwargs):
        assert isinstance(kwargs["view"], InferenceDetailsView)
        streams.append(kwargs["file"].fp)
        assert streams[-1].read().decode("utf-8") == text
        commit.assert_not_awaited()
        return target

    ctx.edit_original_response.side_effect = edit_original
    ctx.channel.send.side_effect = fallback
    env.cog._enqueue_request(
        module.QueuedLLMRequest(ctx, "question", module.time.time())
    )
    worker = asyncio.create_task(env.cog.worker())
    env.cog.worker_task = worker
    try:
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        commit.assert_awaited_once_with(pending, 22)
        assert len(streams) == 2 and streams[0] is not streams[1]
        assert all(stream.closed for stream in streams)
    finally:
        await env.cog.cog_unload()


@pytest.mark.asyncio
async def test_failed_delivery_does_not_persist_a_turn(queue_boundary, monkeypatch):
    env = queue_boundary
    ctx = env.interaction()
    env.provider.return_value = ("x" * 6000, False, {"_pending_turn": object()}, 0)
    commit = AsyncMock()
    monkeypatch.setattr(module, "commit_conversation_turn", commit)
    error = discord.HTTPException(
        SimpleNamespace(status=503, reason="unavailable"), "unavailable"
    )

    async def edit_original(**kwargs):
        if "attachments" in kwargs:
            raise error

    ctx.edit_original_response.side_effect = edit_original
    ctx.channel.send.side_effect = [error, None]
    env.cog._enqueue_request(
        module.QueuedLLMRequest(ctx, "question", module.time.time())
    )
    worker = asyncio.create_task(env.cog.worker())
    env.cog.worker_task = worker
    try:
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        commit.assert_not_awaited()
        assert env.cog._compaction_tasks == {}
    finally:
        await env.cog.cog_unload()
