import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from cogs import agent_orchestrator as module


@pytest.mark.asyncio
async def test_compaction_single_flight_and_unload(monkeypatch):
    entered = asyncio.Queue()
    cancelled = []

    async def summarize(user_id, _client, **kwargs):
        key = (user_id, kwargs["channel_id"])
        entered.put_nowait(key)
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.append(key)

    monkeypatch.setattr(module, "check_and_trigger_rolling_summary", summarize)
    cog = module.AgentOrchestrator(SimpleNamespace())
    callbacks = {"on_start": AsyncMock(), "on_end": AsyncMock()}
    first = cog._schedule_compaction(1, 2, **callbacks)
    assert all(cog._schedule_compaction(1, 2, **callbacks) is first for _ in range(5))
    other = cog._schedule_compaction(1, 3, **callbacks)
    assert other is not first
    assert {await asyncio.wait_for(entered.get(), 2) for _ in range(2)} == {
        (1, 2),
        (1, 3),
    }
    await cog.cog_unload()
    assert first.cancelled() and other.cancelled()
    assert set(cancelled) == {(1, 2), (1, 3)}
    assert cog._compaction_tasks == {}


@pytest.mark.asyncio
async def test_failed_compaction_allows_another_attempt(monkeypatch):
    summarize = AsyncMock(side_effect=[RuntimeError("fake"), None])
    monkeypatch.setattr(module, "check_and_trigger_rolling_summary", summarize)
    cog = module.AgentOrchestrator(SimpleNamespace())
    callbacks = {"on_start": AsyncMock(), "on_end": AsyncMock()}
    first = cog._schedule_compaction(1, 2, **callbacks)
    with pytest.raises(RuntimeError):
        await first
    second = cog._schedule_compaction(1, 2, **callbacks)
    assert second is not first
    await second
    await cog.cog_unload()


@pytest.mark.asyncio
@pytest.mark.parametrize("interaction", [False, True])
async def test_delayed_footer_keeps_its_original_response(interaction):
    first, second = SimpleNamespace(edit=AsyncMock()), SimpleNamespace(edit=AsyncMock())
    ctx = SimpleNamespace(edit_original_response=AsyncMock())
    callbacks = []
    for target, content in [(first, "answer-1"), (second, "answer-2")]:
        callbacks.append(
            module._compaction_callbacks(
                ctx_obj=ctx,
                sent_msg=target,
                embed=discord.Embed(description=content),
                base_footer=content,
                is_interaction=interaction,
            )
        )
    await callbacks[0][1](True)
    first.edit.assert_awaited_once()
    second.edit.assert_not_awaited()
    embed = first.edit.await_args.kwargs["embed"]
    assert embed.description == "answer-1"
    assert embed.footer.text.startswith("answer-1")
    ctx.edit_original_response.assert_not_awaited()
