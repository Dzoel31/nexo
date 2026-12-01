import pytest

from cogs.webhook_deploy import WebhookDeployCog


class FakeChannel:
    def __init__(self):
        self.send_kwargs = None

    async def send(self, **kwargs):
        self.send_kwargs = kwargs


class FakeBot:
    def __init__(self, channel):
        self.channel = channel

    def get_channel(self, _channel_id):
        return self.channel


@pytest.mark.asyncio
async def test_everyone_mode_explicitly_allows_everyone_mentions():
    channel = FakeChannel()
    cog = WebhookDeployCog(FakeBot(channel))

    await cog.send_discord_notification(
        {"content": "Repo updated"},
        target_channel_id=123,
        mention_mode="everyone",
    )

    assert channel.send_kwargs["content"] == "@everyone\nRepo updated"
    assert channel.send_kwargs["allowed_mentions"].everyone is True
    assert channel.send_kwargs["allowed_mentions"].roles is False
    assert channel.send_kwargs["allowed_mentions"].users is False


@pytest.mark.asyncio
async def test_role_mode_only_allows_the_configured_role():
    channel = FakeChannel()
    cog = WebhookDeployCog(FakeBot(channel))

    await cog.send_discord_notification(
        {"content": "<@&456> Repo updated"},
        target_channel_id=123,
        mention_mode="role",
        mention_role_id=456,
    )

    allowed_mentions = channel.send_kwargs["allowed_mentions"]
    assert allowed_mentions.everyone is False
    assert [role.id for role in allowed_mentions.roles] == [456]
    assert allowed_mentions.users is False


@pytest.mark.asyncio
async def test_none_mode_blocks_all_configured_mentions():
    channel = FakeChannel()
    cog = WebhookDeployCog(FakeBot(channel))

    await cog.send_discord_notification(
        {"content": "@everyone <@&456> Repo updated"},
        target_channel_id=123,
        mention_mode="none",
    )

    allowed_mentions = channel.send_kwargs["allowed_mentions"]
    assert allowed_mentions.everyone is False
    assert allowed_mentions.roles is False
    assert allowed_mentions.users is False
