"""Validate and prepare asynchronous peripheral operations."""

from __future__ import annotations

from typing import Any, Iterable

from app.navproxy.peripheral.configuration_loader import (
    thaw_configuration,
)

from app.navproxy.peripheral.operation_resolver import (
    resolve_operation,
    validate_operation_request,
)

from app.navproxy.tooling.compile_command import (
    compile_command,
)

from app.navproxy.tooling.emit_command_long import (
    emit_command_long,
    CommandLongEmissionError,
)

from app.navproxy.peripheral.models import (
    PeripheralRegistryEntry,
    PeripheralOperationRequest,
    PeripheralOperationRecord,
)

from app.navproxy.peripheral.peripheral_constants import (
    ConfigurationStatus,
    AvailabilityStatus,
    VerificationStatus,
    OperationStatus,
)

from app.navproxy.peripheral.profile_validator import (
    PeripheralOperationValidationError,
    validate_parameter_values,
)


def validate_peripheral_eligibility(
    entry: PeripheralRegistryEntry,
) -> None:
    """Validate peripheral eligibility for runtime operations."""

    installation = entry.installation
    runtime_status = entry.runtime_status

    if installation.operational_status != "active":
        raise PeripheralOperationValidationError(
            "Peripheral installation is not active."
        )

    if (
        runtime_status.configuration_status
        != ConfigurationStatus.CONFIGURED
        or installation.profile is None
    ):
        raise PeripheralOperationValidationError(
            "Peripheral installation is not configured."
        )

    if (
        runtime_status.availability_status
        != AvailabilityStatus.AVAILABLE
    ):
        raise PeripheralOperationValidationError(
            "Peripheral is not available."
        )

    if runtime_status.verification_status not in {
        VerificationStatus.VERIFIED,
        VerificationStatus.NOT_SUPPORTED,
    }:
        raise PeripheralOperationValidationError(
            "Peripheral verification requirements are not satisfied."
        )

    if (
        installation.safety_critical
        and runtime_status.verification_status
        != VerificationStatus.VERIFIED
    ):
        raise PeripheralOperationValidationError(
            "Safety Critical peripheral requires positive verification."
        )


def validate_operation_compatibility(
    *,
    entry: PeripheralRegistryEntry,
    request: PeripheralOperationRequest,
    existing_operations: Iterable[PeripheralOperationRecord],
) -> None:
    """Validate compatibility with existing peripheral operations."""

    profile = entry.installation.profile

    operation = profile["operations"][request.operation_name]

    incompatible_operations = operation["runtime"].get(
        "incompatible_operations",
        (),
    )

    outstanding_statuses = {
        OperationStatus.QUEUED,
        OperationStatus.TRANSMITTED,
        OperationStatus.ACKNOWLEDGED,
        OperationStatus.RETRY_PENDING,
    }

    for record in existing_operations:
        existing_request = record.request

        if existing_request.operation_id == request.operation_id:
            continue

        if (
            existing_request.aircraft_peripheral_id
            != request.aircraft_peripheral_id
        ):
            continue

        if (
            entry.installation.safety_critical
            and record.status == OperationStatus.INDETERMINATE
        ):
            raise PeripheralOperationValidationError(
                "Safety Critical peripheral has an "
                "unresolved operation outcome."
            )

        if record.status not in outstanding_statuses:
            continue

        existing_operation = profile["operations"][
            existing_request.operation_name
        ]

        existing_incompatible_operations = (
            existing_operation["runtime"].get(
                "incompatible_operations",
                (),
            )
        )

        if (
            existing_request.operation_name
            in incompatible_operations
            or request.operation_name
            in existing_incompatible_operations
        ):
            raise PeripheralOperationValidationError(
                "Incompatible peripheral operation "
                "is outstanding."
            )


def prepare_operation(
    *,
    entry: PeripheralRegistryEntry,
    request: PeripheralOperationRequest,
    command_metadata: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate, resolve and compile a peripheral operation."""

    validate_peripheral_eligibility(entry)

    profile = thaw_configuration(
        entry.installation.profile
    )

    installation_parameters = thaw_configuration(
        entry.installation.installation_parameters
    )

    operation = validate_operation_request(
        profile=profile,
        operation_name=request.operation_name,
        execution_mechanism="COMMAND_LONG",
    )

    if "runtime" not in operation:
        raise PeripheralOperationValidationError(
            "Peripheral operation has no runtime policy."
        )

    if (
        entry.installation.safety_critical
        and operation["runtime"]["completion"]["mechanism"]
        not in {"reported_state", "event"}
    ):
        raise PeripheralOperationValidationError(
            "Safety Critical operation requires independent "
            "completion evidence."
        )

    validated_parameters = validate_parameter_values(
        definitions=operation["parameters"],
        supplied_values=dict(request.operation_parameters),
        context=(
            f"Peripheral operation '{request.operation_name}'"
        ),
    )

    command_instance = resolve_operation(
        profile=profile,
        installation_configuration=installation_parameters,
        operation_name=request.operation_name,
        operation_parameters=validated_parameters,
        execution_mechanism="COMMAND_LONG",
        command_metadata=command_metadata,
    )

    compiled_command = compile_command(
        command_metadata,
        command_instance,
        emission_message="COMMAND_LONG",
    )

    return validated_parameters, compiled_command


def prepare_native_command(
    *,
    compiled_command: dict[str, Any],
    target_system: int,
    target_component: int,
    confirmation: int = 0,
) -> dict[str, Any]:
    """Prepare a native command for transmission."""

    try:
        return emit_command_long(
            compiled_command,
            target_system=target_system,
            target_component=target_component,
            confirmation=confirmation,
        )

    except CommandLongEmissionError as exc:
        raise PeripheralOperationValidationError(
            str(exc)
        ) from exc


