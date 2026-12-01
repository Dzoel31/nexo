import json
from pathlib import Path

import pytest

from utils import github_project_config as config


def _write_base_config(path, projects):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(projects), encoding="utf-8")


@pytest.fixture
def isolated_project_files(tmp_path, monkeypatch):
    base_path = tmp_path / "projects.json"
    overrides_path = tmp_path / "data" / "github_project_overrides.json"
    _write_base_config(
        base_path,
        {
            "org/a-disabled": {"discord_channel_id": 101},
            "org/z-active": {"discord_channel_id": 102},
            "org/base": {"discord_channel_id": 103, "title": "Base title"},
        },
    )
    monkeypatch.setattr(config, "PROJECTS_CONFIG_PATH", base_path)
    monkeypatch.setattr(config, "PROJECT_OVERRIDES_PATH", overrides_path)
    return base_path, overrides_path


@pytest.mark.parametrize("field", ["channel", "role", "alert"])
def test_negative_route_ids_are_rejected_without_writing(isolated_project_files, field):
    base_path, overrides_path = isolated_project_files
    original_base = base_path.read_bytes()

    with pytest.raises(ValueError, match="must be a positive ID"):
        if field == "channel":
            config.add_project_config("org/new", -1)
        elif field == "role":
            config.add_project_config("org/new", 123, role_id=-1)
        else:
            config.set_unconfigured_repo_alert_channel(-1)

    assert not overrides_path.exists()
    assert base_path.read_bytes() == original_base


@pytest.mark.parametrize("repository", ["./repo", "../repo", "org/.", "org/.."])
def test_dot_repository_segments_are_rejected(isolated_project_files, repository):
    _base_path, overrides_path = isolated_project_files

    with pytest.raises(ValueError, match="owner/repository"):
        config.add_project_config(repository, 123)

    assert not overrides_path.exists()


def test_updating_route_preserves_other_repository_tombstones(isolated_project_files):
    config.delete_project_config("org/a-disabled")
    assert config.get_project_config("org/a-disabled") is None

    config.update_project_config("org/z-active", channel_id=999)

    assert config.get_project_config("org/z-active")["discord_channel_id"] == 999
    assert config.get_project_config("org/a-disabled") is None
    assert config.get_project_config("org/base")["title"] == "Base title"


@pytest.mark.parametrize(
    "contents",
    [
        "{broken",
        "[]",
        '{"repositories": []}',
        '{"disabled_repositories": {}}',
        '{"repositories": {"not-a-repository": {}}}',
        '{"unconfigured_repo_alert_channel_id": -1}',
    ],
    ids=[
        "malformed-json",
        "wrong-root",
        "wrong-repositories",
        "wrong-disabled",
        "bad-key",
        "bad-alert",
    ],
)
def test_invalid_overrides_preserve_defaults_and_block_writes(
    isolated_project_files, contents
):
    base_path, overrides_path = isolated_project_files
    overrides_path.parent.mkdir(parents=True)
    overrides_path.write_text(contents, encoding="utf-8")
    original_base = base_path.read_bytes()
    original_overrides = overrides_path.read_bytes()

    assert config.get_project_config("org/base")["title"] == "Base title"
    assert config.get_project_config("org/z-active")["discord_channel_id"] == 102
    with pytest.raises(RuntimeError, match="configuration is invalid"):
        config.update_project_config("org/z-active", channel_id=999)

    assert base_path.read_bytes() == original_base
    assert overrides_path.read_bytes() == original_overrides


def test_failed_atomic_replace_preserves_previous_config(
    isolated_project_files, monkeypatch
):
    base_path, overrides_path = isolated_project_files
    config.add_project_config("org/runtime", 222)
    original_base = base_path.read_bytes()
    original_overrides = overrides_path.read_bytes()
    real_replace = config.os.replace

    def fail_override_replace(source, target, *args, **kwargs):
        if Path(target).resolve() == overrides_path.resolve():
            raise OSError("simulated override replacement failure")
        return real_replace(source, target, *args, **kwargs)

    monkeypatch.setattr(config.os, "replace", fail_override_replace)
    with pytest.raises(OSError, match="simulated override replacement failure"):
        config.update_project_config("org/runtime", channel_id=333)

    assert base_path.read_bytes() == original_base
    assert overrides_path.read_bytes() == original_overrides
    assert config.get_project_config("org/runtime")["discord_channel_id"] == 222
    assert set(overrides_path.parent.iterdir()) == {overrides_path}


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
