import asyncio
import os
import socket
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import uuid7

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from db.base import Base
from db.models import GitHubWebhookDelivery, WebhookOutboxJob
from db.repositories import webhook_outbox
from db.session import DATABASE_URL, engine


def is_postgres_available() -> bool:
    """Check if PostgreSQL database is reachable on the configured host/port."""
    try:
        parsed = urlparse(DATABASE_URL)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 5432
        with socket.create_connection((host, port), timeout=1.0):
            return True
    except OSError:
        return False


requires_postgres = pytest.mark.skipif(
    not is_postgres_available(),
    reason="PostgreSQL database is offline or unreachable",
)


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "postgres_integration: opt-in PostgreSQL tests using TEST_DATABASE_URL and isolated schemas",
    )


@pytest.fixture
def outbox_clock(monkeypatch):
    now = datetime(2026, 12, 1, 12, tzinfo=UTC)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    monkeypatch.setattr(webhook_outbox, "datetime", FixedDateTime)
    monkeypatch.setattr(
        webhook_outbox.settings, "GITHUB_WEBHOOK_OUTBOX_LEASE_SECONDS", 30
    )
    monkeypatch.setattr(
        webhook_outbox.settings, "GITHUB_WEBHOOK_OUTBOX_MAX_ATTEMPTS", 5
    )
    return now


@pytest.fixture
async def pg_outbox(monkeypatch, outbox_clock, record_property):
    """Use only UUID-named schema tables, even when the URL is a Dev database."""
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip(
            "Set TEST_DATABASE_URL to opt in to isolated PostgreSQL integration tests"
        )
    if not url.startswith("postgresql+asyncpg://"):
        pytest.fail("TEST_DATABASE_URL must use postgresql+asyncpg", pytrace=False)
    schema = "nexo_audit_" + uuid7().hex
    record_property("audit_schema", schema)
    test_engine = create_async_engine(
        url,
        execution_options={"schema_translate_map": {None: schema}},
        connect_args={"timeout": 5, "command_timeout": 10},
    )
    sessions = async_sessionmaker(test_engine, expire_on_commit=False)
    tables = [GitHubWebhookDelivery.__table__, WebhookOutboxJob.__table__]
    created = False
    try:
        async with test_engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(sync, tables=tables)
            )
        created = True
        monkeypatch.setattr(webhook_outbox, "async_session", sessions)

        async def delivery(delivery_id=None, status="processing"):
            delivery_id = delivery_id or "audit-" + uuid7().hex
            async with sessions() as session, session.begin():
                session.add(
                    GitHubWebhookDelivery(
                        delivery_id=delivery_id,
                        event="push",
                        status=status,
                        attempt_count=1,
                        received_at=outbox_clock,
                        updated_at=outbox_clock,
                    )
                )
            return delivery_id

        async def job(
            *,
            delivery_id=None,
            status="pending",
            available_at=None,
            locked_until=None,
            attempt_count=0,
            created_at=None,
        ):
            delivery_id = delivery_id or await delivery()
            job_id = uuid7()
            async with sessions() as session, session.begin():
                session.add(
                    WebhookOutboxJob(
                        id=job_id,
                        delivery_id=delivery_id,
                        effect_key=job_id.hex,
                        job_type="discord_notification",
                        payload={"test": job_id.hex},
                        status=status,
                        available_at=available_at or outbox_clock,
                        locked_until=locked_until,
                        attempt_count=attempt_count,
                        created_at=created_at or outbox_clock,
                        updated_at=outbox_clock,
                    )
                )
            return job_id

        async def state(job_id):
            async with sessions() as session:
                row = await session.get(WebhookOutboxJob, job_id)
                return {
                    column.name: getattr(row, column.name)
                    for column in row.__table__.columns
                }

        async def delivery_status(delivery_id):
            async with sessions() as session:
                return await session.scalar(
                    select(GitHubWebhookDelivery.status).where(
                        GitHubWebhookDelivery.delivery_id == delivery_id
                    )
                )

        yield SimpleNamespace(
            sessions=sessions,
            job=job,
            delivery=delivery,
            state=state,
            delivery_status=delivery_status,
            now=outbox_clock,
            schema=schema,
        )
    finally:
        try:
            if created:
                # No CASCADE: remove only the two tables this fixture owns.
                async with test_engine.begin() as connection:
                    await connection.run_sync(
                        lambda sync: Base.metadata.drop_all(sync, tables=tables)
                    )
                    await connection.execute(DropSchema(schema))
        finally:
            await test_engine.dispose()


@pytest.fixture(autouse=True, scope="function")
async def dispose_engine_after_test():
    yield
    await engine.dispose()

    pending = [t for t in asyncio.all_tasks() if t != asyncio.current_task()]
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    await asyncio.sleep(0)
