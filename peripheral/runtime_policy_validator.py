"""Validate declarative Peripheral Profile runtime policies."""

from __future__ import annotations

import math

from typing import Any



def validate_discovery(
    discovery: Any,
    installation_definitions: dict[str, Any],
) -> None:
    """Validate a peripheral discovery declaration."""

    from app.navproxy.peripheral.profile_validator import (
        PeripheralProfileValidationError,
        require_mapping,
        require_string,
        validate_fields,
    )

    context = "Peripheral discovery"

    discovery = require_mapping(discovery, context)

    mechanism = require_string(
        discovery.get("mechanism"),
        f"{context} mechanism",
    )

    if mechanism == "communication_interface":
        validate_fields(
            discovery,
            required_fields={"mechanism"},
            optional_fields=set(),
            context=context,
        )

    elif mechanism == "message":
        validate_fields(
            discovery,
            required_fields={
                "mechanism",
                "evidence",
                "maximum_age_seconds",
            },
            optional_fields=set(),
            context=context,
        )

        validate_message_evidence(
            discovery["evidence"],
            installation_definitions,
            None,
            context,
        )

        validate_timeout(
            discovery["maximum_age_seconds"],
            f"{context} maximum_age_seconds",
        )

    else:
        raise PeripheralProfileValidationError(
            f"{context} has unsupported mechanism "
            f"'{mechanism}'."
        )


def validate_verification(
    verification: Any,
    installation_definitions: dict[str, Any],
) -> None:
    """Validate a peripheral verification declaration."""

    from app.navproxy.peripheral.profile_validator import (
        PeripheralProfileValidationError,
        require_mapping,
        require_string,
        validate_fields,
    )

    context = "Peripheral verification"

    verification = require_mapping(
        verification,
        context,
    )

    mechanism = require_string(
        verification.get("mechanism"),
        f"{context} mechanism",
    )

    if mechanism == "none":
        validate_fields(
            verification,
            required_fields={"mechanism"},
            optional_fields=set(),
            context=context,
        )

    elif mechanism == "message":
        validate_fields(
            verification,
            required_fields={
                "mechanism",
                "evidence",
                "maximum_age_seconds",
            },
            optional_fields=set(),
            context=context,
        )

        validate_message_evidence(
            verification["evidence"],
            installation_definitions,
            None,
            context,
        )

        validate_timeout(
            verification["maximum_age_seconds"],
            f"{context} maximum_age_seconds",
        )

    else:
        raise PeripheralProfileValidationError(
            f"{context} has unsupported mechanism "
            f"'{mechanism}'."
        )


def validate_timeout(value: Any, context: str) -> None:
    """Validate a positive timeout expressed in seconds."""

    from app.navproxy.peripheral.profile_validator import (
        PeripheralProfileValidationError,
    )

    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or (
            isinstance(value, float)
            and not math.isfinite(value)
        )
        or value <= 0
    ):
        raise PeripheralProfileValidationError(
            f"{context} must be a positive finite number."
        )


def validate_retry_policy(retry: Any, context: str) -> None:
    """Validate an operation retry policy."""

    from app.navproxy.peripheral.profile_validator import (
        PeripheralProfileValidationError,
        require_mapping,
        validate_fields,
    )

    context = f"{context} retry"

    retry = require_mapping(retry, context)

    validate_fields(
        retry,
        required_fields={"maximum_retries"},
        optional_fields={
            "interval_seconds",
            "allow_indeterminate_retry",
        },
        context=context,
    )

    maximum_retries = retry["maximum_retries"]

    if (
        isinstance(maximum_retries, bool)
        or not isinstance(maximum_retries, int)
        or maximum_retries < 0
    ):
        raise PeripheralProfileValidationError(
            f"{context} maximum_retries must be "
            "a nonnegative integer."
        )

    if "interval_seconds" in retry:
        validate_timeout(
            retry["interval_seconds"],
            f"{context} interval_seconds",
        )

    if "allow_indeterminate_retry" in retry:
        if not isinstance(
            retry["allow_indeterminate_retry"], bool
        ):
            raise PeripheralProfileValidationError(
                f"{context} allow_indeterminate_retry "
                "must be boolean."
            )

    if maximum_retries > 0:
        if "interval_seconds" not in retry:
            raise PeripheralProfileValidationError(
                f"{context} requires interval_seconds "
                "when retries are enabled."
            )

    elif retry.get("allow_indeterminate_retry", False):
        raise PeripheralProfileValidationError(
            f"{context} cannot authorize indeterminate "
            "retries when retries are disabled."
        )


def validate_operation_compatibility(
    incompatible_operations: Any,
    operation_names: set[str],
    context: str,
) -> None:
    """Validate declared incompatible operations."""

    from app.navproxy.peripheral.profile_validator import (
        PeripheralProfileValidationError,
        require_string,
    )

    context = f"{context} incompatible_operations"

    if not isinstance(incompatible_operations, list):
        raise PeripheralProfileValidationError(
            f"{context} must be a list."
        )

    declared_operations: set[str] = set()

    for operation_name in incompatible_operations:
        operation_name = require_string(
            operation_name,
            context,
        )

        if operation_name not in operation_names:
            raise PeripheralProfileValidationError(
                f"{context} references undefined operation "
                f"'{operation_name}'."
            )

        if operation_name in declared_operations:
            raise PeripheralProfileValidationError(
                f"{context} contains duplicate operation "
                f"'{operation_name}'."
            )

        declared_operations.add(operation_name)


def validate_completion_policy(
    completion: Any,
    installation_definitions: dict[str, Any],
    operation_definitions: dict[str, Any],
    context: str,
) -> None:
    """Validate an operation completion policy."""

    from app.navproxy.peripheral.profile_validator import (
        PeripheralProfileValidationError,
        require_mapping,
        require_string,
        validate_fields,
    )

    context = f"{context} completion"

    completion = require_mapping(completion, context)

    mechanism = require_string(
        completion.get("mechanism"),
        f"{context} mechanism",
    )

    if mechanism == "acknowledgment":
        validate_fields(
            completion,
            required_fields={"mechanism"},
            optional_fields=set(),
            context=context,
        )

    elif mechanism in {"reported_state", "event"}:
        validate_fields(
            completion,
            required_fields={
                "mechanism",
                "evidence",
            },
            optional_fields=set(),
            context=context,
        )

        validate_message_evidence(
            completion["evidence"],
            installation_definitions,
            operation_definitions,
            context,
        )

    else:
        raise PeripheralProfileValidationError(
            f"{context} has unsupported mechanism "
            f"'{mechanism}'."
        )


def validate_runtime_policy(
    runtime: Any,
    operation_names: set[str],
    installation_definitions: dict[str, Any],
    operation_definitions: dict[str, Any],
    context: str,
) -> None:
    """Validate an operation's runtime policy."""

    from app.navproxy.peripheral.profile_validator import (
        PeripheralProfileValidationError,
        require_mapping,
        validate_fields,
    )

    context = f"{context} runtime"

    runtime = require_mapping(runtime, context)

    validate_fields(
        runtime,
        required_fields={
            "completion",
            "acknowledgment_timeout_seconds",
        },
        optional_fields={
            "completion_timeout_seconds",
            "retry",
            "incompatible_operations",
        },
        context=context,
    )

    validate_completion_policy(
        runtime["completion"],
        installation_definitions,
        operation_definitions,
        context,
    )

    validate_timeout(
        runtime["acknowledgment_timeout_seconds"],
        f"{context} acknowledgment_timeout_seconds",
    )

    completion_mechanism = runtime["completion"]["mechanism"]

    if completion_mechanism in {"reported_state", "event"}:
        if "completion_timeout_seconds" not in runtime:
            raise PeripheralProfileValidationError(
                f"{context} requires "
                "completion_timeout_seconds."
            )

        validate_timeout(
            runtime["completion_timeout_seconds"],
            f"{context} completion_timeout_seconds",
        )

    elif "completion_timeout_seconds" in runtime:
        raise PeripheralProfileValidationError(
            f"{context} cannot declare "
            "completion_timeout_seconds for "
            "acknowledgment-based completion."
        )

    if "retry" in runtime:
        validate_retry_policy(
            runtime["retry"],
            context,
        )

    if "incompatible_operations" in runtime:
        validate_operation_compatibility(
            runtime["incompatible_operations"],
            operation_names,
            context,
        )


def validate_message_evidence(
    evidence: Any,
    installation_definitions: dict[str, Any],
    operation_definitions: dict[str, Any] | None,
    context: str,
) -> None:
    """Validate declarative message evidence criteria."""

    from app.navproxy.peripheral.profile_validator import (
        PeripheralProfileValidationError,
        require_mapping,
        require_string,
        validate_fields,
    )

    context = f"{context} evidence"

    evidence = require_mapping(evidence, context)

    validate_fields(
        evidence,
        required_fields={"message_type", "match"},
        optional_fields=set(),
        context=context,
    )

    require_string(
        evidence["message_type"],
        f"{context} message_type",
    )

    matches = require_mapping(
        evidence["match"],
        f"{context} match",
    )

    if not matches:
        raise PeripheralProfileValidationError(
            f"{context} must declare at least one "
            "field match."
        )

    for field_name, mapping in matches.items():
        field_context = f"{context} field '{field_name}'"

        mapping = require_mapping(
            mapping,
            field_context,
        )

        source = require_string(
            mapping.get("source"),
            f"{field_context} source",
        )

        if source == "constant":
            validate_fields(
                mapping,
                required_fields={"source", "value"},
                optional_fields=set(),
                context=field_context,
            )

            value = mapping["value"]

            if (
                not isinstance(
                    value, (str, int, float, bool)
                )
                or (
                    isinstance(value, float)
                    and not math.isfinite(value)
                )
            ):
                raise PeripheralProfileValidationError(
                    f"{field_context} requires a finite "
                    "scalar constant."
                )

            continue

        if source == "installation":
            definitions = installation_definitions

        elif (
            source == "operation"
            and operation_definitions is not None
        ):
            definitions = operation_definitions

        else:
            raise PeripheralProfileValidationError(
                f"{field_context} has unsupported "
                f"source '{source}'."
            )

        validate_fields(
            mapping,
            required_fields={"source", "parameter"},
            optional_fields=set(),
            context=field_context,
        )

        parameter_name = require_string(
            mapping["parameter"],
            f"{field_context} parameter",
        )

        if parameter_name not in definitions:
            raise PeripheralProfileValidationError(
                f"{field_context} references undefined "
                f"{source} parameter '{parameter_name}'."
            )

        definition = definitions[parameter_name]

        if (
            not definition["required"]
            and "default" not in definition
        ):
            raise PeripheralProfileValidationError(
                f"{field_context} references an optional "
                "parameter without a default value."
            )


