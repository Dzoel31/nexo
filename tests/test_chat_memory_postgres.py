"""Conversation regressions using only isolated UUID schemas."""

import asyncio
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from cogs import agent_orchestrator as cog_module
from db.base import Base
from db.models import Conversation, Message
from db.repositories import conversation as repository
from schemas.llm.conversation import PendingConversationTurn
from services.llm import context

pytestmark = pytest.mark.postgres_integration


@pytest.fixture
async def memory_db(monkeypatch, record_property):
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to opt in to isolated PostgreSQL tests")
    schema = "nexo_memory_test_" + uuid4().hex
    engine = create_async_engine(
        url,
        connect_args={
            "timeout": 5,
            "command_timeout": 10,
            "server_settings": {"search_path": schema},
        },
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    conv_id = uuid4()
    created = False
    try:
        async with engine.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.run_sync(
                lambda sync: Base.metadata.create_all(
                    sync, tables=[Conversation.__table__, Message.__table__]
                )
            )
        created = True
        record_property("audit_schema", schema)
        monkeypatch.setattr(repository, "async_session", sessions)
        monkeypatch.setattr(
            context, "get_context_budget", AsyncMock(return_value=(8192, 10, 4))
        )
        async with sessions() as session, session.begin():
            session.add(Conversation(id=conv_id, user_id=9001, channel_id=9002))

        async def state():
            async with sessions() as session:
                summary = await session.scalar(
                    text("SELECT summary FROM conversations")
                )
                rows = (
                    await session.execute(
                        text(
                            "SELECT content,discord_message_id FROM messages ORDER BY created_at,id"
                        )
                    )
                ).all()
                return summary, [tuple(row) for row in rows]

        turn = PendingConversationTurn(conv_id, "question", "answer", 5, 5, 11)
        yield SimpleNamespace(engine=engine, state=state, turn=turn, schema=schema)
    finally:
        if created:
            async with engine.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
                assert not await connection.scalar(
                    text(
                        "SELECT EXISTS(SELECT 1 FROM pg_namespace WHERE nspname=:schema)"
                    ),
                    {"schema": schema},
                )
        await engine.dispose()


def provider(content, reason="stop"):
    return SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(
                create=AsyncMock(
                    return_value=SimpleNamespace(
                        choices=[
                            SimpleNamespace(
                                finish_reason=reason,
                                message=SimpleNamespace(content=content),
                            )
                        ]
                    )
                )
            )
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content,reason", [("", "stop"), ("   ", "stop"), ("partial", "length")]
)
async def test_invalid_summary_does_not_delete_messages(memory_db, content, reason):
    await repository.persist_conversation_turn(memory_db.turn, 12)
    before = await memory_db.state()
    await context.check_and_trigger_rolling_summary(
        9001, provider(content, reason), channel_id=9002
    )
    assert await memory_db.state() == before


@pytest.mark.asyncio
async def test_summary_persistence_failure_rolls_back_both_changes(memory_db):
    await repository.persist_conversation_turn(memory_db.turn, 12)
    before = await memory_db.state()

    def fail_delete(
        conn, cursor, statement, parameters, execution_context, executemany
    ):
        if "DELETE FROM messages" in statement:
            raise RuntimeError("synthetic deletion failure")

    event.listen(memory_db.engine.sync_engine, "before_cursor_execute", fail_delete)
    try:
        await context.check_and_trigger_rolling_summary(
            9001, provider("valid summary"), channel_id=9002
        )
    finally:
        event.remove(memory_db.engine.sync_engine, "before_cursor_execute", fail_delete)
    assert await memory_db.state() == before


@pytest.mark.asyncio
async def test_single_flight_guards_real_compaction(memory_db, monkeypatch):
    await repository.persist_conversation_turn(memory_db.turn, 12)
    entered, release = asyncio.Event(), asyncio.Event()
    create = AsyncMock()

    async def summarize(**kwargs):
        entered.set()
        await release.wait()
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    finish_reason="stop",
                    message=SimpleNamespace(content="question and answer"),
                )
            ]
        )

    create.side_effect = summarize
    monkeypatch.setattr(
        cog_module,
        "ai_client",
        SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        ),
    )
    cog = cog_module.AgentOrchestrator(SimpleNamespace())
    callbacks = {"on_start": None, "on_end": None}
    task = cog._schedule_compaction(9001, 9002, **callbacks)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert cog._schedule_compaction(9001, 9002, **callbacks) is task
        release.set()
        await asyncio.wait_for(task, 5)
        assert create.await_count == 1
        assert await memory_db.state() == ("question and answer", [])
    finally:
        release.set()
        await cog.cog_unload()


@pytest.mark.asyncio
async def test_turn_origins_and_additive_migration(memory_db):
    filename = (
        Path(__file__).resolve().parents[1]
        / "migrations/versions/c5d7a2e91f04_track_conversation_message_sources.py"
    )
    spec = importlib.util.spec_from_file_location("message_origins", filename)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def migrate(connection):
        with Operations.context(MigrationContext.configure(connection)):
            migration.downgrade()
            migration.upgrade()

    async with memory_db.engine.begin() as connection:
        await connection.run_sync(migrate)
    await repository.persist_conversation_turn(memory_db.turn, 12)
    assert await memory_db.state() == (None, [("question", 11), ("answer", 12)])
