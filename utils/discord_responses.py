"""Package complete chatbot answers within Discord's embed limits."""

import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from io import BytesIO

import discord

DESCRIPTION_LIMIT = 4096
INLINE_LIMIT = 5000
EMBED_TOTAL_LIMIT = 6000
TITLE = "✨ Nexo Response"
WIB = timezone(timedelta(hours=7))
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def _open_fence(text):
    opening = None
    for line in text.splitlines():
        match = FENCE.match(line)
        if not match:
            continue
        token, info = match.groups()
        if opening is None:
            opening = (token, line.strip())
        elif (
            token[0] == opening[0][0]
            and len(token) >= len(opening[0])
            and not info.strip()
        ):
            opening = None
    return opening


def _split(text, limit=DESCRIPTION_LIMIT):
    """Split at a readable boundary and close/reopen a code fence when needed."""
    if len(text) <= limit:
        return [text]
    budget = limit
    while budget > 0:
        boundary = max(text.rfind("\n\n", 0, budget), text.rfind("\n", 0, budget))
        if boundary < budget // 2:
            boundary = text.rfind(" ", 0, budget)
        if boundary < budget // 2:
            boundary = budget
        first, rest = text[:boundary], text[boundary:]
        opening = _open_fence(first)
        closing = "\n" + opening[0] if opening else ""
        if len(first) + len(closing) > limit:
            budget = limit - len(closing)
            continue
        second = (opening[1] + "\n" if opening else "") + rest.lstrip("\n")
        return [first + closing, second]
    return []


@dataclass
class ResponseDelivery:
    embeds: list[discord.Embed]
    full_text: str | None = None
    filename: str | None = None
    view: discord.ui.View | None = None

    @contextmanager
    def payload(self, *, edit=False):
        """Create a fresh upload stream for each send/edit attempt and always close it."""
        kwargs = (
            {"embed": self.embeds[0]}
            if len(self.embeds) == 1
            else {"embeds": self.embeds}
        )
        if self.view is not None:
            kwargs["view"] = self.view
        if self.full_text is None:
            yield kwargs
            return
        with BytesIO(self.full_text.encode("utf-8")) as buffer:
            attachment = discord.File(buffer, filename=self.filename)
            try:
                kwargs.update(
                    {"attachments": [attachment]} if edit else {"file": attachment}
                )
                yield kwargs
            finally:
                attachment.close()


def build_response(reply, footer, *, now=None):
    footer = footer[:1800]
    pieces = _split(reply) if len(reply) <= INLINE_LIMIT else []
    embeds = []
    for index, piece in enumerate(pieces):
        embeds.append(
            discord.Embed(
                title=TITLE if index == 0 else TITLE + " (continued)",
                description=piece,
                color=discord.Color.blue(),
            )
        )
    if embeds:
        embeds[0].set_footer(text=footer)
    # Reserve space for a later compaction status in the footer.
    if (
        embeds
        and all(len(embed.description) <= DESCRIPTION_LIMIT for embed in embeds)
        and sum(map(len, embeds)) + 100 <= EMBED_TOTAL_LIMIT
    ):
        return ResponseDelivery(embeds)

    notice = "\n\n📎 Jawaban lengkap tersedia di lampiran Markdown."
    preview_limit = min(
        DESCRIPTION_LIMIT, EMBED_TOTAL_LIMIT - len(TITLE) - len(footer) - 100
    ) - len(notice)
    pieces = _split(reply, preview_limit)
    preview = (
        pieces[0]
        if pieces and len(pieces[0]) <= preview_limit
        else "Jawaban lengkap tersedia di lampiran."
    )
    embed = discord.Embed(
        title=TITLE, description=preview + notice, color=discord.Color.blue()
    )
    embed.set_footer(text=footer)
    timestamp = (now or datetime.now(WIB)).astimezone(WIB)
    return ResponseDelivery(
        [embed], reply, f"nexo-response-{timestamp:%Y%m%d-%H%M%S}.md"
    )
