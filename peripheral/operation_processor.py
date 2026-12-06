"""Validate and prepare asynchronous peripheral operations."""

from __future__ import annotations

from typing import Any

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

from app.navproxy.peripheral.models import (
    PeripheralRegistryEntry,
    PeripheralOperationRequest,
)

from app.navproxy.peripheral.peripheral_constants import (
    ConfigurationStatus,
    AvailabilityStatus,
    VerificationStatus,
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


