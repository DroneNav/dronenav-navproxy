"""Resolve peripheral operations into declarative command instances."""

from __future__ import annotations

from typing import Any

from app.navproxy.peripheral.profile_validator import (
    PeripheralOperationValidationError,
    validate_profile,
    validate_parameter_values,
)


def validate_operation_request(
    *,
    profile: dict[str, Any],
    operation_name: str,
    execution_mechanism: str,
) -> dict[str, Any]:
    """Validate a requested operation and execution mechanism."""

    operations = profile["operations"]

    if operation_name not in operations:
        raise PeripheralOperationValidationError(
            f"Peripheral Profile '{profile['profile_id']}' "
            f"does not support operation '{operation_name}'."
        )

    operation = operations[operation_name]

    if execution_mechanism not in operation["execution_mechanisms"]:
        raise PeripheralOperationValidationError(
            f"Peripheral operation '{operation_name}' "
            f"does not support execution mechanism "
            f"'{execution_mechanism}'."
        )

    return operation


def resolve_command_parameters(
    *,
    mappings: dict[str, Any],
    installation_values: dict[str, Any],
    operation_values: dict[str, Any],
) -> dict[str, Any]:
    """Resolve declarative command parameter mappings."""

    command_parameters: dict[str, Any] = {}

    for parameter_name, mapping in mappings.items():
        source = mapping["source"]

        if source == "installation":
            value = installation_values[mapping["parameter"]]

        elif source == "operation":
            value = operation_values[mapping["parameter"]]

        elif source == "constant":
            value = mapping["value"]

        else:
            raise PeripheralOperationValidationError(
                f"Unsupported parameter source '{source}'."
            )

        command_parameters[parameter_name] = value

    return command_parameters


def resolve_operation(
    *,
    profile: dict[str, Any],
    installation_configuration: dict[str, Any],
    operation_name: str,
    operation_parameters: dict[str, Any],
    execution_mechanism: str,
    command_metadata: dict[str, Any],
) -> dict[str, Any]:
    """Resolve a peripheral operation into a command instance."""

    validate_profile(
        profile=profile,
        command_metadata=command_metadata,
    )

    operation = validate_operation_request(
        profile=profile,
        operation_name=operation_name,
        execution_mechanism=execution_mechanism,
    )

    installation_values = validate_parameter_values(
        definitions=profile["installation_parameters"],
        supplied_values=installation_configuration,
        context="Peripheral installation",
    )

    operation_values = validate_parameter_values(
        definitions=operation["parameters"],
        supplied_values=operation_parameters,
        context=f"Peripheral operation '{operation_name}'",
    )

    command_parameters = resolve_command_parameters(
        mappings=operation["command"]["parameters"],
        installation_values=installation_values,
        operation_values=operation_values,
    )

    return {
        "command": operation["command"]["name"],
        "parameters": command_parameters,
    }


