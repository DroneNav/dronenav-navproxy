"""Evaluate declarative MAVLink message evidence."""

from __future__ import annotations

from typing import Any, Mapping

from pymavlink import mavutil


def resolve_message_evidence(
    *,
    evidence: Mapping[str, Any],
    installation_parameters: Mapping[str, Any],
    operation_parameters: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Resolve declarative evidence into concrete matching criteria."""

    resolved_fields = {}

    for field_name, mapping in evidence["match"].items():
        source = mapping["source"]

        if source == "constant":
            expected_value = mapping["value"]

        elif source == "installation":
            expected_value = installation_parameters[
                mapping["parameter"]
            ]

        elif source == "operation":
            if operation_parameters is None:
                raise ValueError(
                    "Operation parameters are required "
                    "to resolve message evidence."
                )

            expected_value = operation_parameters[
                mapping["parameter"]
            ]

        else:
            raise ValueError(
                f"Unsupported evidence source '{source}'."
            )

        resolved_fields[field_name] = expected_value

    return {
        "message_type": evidence["message_type"],
        "match": resolved_fields,
    }


def message_evidence_overlaps(
    first: Mapping[str, Any],
    second: Mapping[str, Any],
) -> bool:
    """Determine whether resolved evidence could match the same message."""

    if first["message_type"] != second["message_type"]:
        return False

    first_fields = first["match"]
    second_fields = second["match"]

    shared_fields = (
        first_fields.keys() & second_fields.keys()
    )

    for field_name in shared_fields:
        if first_fields[field_name] != second_fields[field_name]:
            return False

    return True


def matches_resolved_message_evidence(
    *,
    message: mavutil.mavlink.MAVLink_message,
    evidence: Mapping[str, Any],
) -> bool:
    """Determine whether a message satisfies resolved evidence criteria."""

    if message.get_type() != evidence["message_type"]:
        return False

    message_fields = message.to_dict()

    for field_name, expected_value in evidence["match"].items():
        if field_name not in message_fields:
            return False

        if message_fields[field_name] != expected_value:
            return False

    return True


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


