"""Evaluate peripheral discovery and verification policies."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

from pymavlink import mavutil

from app.navproxy.peripheral.models import (
    PeripheralRegistryEntry,
)

from app.navproxy.peripheral.peripheral_constants import (
    ConfigurationStatus,
    AvailabilityStatus,
    VerificationStatus,
)

from app.navproxy.peripheral.message_evidence import (
    matches_message_evidence,
)


@dataclass(slots=True)
class PeripheralEvidenceState:
    """Internal timing information for peripheral evidence."""

    last_discovery_monotonic: float | None = None
    last_verification_monotonic: float | None = None


def is_discovery_eligible(
    entry: PeripheralRegistryEntry,
) -> bool:
    """Determine whether an installation can be evaluated."""

    return (
        entry.installation.operational_status == "active"
        and entry.runtime_status.configuration_status
        == ConfigurationStatus.CONFIGURED
        and entry.installation.profile is not None
    )


def update_availability(
    entry: PeripheralRegistryEntry,
    status: AvailabilityStatus,
    observed_at: datetime,
) -> None:
    """Update peripheral availability when its status changes."""

    runtime_status = entry.runtime_status

    if runtime_status.availability_status != status:
        runtime_status.availability_status = status
        runtime_status.last_status_change_at = observed_at


def update_verification(
    entry: PeripheralRegistryEntry,
    status: VerificationStatus,
    observed_at: datetime,
) -> None:
    """Update peripheral verification when its status changes."""

    runtime_status = entry.runtime_status

    if runtime_status.verification_status != status:
        runtime_status.verification_status = status
        runtime_status.last_status_change_at = observed_at


def process_message_evidence(
    *,
    entry: PeripheralRegistryEntry,
    evidence_state: PeripheralEvidenceState,
    message: mavutil.mavlink.MAVLink_message,
    observed_monotonic: float,
    observed_at: datetime,
) -> None:
    """Evaluate incoming discovery and verification evidence."""

    if not is_discovery_eligible(entry):
        return

    profile = entry.installation.profile
    installation_parameters = (
        entry.installation.installation_parameters
    )

    discovery = profile.get("discovery", {})

    if discovery.get("mechanism") == "message":
        if matches_message_evidence(
            message=message,
            evidence=discovery["evidence"],
            installation_parameters=installation_parameters,
        ):
            evidence_state.last_discovery_monotonic = (
                observed_monotonic
            )

            entry.runtime_status.last_discovery_evidence_at = (
                observed_at
            )

            update_availability(
                entry,
                AvailabilityStatus.AVAILABLE,
                observed_at,
            )

    verification = profile.get("verification", {})

    if verification.get("mechanism") == "message":
        if matches_message_evidence(
            message=message,
            evidence=verification["evidence"],
            installation_parameters=installation_parameters,
        ):
            evidence_state.last_verification_monotonic = (
                observed_monotonic
            )

            entry.runtime_status.last_verification_evidence_at = (
                observed_at
            )

            update_verification(
                entry,
                VerificationStatus.VERIFIED,
                observed_at,
            )


def expire_message_evidence(
    *,
    entry: PeripheralRegistryEntry,
    evidence_state: PeripheralEvidenceState,
    current_monotonic: float,
    observed_at: datetime,
) -> None:
    """Expire discovery and verification evidence."""

    if not is_discovery_eligible(entry):
        return

    profile = entry.installation.profile

    discovery = profile.get("discovery", {})

    if discovery.get("mechanism") == "message":
        last_observation = (
            evidence_state.last_discovery_monotonic
        )

        if last_observation is not None:
            evidence_age = (
                current_monotonic - last_observation
            )

            if evidence_age >= discovery["maximum_age_seconds"]:
                update_availability(
                    entry,
                    AvailabilityStatus.UNAVAILABLE,
                    observed_at,
                )

    verification = profile.get("verification", {})

    if verification.get("mechanism") == "message":
        last_observation = (
            evidence_state.last_verification_monotonic
        )

        if last_observation is not None:
            evidence_age = (
                current_monotonic - last_observation
            )

            if evidence_age >= verification["maximum_age_seconds"]:
                update_verification(
                    entry,
                    VerificationStatus.UNVERIFIED,
                    observed_at,
                )


def process_communication_available(
    *,
    entry: PeripheralRegistryEntry,
    evidence_state: PeripheralEvidenceState,
    observed_monotonic: float,
    observed_at: datetime,
) -> None:
    """Establish availability through the communication interface."""

    if not is_discovery_eligible(entry):
        return

    profile = entry.installation.profile

    discovery = profile.get("discovery", {})

    if discovery.get("mechanism") != "communication_interface":
        return

    evidence_state.last_discovery_monotonic = (
        observed_monotonic
    )

    entry.runtime_status.last_discovery_evidence_at = (
        observed_at
    )

    update_availability(
        entry,
        AvailabilityStatus.AVAILABLE,
        observed_at,
    )


def process_communication_unavailable(
    *,
    entry: PeripheralRegistryEntry,
    evidence_state: PeripheralEvidenceState,
    observed_at: datetime,
) -> None:
    """Invalidate peripheral evidence upon communications loss."""

    if not is_discovery_eligible(entry):
        return

    profile = entry.installation.profile

    evidence_state.last_discovery_monotonic = None
    evidence_state.last_verification_monotonic = None

    discovery = profile.get("discovery", {})

    if discovery.get("mechanism") in {
        "communication_interface",
        "message",
    }:
        update_availability(
            entry,
            AvailabilityStatus.UNAVAILABLE,
            observed_at,
        )

    verification = profile.get("verification", {})

    if verification.get("mechanism") == "message":
        update_verification(
            entry,
            VerificationStatus.UNVERIFIED,
            observed_at,
        )



