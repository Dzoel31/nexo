from pathlib import Path
from types import SimpleNamespace

import pytest

from utils import gateway_server, github_project_config


class FakeCog:
    pass


class FakeBot:
    def __init__(self, cog=None):
        self.cog = cog

    def get_cog(self, name):
        return self.cog if name == "WebhookDeployCog" else None


def _repository_payload(owner, repository, action="created"):
    return {
        "action": action,
        "repository": {
            "name": repository,
            "full_name": f"{owner}/{repository}",
            "html_url": f"https://github.com/{owner}/{repository}",
        },
        "sender": {"login": "maintainer"},
    }


def _push_payload(full_name):
    owner = {
        "login": "org",
        "id": 1,
        "avatar_url": "https://github.com/images/avatar.png",
        "html_url": "https://github.com/org",
    }
    commit = {
        "id": "a" * 40,
        "message": "Update docs",
        "url": f"https://github.com/{full_name}/commit/{'a' * 40}",
        "author": {"name": "Maintainer", "email": "maintainer@example.com"},
        "committer": {"name": "Maintainer", "email": "maintainer@example.com"},
        "timestamp": "2026-12-01T00:00:00Z",
    }
    return {
        "ref": "refs/heads/main",
        "before": "0" * 40,
        "after": "a" * 40,
        "repository": {
            "name": full_name.rsplit("/", 1)[-1],
            "full_name": full_name,
            "private": False,
            "html_url": f"https://github.com/{full_name}",
            "owner": owner,
            "homepage": None,
        },
        "pusher": {"name": "Maintainer", "email": "maintainer@example.com"},
        "sender": owner,
        "created": False,
        "deleted": False,
        "forced": False,
        "compare": f"https://github.com/{full_name}/compare/{'0' * 40}...{'a' * 40}",
        "commits": [commit],
        "head_commit": commit,
    }


@pytest.fixture
def patch_gateway_io(monkeypatch, tmp_path):
    monkeypatch.setattr(
        gateway_server,
        "save_webhook_payload",
        lambda *_args, **_kwargs: tmp_path / "payload.json",
    )
    monkeypatch.setattr(gateway_server, "_bot", FakeBot(FakeCog()))


@pytest.mark.asyncio
async def test_new_unconfigured_repository_queues_one_developer_alert(
    monkeypatch, patch_gateway_io
):
    monkeypatch.setattr(gateway_server, "load_projects_config", dict)
    monkeypatch.setattr(
        gateway_server,
        "get_unconfigured_repo_alert_channel_id",
        lambda: 1520017240097951774,
    )
    jobs = []

    result = await gateway_server._process_verified_webhook(
        "repository",
        "delivery-1",
        _repository_payload("org", "new-repo"),
        jobs,
    )

    assert result["status"] == "unconfigured_repository_alert_queued"
    assert len(jobs) == 1
    assert jobs[0]["payload"]["target_channel_id"] == 1520017240097951774
    assert jobs[0]["payload"]["fallback_to_devlogs"] is False
    assert "org/new-repo" in jobs[0]["payload"]["message"]["content"]


@pytest.mark.asyncio
async def test_configured_repository_does_not_get_new_repo_alert(
    monkeypatch, patch_gateway_io
):
    monkeypatch.setattr(
        gateway_server,
        "load_projects_config",
        lambda: {"org/new-repo": {"discord_channel_id": 123}},
    )
    jobs = []

    result = await gateway_server._process_verified_webhook(
        "repository",
        "delivery-2",
        _repository_payload("org", "new-repo"),
        jobs,
    )

    assert result["status"] == "repository_already_configured"
    assert jobs == []


@pytest.mark.asyncio
async def test_deleted_repository_queues_developer_alert_without_removing_config(
    monkeypatch, patch_gateway_io
):
    monkeypatch.setattr(
        gateway_server,
        "load_projects_config",
        lambda: {"org/retired-repo": {"discord_channel_id": 123}},
    )
    monkeypatch.setattr(
        gateway_server,
        "get_unconfigured_repo_alert_channel_id",
        lambda: 1520017240097951774,
    )
    jobs = []

    result = await gateway_server._process_verified_webhook(
        "repository",
        "delivery-deleted",
        _repository_payload("org", "retired-repo", action="deleted"),
        jobs,
    )

    assert result["status"] == "repository_deleted_alert_queued"
    assert len(jobs) == 1
    assert jobs[0]["payload"]["target_channel_id"] == 1520017240097951774
    assert jobs[0]["payload"]["fallback_to_devlogs"] is False
    content = jobs[0]["payload"]["message"]["content"]
    assert "org/retired-repo" in content
    assert "Nexo's routing configuration is still saved" in content


@pytest.mark.asyncio
async def test_unconfigured_push_is_suppressed_without_devlog_fallback(
    monkeypatch, patch_gateway_io
):
    monkeypatch.setattr(gateway_server, "load_projects_config", dict)
    jobs = []

    await gateway_server._process_verified_webhook(
        "push", "delivery-3", _push_payload("org/unconfigured"), jobs
    )

    assert jobs == []


@pytest.mark.asyncio
async def test_unconfigured_unsupported_event_is_suppressed(
    monkeypatch, patch_gateway_io
):
    monkeypatch.setattr(gateway_server, "load_projects_config", dict)
    jobs = []

    result = await gateway_server._process_verified_webhook(
        "issues",
        "delivery-4",
        {"action": "opened", "repository": {"full_name": "org/unconfigured"}},
        jobs,
    )

    assert result["status"] == "unconfigured_repository_event_suppressed"
    assert jobs == []


@pytest.mark.asyncio
async def test_configured_push_routes_to_project_channel(monkeypatch, patch_gateway_io):
    monkeypatch.setattr(
        gateway_server,
        "load_projects_config",
        lambda: {
            "org/project": {
                "discord_channel_id": 321,
                "discord_role_id": 654,
                "title": "Project updated",
                "emoji": "🚀",
            }
        },
    )
    jobs = []

    await gateway_server._process_verified_webhook(
        "push", "delivery-5", _push_payload("org/project"), jobs
    )

    assert len(jobs) == 1
    assert jobs[0]["payload"]["target_channel_id"] == 321
    assert jobs[0]["payload"]["mention_mode"] == "none"
    assert jobs[0]["payload"]["mention_role_id"] is None


@pytest.mark.asyncio
async def test_plan_push_queues_staff_core_mention_in_private_channel(
    monkeypatch, patch_gateway_io, tmp_path
):
    monkeypatch.setattr(
        github_project_config,
        "PROJECTS_CONFIG_PATH",
        Path(__file__).resolve().parents[1] / "config/projects.json",
    )
    monkeypatch.setattr(
        github_project_config, "PROJECT_OVERRIDES_PATH", tmp_path / "overrides.json"
    )
    jobs = []
    await gateway_server._process_verified_webhook(
        "push", "delivery-plan-staff", _push_payload("ksm-aiot-upnvj/plan"), jobs
    )
    assert len(jobs) == 1
    payload = jobs[0]["payload"]
    assert payload["target_channel_id"] == 1492053578578264115
    assert payload["mention_mode"] == "role"
    assert payload["mention_role_id"] == 1492049177876893836
    content = payload["message"]["content"]
    assert "<@&1492049177876893836>" in content
    assert "@here" not in content and "@everyone" not in content


def test_repository_event_filter_allows_created_and_deleted_actions():
    assert gateway_server.should_send_event(
        "repository", SimpleNamespace(action="created")
    )
    assert gateway_server.should_send_event(
        "repository", SimpleNamespace(action="deleted")
    )
    assert not gateway_server.should_send_event(
        "repository", SimpleNamespace(action="archived")
    )
