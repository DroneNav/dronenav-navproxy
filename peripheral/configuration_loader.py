"""Load Aircraft Peripheral configuration for the Peripheral Manager."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from types import MappingProxyType

from app.services.aircraft_peripheral_service import (
    get_aircraft_peripherals_by_aircraft,
    get_peripheral_profile,
)

from app.navproxy.peripheral.profile_validator import (
    validate_parameter_values,
)

from app.navproxy.peripheral.models import (
    PeripheralInstallation,
    PeripheralRuntimeStatus,
    PeripheralRegistryEntry,
)

from app.navproxy.peripheral.peripheral_constants import (
    ConfigurationStatus,
    AvailabilityStatus,
    VerificationStatus,
)


def freeze_configuration(value: Any) -> Any:
    """Recursively convert configuration into immutable structures."""

    if isinstance(value, dict):
        return MappingProxyType({
            key: freeze_configuration(item)
            for key, item in value.items()
        })

    if isinstance(value, list):
        return tuple(
            freeze_configuration(item)
            for item in value
        )

    return value


def thaw_configuration(value: Any) -> Any:
    """Create a mutable copy of an immutable configuration."""

    if isinstance(value, MappingProxyType):
        return {
            key: thaw_configuration(item)
            for key, item in value.items()
        }

    if isinstance(value, tuple):
        return [
            thaw_configuration(item)
            for item in value
        ]

    return value


def resolve_installation_configuration(
    record: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Resolve and validate an installed peripheral configuration."""

    profile = get_peripheral_profile(
        record["profile_id"],
        record["profile_version"],
    )

    installation_parameters = validate_parameter_values(
        definitions=profile["installation_parameters"],
        supplied_values=record["installation_parameters"],
        context="Peripheral installation",
    )

    return profile, installation_parameters


def build_registry_entry(
    record: dict[str, Any],
) -> PeripheralRegistryEntry:
    """Construct a registry entry for an installed peripheral."""

    profile = None
    installation_parameters = record["installation_parameters"]

    safety_critical = record.get("safety_critical")

    configuration_status = ConfigurationStatus.INVALID
    diagnostic_message = None

    try:
        if not isinstance(safety_critical, bool):
            raise ValueError(
                "safety_critical must be a boolean."
            )

        profile, installation_parameters = (
            resolve_installation_configuration(record)
        )

        configuration_status = ConfigurationStatus.CONFIGURED

    except Exception as exc:
        diagnostic_message = (
            f"{type(exc).__name__}: {exc}"
        )

    installation = PeripheralInstallation(
        aircraft_peripheral_id=record["aircraft_peripheral_id"],
        aircraft_id=record["aircraft_id"],
        peripheral_name=record["peripheral_name"],
        profile_id=record["profile_id"],
        profile_version=record["profile_version"],
        installation_parameters=freeze_configuration(
            installation_parameters
        ),
        safety_critical=(
            safety_critical
            if isinstance(safety_critical, bool)
            else True
        ),
        operational_status=record["operational_status"],
        profile=freeze_configuration(profile),
    )

    availability_status = AvailabilityStatus.UNKNOWN
    verification_status = VerificationStatus.UNKNOWN

    if (
        configuration_status == ConfigurationStatus.INVALID
        or installation.operational_status != "active"
    ):
        availability_status = AvailabilityStatus.NOT_APPLICABLE
        verification_status = VerificationStatus.NOT_APPLICABLE

    elif profile.get("verification", {}).get("mechanism") == "none":
        verification_status = VerificationStatus.NOT_SUPPORTED

    runtime_status = PeripheralRuntimeStatus(
        configuration_status=configuration_status,
        availability_status=availability_status,
        verification_status=verification_status,
        last_status_change_at=datetime.now(timezone.utc),
        diagnostic_message=diagnostic_message,
    )

    return PeripheralRegistryEntry(
        installation=installation,
        runtime_status=runtime_status,
    )


def load_peripheral_registry(
    aircraft_id: str,
) -> dict[str, PeripheralRegistryEntry]:
    """Load the installed peripheral registry for an aircraft."""

    records = get_aircraft_peripherals_by_aircraft(
        aircraft_id
    )

    registry: dict[str, PeripheralRegistryEntry] = {}

    for record in records:
        entry = build_registry_entry(record)

        peripheral_id = (
            entry.installation.aircraft_peripheral_id
        )

        registry[peripheral_id] = entry

    return registry


def requires_communication(
    registry: dict[str, PeripheralRegistryEntry],
) -> bool:
    """Determine whether configured peripherals require communication."""

    return any(
        entry.installation.operational_status == "active"
        and entry.runtime_status.configuration_status
        == ConfigurationStatus.CONFIGURED
        for entry in registry.values()
    )


