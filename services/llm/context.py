"""LLM conversation context selection and rolling summary orchestration."""

import inspect
import logging
from uuid import UUID

from config.settings import settings
from db.models import MessageRole
from db.repositories.conversation import (
    _compact_conversation,
    _with_context_data,
    persist_conversation_turn,
    persist_message,
)
from schemas.llm.conversation import LLMMessagePayload
from services.llm.token_counter import count_token, get_context_budget
from services.llm.turns import canonical_user_content, complete_turns, role_of

logger = logging.getLogger("chat_repository")


async def save_message(
    conversation_id: UUID,
    role: MessageRole,
    content: str,
    token_count: int | None = None,
):
    """Count tokens when needed, then persist a conversation message."""
    if token_count is None:
        token_count = await count_token(content)
    return await persist_message(conversation_id, role, content, token_count)


async def commit_conversation_turn(turn, assistant_message_id=None):
    await persist_conversation_turn(turn, assistant_message_id)


async def _canonical_rows(messages):
    rows = []
    for message in messages:
        row = dict(message)
        role = role_of(row)
        if role not in {"system", "user", "assistant", "tool"}:
            raise ValueError(f"Unsupported persisted message role: {role!r}")
        content = (
            canonical_user_content(row["content"]) if role == "user" else row["content"]
        )
        if content != row["content"] or row["token_count"] <= 0:
            row["token_count"] = await count_token(content)
        row["content"] = content
        rows.append(row)
    return rows


async def get_conversation_context(
    user_id: int,
    channel_id: int | None,
    *,
    prompt_overhead_tokens: int = 1400,
) -> tuple[str | None, list[dict], int]:
    """Build a token-budgeted LLM context from persisted conversation rows."""

    async def build_context(summary, sorted_messages):
        (
            _context_window,
            history_budget,
            _target_retain_tokens,
        ) = await get_context_budget(prompt_overhead_tokens)
        current_tokens = 0
        if summary:
            current_tokens += await count_token(summary)
            if current_tokens > history_budget:
                low, high = 0, len(summary)
                suffix = " [Summary truncated to fit the context budget.]"
                while low < high:
                    midpoint = (low + high + 1) // 2
                    if await count_token(summary[:midpoint] + suffix) <= history_budget:
                        low = midpoint
                    else:
                        high = midpoint - 1
                truncated_summary = summary[:low] + suffix
                if await count_token(truncated_summary) <= history_budget:
                    summary = truncated_summary
                    current_tokens = await count_token(summary)
                else:
                    summary = None
                    current_tokens = 0
        if not sorted_messages:
            return summary, [], current_tokens
        recent_selected = []
        turns = complete_turns(await _canonical_rows(sorted_messages))
        for turn in reversed(turns):
            turn_tokens = sum(message["token_count"] for message in turn)
            if current_tokens + turn_tokens > history_budget:
                break
            recent_selected.append(turn)
            current_tokens += turn_tokens
        recent_selected = [
            message for turn in reversed(recent_selected) for message in turn
        ]
        payloads = []
        for msg in recent_selected:
            raw_role = msg["role"]
            role_str = (
                raw_role.value if hasattr(raw_role, "value") else str(raw_role)
            ).lower()
            if role_str not in {"system", "user", "assistant", "tool"}:
                raise ValueError(f"Unsupported persisted message role: {raw_role!r}")
            payload = LLMMessagePayload(
                role=role_str, content=msg["content"]
            ).model_dump()
            if msg.get("discord_message_id") is not None:
                payload["_discord_message_id"] = msg["discord_message_id"]
            payloads.append(payload)
        logger.info(
            "Context loaded for user %s: %s messages (~%s tokens)",
            user_id,
            len(payloads),
            current_tokens,
        )
        return summary, payloads, current_tokens

    return await _with_context_data(user_id, channel_id, build_context)


async def check_and_trigger_rolling_summary(
    user_id: int,
    ai_client,
    *,
    channel_id: int | None,
    on_compaction_start=None,
    on_compaction_end=None,
):
    """Compact old conversation messages and persist the generated rolling summary."""
    end_callback_required = False
    compaction_succeeded = False

    async def compact(conv_row, sorted_messages):
        nonlocal end_callback_required
        if not sorted_messages:
            return None
        turns = complete_turns(await _canonical_rows(sorted_messages))
        if not turns:
            return None
        (
            _context_window,
            compaction_threshold,
            target_retain_tokens,
        ) = await get_context_budget(1400)
        turn_tokens = [
            sum(message["token_count"] for message in turn) for turn in turns
        ]
        if sum(turn_tokens) < compaction_threshold:
            return None
        retained_tokens = 0
        split_index = len(turns)
        for i in range(len(turns) - 1, -1, -1):
            if retained_tokens + turn_tokens[i] > target_retain_tokens:
                break
            retained_tokens += turn_tokens[i]
            split_index = i
        to_summarize = []
        summary_input_tokens = 0
        for turn, tokens in zip(
            turns[:split_index], turn_tokens[:split_index], strict=True
        ):
            if summary_input_tokens + tokens > compaction_threshold:
                break
            to_summarize.extend(turn)
            summary_input_tokens += tokens
        if not to_summarize:
            return None
        if callable(on_compaction_start):
            try:
                result = on_compaction_start()
                if inspect.isawaitable(result):
                    await result
            except Exception as cb_err:  # noqa: BLE001
                logger.warning("Error in on_compaction_start callback: %s", cb_err)
        old_dialogue = "\n".join(
            [
                f"{(m['role'].value if hasattr(m['role'], 'value') else str(m['role'])).upper()}: {m['content']}"
                for m in to_summarize
            ]
        )
        previous_summary = (
            f"Previous summary:\n{conv_row['summary']}\n\n"
            if conv_row["summary"]
            else ""
        )
        summarize_prompt = [
            {
                "role": "system",
                "content": "You're an AI memory summarizer. Your job is to combine and summarize the following conversation concisely, clearly, and factually. Focus on names, facts, preferences, topics discussed, and important decisions. Don't be long-winded.",
            },
            {
                "role": "user",
                "content": f"{previous_summary}Conversation to summarize:\n{old_dialogue}\n\nMake a concise summary of the conversation above:",
            },
        ]
        end_callback_required = True
        try:
            response = await ai_client.chat.completions.create(
                model=settings.LLM_MODEL_NAME,
                messages=summarize_prompt,
                max_completion_tokens=400,
                temperature=0.3,
                reasoning_effort="none",
            )
            choice = response.choices[0]
            content = choice.message.content
            if (
                getattr(choice, "finish_reason", "stop") != "stop"
                or not isinstance(content, str)
                or not content.strip()
            ):
                logger.warning(
                    "Rejected unusable conversation summary for user %s", user_id
                )
                return None
            new_summary = content.strip()
            to_delete_ids = [message["id"] for message in to_summarize]
            return (
                new_summary,
                to_delete_ids,
                len(to_summarize),
                summary_input_tokens,
            )
        except Exception as error:  # noqa: BLE001
            logger.error(
                "Failed to execute rolling summary for user %s: %s", user_id, error
            )
            return None

    try:
        result = await _compact_conversation(user_id, channel_id, compact)
        if result:
            compaction_succeeded = True
            logger.info(
                "Rolling summary completed for user %s. Summarized & purged %s messages (~%s tokens saved).",
                user_id,
                result[2],
                result[3],
            )
    except Exception as error:  # noqa: BLE001
        logger.error(
            "Failed to execute rolling summary for user %s: %s", user_id, error
        )
    finally:
        if end_callback_required and callable(on_compaction_end):
            try:
                callback_result = on_compaction_end(compaction_succeeded)
                if inspect.isawaitable(callback_result):
                    await callback_result
            except Exception as cb_err:  # noqa: BLE001
                logger.warning("Error in on_compaction_end callback: %s", cb_err)
