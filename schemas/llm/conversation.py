"""LLM conversation payload contracts."""

from dataclasses import dataclass
from uuid import UUID

from pydantic import BaseModel, Field


@dataclass(frozen=True)
class PendingConversationTurn:
    conversation_id: UUID
    user_content: str
    assistant_content: str
    user_tokens: int
    assistant_tokens: int
    source_message_id: int | None = None


class LLMMessagePayload(BaseModel):
    """Standard message payload sent to an LLM."""

    role: str = Field(description="Role string recognized by the LLM API")
    content: str = Field(description="Prompt or response text")


class ConversationContext(BaseModel):
    """Previous summary and active messages supplied to an LLM."""

    summary: str | None = Field(
        default=None, description="Rolling conversation summary"
    )
    messages: list[LLMMessagePayload] = Field(
        default_factory=list, description="Recent messages within the token budget"
    )
