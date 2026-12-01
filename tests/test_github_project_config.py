import json

import pytest

from utils import github_project_config as config


def _write_base_config(path, projects):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(projects), encoding="utf-8")


def test_runtime_route_crud_overlays_and_restores_tracked_defaults(
    tmp_path, monkeypatch
):
    base_path = tmp_path / "projects.json"
    overrides_path = tmp_path / "data" / "github_project_overrides.json"
    _write_base_config(
        base_path,
        {
            "org/base": {
                "team_name": "Base Team",
                "discord_channel_id": 101,
                "discord_role_id": 201,
            }
        },
    )
    monkeypatch.setattr(config, "PROJECTS_CONFIG_PATH", base_path)
    monkeypatch.setattr(config, "PROJECT_OVERRIDES_PATH", overrides_path)

    added = config.add_project_config("ORG/new-repo", 102, 202)
    assert added["mention_mode"] == "role"
    assert config.get_project_config("org/new-repo")["discord_channel_id"] == 102

    updated = config.update_project_config(
        "org/new-repo", channel_id=103, clear_role=True
    )
    assert updated["discord_channel_id"] == 103
    assert updated["discord_role_id"] is None
    assert updated["mention_mode"] == "none"

    config.delete_project_config("org/new-repo")
    assert config.get_project_config("org/new-repo") is None

    config.delete_project_config("org/base")
    assert config.get_project_config("org/base") is None
    restored = config.reset_project_config("org/base")
    assert restored["team_name"] == "Base Team"
    assert config.get_project_config("org/base")["discord_channel_id"] == 101


def test_runtime_everyone_and_alert_channel_overrides(tmp_path, monkeypatch):
    base_path = tmp_path / "projects.json"
    overrides_path = tmp_path / "data" / "github_project_overrides.json"
    _write_base_config(
        base_path,
        {
            "ksm-aiot-upnvj/nexo": {
                "discord_channel_id": 111,
                "discord_role_id": 222,
            }
        },
    )
    monkeypatch.setattr(config, "PROJECTS_CONFIG_PATH", base_path)
    monkeypatch.setattr(config, "PROJECT_OVERRIDES_PATH", overrides_path)

    route = config.add_project_config("org/new", 333, mention_mode="everyone")
    assert route["mention_mode"] == "everyone"
    assert config.get_unconfigured_repo_alert_channel_id() == 111

    config.set_unconfigured_repo_alert_channel(444)
    assert config.get_unconfigured_repo_alert_channel_id() == 444
    config.set_unconfigured_repo_alert_channel(None)
    assert config.get_unconfigured_repo_alert_channel_id() == 111

    stored = json.loads(overrides_path.read_text(encoding="utf-8"))
    assert stored["repositories"]["org/new"]["mention_mode"] == "everyone"


@pytest.mark.parametrize(
    ("repository", "channel_id", "role_id", "mention_mode"),
    [
        ("not-a-repo", 123, None, None),
        ("org/repo", 0, None, None),
        ("org/repo", 123, None, "role"),
        ("org/repo", 123, None, "unexpected"),
    ],
)
def test_invalid_route_values_are_rejected(
    tmp_path, monkeypatch, repository, channel_id, role_id, mention_mode
):
    base_path = tmp_path / "projects.json"
    overrides_path = tmp_path / "data" / "github_project_overrides.json"
    _write_base_config(base_path, {})
    monkeypatch.setattr(config, "PROJECTS_CONFIG_PATH", base_path)
    monkeypatch.setattr(config, "PROJECT_OVERRIDES_PATH", overrides_path)

    with pytest.raises(ValueError):
        config.add_project_config(repository, channel_id, role_id, mention_mode)
