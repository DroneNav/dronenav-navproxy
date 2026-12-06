"""Internal data models for the Peripheral Manager."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from datetime import datetime

from app.navproxy.peripheral.peripheral_constants import (
    ManagerState,
    CommunicationState,
    ConfigurationStatus,
    AvailabilityStatus,
    VerificationStatus,
    OperationStatus,
)

@dataclass(frozen=True, slots=True)
class PeripheralInstallation:
    """Configuration of an installed Aircraft Peripheral."""

    aircraft_peripheral_id: str
    aircraft_id: str
    peripheral_name: str
    profile_id: str
    profile_version: str
    installation_parameters: Mapping[str, Any]
    safety_critical: bool
    operational_status: str
    profile: Mapping[str, Any] | None


@dataclass(slots=True)
class PeripheralRuntimeStatus:
    """Mutable runtime status of an installed peripheral."""

    configuration_status: ConfigurationStatus
    availability_status: AvailabilityStatus = (
        AvailabilityStatus.UNKNOWN
    )
    verification_status: VerificationStatus = (
        VerificationStatus.UNKNOWN
    )

    last_discovery_evidence_at: datetime | None = None
    last_verification_evidence_at: datetime | None = None
    last_status_change_at: datetime | None = None

    diagnostic_message: str | None = None


@dataclass(frozen=True, slots=True)
class PeripheralRegistryEntry:
    """Installed peripheral configuration and runtime status."""

    installation: PeripheralInstallation
    runtime_status: PeripheralRuntimeStatus


@dataclass(frozen=True, slots=True)
class PeripheralOperationRequest:
    """Submitted request for a peripheral operation."""

    operation_id: str
    aircraft_peripheral_id: str
    operation_name: str
    operation_parameters: Mapping[str, Any]
    requested_at: datetime


@dataclass(slots=True)
class PeripheralOperationRecord:
    """Mutable runtime record of a peripheral operation."""

    request: PeripheralOperationRequest

    status: OperationStatus = OperationStatus.REQUESTED

    validated_parameters: Mapping[str, Any] | None = None

    transmitted_at: datetime | None = None
    acknowledged_at: datetime | None = None
    completed_at: datetime | None = None
    finished_at: datetime | None = None

    attempt_count: int = 0

    diagnostic_message: str | None = None


@dataclass(slots=True)
class PeripheralManagerRuntimeStatus:
    """Mutable runtime status of the Peripheral Manager."""

    manager_state: ManagerState = ManagerState.INITIALIZED

    communication_state: CommunicationState = (
        CommunicationState.DISCONNECTED
    )

    started_at: datetime | None = None
    stopped_at: datetime | None = None

    last_heartbeat_at: datetime | None = None
    last_connection_at: datetime | None = None
    last_disconnection_at: datetime | None = None

    diagnostic_message: str | None = None
    communication_diagnostic_message: str | None = None


@dataclass(frozen=True, slots=True)
class PeripheralCommunicationConfiguration:
    """Immutable configuration for independent peripheral communications."""

    connection_string: str
    source_system: int
    source_component: int
    heartbeat_timeout_seconds: float = 5.0
    reconnect_interval_seconds: float = 1.0



