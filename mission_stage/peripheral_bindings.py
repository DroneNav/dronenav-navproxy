from pathlib import Path
from typing import Any
from uuid import UUID

import yaml

from ..peripheral.manager import PeripheralManager
from .peripheral_readiness import wait_for_peripheral_manager


BINDINGS_PATH = (
    Path(__file__).parent
    / "configuration"
    / "peripheral_bindings.yaml"
)


def resolve_peripheral_bindings(
    definition: dict[str, Any],
    aircraft_id: str,
    peripheral_manager: PeripheralManager | None,
) -> dict[str, str]:
    """Resolve logical peripherals to installed Aircraft Peripherals."""

    required_peripherals = {
        operation["peripheral"]
        for operation in definition["sequence"]
        if operation["type"] == "peripheral"
    }

    if not required_peripherals:
        return {}

    if peripheral_manager is None:
        raise RuntimeError(
            "Mission Stage requires a Peripheral Manager."
        )

    with BINDINGS_PATH.open("r", encoding="utf-8") as stream:
        configuration = yaml.safe_load(stream)

    if not isinstance(configuration, dict):
        raise ValueError("Invalid peripheral binding configuration.")

    aircraft = configuration.get("aircraft")

    if not isinstance(aircraft, dict):
        raise ValueError("Invalid aircraft binding configuration.")

    aircraft_configuration = aircraft.get(str(aircraft_id))

    if not isinstance(aircraft_configuration, dict):
        raise ValueError(
            f"No peripheral bindings for aircraft {aircraft_id}."
        )

    bindings = aircraft_configuration.get("peripherals")

    if not isinstance(bindings, dict):
        raise ValueError(
            f"Invalid peripheral bindings for aircraft {aircraft_id}."
        )

    wait_for_peripheral_manager(peripheral_manager)

    installed_peripherals = peripheral_manager.get_peripherals()
    resolved_bindings = {}

    for identifier in sorted(required_peripherals):
        peripheral_id = bindings.get(identifier)

        if not isinstance(peripheral_id, str):
            raise ValueError(
                f"Missing peripheral binding: {identifier}."
            )

        try:
            peripheral_id = str(UUID(peripheral_id))
        except ValueError as exc:
            raise ValueError(
                f"Invalid peripheral UUID for {identifier}."
            ) from exc

        if peripheral_id not in installed_peripherals:
            raise ValueError(
                f"Peripheral {peripheral_id} bound to {identifier} "
                f"is not installed on aircraft {aircraft_id}."
            )

        resolved_bindings[identifier] = peripheral_id

    return resolved_bindings
