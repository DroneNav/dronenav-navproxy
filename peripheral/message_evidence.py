"""Evaluate declarative MAVLink message evidence."""

from __future__ import annotations

from typing import Any, Mapping

from pymavlink import mavutil


def matches_message_evidence(
    *,
    message: mavutil.mavlink.MAVLink_message,
    evidence: Mapping[str, Any],
    installation_parameters: Mapping[str, Any],
    operation_parameters: Mapping[str, Any] | None = None,
) -> bool:
    """Determine whether a message satisfies declared evidence criteria."""

    if message.get_type() != evidence["message_type"]:
        return False

    message_fields = message.to_dict()

    for field_name, mapping in evidence["match"].items():
        if field_name not in message_fields:
            return False

        source = mapping["source"]

        if source == "constant":
            expected_value = mapping["value"]

        elif source == "installation":
            expected_value = installation_parameters[
                mapping["parameter"]
            ]

        elif source == "operation":
            if operation_parameters is None:
                return False

            expected_value = operation_parameters[
                mapping["parameter"]
            ]

        else:
            return False

        if message_fields[field_name] != expected_value:
            return False

    return True


