"""Batch 3 regressions and approved metadata/legacy migration contracts."""

import json
from pathlib import Path

import pytest

from utils import github_project_config as config


@pytest.fixture
def isolated_legacy_projects(tmp_path, monkeypatch):
    base_path = tmp_path / "projects.json"
    overrides_path = tmp_path / "github_project_overrides.json"
    base_path.write_text(
        json.dumps(
            {
                "org/base": {
                    "discord_channel_id": 101,
                    "discord_role_id": 201,
                    "title": "Original title",
                    "team_name": "Original team",
                    "emoji": "📦",
                },
                "ksm-aiot-upnvj/plan": {
                    "discord_channel_id": 102,
                    "discord_role_id": "@here",
                    "title": "Original plan",
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "PROJECTS_CONFIG_PATH", base_path)
    monkeypatch.setattr(config, "PROJECT_OVERRIDES_PATH", overrides_path)


@pytest.mark.usefixtures("isolated_legacy_projects")
@pytest.mark.parametrize(
    ("field", "clear_option"),
    [
        ("title", "clear_title"),
        ("team_name", "clear_team_name"),
        ("emoji", "clear_emoji"),
    ],
    ids=["clear-title", "clear-team-name", "clear-emoji"],
)
def test_regression_cleared_metadata_stays_cleared_after_reload(field, clear_option):
    updated = config.update_project_config("org/base", **{clear_option: True})

    assert updated.get(field) is None
    reloaded = config.get_project_config("org/base")
    assert reloaded.get(field) is None


@pytest.mark.usefixtures("isolated_legacy_projects")
@pytest.mark.parametrize(
    ("option", "value", "stored_field"),
    [("title", "Updated plan", "title"), ("channel_id", 999, "discord_channel_id")],
    ids=["update-title", "update-channel"],
)
def test_regression_legacy_role_allows_unrelated_updates(option, value, stored_field):
    repository = "ksm-aiot-upnvj/plan"

    updated = config.update_project_config(repository, **{option: value})

    assert updated[stored_field] == value
    assert config.get_project_config(repository)[stored_field] == value


@pytest.mark.usefixtures("isolated_legacy_projects")
def test_clear_lifecycle_preserves_other_tombstones_and_reset_restores_defaults():
    config.update_project_config("org/base", clear_title=True, clear_emoji=True)
    updated = config.update_project_config("org/base", channel_id=999)
    assert "title" not in updated and "emoji" not in updated
    assert "cleared_fields" not in updated
    stored = json.loads(config.PROJECT_OVERRIDES_PATH.read_text())
    assert stored["repositories"]["org/base"]["cleared_fields"] == ["emoji", "title"]

    config.update_project_config("org/base", title=" New title ", clear_emoji=True)
    reloaded = config.get_project_config("org/base")
    assert reloaded["title"] == "New title"
    assert "emoji" not in reloaded
    assert "cleared_fields" not in reloaded
    stored = json.loads(config.PROJECT_OVERRIDES_PATH.read_text())
    assert stored["repositories"]["org/base"]["cleared_fields"] == ["emoji"]

    restored = config.reset_project_config("org/base")
    assert restored == config.get_project_config("org/base")
    assert restored["title"] == "Original title"
    assert restored["emoji"] == "📦"
    assert restored["discord_channel_id"] == 101


@pytest.mark.usefixtures("isolated_legacy_projects")
def test_setting_last_cleared_field_removes_tombstone():
    config.update_project_config("org/base", clear_title=True)
    config.update_project_config("org/base", title="Replacement")
    stored = json.loads(config.PROJECT_OVERRIDES_PATH.read_text())
    assert "cleared_fields" not in stored["repositories"]["org/base"]
    assert config.get_project_config("org/base")["title"] == "Replacement"


@pytest.mark.usefixtures("isolated_legacy_projects")
def test_runtime_only_route_clear_and_reset():
    config.add_project_config("org/runtime", channel_id=500, title="Runtime")
    config.update_project_config("org/runtime", clear_title=True)
    assert "title" not in config.get_project_config("org/runtime")
    assert config.reset_project_config("org/runtime") is None
    assert config.get_project_config("org/runtime") is None


@pytest.mark.usefixtures("isolated_legacy_projects")
@pytest.mark.parametrize("invalid", [None, "title", ["discord_channel_id"], [3]])
def test_invalid_cleared_fields_block_writes_without_overwriting(invalid):
    config.PROJECT_OVERRIDES_PATH.write_text(
        json.dumps({"repositories": {"org/base": {"cleared_fields": invalid}}}),
        encoding="utf-8",
    )
    original = config.PROJECT_OVERRIDES_PATH.read_bytes()
    assert config.get_project_config("org/base")["title"] == "Original title"
    with pytest.raises(RuntimeError, match="configuration is invalid"):
        config.update_project_config("org/base", title="Changed")
    assert config.PROJECT_OVERRIDES_PATH.read_bytes() == original


@pytest.mark.usefixtures("isolated_legacy_projects")
@pytest.mark.parametrize("mode", [None, "none"])
def test_persisted_plan_legacy_role_migrates_without_writes_on_read(mode):
    route = {"discord_role_id": "@here"}
    if mode is not None:
        route["mention_mode"] = mode
    config.PROJECT_OVERRIDES_PATH.write_text(
        json.dumps({"repositories": {"ksm-aiot-upnvj/plan": route}}), encoding="utf-8"
    )
    original = config.PROJECT_OVERRIDES_PATH.read_bytes()
    expected_mode = mode if mode is not None else "role"
    read = config.get_project_config("ksm-aiot-upnvj/plan")
    assert read["discord_role_id"] == 1492049177876893836
    assert read["mention_mode"] == expected_mode
    assert config.PROJECT_OVERRIDES_PATH.read_bytes() == original
    updated = config.update_project_config("ksm-aiot-upnvj/plan", title="New plan")
    assert updated["discord_role_id"] == 1492049177876893836
    stored = json.loads(config.PROJECT_OVERRIDES_PATH.read_text())
    assert (
        stored["repositories"]["ksm-aiot-upnvj/plan"]["discord_role_id"]
        == 1492049177876893836
    )
    assert (
        stored["repositories"]["ksm-aiot-upnvj/plan"]["mention_mode"] == expected_mode
    )
    restored = config.reset_project_config("ksm-aiot-upnvj/plan")
    assert restored == config.get_project_config("ksm-aiot-upnvj/plan")
    assert restored["discord_role_id"] == 1492049177876893836


@pytest.mark.usefixtures("isolated_legacy_projects")
def test_numeric_plan_role_override_is_preserved():
    config.update_project_config("ksm-aiot-upnvj/plan", role_id=555)
    assert config.get_project_config("ksm-aiot-upnvj/plan")["discord_role_id"] == 555


@pytest.mark.usefixtures("isolated_legacy_projects")
def test_legacy_migration_does_not_accept_new_here_roles_or_other_repositories():
    config.PROJECT_OVERRIDES_PATH.write_text(
        json.dumps({"repositories": {"org/base": {"discord_role_id": "@here"}}}),
        encoding="utf-8",
    )
    assert config.get_project_config("org/base")["discord_role_id"] == "@here"
    original = config.PROJECT_OVERRIDES_PATH.read_bytes()
    with pytest.raises(ValueError, match="numeric ID"):
        config.update_project_config("org/base", title="New")
    with pytest.raises(ValueError, match="numeric ID"):
        config.update_project_config("ksm-aiot-upnvj/plan", role_id="@here")
    with pytest.raises(ValueError, match="numeric ID"):
        config.add_project_config("org/new", channel_id=123, role_id="@here")
    assert config.PROJECT_OVERRIDES_PATH.read_bytes() == original


def test_tracked_plan_targets_staff_core_in_existing_private_channel():
    projects = json.loads(
        (Path(__file__).resolve().parents[1] / "config/projects.json").read_text(
            encoding="utf-8"
        )
    )
    assert projects["ksm-aiot-upnvj/plan"]["discord_role_id"] == 1492049177876893836
    assert projects["ksm-aiot-upnvj/plan"]["mention_mode"] == "role"
    assert projects["ksm-aiot-upnvj/plan"]["discord_channel_id"] == 1492053578578264115
