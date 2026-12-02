"""Render context and usage without conflating their different scopes."""

import copy
import logging

import discord

logger = logging.getLogger(__name__)


def _number(value, estimated=False):
    return (
        f"{'≈' if estimated else ''}{value:,}" if value is not None else "Unavailable"
    )


def inference_footer(usage, elapsed_s):
    telemetry = usage.get("inference", {})
    requests = telemetry.get("requests", [])
    parts = [f"⚡ {elapsed_s:.2f}s"]
    if requests:
        last = requests[-1]
        context = last["context_tokens"]
        limit = telemetry["context_window"]
        label = _number(context, last["context_estimated"])
        if limit > 0:
            label += f"/{limit:,} ({context / limit:.0%})"
        parts.append(f"Context {label}")
    else:
        parts.append("Context unavailable")
    output = usage.get("completion_tokens")
    if output is not None:
        parts.append(
            f"Output {_number(output, any(r['output_estimated'] for r in requests))}"
        )
    if requests:
        parts.append(f"Requests {len(requests)}")
    return " • ".join(parts)


def token_details(usage):
    telemetry = usage.get("inference", {})
    requests = telemetry.get("requests", [])
    embed = discord.Embed(title="📊 Detail token", color=discord.Color.blue())
    if requests:
        last = requests[-1]
        limit = telemetry["context_window"]
        context = _number(last["context_tokens"], last["context_estimated"])
        if limit > 0:
            context += f" / {limit:,} ({last['context_tokens'] / limit:.0%})"
        lines = [
            f"Input: {_number(last['input_tokens'], last['input_estimated'])}",
            f"Output: {_number(last['output_tokens'], last['output_estimated'])}",
            f"Context setelah generasi: {context}",
            f"Input dari cache: {_number(last['cached_tokens'])}",
        ]
        if last["cached_tokens"] is not None:
            lines.append(
                f"Input tanpa cache: {last['input_tokens'] - last['cached_tokens']:,}"
            )
        embed.add_field(name="Request terakhir", value="\n".join(lines), inline=False)
    else:
        embed.add_field(
            name="Request terakhir",
            value="Rincian konteks tidak tersedia untuk respons ini.",
            inline=False,
        )
    embed.add_field(
        name="Penggunaan seluruh turn",
        value=(
            f"Total input: {_number(usage.get('prompt_tokens'), any(r['input_estimated'] for r in requests))}\n"
            f"Total output: {_number(usage.get('completion_tokens'), any(r['output_estimated'] for r in requests))}\n"
            f"Jumlah request: {len(requests) if requests else 'Unavailable'}"
        ),
        inline=False,
    )
    if len(requests) > 1:
        embed.add_field(
            name="Per request: input / output",
            value="\n".join(
                f"{index}. {_number(item['input_tokens'], item['input_estimated'])} / "
                f"{_number(item['output_tokens'], item['output_estimated'])}"
                for index, item in enumerate(requests, start=1)
            ),
            inline=False,
        )
    embed.description = (
        "Context adalah kondisi request terakhir sebelum compaction, bukan total seluruh request "
        "atau jaminan ukuran request berikutnya.\n"
        "≈ menandakan estimasi. Token cache tetap termasuk konteks. "
        "Total input menghitung ulang konteks pada setiap request."
    )
    return embed


class InferenceDetailsView(discord.ui.View):
    def __init__(self, usage):
        super().__init__(timeout=900)
        self.usage = copy.deepcopy(usage)
        self.message = None

    @discord.ui.button(
        label="Detail token", emoji="📊", style=discord.ButtonStyle.secondary
    )
    async def details(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ):
        await interaction.response.send_message(
            embed=token_details(self.usage), ephemeral=True
        )

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                logger.debug("Could not disable expired token details button")
