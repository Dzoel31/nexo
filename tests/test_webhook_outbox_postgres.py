"""Opt-in PostgreSQL oracles; every case uses its own schema and real queries."""

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from db.models import WebhookOutboxJob
from db.repositories import webhook_outbox as outbox

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres_integration]


@pytest.mark.parametrize(
    ("status", "available_delta", "lease_delta", "eligible"),
    [
        ("pending", 0, None, True),
        ("pending", 1, -1, False),
        ("processing", -10, 1, False),
        ("processing", -10, 0, True),
        ("processing", -10, -1, True),
        ("failed", -10, -1, False),
        ("sent", -10, -1, False),
    ],
    ids=[
        "due",
        "future",
        "active-lease",
        "lease-boundary",
        "expired",
        "failed",
        "sent",
    ],
)
async def test_claim_selects_only_ready_or_expired_jobs(
    pg_outbox, status, available_delta, lease_delta, eligible
):
    job_id = await pg_outbox.job(
        status=status,
        available_at=pg_outbox.now + timedelta(seconds=available_delta),
        locked_until=pg_outbox.now + timedelta(seconds=lease_delta)
        if lease_delta is not None
        else None,
    )
    before = await pg_outbox.state(job_id)
    claimed = await outbox.claim_next_webhook_job()
    if eligible:
        assert claimed["id"] == job_id
        assert claimed["attempt_count"] == 1
        stored = await pg_outbox.state(job_id)
        assert stored["locked_until"] == pg_outbox.now + timedelta(seconds=30)
    else:
        assert claimed is None
        assert await pg_outbox.state(job_id) == before


async def test_claim_limits_one_job_and_orders_by_availability_then_creation(pg_outbox):
    newest = await pg_outbox.job(available_at=pg_outbox.now)
    later = await pg_outbox.job(available_at=pg_outbox.now - timedelta(seconds=5))
    earlier = await pg_outbox.job(
        available_at=pg_outbox.now - timedelta(seconds=5),
        created_at=pg_outbox.now - timedelta(seconds=10),
    )
    claimed = await outbox.claim_next_webhook_job()
    assert claimed["id"] == earlier
    assert (await pg_outbox.state(later))["status"] == "pending"
    assert (await pg_outbox.state(newest))["status"] == "pending"
    assert (await outbox.claim_next_webhook_job())["id"] == later
    assert (await outbox.claim_next_webhook_job())["id"] == newest
    assert await outbox.claim_next_webhook_job() is None


@pytest.mark.parametrize("second_job", [False, True], ids=["one-job", "two-jobs"])
async def test_claim_skips_locked_job_without_waiting(
    pg_outbox, monkeypatch, second_job
):
    first_id = await pg_outbox.job(available_at=pg_outbox.now - timedelta(seconds=1))
    second_id = await pg_outbox.job() if second_job else None
    acquired = asyncio.Event()
    release = asyncio.Event()
    session_count = 0

    def sessions():
        nonlocal session_count
        session = pg_outbox.sessions()
        session_count += 1
        if session_count == 1:
            execute = session.execute

            async def hold_selected_row(*args, **kwargs):
                result = await execute(*args, **kwargs)
                # PostgreSQL has executed SELECT FOR UPDATE; keep its transaction open.
                acquired.set()
                await release.wait()
                return result

            monkeypatch.setattr(session, "execute", hold_selected_row)
        return session

    monkeypatch.setattr(outbox, "async_session", sessions)
    first = asyncio.create_task(outbox.claim_next_webhook_job())
    try:
        await asyncio.wait_for(acquired.wait(), timeout=5)
        try:
            second = await asyncio.wait_for(outbox.claim_next_webhook_job(), timeout=2)
        except TimeoutError:
            pytest.fail("worker B waited for a locked job instead of skipping it")
        assert second["id"] == second_id if second_job else second is None
    finally:
        release.set()
        first_result = await asyncio.wait_for(first, timeout=5)
    assert first_result["id"] == first_id
    assert (await pg_outbox.state(first_id))["attempt_count"] == 1
    if second_job:
        assert (await pg_outbox.state(second_id))["attempt_count"] == 1
    assert await outbox.claim_next_webhook_job() is None


async def test_enqueue_is_idempotent_per_delivery_and_effect(pg_outbox):
    delivery = await pg_outbox.delivery()
    jobs = [
        {"job_type": "discord_notification", "payload": {"content": "test"}},
        {"job_type": "portainer_deployment", "payload": {"repo_key": "org/test"}},
    ]
    assert await outbox.enqueue_webhook_jobs(delivery, jobs) == 2
    assert await outbox.enqueue_webhook_jobs(delivery, jobs) == 0
    async with pg_outbox.sessions() as session:
        rows = (await session.scalars(select(WebhookOutboxJob))).all()
        assert len(rows) == 2
        assert {row.effect_key for row in rows} == {
            outbox.build_effect_key(j["job_type"], j["payload"]) for j in jobs
        }
        assert all(row.status == "pending" and row.attempt_count == 0 for row in rows)
    other = await pg_outbox.delivery()
    assert await outbox.enqueue_webhook_jobs(other, jobs) == 2


@pytest.mark.parametrize("status", ["failed", "pending", "processing", "sent"])
async def test_replay_revives_only_failed_effects(pg_outbox, status):
    delivery = await pg_outbox.delivery()
    jobs = [{"job_type": "discord_notification", "payload": {"content": "test"}}]
    assert await outbox.enqueue_webhook_jobs(delivery, jobs) == 1
    async with pg_outbox.sessions() as session, session.begin():
        job_id = await session.scalar(select(WebhookOutboxJob.id))
        await session.execute(
            update(WebhookOutboxJob).values(
                status=status,
                attempt_count=4,
                locked_until=pg_outbox.now + timedelta(seconds=5),
                available_at=pg_outbox.now - timedelta(seconds=5),
                last_error="TimeoutError",
            )
        )
    before = await pg_outbox.state(job_id)
    assert await outbox.enqueue_webhook_jobs(delivery, jobs) == 0
    after = await pg_outbox.state(job_id)
    if status == "failed":
        assert after["status"] == "pending"
        assert after["attempt_count"] == 0
        assert after["available_at"] == pg_outbox.now
        assert after["locked_until"] is None
        assert after["last_error"] is None
        assert after["payload"] == before["payload"]
    else:
        assert after == before


async def test_failure_is_scoped_to_its_delivery(pg_outbox):
    a = await pg_outbox.delivery("audit-a")
    b = await pg_outbox.delivery("audit-b")
    failed = await pg_outbox.job(delivery_id=a, status="processing", attempt_count=5)
    other = await pg_outbox.job(delivery_id=b, status="sent", attempt_count=1)
    other_before = await pg_outbox.state(other)
    assert (
        await outbox.fail_or_retry_webhook_job(failed, TimeoutError("private URL"))
        is True
    )
    assert await pg_outbox.delivery_status(a) == "failed"
    assert await pg_outbox.delivery_status(b) == "processing"
    assert await pg_outbox.state(other) == other_before
    stored = await pg_outbox.state(failed)
    assert stored["status"] == "failed"
    assert stored["locked_until"] is None
    assert stored["last_error"] == "TimeoutError"


async def test_completion_counts_only_failures_in_same_delivery(pg_outbox):
    a = await pg_outbox.delivery("audit-a")
    b = await pg_outbox.delivery("audit-b")
    a_failed = await pg_outbox.job(delivery_id=a, status="failed", attempt_count=5)
    a_sent = await pg_outbox.job(delivery_id=a, status="processing")
    b_sent = await pg_outbox.job(delivery_id=b, status="processing")
    await outbox.complete_webhook_job(a_sent)
    assert await pg_outbox.delivery_status(a) == "failed"
    assert await pg_outbox.delivery_status(b) == "processing"
    await outbox.complete_webhook_job(b_sent)
    assert await pg_outbox.delivery_status(b) == "accepted"
    assert (await pg_outbox.state(a_failed))["status"] == "failed"
    assert (await pg_outbox.state(a_sent))["sent_at"] == pg_outbox.now


async def test_terminal_failure_waits_for_other_effects(pg_outbox):
    delivery = await pg_outbox.delivery()
    failed = await pg_outbox.job(
        delivery_id=delivery, status="processing", attempt_count=5
    )
    pending = await pg_outbox.job(delivery_id=delivery)
    assert (
        await outbox.fail_or_retry_webhook_job(failed, RuntimeError("fake failure"))
        is True
    )
    assert await pg_outbox.delivery_status(delivery) == "processing"
    await outbox.complete_webhook_job(pending)
    assert await pg_outbox.delivery_status(delivery) == "failed"
