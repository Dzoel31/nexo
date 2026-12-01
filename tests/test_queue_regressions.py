import asyncio
import time

import pytest

from cogs.agent_orchestrator import QueuedLLMRequest
from tests.test_queue_lifecycle import queue_boundary as queue_boundary  # noqa: PLC0414 -- expose fixture


@pytest.mark.asyncio
async def test_concurrent_ask_positions_follow_accepted_fifo(queue_boundary):
    env = queue_boundary
    second_enqueued = asyncio.Event()

    class ObservedQueue(asyncio.Queue):
        def put_nowait(self, item):
            super().put_nowait(item)
            if item.prompt == "second":
                second_enqueued.set()

    env.bot.message_queue = ObservedQueue()
    env.bot.message_queue.put_nowait(
        QueuedLLMRequest(env.interaction(), "existing", time.time())
    )
    first_ctx, second_ctx = env.interaction(), env.interaction()
    entered, release = asyncio.Event(), asyncio.Event()

    async def hold_status(**kwargs):
        entered.set()
        await release.wait()

    first_ctx.edit_original_response.side_effect = hold_status
    first = asyncio.create_task(env.cog.ask.callback(env.cog, first_ctx, "first"))
    second = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        second = asyncio.create_task(
            env.cog.ask.callback(env.cog, second_ctx, "second")
        )
        await asyncio.wait_for(second_enqueued.wait(), 3)
    finally:
        release.set()
        await asyncio.wait_for(asyncio.gather(first, *([second] if second else [])), 3)
    order = []
    while not env.bot.message_queue.empty():
        order.append(env.bot.message_queue.get_nowait().prompt)
        env.bot.message_queue.task_done()
    statuses = [
        ctx.edit_original_response.await_args.kwargs["content"]
        for ctx in (first_ctx, second_ctx)
    ]
    assert order == ["existing", "first", "second"], {
        "order": order,
        "statuses": statuses,
    }
    assert "#1" in first_ctx.edit_original_response.await_args.kwargs["content"]
    assert "#2" in second_ctx.edit_original_response.await_args.kwargs["content"]
