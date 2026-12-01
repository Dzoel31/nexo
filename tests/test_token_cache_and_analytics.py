import asyncio
from collections import Counter, OrderedDict
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import text

from db.repositories.token_usage import (
    get_guild_token_leaderboard,
    get_user_token_stats,
    log_token_usage,
)
from db.session import async_session
from services.llm import token_counter
from services.llm.token_counter import count_token
from tests.conftest import requires_postgres


def test_parse_litellm_metadata_for_configured_model():
    payload = {
        "data": [
            {
                "model_name": "other-model",
                "litellm_params": {"tokenizer_with_hf_repo": "other/tokenizer"},
                "model_info": {"max_input_tokens": 4096},
            },
            {
                "model_name": "active-model",
                "litellm_params": {"tokenizer_with_hf_repo": "google/gemma-it"},
                "model_info": {"max_input_tokens": 8192},
            },
        ]
    }

    assert token_counter.parse_litellm_model_metadata(payload, "active-model") == (
        "google/gemma-it",
        8192,
    )


@pytest.mark.asyncio
async def test_context_budget_uses_resolved_model_limit_without_minimum_floor(
    monkeypatch,
):
    monkeypatch.setattr(token_counter, "_resolve_model_metadata", AsyncMock())
    monkeypatch.setattr(token_counter, "_RESOLVED_CONTEXT_WINDOW", 2048)

    (
        context_window,
        history_budget,
        retained_budget,
    ) = await token_counter.get_context_budget(prompt_overhead_tokens=500)

    assert context_window == 2048
    assert history_budget == 0
    assert retained_budget == 0


@pytest.mark.asyncio
async def test_context_budget_never_exceeds_configured_total_limit(monkeypatch):
    monkeypatch.setattr(token_counter, "_resolve_model_metadata", AsyncMock())
    monkeypatch.setattr(token_counter, "_RESOLVED_CONTEXT_WINDOW", 16384)
    monkeypatch.setattr(token_counter, "TOTAL_CONTEXT_WINDOW", 8192)

    context_window, _, _ = await token_counter.get_context_budget(
        prompt_overhead_tokens=500
    )

    assert context_window == 8192


@pytest.mark.asyncio
async def test_context_budget_uses_configured_limit_when_metadata_is_missing(
    monkeypatch,
):
    monkeypatch.setattr(token_counter, "_resolve_model_metadata", AsyncMock())
    monkeypatch.setattr(token_counter, "_RESOLVED_CONTEXT_WINDOW", None)
    monkeypatch.setattr(token_counter, "TOTAL_CONTEXT_WINDOW", 8192)

    context_window, _, _ = await token_counter.get_context_budget(
        prompt_overhead_tokens=500
    )

    assert context_window == 8192


@pytest.mark.asyncio
async def test_context_budget_includes_observed_estimation_margin(monkeypatch):
    monkeypatch.setattr(token_counter, "_resolve_model_metadata", AsyncMock())
    monkeypatch.setattr(token_counter, "_RESOLVED_CONTEXT_WINDOW", 8192)
    monkeypatch.setattr(token_counter, "_PROMPT_ESTIMATE_SAFETY_MARGIN", 200)

    _, history_budget, _ = await token_counter.get_context_budget(500)

    assert history_budget == 5268


def test_prompt_estimation_margin_waits_for_enough_samples(monkeypatch):
    monkeypatch.setattr(
        token_counter,
        "_PROMPT_ESTIMATE_GAPS",
        token_counter.deque(maxlen=token_counter.PROMPT_ESTIMATE_HISTORY_SIZE),
    )
    monkeypatch.setattr(token_counter, "_PROMPT_ESTIMATE_SAFETY_MARGIN", 128)

    for _ in range(token_counter.PROMPT_ESTIMATE_MIN_SAMPLES - 1):
        token_counter.record_prompt_token_usage(100, 400)
    assert token_counter.get_prompt_estimate_safety_margin() == 128

    gap = token_counter.record_prompt_token_usage(100, 400)

    assert gap == 300
    assert token_counter.get_prompt_estimate_safety_margin() == 364


def test_tokenizer_uses_local_cache_before_network(monkeypatch):
    tokenizer = MagicMock(chat_template="<chat template>")
    loader = MagicMock(side_effect=[OSError("cache miss"), tokenizer])
    monkeypatch.setattr(token_counter, "HF_HUB_OFFLINE", False)
    monkeypatch.setattr(token_counter.AutoTokenizer, "from_pretrained", loader)

    counter = token_counter.TokenCounter("google/gemma-it")

    assert counter.tokenizer is tokenizer
    assert loader.call_count == 2
    assert loader.call_args_list[0].kwargs["local_files_only"] is True
    assert loader.call_args_list[1].kwargs["local_files_only"] is False


def test_tokenizer_stays_local_in_offline_mode(monkeypatch):
    loader = MagicMock(side_effect=OSError("tokenizer is not cached"))
    monkeypatch.setattr(token_counter, "HF_HUB_OFFLINE", True)
    monkeypatch.setattr(token_counter.AutoTokenizer, "from_pretrained", loader)

    with pytest.raises(OSError, match="not cached"):
        token_counter.TokenCounter("google/gemma-it")

    loader.assert_called_once()
    assert loader.call_args.kwargs["local_files_only"] is True


@pytest.mark.asyncio
async def test_token_counter_uses_character_estimate_after_tokenizer_download_fails(
    monkeypatch, caplog
):
    model_name = "test/model-without-tokenizer"
    monkeypatch.setattr(
        token_counter, "_resolve_tokenizer_model", AsyncMock(return_value=model_name)
    )
    monkeypatch.setattr(
        token_counter,
        "_get_tokenizer",
        MagicMock(side_effect=OSError("download failed")),
    )
    monkeypatch.setattr(token_counter, "_TOKENIZER_LOAD_ERRORS", set())
    monkeypatch.setattr(token_counter, "_TOKEN_CACHE", token_counter.OrderedDict())
    monkeypatch.setattr(token_counter, "_INFLIGHT_TOKEN_REQUESTS", {})
    text = "tokenizer download failure fallback check"

    with caplog.at_level("WARNING", logger="token_counter"):
        result = await token_counter.count_token(text)

    assert result == len(text) // 4
    assert model_name in token_counter._TOKENIZER_LOAD_ERRORS
    assert "Token counter fallback selected" in caplog.text


@pytest.fixture
async def isolated_token_backend(monkeypatch):
    loop = asyncio.get_running_loop()
    backend = SimpleNamespace(
        calls=Counter(), started=asyncio.Event(), release=asyncio.Event(), blocked=set()
    )

    class FakeTokenizer:
        def count_text(self, text):
            backend.calls[text] += 1
            if text in backend.blocked:
                loop.call_soon_threadsafe(backend.started.set)
                # Coordinate the real to_thread boundary without sleeps or network.
                asyncio.run_coroutine_threadsafe(backend.release.wait(), loop).result(
                    timeout=5
                )
            return 100 + len(text)

    monkeypatch.setattr(token_counter, "_TOKEN_CACHE", OrderedDict())
    monkeypatch.setattr(token_counter, "_INFLIGHT_TOKEN_REQUESTS", {})
    monkeypatch.setattr(token_counter, "_TOKENIZERS", {"audit/fake": FakeTokenizer()})
    monkeypatch.setattr(token_counter, "_TOKENIZER_LOAD_ERRORS", set())
    monkeypatch.setattr(token_counter, "_MODEL_METADATA_RESOLVED", True)
    monkeypatch.setattr(token_counter, "_RESOLVED_TOKENIZER_MODEL", "audit/fake")
    monkeypatch.setattr(token_counter, "_MAX_CACHE_SIZE", 2)
    try:
        yield backend
    finally:
        backend.release.set()


@pytest.mark.asyncio
async def test_token_lru_cache_and_single_flight(isolated_token_backend):
    backend = isolated_token_backend
    assert await count_token("") == 0
    assert backend.calls == {}
    assert await count_token("a") == 101
    assert await count_token("a") == 101
    assert backend.calls == {"a": 1}

    backend.blocked.add("shared")
    leader = asyncio.create_task(count_token("shared"))
    waiters = []
    try:
        await asyncio.wait_for(backend.started.wait(), timeout=3)
        for _ in range(2):
            joined = asyncio.Event()

            async def join_shared(entered=joined):
                entered.set()
                return await count_token("shared")

            waiters.append(asyncio.create_task(join_shared()))
            await asyncio.wait_for(joined.wait(), timeout=3)
        # A different key makes progress while the shared key is still blocked.
        assert await asyncio.wait_for(count_token("different"), timeout=3) == 109
        assert not leader.done()
        assert backend.calls == {"a": 1, "shared": 1, "different": 1}
        backend.release.set()
        assert await asyncio.wait_for(asyncio.gather(leader, *waiters), timeout=3) == [
            106,
            106,
            106,
        ]
    finally:
        backend.release.set()
        await asyncio.gather(leader, *waiters, return_exceptions=True)
    assert backend.calls["shared"] == 1
    assert await count_token("shared") == 106
    assert backend.calls["shared"] == 1

    # Capacity two: touching shared makes different the least recently used key.
    assert await count_token("new") == 103
    assert await count_token("shared") == 106
    assert backend.calls["shared"] == 1
    assert await count_token("different") == 109
    assert backend.calls == {"a": 1, "shared": 1, "different": 2, "new": 1}


@pytest.mark.asyncio
async def test_cancelling_one_token_waiter_does_not_cancel_other_waiters(
    isolated_token_backend,
):
    backend = isolated_token_backend
    backend.blocked.add("shared")
    leader = asyncio.create_task(count_token("shared"))
    waiters = []
    try:
        await asyncio.wait_for(backend.started.wait(), timeout=3)
        for _ in range(2):
            joined = asyncio.Event()

            async def join_shared(entered=joined):
                entered.set()
                return await count_token("shared")

            waiters.append(asyncio.create_task(join_shared()))
            await asyncio.wait_for(joined.wait(), timeout=3)
        waiters[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiters[0]
        backend.release.set()
        results = await asyncio.wait_for(
            asyncio.gather(leader, waiters[1], return_exceptions=True), timeout=3
        )
        assert results == [106, 106], (
            "Cancelling one waiter must preserve the leader and surviving waiter"
        )
        assert backend.calls == {"shared": 1}
        assert await count_token("shared") == 106
        assert backend.calls == {"shared": 1}
    finally:
        backend.release.set()
        await asyncio.gather(leader, *waiters, return_exceptions=True)


@requires_postgres
@pytest.mark.asyncio
async def test_token_analytics_sql_aggregation():
    test_user_1 = 888111222333
    test_user_2 = 888111222444
    guild_id = 999888777666

    # Cleanup previous test records
    async with async_session() as session:
        await session.execute(
            text(
                "DELETE FROM token_usage_logs WHERE user_id IN (:u1, :u2) OR guild_id = :gid"
            ),
            {"u1": test_user_1, "u2": test_user_2, "gid": guild_id},
        )
        await session.commit()

    try:
        # Insert test records
        await log_token_usage(
            guild_id, test_user_1, "TesterAlpha", 1200, 250, 1450, 1500
        )
        await log_token_usage(
            guild_id, test_user_1, "TesterAlpha", 1500, 300, 1800, 1700
        )
        await log_token_usage(
            guild_id, test_user_2, "TesterBeta", 2000, 400, 2400, 2100
        )

        # Aggregate user stats
        stats = await get_user_token_stats(test_user_1)
        assert stats["total_prompt_tokens"] == 2700
        assert stats["total_completion_tokens"] == 550
        assert stats["total_tokens"] == 3250
        assert stats["interactions"] == 2
        assert stats["avg_tokens_per_interaction"] == 1625.0

        # Leaderboard aggregation
        leaderboard, summary = await get_guild_token_leaderboard(
            guild_id=guild_id, limit=5
        )
        assert summary["guild_total_tokens"] == 5650
        assert summary["guild_interactions"] == 3
        assert len(leaderboard) == 2
        assert leaderboard[0]["user_id"] == test_user_1
        assert leaderboard[1]["user_id"] == test_user_2

    finally:
        # Cleanup
        async with async_session() as session:
            await session.execute(
                text(
                    "DELETE FROM token_usage_logs WHERE user_id IN (:u1, :u2) OR guild_id = :gid"
                ),
                {"u1": test_user_1, "u2": test_user_2, "gid": guild_id},
            )
            await session.commit()
