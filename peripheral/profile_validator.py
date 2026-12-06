"""Validate declarative Peripheral Profiles and parameter values."""

from __future__ import annotations

import math

from typing import Any

from app.navproxy.tooling.compile_command import (
    validate_metadata,
)

from app.navproxy.peripheral.runtime_policy_validator import (
    validate_discovery,
    validate_verification,
    validate_runtime_policy,
)

SUPPORTED_COMMUNICATION_PROTOCOLS = {
    "MAVLink",
}

SUPPORTED_COMMUNICATION_MECHANISMS = {
    "flight_controller",
}

SUPPORTED_EXECUTION_MECHANISMS = {
    "MISSION_ITEM_INT",
    "COMMAND_LONG",
}

SUPPORTED_PARAMETER_TYPES = {
    "integer",
    "number",
    "string",
    "boolean",
}

SUPPORTED_PARAMETER_SOURCES = {
    "installation",
    "operation",
    "constant",
}


class PeripheralProfileValidationError(ValueError):
    """Raised when a Peripheral Profile definition is invalid."""


class PeripheralParameterValidationError(ValueError):
    """Raised when supplied peripheral parameter values are invalid."""


class PeripheralOperationValidationError(ValueError):
    """Raised when a requested peripheral operation is invalid."""

def require_mapping(
    value: Any,
    context: str,
) -> dict[str, Any]:
    """Require a mapping with nonempty string keys."""

    if not isinstance(value, dict):
        raise PeripheralProfileValidationError(
            f"{context} must be a mapping."
        )

    for key in value:
        if not isinstance(key, str) or not key.strip():
            raise PeripheralProfileValidationError(
                f"{context} contains an invalid key."
            )

    return value


def require_string(
    value: Any,
    context: str,
) -> str:
    """Require a nonempty string."""

    if not isinstance(value, str) or not value.strip():
        raise PeripheralProfileValidationError(
            f"{context} must be a nonempty string."
        )

    return value


def validate_fields(
    definition: dict[str, Any],
    *,
    required_fields: set[str],
    optional_fields: set[str],
    context: str,
) -> None:
    """Validate required and permitted definition fields."""

    missing_fields = required_fields - set(definition)

    if missing_fields:
        missing_list = ", ".join(sorted(missing_fields))

        raise PeripheralProfileValidationError(
            f"{context} is missing required field(s): "
            f"{missing_list}."
        )

    unknown_fields = (
        set(definition)
        - required_fields
        - optional_fields
    )

    if unknown_fields:
        unknown_list = ", ".join(sorted(unknown_fields))

        raise PeripheralProfileValidationError(
            f"{context} contains unsupported field(s): "
            f"{unknown_list}."
        )


def validate_parameter_value(
    *,
    parameter_name: str,
    definition: dict[str, Any],
    value: Any,
    context: str,
) -> None:
    """Validate a supplied peripheral parameter value."""

    parameter_type = definition["type"]

    if parameter_type == "integer":
        valid = (
            isinstance(value, int)
            and not isinstance(value, bool)
        )

    elif parameter_type == "number":
        valid = (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
        )

    elif parameter_type == "string":
        valid = isinstance(value, str)

    elif parameter_type == "boolean":
        valid = isinstance(value, bool)

    else:
        valid = False

    if not valid:
        raise PeripheralParameterValidationError(
            f"{context} parameter '{parameter_name}' "
            f"must be of type '{parameter_type}'."
        )

    if isinstance(value, float) and not math.isfinite(value):
        raise PeripheralParameterValidationError(
            f"{context} parameter '{parameter_name}' "
            "must be finite."
        )

    if "minimum" in definition:
        if value < definition["minimum"]:
            raise PeripheralParameterValidationError(
                f"{context} parameter '{parameter_name}' "
                f"must be at least {definition['minimum']}."
            )

    if "maximum" in definition:
        if value > definition["maximum"]:
            raise PeripheralParameterValidationError(
                f"{context} parameter '{parameter_name}' "
                f"must not exceed {definition['maximum']}."
            )


def validate_parameter_definitions(
    definitions: Any,
    context: str,
) -> None:
    """Validate declarative peripheral parameter definitions."""

    definitions = require_mapping(definitions, context)

    for parameter_name, definition in definitions.items():
        parameter_context = (
            f"{context} parameter '{parameter_name}'"
        )

        definition = require_mapping(
            definition,
            parameter_context,
        )

        validate_fields(
            definition,
            required_fields={"type", "required"},
            optional_fields={"minimum", "maximum", "default"},
            context=parameter_context,
        )

        parameter_type = require_string(
            definition["type"],
            f"{parameter_context} type",
        )

        if parameter_type not in SUPPORTED_PARAMETER_TYPES:
            raise PeripheralProfileValidationError(
                f"{parameter_context} has unsupported type "
                f"'{parameter_type}'."
            )

        if not isinstance(definition["required"], bool):
            raise PeripheralProfileValidationError(
                f"{parameter_context} required must be boolean."
            )

        for limit_name in ("minimum", "maximum"):
            if limit_name not in definition:
                continue

            if parameter_type not in {"integer", "number"}:
                raise PeripheralProfileValidationError(
                    f"{parameter_context} does not support "
                    f"'{limit_name}'."
                )

            limit = definition[limit_name]

            if (
                isinstance(limit, bool)
                or not isinstance(limit, (int, float))
                or (
                    isinstance(limit, float)
                    and not math.isfinite(limit)
                )
            ):
                raise PeripheralProfileValidationError(
                    f"{parameter_context} {limit_name} "
                    "must be a finite numeric value."
                )

        if (
            "minimum" in definition
            and "maximum" in definition
            and definition["minimum"] > definition["maximum"]
        ):
            raise PeripheralProfileValidationError(
                f"{parameter_context} minimum exceeds maximum."
            )

        if "default" in definition:
            try:
                validate_parameter_value(
                    parameter_name=parameter_name,
                    definition=definition,
                    value=definition["default"],
                    context=context,
                )

            except PeripheralParameterValidationError as exc:
                raise PeripheralProfileValidationError(
                    f"{parameter_context} has an invalid default: {exc}"
                ) from exc


def validate_parameter_values(
    *,
    definitions: dict[str, Any],
    supplied_values: Any,
    context: str,
) -> dict[str, Any]:
    """Validate and resolve supplied peripheral parameter values."""

    if not isinstance(supplied_values, dict):
        raise PeripheralParameterValidationError(
            f"{context} parameters must be a mapping."
        )

    for parameter_name in supplied_values:
        if parameter_name not in definitions:
            raise PeripheralParameterValidationError(
                f"{context} contains unsupported parameter "
                f"'{parameter_name}'."
            )

    resolved_values: dict[str, Any] = {}

    for parameter_name, definition in definitions.items():
        if parameter_name in supplied_values:
            value = supplied_values[parameter_name]

        elif "default" in definition:
            value = definition["default"]

        elif definition["required"]:
            raise PeripheralParameterValidationError(
                f"{context} requires parameter "
                f"'{parameter_name}'."
            )

        else:
            continue

        validate_parameter_value(
            parameter_name=parameter_name,
            definition=definition,
            value=value,
            context=context,
        )

        resolved_values[parameter_name] = value

    return resolved_values

def validate_communication(
    communication: Any,
) -> None:
    """Validate the declared peripheral communication mechanism."""

    context = "Peripheral communication"

    communication = require_mapping(
        communication,
        context,
    )

    validate_fields(
        communication,
        required_fields={"protocol", "mechanism"},
        optional_fields=set(),
        context=context,
    )

    protocol = require_string(
        communication["protocol"],
        f"{context} protocol",
    )

    mechanism = require_string(
        communication["mechanism"],
        f"{context} mechanism",
    )

    if protocol not in SUPPORTED_COMMUNICATION_PROTOCOLS:
        raise PeripheralProfileValidationError(
            f"Unsupported communication protocol '{protocol}'."
        )

    if mechanism not in SUPPORTED_COMMUNICATION_MECHANISMS:
        raise PeripheralProfileValidationError(
            f"Unsupported communication mechanism '{mechanism}'."
        )


def validate_execution_mechanisms(
    mechanisms: Any,
    context: str,
) -> None:
    """Validate the execution mechanisms declared by an operation."""

    if not isinstance(mechanisms, list) or not mechanisms:
        raise PeripheralProfileValidationError(
            f"{context} execution_mechanisms "
            "must be a nonempty list."
        )

    declared_mechanisms: set[str] = set()

    for mechanism in mechanisms:
        mechanism = require_string(
            mechanism,
            f"{context} execution mechanism",
        )

        if mechanism not in SUPPORTED_EXECUTION_MECHANISMS:
            raise PeripheralProfileValidationError(
                f"{context} declares unsupported execution "
                f"mechanism '{mechanism}'."
            )

        if mechanism in declared_mechanisms:
            raise PeripheralProfileValidationError(
                f"{context} declares duplicate execution "
                f"mechanism '{mechanism}'."
            )

        declared_mechanisms.add(mechanism)


def validate_command_reference(
    *,
    command_name: str,
    execution_mechanisms: list[str],
    command_metadata: dict[str, Any],
    context: str,
) -> dict[str, Any]:
    """Validate a referenced command and its execution mechanisms."""

    commands = command_metadata["commands"]

    if command_name not in commands:
        raise PeripheralProfileValidationError(
            f"{context} references unknown MAVLink command "
            f"'{command_name}'."
        )

    command_definition = commands[command_name]

    supported_mechanisms = {
        command_definition["emission"]["message"],
    }

    supported_mechanisms.update(
        command_definition.get("alternate_emissions", {})
    )

    for mechanism in execution_mechanisms:
        if mechanism not in supported_mechanisms:
            raise PeripheralProfileValidationError(
                f"{context} references command '{command_name}' "
                f"which does not support execution mechanism "
                f"'{mechanism}'."
            )

    return command_definition


def validate_command_parameter_mappings(
    *,
    mappings: Any,
    command_definition: dict[str, Any],
    installation_definitions: dict[str, Any],
    operation_definitions: dict[str, Any],
    context: str,
) -> None:
    """Validate declarative command parameter mappings."""

    mappings = require_mapping(
        mappings,
        f"{context} command parameters",
    )

    command_parameters = {
        parameter["name"]: parameter
        for parameter in command_definition["parameters"]
    }

    for parameter_name, mapping in mappings.items():
        mapping_context = (
            f"{context} command parameter '{parameter_name}'"
        )

        if parameter_name not in command_parameters:
            raise PeripheralProfileValidationError(
                f"{mapping_context} is not defined "
                "by the referenced command."
            )

        mapping = require_mapping(
            mapping,
            mapping_context,
        )

        source = require_string(
            mapping.get("source"),
            f"{mapping_context} source",
        )

        if source not in SUPPORTED_PARAMETER_SOURCES:
            raise PeripheralProfileValidationError(
                f"{mapping_context} has unsupported source "
                f"'{source}'."
            )

        if source == "constant":
            validate_fields(
                mapping,
                required_fields={"source", "value"},
                optional_fields=set(),
                context=mapping_context,
            )

            try:
                validate_parameter_value(
                    parameter_name=parameter_name,
                    definition=command_parameters[parameter_name],
                    value=mapping["value"],
                    context=context,
                )

            except PeripheralParameterValidationError as exc:
                raise PeripheralProfileValidationError(
                    f"{mapping_context} has an invalid "
                    f"constant value: {exc}"
                ) from exc

            continue

        validate_fields(
            mapping,
            required_fields={"source", "parameter"},
            optional_fields=set(),
            context=mapping_context,
        )

        source_parameter = require_string(
            mapping["parameter"],
            f"{mapping_context} source parameter",
        )

        source_definitions = (
            installation_definitions
            if source == "installation"
            else operation_definitions
        )

        if source_parameter not in source_definitions:
            raise PeripheralProfileValidationError(
                f"{mapping_context} references undefined "
                f"{source} parameter '{source_parameter}'."
            )

        source_definition = source_definitions[source_parameter]
        source_type = source_definition["type"]
        target_type = command_parameters[parameter_name]["type"]

        if not (
            source_type == target_type
            or (
                source_type == "integer"
                and target_type == "number"
            )
        ):
            raise PeripheralProfileValidationError(
                f"{mapping_context} has incompatible source "
                f"type '{source_type}' for target type "
                f"'{target_type}'."
            )

        if (
            not source_definition["required"]
            and "default" not in source_definition
        ):
            raise PeripheralProfileValidationError(
                f"{mapping_context} references an optional "
                "parameter without a default value."
            )

    for parameter_name, definition in command_parameters.items():
        if (
            definition["required"]
            and "default" not in definition
            and parameter_name not in mappings
        ):
            raise PeripheralProfileValidationError(
                f"{context} does not map required command "
                f"parameter '{parameter_name}'."
            )


def validate_operation_definitions(
    *,
    operations: Any,
    installation_definitions: dict[str, Any],
    command_metadata: dict[str, Any],
) -> None:
    """Validate all operations declared by a Peripheral Profile."""

    operations = require_mapping(
        operations,
        "Peripheral operations",
    )

    if not operations:
        raise PeripheralProfileValidationError(
            "Peripheral Profile must declare at least one operation."
        )

    for operation_name, operation in operations.items():
        context = f"Peripheral operation '{operation_name}'"

        operation = require_mapping(
            operation,
            context,
        )

        validate_fields(
            operation,
            required_fields={
                "parameters",
                "execution_mechanisms",
                "command",
            },
            optional_fields={"runtime"},
            context=context,
        )

        validate_parameter_definitions(
            operation["parameters"],
            f"{context} parameters",
        )

        if "runtime" in operation:
            validate_runtime_policy(
                operation["runtime"],
                set(operations),
                installation_definitions,
                operation["parameters"],
                context,
            )

        validate_execution_mechanisms(
            operation["execution_mechanisms"],
            context,
        )

        command = require_mapping(
            operation["command"],
            f"{context} command",
        )

        validate_fields(
            command,
            required_fields={"name", "parameters"},
            optional_fields=set(),
            context=f"{context} command",
        )

        command_name = require_string(
            command["name"],
            f"{context} command name",
        )

        command_definition = validate_command_reference(
            command_name=command_name,
            execution_mechanisms=operation["execution_mechanisms"],
            command_metadata=command_metadata,
            context=context,
        )

        validate_command_parameter_mappings(
            mappings=command["parameters"],
            command_definition=command_definition,
            installation_definitions=installation_definitions,
            operation_definitions=operation["parameters"],
            context=context,
        )


def validate_profile(
    *,
    profile: Any,
    command_metadata: dict[str, Any],
) -> None:
    """Validate a complete declarative Peripheral Profile."""

    validate_metadata(command_metadata)

    context = "Peripheral Profile"

    profile = require_mapping(
        profile,
        context,
    )

    validate_fields(
        profile,
        required_fields={
            "profile_id",
            "profile_version",
            "peripheral_type",
            "communication",
            "installation_parameters",
            "operations",
        },
        optional_fields={
            "discovery",
            "verification",
        },
        context=context,
    )

    for field in (
        "profile_id",
        "profile_version",
        "peripheral_type",
    ):
        require_string(
            profile[field],
            f"{context} {field}",
        )

    validate_communication(
        profile["communication"],
    )

    validate_parameter_definitions(
        profile["installation_parameters"],
        "Peripheral installation",
    )

    if "discovery" in profile:
        validate_discovery(
            profile["discovery"],
            profile["installation_parameters"],
        )

    if "verification" in profile:
        validate_verification(
            profile["verification"],
            profile["installation_parameters"],
        )

    validate_operation_definitions(
        operations=profile["operations"],
        installation_definitions=profile["installation_parameters"],
        command_metadata=command_metadata,
    )


