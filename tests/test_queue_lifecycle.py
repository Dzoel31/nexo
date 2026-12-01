import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from cogs import agent_orchestrator as module
from cogs.agent_orchestrator import AgentOrchestrator, QueuedLLMRequest


class Typing:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False


@pytest.fixture
def queue_boundary(monkeypatch):
    bot = SimpleNamespace(
        message_queue=asyncio.Queue(maxsize=5),
        bot_lock=asyncio.Lock(),
        cached_mcp_tools=[{}],
    )
    monkeypatch.setattr(module, "check_llm_health", AsyncMock(return_value=(True, "")))
    monkeypatch.setattr(module, "check_and_trigger_rolling_summary", AsyncMock())
    provider = AsyncMock(
        return_value=("Answer", [], {"prompt_tokens": 1, "completion_tokens": 2}, 0.1)
    )
    monkeypatch.setattr(module, "process_with_mcp_tools", provider)
    cog = AgentOrchestrator(bot)

    def interaction():
        ctx = MagicMock(spec=discord.Interaction)
        ctx.user = SimpleNamespace(id=1, name="tester")
        ctx.response = SimpleNamespace(defer=AsyncMock())
        ctx.edit_original_response = AsyncMock()
        ctx.channel = SimpleNamespace(id=11, typing=Typing, send=AsyncMock())
        return ctx

    return SimpleNamespace(cog=cog, bot=bot, provider=provider, interaction=interaction)


async def stop(worker):
    worker.cancel()
    try:
        await worker
    except asyncio.CancelledError:
        pass


@pytest.mark.asyncio
async def test_full_queue_rejects_without_losing_existing_request(queue_boundary):
    env = queue_boundary
    env.bot.message_queue = asyncio.Queue(maxsize=1)
    existing = object()
    env.bot.message_queue.put_nowait(existing)
    ctx = env.interaction()
    await env.cog.ask.callback(env.cog, ctx, "new")
    assert env.bot.message_queue.qsize() == 1
    assert env.bot.message_queue.get_nowait() is existing
    env.bot.message_queue.task_done()
    assert "queue is full" in ctx.edit_original_response.await_args.kwargs["content"]


@pytest.mark.asyncio
async def test_worker_preserves_fifo_and_balances_task_done(queue_boundary):
    env = queue_boundary
    for prompt in ("first", "second"):
        assert env.cog._enqueue_request(
            QueuedLLMRequest(env.interaction(), prompt, time.time())
        )
    worker = asyncio.create_task(env.cog.worker())
    try:
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        assert [call.args[3] for call in env.provider.await_args_list] == [
            "first",
            "second",
        ]
    finally:
        await stop(worker)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [RuntimeError("fake backend error"), TimeoutError("fake backend timeout")],
    ids=["exception", "timeout"],
)
async def test_worker_recovers_after_provider_failure(queue_boundary, failure):
    env = queue_boundary
    first, second = env.interaction(), env.interaction()
    env.provider.side_effect = [failure, ("Recovered", [], {}, 0)]
    for ctx, prompt in ((first, "first"), (second, "second")):
        env.cog._enqueue_request(QueuedLLMRequest(ctx, prompt, time.time()))
    worker = asyncio.create_task(env.cog.worker())
    try:
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        assert env.provider.await_count == 2
        assert (
            "technical issue"
            in first.edit_original_response.await_args.kwargs["content"]
        )
        assert (
            second.edit_original_response.await_args.kwargs["embed"].description
            == "Recovered"
        )
    finally:
        await stop(worker)


@pytest.mark.asyncio
async def test_cancelling_active_worker_balances_queue_for_restart(queue_boundary):
    env = queue_boundary
    entered, release = asyncio.Event(), asyncio.Event()

    async def block(*args, **kwargs):
        entered.set()
        await release.wait()
        return "Answer", [], {}, 0

    env.provider.side_effect = block
    env.cog._enqueue_request(
        QueuedLLMRequest(env.interaction(), "cancelled", time.time())
    )
    worker = asyncio.create_task(env.cog.worker())
    try:
        await asyncio.wait_for(entered.wait(), 3)
    finally:
        await stop(worker)
    await asyncio.wait_for(env.bot.message_queue.join(), 3)
    env.provider.side_effect = None
    ctx = env.interaction()
    env.cog._enqueue_request(QueuedLLMRequest(ctx, "restart", time.time()))
    replacement = asyncio.create_task(env.cog.worker())
    try:
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        assert (
            ctx.edit_original_response.await_args.kwargs["embed"].description
            == "Answer"
        )
    finally:
        await stop(replacement)


@pytest.mark.asyncio
@pytest.mark.parametrize("expired", [True, False], ids=["expired-age", "not-found"])
async def test_worker_sends_fallback_for_expired_interaction(queue_boundary, expired):
    env = queue_boundary
    ctx = env.interaction()
    if not expired:
        ctx.edit_original_response.side_effect = discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"),
            {"message": "expired", "code": 10062},
        )
    env.cog._enqueue_request(
        QueuedLLMRequest(ctx, "fallback", time.time() - (851 if expired else 0))
    )
    worker = asyncio.create_task(env.cog.worker())
    try:
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        ctx.channel.send.assert_awaited_once()
        assert ctx.channel.send.await_args.kwargs["embed"].description == "Answer"
    finally:
        await stop(worker)


@pytest.mark.asyncio
async def test_worker_enforces_job_deadline_and_recovers(queue_boundary, monkeypatch):
    env = queue_boundary
    monkeypatch.setattr(module.settings, "LLM_JOB_TIMEOUT_SECONDS", 0.05)
    cancelled = asyncio.Event()

    async def provider(bot, user_id, user_name, prompt, **kwargs):
        if prompt == "timeout":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        return "Recovered", [], {}, 0

    env.provider.side_effect = provider
    contexts = [env.interaction(), env.interaction()]
    for ctx, prompt in zip(contexts, ["timeout", "next"]):
        env.cog._enqueue_request(QueuedLLMRequest(ctx, prompt, time.time()))
    worker = asyncio.create_task(env.cog.worker())
    try:
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        assert cancelled.is_set()
        assert (
            contexts[1].edit_original_response.await_args.kwargs["embed"].description
            == "Recovered"
        )
    finally:
        await stop(worker)


@pytest.mark.asyncio
async def test_worker_thinking_status_follows_completed_queued_status(queue_boundary):
    env = queue_boundary
    worker_acquired = asyncio.Event()

    class ObservedLock(asyncio.Lock):
        async def __aenter__(self):
            await super().__aenter__()
            worker_acquired.set()
            return self

    env.bot.bot_lock = ObservedLock()
    await env.bot.bot_lock.acquire()
    entered, release = asyncio.Event(), asyncio.Event()
    ctx = env.interaction()

    async def hold_queued_status(**kwargs):
        if "#1" in (kwargs.get("content") or ""):
            entered.set()
            await release.wait()

    ctx.edit_original_response.side_effect = hold_queued_status
    producer = asyncio.create_task(env.cog.ask.callback(env.cog, ctx, "first"))
    worker = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        worker = asyncio.create_task(env.cog.worker())
        env.bot.bot_lock.release()
        await asyncio.wait_for(worker_acquired.wait(), 3)
        assert ctx.edit_original_response.await_count == 1
        release.set()
        await asyncio.wait_for(producer, 3)
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        calls = ctx.edit_original_response.await_args_list
        assert "queued" in calls[0].kwargs["content"]
        assert "thinking" in calls[1].kwargs["content"]
        assert calls[-1].kwargs["embed"].description == "Answer"
    finally:
        release.set()
        await asyncio.gather(producer, return_exceptions=True)
        if worker:
            await stop(worker)
        if env.bot.bot_lock.locked():
            env.bot.bot_lock.release()


@pytest.mark.asyncio
async def test_mention_worker_reuses_status_created_after_queue_get(queue_boundary):
    env = queue_boundary
    got, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class ObservedQueue(asyncio.Queue):
        async def get(self):
            item = await super().get()
            got.set()
            return item

    env.bot.message_queue = ObservedQueue()
    env.bot.user = SimpleNamespace(id=99, name="Nexo")
    status = SimpleNamespace(edit=AsyncMock())
    status.edit.return_value = status

    async def history(**kwargs):
        for item in ():
            yield item

    channel = SimpleNamespace(id=11, history=history, typing=Typing, send=AsyncMock())

    async def reply(*args, **kwargs):
        entered.set()
        await release.wait()
        return status

    message = SimpleNamespace(
        author=SimpleNamespace(id=2, name="tester", bot=False),
        mentions=[env.bot.user],
        content="<@99> hello",
        clean_content="@Nexo hello",
        reference=None,
        channel=channel,
        reply=AsyncMock(side_effect=reply),
    )
    await env.bot.bot_lock.acquire()
    producer = asyncio.create_task(env.cog.on_message(message))
    worker = None
    try:
        await asyncio.wait_for(entered.wait(), 3)
        worker = asyncio.create_task(env.cog.worker())
        await asyncio.wait_for(got.wait(), 3)
        release.set()
        await asyncio.wait_for(producer, 3)
        env.bot.bot_lock.release()
        await asyncio.wait_for(env.bot.message_queue.join(), 3)
        message.reply.assert_awaited_once()
        assert "thinking" in status.edit.await_args_list[0].kwargs["content"]
        assert status.edit.await_args.kwargs["embed"].description == "Answer"
    finally:
        release.set()
        await asyncio.gather(producer, return_exceptions=True)
        if worker:
            await stop(worker)
        if env.bot.bot_lock.locked():
            env.bot.bot_lock.release()
