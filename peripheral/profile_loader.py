"""Load and resolve declarative Peripheral Profiles."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml


PROFILE_DIRECTORY = (
    Path(__file__).resolve().parents[1]
    / "tooling"
    / "metadata"
    / "peripheral_profiles"
)


class PeripheralProfileLoadError(ValueError):
    """Raised when a Peripheral Profile cannot be loaded or resolved."""


def load_profile(profile_path: Path) -> dict[str, Any]:
    """Load a Peripheral Profile from a YAML file."""

    try:
        with profile_path.open("r", encoding="utf-8") as profile_file:
            profile = yaml.safe_load(profile_file)

    except (OSError, yaml.YAMLError) as exc:
        raise PeripheralProfileLoadError(
            f"Unable to load Peripheral Profile '{profile_path}': {exc}"
        ) from exc

    if not isinstance(profile, dict):
        raise PeripheralProfileLoadError(
            f"Peripheral Profile '{profile_path}' must be a mapping."
        )

    for field in ("profile_id", "profile_version"):
        value = profile.get(field)

        if not isinstance(value, str) or not value.strip():
            raise PeripheralProfileLoadError(
                f"Peripheral Profile '{profile_path}' requires "
                f"a nonempty '{field}' string."
            )

    return profile


def load_profile_repository(
    profile_directory: Path = PROFILE_DIRECTORY,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Load and index Peripheral Profiles by identifier and version."""

    if not profile_directory.is_dir():
        raise PeripheralProfileLoadError(
            f"Peripheral Profile directory '{profile_directory}' "
            "does not exist."
        )

    profiles: dict[tuple[str, str], dict[str, Any]] = {}

    profile_paths = sorted(
        list(profile_directory.glob("*.yaml"))
        + list(profile_directory.glob("*.yml"))
    )

    for profile_path in profile_paths:
        profile = load_profile(profile_path)

        profile_key = (
            profile["profile_id"],
            profile["profile_version"],
        )

        if profile_key in profiles:
            raise PeripheralProfileLoadError(
                f"Duplicate Peripheral Profile "
                f"'{profile_key[0]}' version '{profile_key[1]}'."
            )

        profiles[profile_key] = profile

    return profiles


def resolve_profile(
    profile_id: str,
    profile_version: str,
    profile_directory: Path = PROFILE_DIRECTORY,
) -> dict[str, Any]:
    """Resolve a Peripheral Profile by identifier and version."""

    profiles = load_profile_repository(profile_directory)

    profile_key = (profile_id, profile_version)

    if profile_key not in profiles:
        raise PeripheralProfileLoadError(
            f"Peripheral Profile '{profile_id}' "
            f"version '{profile_version}' was not found."
        )

    return profiles[profile_key]


