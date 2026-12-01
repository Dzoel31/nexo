import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid7

import pytest
from sqlalchemy import delete

from db.models import GitHubWebhookDelivery, WebhookOutboxJob
from db.repositories.webhook_outbox import (
    build_effect_key,
    claim_next_webhook_job,
    complete_webhook_job,
    fail_or_retry_webhook_job,
)
from db.session import async_session
from tests.conftest import requires_postgres
from utils import gateway_server


class AsyncContext:
    def __init__(self, value):
        self.value = value

    async def __aenter__(self):
        return self.value

    async def __aexit__(self, *_):
        return False


def test_effect_key_is_stable_and_scoped_to_job_type():
    payload = {"repo": "ksm-aiot-upnvj/nexo", "status": "success"}

    assert build_effect_key("notification", payload) == build_effect_key(
        "notification", {"status": "success", "repo": "ksm-aiot-upnvj/nexo"}
    )
    assert build_effect_key("notification", payload) != build_effect_key(
        "deployment", payload
    )


@pytest.mark.asyncio
@pytest.mark.postgres_integration
async def test_claim_reclaims_expired_processing_lease(pg_outbox):
    job_id = await pg_outbox.job(
        status="processing",
        attempt_count=1,
        locked_until=pg_outbox.now - timedelta(seconds=1),
    )
    claimed = await claim_next_webhook_job()
    assert claimed["id"] == job_id
    assert claimed["attempt_count"] == 2
    stored = await pg_outbox.state(job_id)
    assert stored["status"] == "processing"
    assert stored["locked_until"] == pg_outbox.now + timedelta(seconds=30)
    assert await claim_next_webhook_job() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attempt", "delay"),
    [(0, 1), (1, 1), (2, 2), (3, 4), (9, 256), (10, 300), (50, 300)],
)
async def test_retry_is_bounded_and_does_not_persist_error_details(
    monkeypatch, outbox_clock, attempt, delay
):
    now = outbox_clock
    monkeypatch.setattr(
        gateway_server.settings, "GITHUB_WEBHOOK_OUTBOX_MAX_ATTEMPTS", 100
    )
    job = SimpleNamespace(
        id=uuid7(),
        delivery_id="delivery-test",
        attempt_count=attempt,
        status="processing",
        locked_until=now + timedelta(seconds=10),
        updated_at=now,
        last_error=None,
        available_at=now,
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=job)
    session.begin.return_value = AsyncContext(session)
    monkeypatch.setattr(
        "db.repositories.webhook_outbox.async_session",
        lambda: AsyncContext(session),
    )

    terminal = await fail_or_retry_webhook_job(
        job.id, TimeoutError("request failed with secret URL")
    )

    assert terminal is False
    assert job.status == "pending"
    assert job.attempt_count == attempt
    assert job.available_at == now + timedelta(seconds=delay)
    assert job.updated_at == now
    assert job.locked_until is None
    assert job.last_error == "TimeoutError"


@pytest.mark.asyncio
async def test_retry_limit_marks_job_terminally_failed(monkeypatch):
    now = datetime.now(UTC)
    job = SimpleNamespace(
        id=uuid7(),
        delivery_id="delivery-test",
        attempt_count=5,
        status="processing",
        locked_until=now + timedelta(seconds=10),
        updated_at=now,
        last_error=None,
        available_at=now,
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=job)
    session.scalar = AsyncMock(side_effect=[0, 1])
    session.execute = AsyncMock()
    session.begin.return_value = AsyncContext(session)
    monkeypatch.setattr(
        "db.repositories.webhook_outbox.async_session",
        lambda: AsyncContext(session),
    )

    terminal = await fail_or_retry_webhook_job(job.id, RuntimeError("temporary"))

    assert terminal is True
    assert job.status == "failed"
    assert job.last_error == "RuntimeError"
    session.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_deployment_outbox_job_surfaces_portainer_failure_to_retry_worker(
    monkeypatch, outbox_clock
):
    failure = TimeoutError("private deployment URL")
    cog = SimpleNamespace(trigger_docker_compose=AsyncMock(side_effect=failure))
    bot = SimpleNamespace(get_cog=lambda _: cog, wait_until_ready=AsyncMock())
    job = {
        "id": uuid7(),
        "job_type": "portainer_deployment",
        "attempt_count": 2,
        "payload": {
            "repo_key": "ksm-aiot-upnvj/nexo",
            "repo_name": "nexo",
            "target_channel_id": 12345,
            "announcement_payload": {"content": "release"},
        },
    }

    retry_job = SimpleNamespace(
        id=job["id"],
        delivery_id="worker-test",
        attempt_count=2,
        status="processing",
        locked_until=outbox_clock,
        updated_at=outbox_clock,
        available_at=outbox_clock,
        last_error=None,
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=retry_job)
    session.begin.return_value = AsyncContext(session)
    monkeypatch.setattr(
        "db.repositories.webhook_outbox.async_session", lambda: AsyncContext(session)
    )
    claim = AsyncMock(side_effect=[job, asyncio.CancelledError()])
    complete = AsyncMock()
    monkeypatch.setattr(gateway_server, "claim_next_webhook_job", claim)
    monkeypatch.setattr(gateway_server, "complete_webhook_job", complete)
    # The imported production fail_or_retry function remains in use by the worker.
    # Metrics refresh is a separate DB boundary and has no role in this scenario.
    monkeypatch.setattr(
        gateway_server, "get_webhook_outbox_counts", AsyncMock(return_value={})
    )
    with pytest.raises(asyncio.CancelledError):
        await gateway_server.run_webhook_outbox_worker(bot)

    cog.trigger_docker_compose.assert_awaited_once_with(
        repo_key="ksm-aiot-upnvj/nexo",
        repo_name="nexo",
        target_channel_id=12345,
        announcement_payload={"content": "release"},
        notify_start=False,
        raise_on_failure=True,
    )
    complete.assert_not_awaited()
    session.get.assert_awaited_once_with(
        WebhookOutboxJob, job["id"], with_for_update=True
    )
    assert retry_job.status == "pending"
    assert retry_job.available_at == outbox_clock + timedelta(seconds=2)
    assert retry_job.locked_until is None
    assert retry_job.last_error == "TimeoutError"


@requires_postgres
@pytest.mark.asyncio
async def test_completed_delivery_is_failed_if_another_effect_failed():
    delivery_id = f"test-{uuid7()}"
    failed_job_id = uuid7()
    completed_job_id = uuid7()
    now = datetime.now(UTC)
    async with async_session() as session, session.begin():
        session.add(
            GitHubWebhookDelivery(
                delivery_id=delivery_id,
                event="push",
                status="processing",
                attempt_count=1,
                received_at=now,
                updated_at=now,
            )
        )
        session.add_all(
            [
                WebhookOutboxJob(
                    id=failed_job_id,
                    delivery_id=delivery_id,
                    effect_key="failed-effect",
                    job_type="discord_notification",
                    payload={},
                    status="failed",
                    attempt_count=5,
                    available_at=now,
                    created_at=now,
                    updated_at=now,
                ),
                WebhookOutboxJob(
                    id=completed_job_id,
                    delivery_id=delivery_id,
                    effect_key="successful-effect",
                    job_type="discord_notification",
                    payload={},
                    status="processing",
                    attempt_count=1,
                    available_at=now,
                    created_at=now,
                    updated_at=now,
                ),
            ]
        )

    try:
        await complete_webhook_job(completed_job_id)
        async with async_session() as session:
            delivery = await session.get(GitHubWebhookDelivery, delivery_id)
            assert delivery is not None
            assert delivery.status == "failed"
    finally:
        async with async_session() as session, session.begin():
            await session.execute(
                delete(WebhookOutboxJob).where(
                    WebhookOutboxJob.delivery_id == delivery_id
                )
            )
            await session.execute(
                delete(GitHubWebhookDelivery).where(
                    GitHubWebhookDelivery.delivery_id == delivery_id
                )
            )
