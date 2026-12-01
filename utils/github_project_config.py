"""Load and manage runtime GitHub project routing overrides."""

import json
import logging
import os
import re
import tempfile
from pathlib import Path
from threading import RLock
from typing import Any

logger = logging.getLogger("github_project_config")

PROJECTS_CONFIG_PATH = Path("config/projects.json")
PROJECT_OVERRIDES_PATH = Path("data/github_project_overrides.json")
DEFAULT_ALERT_REPOSITORY = "ksm-aiot-upnvj/nexo"
MENTION_MODES = {"none", "role", "everyone"}
_METADATA_FIELDS = frozenset({"team_name", "title", "emoji"})
_LEGACY_PLAN_REPOSITORY = "ksm-aiot-upnvj/plan"
_PLAN_STAFF_CORE_ROLE_ID = 1492049177876893836

_OVERRIDES_LOCK = RLock()
_REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def normalize_repository(repository: str) -> str:
    """Return a normalized owner/repository key or raise for invalid input."""
    value = repository.strip().strip("/")
    if not _REPOSITORY_PATTERN.fullmatch(value):
        raise ValueError("Repository must use the `owner/repository` format.")
    owner, name = value.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError("Repository must use the `owner/repository` format.")
    return f"{owner.lower()}/{name.lower()}"


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as file:
        return json.load(file)


def _read_base_projects() -> dict[str, dict[str, Any]]:
    try:
        raw = _read_json(PROJECTS_CONFIG_PATH, {})
    except (OSError, json.JSONDecodeError) as error:
        logger.error(
            "Could not load GitHub project defaults (%s)", type(error).__name__
        )
        return {}
    if not isinstance(raw, dict):
        logger.error("GitHub project defaults must be a JSON object")
        return {}
    return {
        normalize_repository(str(key)): value
        for key, value in raw.items()
        if isinstance(value, dict) and _is_repository_key(str(key))
    }


def _is_repository_key(value: str) -> bool:
    try:
        normalize_repository(value)
        return True
    except ValueError:
        return False


def _empty_overrides() -> dict[str, Any]:
    return {
        "repositories": {},
        "disabled_repositories": [],
        "unconfigured_repo_alert_channel_id": None,
    }


def _read_overrides(*, strict: bool = False) -> dict[str, Any]:
    try:
        raw = _read_json(PROJECT_OVERRIDES_PATH, _empty_overrides())
        if not isinstance(raw, dict):
            raise TypeError("Override file must contain a JSON object")
        repositories = raw.get("repositories", {})
        disabled = raw.get("disabled_repositories", [])
        if not isinstance(repositories, dict) or not isinstance(disabled, list):
            raise TypeError("Invalid repositories or disabled_repositories value")
        normalized_repositories: dict[str, dict[str, Any]] = {}
        for key, config in repositories.items():
            if not _is_repository_key(str(key)) or not isinstance(config, dict):
                raise ValueError("Invalid repository override entry")
            cleared_fields = config.get("cleared_fields", [])
            if not isinstance(cleared_fields, list) or any(
                not isinstance(field, str) or field not in _METADATA_FIELDS
                for field in cleared_fields
            ):
                raise ValueError("Invalid cleared metadata fields")
            normalized_repositories[normalize_repository(str(key))] = config
        normalized_disabled = [normalize_repository(str(key)) for key in disabled]
        alert_channel_id = raw.get("unconfigured_repo_alert_channel_id")
        if alert_channel_id is not None:
            alert_channel_id = _positive_id(alert_channel_id, "alert channel")
        return {
            "repositories": normalized_repositories,
            "disabled_repositories": normalized_disabled,
            "unconfigured_repo_alert_channel_id": alert_channel_id,
        }
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as error:
        logger.error(
            "Could not load GitHub project overrides (%s)", type(error).__name__
        )
        if strict:
            raise RuntimeError(
                "The runtime GitHub project configuration is invalid."
            ) from error
        return _empty_overrides()


def _positive_id(value: Any, field_name: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as error:
        raise ValueError(f"{field_name.capitalize()} must be a numeric ID.") from error
    if parsed <= 0:
        raise ValueError(f"{field_name.capitalize()} must be a positive ID.")
    return parsed


def _validate_route(config: dict[str, Any]) -> dict[str, Any]:
    route = dict(config)
    route["discord_channel_id"] = _positive_id(
        route.get("discord_channel_id"), "channel"
    )
    role_id = route.get("discord_role_id")
    route["discord_role_id"] = (
        _positive_id(role_id, "role") if role_id is not None else None
    )
    mode = str(route.get("mention_mode") or ("role" if role_id else "none")).lower()
    if mode not in MENTION_MODES:
        raise ValueError("Mention mode must be `none`, `role`, or `everyone`.")
    if mode == "role" and route["discord_role_id"] is None:
        raise ValueError("Role mention mode requires a configured role.")
    route["mention_mode"] = mode
    return route


def _apply_project_metadata(
    config: dict[str, Any],
    *,
    team_name: str | None = None,
    title: str | None = None,
    emoji: str | None = None,
) -> dict[str, Any]:
    """Add non-routing presentation fields when the caller supplied them."""
    result = dict(config)
    for field_name, value in (
        ("team_name", team_name),
        ("title", title),
        ("emoji", emoji),
    ):
        if value is not None:
            normalized = value.strip()
            if not normalized:
                raise ValueError(
                    f"{field_name.replace('_', ' ').capitalize()} cannot be empty."
                )
            result[field_name] = normalized
    return result


def _effective_project_config(
    repository: str, config: dict[str, Any]
) -> dict[str, Any]:
    """Apply field tombstones and the approved legacy plan-role migration."""
    route = dict(config)
    for field in route.pop("cleared_fields", []):
        route.pop(field, None)
    if (
        repository == _LEGACY_PLAN_REPOSITORY
        and route.get("discord_role_id") == "@here"
    ):
        route["discord_role_id"] = _PLAN_STAFF_CORE_ROLE_ID
        # Preserve explicit mention settings; old routes with no mode use the role.
        route.setdefault("mention_mode", "role")
    return route


def load_projects_config() -> dict[str, dict[str, Any]]:
    """Merge tracked defaults with persistent runtime overrides."""
    projects = _read_base_projects()
    with _OVERRIDES_LOCK:
        overrides = _read_overrides()
    for repository, config in overrides["repositories"].items():
        projects[repository] = {**projects.get(repository, {}), **config}
    for repository in overrides["disabled_repositories"]:
        projects.pop(repository, None)
    return {
        repository: _effective_project_config(repository, config)
        for repository, config in projects.items()
    }


def get_project_config(repository: str) -> dict[str, Any] | None:
    try:
        normalized = normalize_repository(repository)
    except ValueError:
        return None
    return load_projects_config().get(normalized)


def get_unconfigured_repo_alert_channel_id() -> int | None:
    with _OVERRIDES_LOCK:
        overrides = _read_overrides()
    if overrides["unconfigured_repo_alert_channel_id"]:
        return overrides["unconfigured_repo_alert_channel_id"]
    default_project = load_projects_config().get(DEFAULT_ALERT_REPOSITORY, {})
    channel_id = default_project.get("discord_channel_id")
    try:
        return _positive_id(channel_id, "alert channel") if channel_id else None
    except ValueError:
        logger.warning("Default unconfigured-repository alert channel is invalid")
        return None


def list_project_configs() -> list[tuple[str, dict[str, Any]]]:
    return sorted(load_projects_config().items())


def _write_overrides(overrides: dict[str, Any]) -> None:
    PROJECT_OVERRIDES_PATH.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=PROJECT_OVERRIDES_PATH.parent,
            prefix=f"{PROJECT_OVERRIDES_PATH.name}.",
            suffix=".tmp",
            delete=False,
        ) as file:
            temporary_name = file.name
            json.dump(overrides, file, indent=2, ensure_ascii=False)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        Path(temporary_name).replace(PROJECT_OVERRIDES_PATH)
    finally:
        if temporary_name and Path(temporary_name).exists():
            Path(temporary_name).unlink()


def _mutate_overrides(mutator):
    with _OVERRIDES_LOCK:
        overrides = _read_overrides(strict=True)
        result = mutator(overrides)
        _write_overrides(overrides)
        return result


def add_project_config(
    repository: str,
    channel_id: int,
    role_id: int | None = None,
    mention_mode: str | None = None,
    *,
    team_name: str | None = None,
    title: str | None = None,
    emoji: str | None = None,
) -> dict[str, Any]:
    normalized = normalize_repository(repository)
    route = _validate_route(
        {
            "discord_channel_id": channel_id,
            "discord_role_id": role_id,
            "mention_mode": mention_mode,
        }
    )
    route = _apply_project_metadata(
        route, team_name=team_name, title=title, emoji=emoji
    )

    def mutate(overrides):
        if normalized in load_projects_config():
            raise ValueError(f"`{normalized}` is already configured.")
        overrides["disabled_repositories"] = [
            key for key in overrides["disabled_repositories"] if key != normalized
        ]
        overrides["repositories"][normalized] = route
        return route

    return _mutate_overrides(mutate)


def update_project_config(
    repository: str,
    *,
    channel_id: int | None = None,
    role_id: int | None = None,
    clear_role: bool = False,
    mention_mode: str | None = None,
    team_name: str | None = None,
    title: str | None = None,
    emoji: str | None = None,
    clear_team_name: bool = False,
    clear_title: bool = False,
    clear_emoji: bool = False,
) -> dict[str, Any]:
    normalized = normalize_repository(repository)

    def mutate(overrides):
        effective = load_projects_config().get(normalized)
        if effective is None:
            raise ValueError(f"`{normalized}` is not configured.")
        current = dict(effective)
        cleared_fields = set(
            overrides["repositories"].get(normalized, {}).get("cleared_fields", [])
        )
        current.setdefault("mention_mode", "none")
        if channel_id is not None:
            current["discord_channel_id"] = channel_id
        if clear_role:
            current["discord_role_id"] = None
        elif role_id is not None:
            current["discord_role_id"] = role_id
        if mention_mode is not None:
            current["mention_mode"] = mention_mode
        elif (
            current.get("mention_mode") == "role"
            and current.get("discord_role_id") is None
        ):
            current["mention_mode"] = "none"
        for field_name, value, should_clear in (
            ("team_name", team_name, clear_team_name),
            ("title", title, clear_title),
            ("emoji", emoji, clear_emoji),
        ):
            if value is not None and should_clear:
                raise ValueError(
                    f"Choose either a new {field_name.replace('_', ' ')} or clear it, not both."
                )
            if should_clear:
                current.pop(field_name, None)
                cleared_fields.add(field_name)
            elif value is not None:
                current[field_name] = value
                cleared_fields.discard(field_name)
        if cleared_fields:
            current["cleared_fields"] = sorted(cleared_fields)
        route = _validate_route(current)
        route = _apply_project_metadata(
            route,
            team_name=route.get("team_name"),
            title=route.get("title"),
            emoji=route.get("emoji"),
        )
        overrides["disabled_repositories"] = [
            key for key in overrides["disabled_repositories"] if key != normalized
        ]
        overrides["repositories"][normalized] = route
        return _effective_project_config(normalized, route)

    return _mutate_overrides(mutate)


def delete_project_config(repository: str) -> None:
    normalized = normalize_repository(repository)

    def mutate(overrides):
        effective = load_projects_config()
        if normalized not in effective:
            raise ValueError(f"`{normalized}` is not configured.")
        overrides["repositories"].pop(normalized, None)
        if normalized in _read_base_projects():
            if normalized not in overrides["disabled_repositories"]:
                overrides["disabled_repositories"].append(normalized)
        else:
            overrides["disabled_repositories"] = [
                key for key in overrides["disabled_repositories"] if key != normalized
            ]

    _mutate_overrides(mutate)


def reset_project_config(repository: str) -> dict[str, Any] | None:
    normalized = normalize_repository(repository)

    def mutate(overrides):
        overrides["repositories"].pop(normalized, None)
        overrides["disabled_repositories"] = [
            key for key in overrides["disabled_repositories"] if key != normalized
        ]
        base = _read_base_projects().get(normalized)
        return _effective_project_config(normalized, base) if base is not None else None

    return _mutate_overrides(mutate)


def set_unconfigured_repo_alert_channel(channel_id: int | None) -> int | None:
    parsed = (
        _positive_id(channel_id, "alert channel") if channel_id is not None else None
    )

    def mutate(overrides):
        overrides["unconfigured_repo_alert_channel_id"] = parsed
        return parsed

    return _mutate_overrides(mutate)
