import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cogs.agent_orchestrator import AgentOrchestrator, QueuedLLMRequest


@pytest.mark.asyncio
async def test_queue_position_snapshot_counts_active_and_waiting_requests():
    queue = asyncio.Queue()
    bot_lock = asyncio.Lock()
    bot = SimpleNamespace(message_queue=queue, bot_lock=bot_lock)
    cog = AgentOrchestrator(bot)

    assert cog._queue_position_snapshot() == 0

    queue.put_nowait(object())
    first_snapshot = cog._queue_position_snapshot()
    queue.put_nowait(object())

    assert first_snapshot == 1
    assert cog._queue_position_snapshot() == 2

    await bot_lock.acquire()
    assert cog._queue_position_snapshot() == 3
    bot_lock.release()


def test_enqueue_does_not_edit_existing_position_messages():
    bot = SimpleNamespace(
        message_queue=asyncio.Queue(),
        bot_lock=asyncio.Lock(),
    )
    cog = AgentOrchestrator(bot)
    existing_status = SimpleNamespace(edit=AsyncMock())

    assert cog._enqueue_request(
        QueuedLLMRequest(
            context=object(),
            prompt="first",
            queued_at=0,
            status_message=existing_status,
        )
    )
    assert cog._enqueue_request(
        QueuedLLMRequest(
            context=object(),
            prompt="second",
            queued_at=0,
        )
    )

    assert bot.message_queue.qsize() == 2
    existing_status.edit.assert_not_awaited()
