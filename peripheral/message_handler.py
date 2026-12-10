"""Validation and dispatch of peripheral operation requests."""

from __future__ import annotations

import json

from datetime import datetime, timezone
from uuid import UUID


def parse_uuid(value: str) -> str:
    """Validate and normalize a message UUID."""

    if not isinstance(value, str):
        raise ValueError("Invalid UUID.")

    return str(UUID(value))


def parse_timestamp(value: str) -> datetime:
    """Parse a timezone-aware message timestamp."""

    if not isinstance(value, str):
        raise ValueError("Invalid timestamp.")

    timestamp = datetime.fromisoformat(value)

    if timestamp.utcoffset() is None:
        raise ValueError("Timestamp must include a timezone.")

    return timestamp.astimezone(timezone.utc)


def parse_operation_request(
    body: bytes,
    flight_execution_id: str,
) -> dict:
    """Validate an incoming peripheral operation request."""

    message = json.loads(body.decode("utf-8"))

    if not isinstance(message, dict):
        raise ValueError("Invalid peripheral message.")

    if message.get("message_type") != (
        "peripheral.operation.request"
    ):
        raise ValueError("Unsupported peripheral message type.")

    if message.get("flight_execution_id") != (
        flight_execution_id
    ):
        raise ValueError("Flight Execution ID mismatch.")

    payload = message.get("payload")

    if not isinstance(payload, dict):
        raise ValueError("Invalid peripheral request payload.")

    operation_id = parse_uuid(
        payload.get("operation_id")
    )

    aircraft_peripheral_id = parse_uuid(
        payload.get("aircraft_peripheral_id")
    )

    operation_name = payload.get("operation_name")

    if (
        not isinstance(operation_name, str)
        or not operation_name.strip()
    ):
        raise ValueError("Invalid peripheral operation name.")

    operation_parameters = payload.get("operation_parameters")

    if not isinstance(operation_parameters, dict):
        raise ValueError("Invalid peripheral operation parameters.")

    requested_at = parse_timestamp(
        payload.get("requested_at")
    )

    expires_at = parse_timestamp(
        payload.get("expires_at")
    )

    if expires_at <= requested_at:
        raise ValueError("Invalid operation expiration.")

    if expires_at <= datetime.now(timezone.utc):
        raise ValueError("Peripheral operation request expired.")

    return {
        "operation_id": operation_id,
        "aircraft_peripheral_id": aircraft_peripheral_id,
        "operation_name": operation_name,
        "operation_parameters": operation_parameters,
        "requested_at": requested_at,
        "expires_at": expires_at,
    }

