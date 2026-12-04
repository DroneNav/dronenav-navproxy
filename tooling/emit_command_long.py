"""
Emit a native MAVLink COMMAND_LONG representation.

This tool does not connect to an aircraft or invoke the
NAVProxy flight execution runtime.
"""

from __future__ import annotations

import math
from typing import Any


FLOAT32_MAX = float.fromhex("0x1.fffffep+127")


class CommandLongEmissionError(ValueError):
    """Raised when a compiled command cannot become COMMAND_LONG."""


def validate_uint8(name: str, value: int) -> None:
    """Validate an unsigned 8-bit integer."""

    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > 255
    ):
        raise CommandLongEmissionError(
            f"{name} must be an integer from 0 through 255."
        )


def encode_float(value: Any, parameter_name: str) -> float:
    """Encode a numeric parameter as a finite floating-point value."""

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CommandLongEmissionError(
            f"Parameter '{parameter_name}' must be numeric "
            "for float encoding."
        )

    try:
        encoded_value = float(value)
    except OverflowError as exc:
        raise CommandLongEmissionError(
            f"Parameter '{parameter_name}' exceeds floating-point range."
        ) from exc

    if not math.isfinite(encoded_value):
        raise CommandLongEmissionError(
            f"Parameter '{parameter_name}' must be finite."
        )

    if abs(encoded_value) > FLOAT32_MAX:
        raise CommandLongEmissionError(
            f"Parameter '{parameter_name}' exceeds "
            "MAVLink float32 range."
        )

    return encoded_value


def emit_command_long(
    compiled_command: dict[str, Any],
    *,
    target_system: int = 1,
    target_component: int = 1,
    confirmation: int = 0,
) -> dict[str, Any]:
    """
    Convert a compiled command into MAVLink COMMAND_LONG fields.

    Command-specific field mappings and encodings are obtained entirely
    from the compiled intermediate representation.
    """

    validate_uint8("target_system", target_system)
    validate_uint8("target_component", target_component)
    validate_uint8("confirmation", confirmation)

    emission = compiled_command.get("emission")

    if not isinstance(emission, dict):
        raise CommandLongEmissionError(
            "Compiled command does not contain valid emission metadata."
        )

    message_name = emission.get("message")

    if message_name != "COMMAND_LONG":
        raise CommandLongEmissionError(
            f"Unsupported emission message '{message_name}'."
        )

    if "frame" in emission:
        raise CommandLongEmissionError(
            "COMMAND_LONG does not support a frame."
        )

    command_id = compiled_command.get("command_id")

    if (
        isinstance(command_id, bool)
        or not isinstance(command_id, int)
        or command_id < 0
        or command_id > 65535
    ):
        raise CommandLongEmissionError(
            "Compiled command ID must be an integer from 0 through 65535."
        )

    parameters = compiled_command.get("parameters")

    if not isinstance(parameters, list):
        raise CommandLongEmissionError(
            "Compiled command parameters must be a list."
        )

    command_long: dict[str, Any] = {
        "message": "COMMAND_LONG",
        "target_system": target_system,
        "target_component": target_component,
        "command": command_id,
        "confirmation": confirmation,
        "param1": 0.0,
        "param2": 0.0,
        "param3": 0.0,
        "param4": 0.0,
        "param5": 0.0,
        "param6": 0.0,
        "param7": 0.0,
    }

    emitted_fields: set[str] = set()

    for parameter in parameters:
        if not isinstance(parameter, dict):
            raise CommandLongEmissionError(
                "Compiled command contains an invalid parameter record."
            )

        parameter_name = parameter.get("name")

        if not isinstance(parameter_name, str) or not parameter_name:
            raise CommandLongEmissionError(
                "Compiled parameter does not contain a valid name."
            )

        parameter_emission = parameter.get("emit")

        if not isinstance(parameter_emission, dict):
            raise CommandLongEmissionError(
                f"Parameter '{parameter_name}' does not contain valid "
                "emission metadata."
            )

        destination_field = parameter_emission.get("field")
        encoding = parameter_emission.get("encoding")

        if (
            not isinstance(destination_field, str)
            or destination_field not in {
                "param1",
                "param2",
                "param3",
                "param4",
                "param5",
                "param6",
                "param7",
            }
        ):
            raise CommandLongEmissionError(
                f"Parameter '{parameter_name}' maps to unsupported "
                f"COMMAND_LONG field '{destination_field}'."
            )

        if destination_field in emitted_fields:
            raise CommandLongEmissionError(
                f"More than one parameter maps to COMMAND_LONG field "
                f"'{destination_field}'."
            )

        if encoding != "float":
            raise CommandLongEmissionError(
                f"Parameter '{parameter_name}' must use float encoding."
            )

        command_long[destination_field] = encode_float(
            value=parameter.get("value"),
            parameter_name=parameter_name,
        )

        emitted_fields.add(destination_field)

    return command_long


