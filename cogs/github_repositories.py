"""Admin commands for GitHub repository notification routes."""

import logging

import discord
from discord import app_commands
from discord.ext import commands

from utils.auth_helper import has_permission
from utils.github_project_config import (
    add_project_config,
    delete_project_config,
    get_project_config,
    get_unconfigured_repo_alert_channel_id,
    list_project_configs,
    normalize_repository,
    reset_project_config,
    set_unconfigured_repo_alert_channel,
    update_project_config,
)

logger = logging.getLogger("github_repositories")

ALLOWED_ROLES = ["Leader", "Co-Leader", "Staff-Core", "Admin"]
MENTION_MODE_CHOICES = [
    app_commands.Choice(name="No mention", value="none"),
    app_commands.Choice(name="Configured role", value="role"),
    app_commands.Choice(name="@everyone", value="everyone"),
]


class GitHubRepositories(commands.Cog):
    """Manage GitHub webhook notification routing from Discord."""

    github_repo = app_commands.Group(
        name="github-repo",
        description="Manage GitHub repository notification routes.",
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @staticmethod
    def _authorized(interaction: discord.Interaction) -> bool:
        return has_permission(
            interaction,
            "administrator",
            allowed_roles=ALLOWED_ROLES,
        )

    @staticmethod
    def _channel_label(channel_id: int | None) -> str:
        return f"<#{channel_id}>" if channel_id else "not set"

    @staticmethod
    def _role_label(role_id: int | None) -> str:
        return f"<@&{role_id}>" if role_id else "none"

    async def _deny(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_message(
            "You do not have permission to manage GitHub routes.", ephemeral=True
        )

    async def _send_error(self, interaction: discord.Interaction, error: Exception):
        await interaction.response.send_message(f"❌ {error}", ephemeral=True)

    @github_repo.command(
        name="list", description="List configured GitHub repositories."
    )
    async def list_repositories(self, interaction: discord.Interaction):
        if not self._authorized(interaction):
            return await self._deny(interaction)

        entries = list_project_configs()
        if not entries:
            return await interaction.response.send_message(
                "No GitHub repositories are configured.", ephemeral=True
            )

        lines = []
        for repository, config in entries:
            channel_id = config.get("discord_channel_id")
            role_id = config.get("discord_role_id")
            mode = config.get("mention_mode") or "none"
            lines.append(
                f"• `{repository}` → {self._channel_label(channel_id)}; "
                f"role {self._role_label(role_id)}; mention `{mode}`"
            )
        output = "\n".join(lines)
        if len(output) > 1900:
            output = output[:1850] + "\n… list truncated; use `/github-repo show`."
        await interaction.response.send_message(output, ephemeral=True)

    @github_repo.command(name="show", description="Show a repository route.")
    @app_commands.describe(repository="GitHub repository in owner/name format.")
    async def show_repository(self, interaction: discord.Interaction, repository: str):
        if not self._authorized(interaction):
            return await self._deny(interaction)
        try:
            normalized = normalize_repository(repository)
            config = get_project_config(normalized)
            if config is None:
                raise ValueError(f"`{normalized}` is not configured.")
            role_id = config.get("discord_role_id")
            mode = config.get("mention_mode") or "none"
            await interaction.response.send_message(
                "\n".join(
                    [
                        f"Repository: `{normalized}`",
                        f"Channel: {self._channel_label(config.get('discord_channel_id'))}",
                        f"Role: {self._role_label(role_id)}",
                        f"Mention mode: `{mode}`",
                        f"Team: {config.get('team_name', 'not set')}",
                        f"Title: {config.get('title', 'not set')}",
                        f"Emoji: {config.get('emoji', 'not set')}",
                    ]
                ),
                ephemeral=True,
            )
        except (ValueError, RuntimeError) as error:
            await self._send_error(interaction, error)

    @github_repo.command(name="add", description="Add a GitHub repository route.")
    @app_commands.describe(
        repository="GitHub repository in owner/name format.",
        channel="Discord channel for repository notifications.",
        role="Optional role to mention.",
        mention_mode="Who Nexo may mention in these notifications.",
        team_name="Team name shown in the repository configuration.",
        title="Title used for successful deployment notifications.",
        emoji="Emoji used for successful deployment notifications.",
    )
    @app_commands.choices(mention_mode=MENTION_MODE_CHOICES)
    async def add_repository(
        self,
        interaction: discord.Interaction,
        repository: str,
        channel: discord.TextChannel,
        role: discord.Role | None = None,
        mention_mode: app_commands.Choice[str] | None = None,
        team_name: str | None = None,
        title: str | None = None,
        emoji: str | None = None,
    ):
        if not self._authorized(interaction):
            return await self._deny(interaction)
        try:
            mode = mention_mode.value if mention_mode else ("role" if role else "none")
            config = add_project_config(
                repository,
                channel.id,
                role.id if role else None,
                mode,
                team_name=team_name,
                title=title,
                emoji=emoji,
            )
            await interaction.response.send_message(
                f"✅ Added `{normalize_repository(repository)}` → {channel.mention}; "
                f"mention mode `{config['mention_mode']}`; "
                f"team `{config.get('team_name', 'not set')}`; "
                f"title `{config.get('title', 'not set')}`; "
                f"emoji {config.get('emoji', 'not set')}.",
                ephemeral=True,
            )
        except (ValueError, RuntimeError, OSError) as error:
            await self._send_error(interaction, error)

    @github_repo.command(name="update", description="Update a GitHub repository route.")
    @app_commands.describe(
        repository="Configured GitHub repository in owner/name format.",
        channel="New notification channel; omit to keep the current channel.",
        role="New role to mention; use clear_role to remove the current role.",
        clear_role="Remove the configured role.",
        mention_mode="Who Nexo may mention in these notifications.",
        team_name="New team name; omit to keep the current value.",
        title="New deployment notification title; omit to keep the current value.",
        emoji="New deployment notification emoji; omit to keep the current value.",
        clear_team_name="Remove the configured team name.",
        clear_title="Remove the configured deployment notification title.",
        clear_emoji="Remove the configured deployment notification emoji.",
    )
    @app_commands.choices(mention_mode=MENTION_MODE_CHOICES)
    async def update_repository(
        self,
        interaction: discord.Interaction,
        repository: str,
        channel: discord.TextChannel | None = None,
        role: discord.Role | None = None,
        clear_role: bool = False,
        mention_mode: app_commands.Choice[str] | None = None,
        team_name: str | None = None,
        title: str | None = None,
        emoji: str | None = None,
        clear_team_name: bool = False,
        clear_title: bool = False,
        clear_emoji: bool = False,
    ):
        if not self._authorized(interaction):
            return await self._deny(interaction)
        if clear_role and role is not None:
            return await interaction.response.send_message(
                "Choose either a new role or `clear_role`, not both.", ephemeral=True
            )
        if (
            channel is None
            and role is None
            and not clear_role
            and mention_mode is None
            and team_name is None
            and title is None
            and emoji is None
            and not clear_team_name
            and not clear_title
            and not clear_emoji
        ):
            return await interaction.response.send_message(
                "Provide at least one field to update.", ephemeral=True
            )
        try:
            config = update_project_config(
                repository,
                channel_id=channel.id if channel else None,
                role_id=role.id if role else None,
                clear_role=clear_role,
                mention_mode=mention_mode.value if mention_mode else None,
                team_name=team_name,
                title=title,
                emoji=emoji,
                clear_team_name=clear_team_name,
                clear_title=clear_title,
                clear_emoji=clear_emoji,
            )
            await interaction.response.send_message(
                f"✅ Updated `{normalize_repository(repository)}` → "
                f"{self._channel_label(config.get('discord_channel_id'))}; "
                f"role {self._role_label(config.get('discord_role_id'))}; "
                f"mention mode `{config['mention_mode']}`; "
                f"team `{config.get('team_name', 'not set')}`; "
                f"title `{config.get('title', 'not set')}`; "
                f"emoji {config.get('emoji', 'not set')}.",
                ephemeral=True,
            )
        except (ValueError, RuntimeError, OSError) as error:
            await self._send_error(interaction, error)

    @github_repo.command(name="delete", description="Disable a repository route.")
    @app_commands.describe(
        repository="Configured GitHub repository in owner/name format."
    )
    async def delete_repository(
        self, interaction: discord.Interaction, repository: str
    ):
        if not self._authorized(interaction):
            return await self._deny(interaction)
        try:
            normalized = normalize_repository(repository)
            delete_project_config(normalized)
            await interaction.response.send_message(
                f"✅ Disabled the GitHub route for `{normalized}`.", ephemeral=True
            )
        except (ValueError, RuntimeError, OSError) as error:
            await self._send_error(interaction, error)

    @github_repo.command(
        name="reset", description="Restore a repository's tracked default."
    )
    @app_commands.describe(
        repository="Repository whose runtime override should be removed."
    )
    async def reset_repository(self, interaction: discord.Interaction, repository: str):
        if not self._authorized(interaction):
            return await self._deny(interaction)
        try:
            normalized = normalize_repository(repository)
            config = reset_project_config(normalized)
            if config is None:
                await interaction.response.send_message(
                    f"✅ Removed the runtime route for `{normalized}`; it is now unconfigured.",
                    ephemeral=True,
                )
            else:
                await interaction.response.send_message(
                    f"✅ Restored `{normalized}` to its tracked default → "
                    f"{self._channel_label(config.get('discord_channel_id'))}.",
                    ephemeral=True,
                )
        except (ValueError, RuntimeError, OSError) as error:
            await self._send_error(interaction, error)

    @github_repo.command(
        name="set-alert-channel",
        description="Choose the channel for newly detected, unconfigured repositories.",
    )
    @app_commands.describe(channel="Channel for new-repository setup alerts.")
    async def set_alert_channel(
        self, interaction: discord.Interaction, channel: discord.TextChannel
    ):
        if not self._authorized(interaction):
            return await self._deny(interaction)
        try:
            set_unconfigured_repo_alert_channel(channel.id)
            await interaction.response.send_message(
                f"✅ New repository alerts will go to {channel.mention}.",
                ephemeral=True,
            )
        except (ValueError, RuntimeError, OSError) as error:
            await self._send_error(interaction, error)

    @github_repo.command(
        name="alert-channel",
        description="Show the current new-repository alert channel.",
    )
    async def show_alert_channel(self, interaction: discord.Interaction):
        if not self._authorized(interaction):
            return await self._deny(interaction)
        channel_id = get_unconfigured_repo_alert_channel_id()
        await interaction.response.send_message(
            f"New repository alerts: {self._channel_label(channel_id)}",
            ephemeral=True,
        )

    @github_repo.command(
        name="reset-alert-channel",
        description="Use the Nexo repository channel for new-repository alerts.",
    )
    async def reset_alert_channel(self, interaction: discord.Interaction):
        if not self._authorized(interaction):
            return await self._deny(interaction)
        try:
            set_unconfigured_repo_alert_channel(None)
            channel_id = get_unconfigured_repo_alert_channel_id()
            await interaction.response.send_message(
                f"✅ New repository alerts use the default channel: "
                f"{self._channel_label(channel_id)}.",
                ephemeral=True,
            )
        except (ValueError, RuntimeError, OSError) as error:
            await self._send_error(interaction, error)


async def setup(bot: commands.Bot):
    await bot.add_cog(GitHubRepositories(bot))
