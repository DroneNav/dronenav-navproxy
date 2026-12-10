"""Independent Peripheral Manager for NAVProxy."""

from __future__ import annotations

import logging

from queue import Empty, Queue
from pathlib import Path
from threading import Event, Lock, Thread
from dataclasses import replace
from copy import deepcopy
from typing import Any
from uuid import uuid4
from time import monotonic
from pymavlink import mavutil


from app.navproxy.peripheral.models import (
    PeripheralCommunicationConfiguration,
    PeripheralManagerRuntimeStatus,
    PeripheralRegistryEntry,
    PeripheralRuntimeStatus,
    PeripheralOperationRequest,
    PeripheralOperationRecord,
)

from datetime import datetime, timezone

from app.navproxy.peripheral.peripheral_constants import (
    ManagerState,
    CommunicationState,
    OperationStatus,
)

from app.navproxy.peripheral.configuration_loader import (
    load_peripheral_registry,
    requires_communication,
)

from app.navproxy.peripheral.communication import (
    PeripheralCommunication,
    resolve_peripheral_dialect,
)

from app.navproxy.peripheral.acknowledgment import (
    AcknowledgmentCorrelationKey,
    AcknowledgmentCorrelationRegistry,
    resolve_acknowledgment_key,
)

from app.navproxy.peripheral.message_evidence import (
    resolve_message_evidence,
    message_evidence_overlaps,
    matches_resolved_message_evidence,
)

from app.navproxy.peripheral.discovery import (
    PeripheralEvidenceState,
    process_message_evidence,
    expire_message_evidence,
    process_communication_available,
    process_communication_unavailable,
)

from app.navproxy.peripheral.operation_processor import (
    prepare_operation,
    prepare_native_command,
    validate_peripheral_eligibility,
    validate_operation_compatibility,
)

from app.navproxy.peripheral.transport_writer import (
    PeripheralTransportUnavailableError,
    PeripheralTransmissionUncertainError,
)

from app.navproxy.peripheral.profile_validator import (
    PeripheralOperationValidationError,
    PeripheralParameterValidationError,
)

from app.navproxy.tooling.compile_command import (
    load_yaml_file,
    validate_metadata,
    CommandValidationError,
)


LOGGER = logging.getLogger(__name__)


class PeripheralManager:
    """Manage installed aircraft peripherals independently."""

    def __init__(
        self,
        aircraft_id: str,
        communication_configuration: (
            PeripheralCommunicationConfiguration | None
        ) = None,
    ) -> None:
        self._aircraft_id = aircraft_id
        self._communication_configuration = (
            communication_configuration
        )

        self._communication: PeripheralCommunication | None = None
        self._connection_opened_at: float | None = None
        self._last_heartbeat_monotonic: float | None = None
        self._next_connection_attempt_at: float = 0.0

        self._status = PeripheralManagerRuntimeStatus()

        self._registry: dict[
            str, PeripheralRegistryEntry
        ] = {}

        self._evidence_states: dict[
            str, PeripheralEvidenceState
        ] = {}

        self._command_metadata: dict[str, Any] = {}

        self._acknowledgment_registry = (
            AcknowledgmentCorrelationRegistry()
        )

        self._acknowledgment_deadlines: dict[
            AcknowledgmentCorrelationKey, float
        ] = {}

        self._resolved_acknowledgments: set[str] = set()

        self._completion_evidence: dict[
            str, dict[str, Any]
        ] = {}

        self._completion_deadlines: dict[
            str, float
        ] = {}

        self._observed_completion_evidence: dict[
            str, datetime
        ] = {}

        self._quarantined_completion_evidence: set[str] = set()

        self._retry_deadlines: dict[
            str, float
        ] = {}

        self._prepared_commands: dict[
            str, dict[str, Any]
        ] = {}

        self._operations: dict[
            str, PeripheralOperationRecord
        ] = {}

        self._request_queue: Queue[
            PeripheralOperationRequest
        ] = Queue()

        self._state_lock = Lock()
        self._stop_event = Event()

        self._worker_thread: Thread | None = None


    def start(self) -> None:
        """Start the dedicated Peripheral Manager worker."""

        with self._state_lock:
            if self._status.manager_state != ManagerState.INITIALIZED:
                raise RuntimeError(
                    "Peripheral Manager can only be started "
                    "from the initialized state."
                )

            self._status.manager_state = ManagerState.STARTING

            try:
                self._worker_thread = Thread(
                    target=self._run,
                    name=f"PeripheralManager-{self._aircraft_id}",
                    daemon=False,
                )

                self._worker_thread.start()

            except Exception as exc:
                self._worker_thread = None

                self._status.manager_state = ManagerState.FAILED
                self._status.diagnostic_message = str(exc)
                self._status.stopped_at = datetime.now(timezone.utc)

                raise


    def stop(self) -> None:
        """Request orderly Peripheral Manager shutdown."""

        with self._state_lock:
            state = self._status.manager_state

            if state == ManagerState.INITIALIZED:
                self._status.manager_state = ManagerState.STOPPED
                self._status.stopped_at = datetime.now(timezone.utc)
                return

            if state in {
                ManagerState.STARTING,
                ManagerState.RUNNING,
            }:
                self._status.manager_state = ManagerState.STOPPING

            self._stop_event.set()

            worker_thread = self._worker_thread

        if worker_thread is not None:
            worker_thread.join()


    def _initialize_configuration(self) -> None:
        """Load and establish the installed peripheral configuration."""

        registry = load_peripheral_registry(
            self._aircraft_id
        )

        communication_required = requires_communication(
            registry
        )

        with self._state_lock:
            self._registry = registry
            self._evidence_states = {
                peripheral_id: PeripheralEvidenceState()
                for peripheral_id in registry
            }

            if communication_required:
                self._status.communication_state = (
                    CommunicationState.DISCONNECTED
                )
            else:
                self._status.communication_state = (
                    CommunicationState.NOT_REQUIRED
                )

        LOGGER.info(
            "Peripheral configuration loaded: "
            "aircraft=%s peripherals=%s communication_required=%s",
            self._aircraft_id,
            len(registry),
            communication_required,
        )

        for peripheral_id, entry in registry.items():
            LOGGER.info(
                "Peripheral configuration: "
                "aircraft=%s peripheral=%s status=%s diagnostic=%s",
                self._aircraft_id,
                peripheral_id,
                entry.runtime_status.configuration_status,
                entry.runtime_status.diagnostic_message,
            )


    def _initialize_command_metadata(self) -> None:
        """Load and validate declarative command metadata."""

        metadata_path = (
            Path(__file__).resolve().parents[1]
            / "tooling"
            / "metadata"
            / "mavlink_commands.yaml"
        )

        metadata = load_yaml_file(metadata_path)

        validate_metadata(metadata)

        self._command_metadata = metadata


    def _initialize_communication(self) -> None:
        """Initialize independent peripheral communications."""

        if self._status.communication_state == (
            CommunicationState.NOT_REQUIRED
        ):
            LOGGER.info(
                "Peripheral communication not required: aircraft=%s",
                self._aircraft_id,
            )
            return

        if self._communication_configuration is None:
            with self._state_lock:
                self._status.communication_diagnostic_message = (
                    "Peripheral communication configuration "
                    "has not been supplied."
                )

            LOGGER.warning(
                "Peripheral communication required but not configured: "
                "aircraft=%s",
                self._aircraft_id,
            )

            return

        self._communication = PeripheralCommunication(
            self._communication_configuration
        )

        LOGGER.info(
            "Peripheral communication initialized: aircraft=%s",
            self._aircraft_id,
        )


    def _attempt_connection(self) -> None:
        """Attempt to establish independent peripheral communications."""

        if self._communication is None:
            return

        if self._communication_configuration is None:
            return

        if monotonic() < self._next_connection_attempt_at:
            return

        with self._state_lock:
            previous_state = self._status.communication_state

            self._status.communication_state = (
                CommunicationState.CONNECTING
            )

        try:
            self._communication.open()

        except (OSError, ConnectionError) as exc:
            self._next_connection_attempt_at = (
                monotonic()
                + self._communication_configuration.reconnect_interval_seconds
            )

            with self._state_lock:
                self._status.communication_state = (
                    CommunicationState.RECONNECTING
                )
                self._status.communication_diagnostic_message = str(exc)

            if previous_state != CommunicationState.RECONNECTING:
                LOGGER.warning(
                    "Peripheral communication connection failed: "
                    "aircraft=%s diagnostic=%s",
                    self._aircraft_id,
                    exc,
                )

            return

        self._connection_opened_at = monotonic()
        self._last_heartbeat_monotonic = None


    def _invalidate_outstanding_acknowledgments(
        self,
        diagnostic_message: str,
    ) -> None:
        with self._state_lock:
            for correlation_key in tuple(
                self._acknowledgment_deadlines
            ):
                owner = self._acknowledgment_registry.get_owner(
                    correlation_key
                )

                if owner is None:
                    raise RuntimeError(
                        "Acknowledgment deadline has no correlation owner."
                    )

                operation_id = owner.operation_id
                record = self._operations[operation_id]

                self._acknowledgment_registry.quarantine(
                    correlation_key,
                    operation_id,
                )

                self._quarantine_completion_evidence(
                    operation_id
                )

                self._observed_completion_evidence.pop(
                    operation_id,
                    None,
                )

                record.status = OperationStatus.INDETERMINATE
                record.finished_at = datetime.now(timezone.utc)
                record.diagnostic_message = diagnostic_message

                del self._acknowledgment_deadlines[
                    correlation_key
                ]


    def _invalidate_outstanding_completions(
        self,
        diagnostic_message: str,
    ) -> None:
        with self._state_lock:
            for operation_id in tuple(
                self._completion_deadlines
            ):
                record = self._operations[operation_id]

                self._quarantine_completion_evidence(
                    operation_id
                )

                self._observed_completion_evidence.pop(
                    operation_id,
                    None,
                )

                record.status = OperationStatus.INDETERMINATE
                record.finished_at = datetime.now(timezone.utc)
                record.diagnostic_message = diagnostic_message


    def _cancel_pending_retries(
        self,
        diagnostic_message: str,
    ) -> None:
        """Terminate retries without retransmitting commands."""

        with self._state_lock:
            now = datetime.now(timezone.utc)

            for operation_id, record in self._operations.items():
                if record.status not in {
                    OperationStatus.RETRY_PENDING,
                    OperationStatus.QUEUED,
                }:
                    continue

                if record.attempt_count == 0:
                    continue

                self._retry_deadlines.pop(
                    operation_id,
                    None,
                )

                self._prepared_commands.pop(
                    operation_id,
                    None,
                )

                record.status = OperationStatus.FAILED
                record.finished_at = now
                record.diagnostic_message = (
                    "Retry cancelled: "
                    f"{diagnostic_message}"
                )


    def _handle_communication_loss(
        self,
        diagnostic_message: str,
    ) -> None:
        """Release the connection and schedule communications recovery."""

        if self._communication is not None:
            try:
                self._communication.close()

            except OSError as exc:
                diagnostic_message += f"; cleanup error: {exc}"

        self._connection_opened_at = None
        self._last_heartbeat_monotonic = None

        self._invalidate_outstanding_acknowledgments(
            diagnostic_message
        )

        self._invalidate_outstanding_completions(
            diagnostic_message
        )

        self._cancel_pending_retries(
            diagnostic_message
        )

        if self._communication_configuration is not None:
            self._next_connection_attempt_at = (
                monotonic()
                + self._communication_configuration.reconnect_interval_seconds
            )

        with self._state_lock:
            self._status.communication_state = (
                CommunicationState.RECONNECTING
            )

            self._status.last_disconnection_at = datetime.now(
                timezone.utc
            )

            self._status.communication_diagnostic_message = (
                diagnostic_message
            )

            observed_at = self._status.last_disconnection_at

            for peripheral_id, entry in self._registry.items():
                process_communication_unavailable(
                    entry=entry,
                    evidence_state=self._evidence_states[
                        peripheral_id
                    ],
                    observed_at=observed_at,
                )

        LOGGER.warning(
            "Peripheral communication lost: "
            "aircraft=%s diagnostic=%s",
            self._aircraft_id,
            diagnostic_message,
        )


    def _process_heartbeat(
        self,
        message: mavutil.mavlink.MAVLink_message,
    ) -> None:
        """Process heartbeat evidence from the flight controller."""

        if self._communication is None:
            return

        if not self._communication.accept_heartbeat(message):
            return

        observed_monotonic = monotonic()
        self._last_heartbeat_monotonic = observed_monotonic

        observed_at = datetime.now(timezone.utc)
        connection_established = False
        connection_recovered = False

        with self._state_lock:
            self._status.last_heartbeat_at = observed_at

            if self._status.communication_state != (
                CommunicationState.CONNECTED
            ):
                connection_established = True
                connection_recovered = (
                    self._status.last_connection_at is not None
                )

                self._status.communication_state = (
                    CommunicationState.CONNECTED
                )

                self._status.last_connection_at = observed_at

                self._status.communication_diagnostic_message = None

            for peripheral_id, entry in self._registry.items():
                process_communication_available(
                    entry=entry,
                    evidence_state=self._evidence_states[
                        peripheral_id
                    ],
                    observed_monotonic=observed_monotonic,
                    observed_at=observed_at,
                )

        if connection_established:
            LOGGER.info(
                "Peripheral communication %s: aircraft=%s",
                "recovered" if connection_recovered else "established",
                self._aircraft_id,
            )


    def _check_heartbeat_timeout(self) -> None:
        """Detect missing or expired flight controller heartbeats."""

        if self._communication_configuration is None:
            return

        if self._connection_opened_at is None:
            return

        timeout = (
            self._communication_configuration.heartbeat_timeout_seconds
        )

        if self._last_heartbeat_monotonic is None:
            heartbeat_age = (
                monotonic() - self._connection_opened_at
            )

            if heartbeat_age >= timeout:
                self._handle_communication_loss(
                    "Timed out waiting for initial "
                    "flight controller heartbeat."
                )

            return

        heartbeat_age = (
            monotonic() - self._last_heartbeat_monotonic
        )

        if heartbeat_age >= timeout:
            self._handle_communication_loss(
                "Flight controller heartbeat lost."
            )


    def _process_peripheral_evidence(
        self,
        message: mavutil.mavlink.MAVLink_message,
    ) -> None:
        """Process evidence originating from the target aircraft."""

        if self._communication is None:
            return

        if not self._communication.is_target_system_message(message):
            return

        observed_monotonic = monotonic()
        observed_at = datetime.now(timezone.utc)

        with self._state_lock:
            if self._status.communication_state != (
                CommunicationState.CONNECTED
            ):
                return

            for peripheral_id, entry in self._registry.items():
                process_message_evidence(
                    entry=entry,
                    evidence_state=self._evidence_states[
                        peripheral_id
                    ],
                    message=message,
                    observed_monotonic=observed_monotonic,
                    observed_at=observed_at,
                )


    def _expire_peripheral_evidence(self) -> None:
        """Evaluate the expiration of peripheral evidence."""

        current_monotonic = monotonic()
        observed_at = datetime.now(timezone.utc)

        with self._state_lock:
            for peripheral_id, entry in self._registry.items():
                expire_message_evidence(
                    entry=entry,
                    evidence_state=self._evidence_states[
                        peripheral_id
                    ],
                    current_monotonic=current_monotonic,
                    observed_at=observed_at,
                )


    def _resolve_completion_mechanism(
        self,
        request: PeripheralOperationRequest,
    ) -> str:
        """Resolve the profile-declared operation completion mechanism."""

        entry = self._registry[
            request.aircraft_peripheral_id
        ]

        operation = entry.installation.profile[
            "operations"
        ][request.operation_name]

        return operation["runtime"]["completion"]["mechanism"]


    def _resolve_completion_timeout(
        self,
        request: PeripheralOperationRequest,
    ) -> float:
        """Resolve the profile-declared completion timeout."""

        entry = self._registry[
            request.aircraft_peripheral_id
        ]

        operation = entry.installation.profile[
            "operations"
        ][request.operation_name]

        return float(
            operation["runtime"][
                "completion_timeout_seconds"
            ]
        )


    def _resolve_completion_evidence(
        self,
        record: PeripheralOperationRecord,
    ) -> dict[str, Any] | None:
        """Resolve the independent completion evidence for an operation."""

        request = record.request

        entry = self._registry[
            request.aircraft_peripheral_id
        ]

        operation = entry.installation.profile[
            "operations"
        ][request.operation_name]

        completion = operation["runtime"]["completion"]

        if completion["mechanism"] == "acknowledgment":
            return None

        return resolve_message_evidence(
            evidence=completion["evidence"],
            installation_parameters=(
                entry.installation.installation_parameters
            ),
            operation_parameters=record.validated_parameters,
        )


    def _completion_evidence_available(
        self,
        evidence: dict[str, Any] | None,
    ) -> bool:
        """Determine whether completion evidence is available for reservation."""

        if evidence is None:
            return True

        available = True

        for operation_id, existing_evidence in (
            self._completion_evidence.items()
        ):
            if not message_evidence_overlaps(
                evidence,
                existing_evidence,
            ):
                continue

            if operation_id in (
                self._quarantined_completion_evidence
            ):
                raise PeripheralOperationValidationError(
                    "Overlapping completion evidence is quarantined."
                )

            available = False

        return available


    def _release_completion_evidence(
        self,
        operation_id: str,
    ) -> None:
        """Release completion evidence ownership when permitted."""

        if operation_id in self._quarantined_completion_evidence:
            return

        self._completion_evidence.pop(
            operation_id,
            None,
        )

        self._completion_deadlines.pop(
            operation_id,
            None,
        )


    def _quarantine_completion_evidence(
        self,
        operation_id: str,
    ) -> None:
        """Retain completion evidence ownership following uncertainty."""

        if operation_id not in self._completion_evidence:
            return

        self._quarantined_completion_evidence.add(
            operation_id
        )

        self._completion_deadlines.pop(
            operation_id,
            None,
        )


    def _process_acknowledgment_in_progress(
        self,
        correlation_key: AcknowledgmentCorrelationKey,
        operation_id: str,
    ) -> None:
        """Record a nonterminal command acknowledgment."""

        with self._state_lock:
            record = self._operations[operation_id]

            if record.status != OperationStatus.TRANSMITTED:
                return

            acknowledgment_deadline = (
                self._acknowledgment_deadlines.get(
                    correlation_key
                )
            )

            if (
                acknowledgment_deadline is None
                or monotonic() >= acknowledgment_deadline
            ):
                return

            if self._acknowledgment_registry.is_quarantined(
                correlation_key
            ):
                return

            record.acknowledged_at = datetime.now(timezone.utc)
            record.status = OperationStatus.ACKNOWLEDGED


    def _complete_operation_from_evidence(
        self,
        operation_id: str,
    ) -> None:
        """Finalize an acknowledged operation with independent evidence."""

        record = self._operations[operation_id]

        if operation_id not in self._resolved_acknowledgments:
            return

        if record.status not in {
            OperationStatus.ACKNOWLEDGED,
            OperationStatus.INDETERMINATE,
        }:
            return

        completion_deadline = self._completion_deadlines.get(
            operation_id
        )

        if (
            completion_deadline is None
            or monotonic() >= completion_deadline
        ):
            return

        if operation_id not in self._observed_completion_evidence:
            return

        now = datetime.now(timezone.utc)

        record.status = OperationStatus.COMPLETED
        record.completed_at = now
        record.finished_at = now
        record.diagnostic_message = None

        self._completion_deadlines.pop(
            operation_id,
            None,
        )

        self._observed_completion_evidence.pop(
            operation_id,
            None,
        )

        self._release_completion_evidence(
            operation_id
        )


    def _process_acknowledgment_accepted(
        self,
        correlation_key: AcknowledgmentCorrelationKey,
        operation_id: str,
    ) -> None:
        """Process a successful terminal command acknowledgment."""

        with self._state_lock:
            if operation_id in self._resolved_acknowledgments:
                return

            record = self._operations[operation_id]

            if record.status not in {
                OperationStatus.TRANSMITTED,
                OperationStatus.ACKNOWLEDGED,
                OperationStatus.INDETERMINATE,
            }:
                return

            acknowledgment_deadline = (
                self._acknowledgment_deadlines.get(
                    correlation_key
                )
            )

            now = datetime.now(timezone.utc)

            if (
                acknowledgment_deadline is None
                or monotonic() >= acknowledgment_deadline
            ):
                self._acknowledgment_registry.quarantine(
                    correlation_key,
                    operation_id,
                )

                self._quarantine_completion_evidence(
                    operation_id
                )

                self._observed_completion_evidence.pop(
                    operation_id,
                    None,
                )

                record.status = OperationStatus.INDETERMINATE
                record.finished_at = now
                record.diagnostic_message = (
                    "Command acknowledgment deadline expired."
                )

            was_indeterminate = (
                record.status == OperationStatus.INDETERMINATE
            )

            completion_mechanism = (
                self._resolve_completion_mechanism(
                    record.request
                )
            )

            if record.acknowledged_at is None:
                record.acknowledged_at = now

            self._acknowledgment_deadlines.pop(
                correlation_key,
                None,
            )

            self._acknowledgment_registry.release(
                correlation_key,
                operation_id,
            )

            self._resolved_acknowledgments.add(
                operation_id
            )

            if completion_mechanism == "acknowledgment":
                record.status = OperationStatus.COMPLETED
                record.completed_at = now
                record.finished_at = now
                record.diagnostic_message = None

            else:
                completion_timeout = (
                    self._resolve_completion_timeout(
                        record.request
                    )
                )

                self._completion_deadlines[
                    operation_id
                ] = monotonic() + completion_timeout

                if was_indeterminate:
                    record.diagnostic_message = (
                        "Late acknowledgment received; "
                        "independent completion evidence required."
                    )
                else:
                    record.status = OperationStatus.ACKNOWLEDGED
                    record.finished_at = None
                    record.diagnostic_message = None

                self._complete_operation_from_evidence(
                    operation_id
                )


    def _process_acknowledgment_failed(
        self,
        correlation_key,
        operation_id,
        result,
    ) -> None:
        """Process a rejected command and evaluate retry eligibility."""

        with self._state_lock:
            if operation_id in self._resolved_acknowledgments:
                return

            record = self._operations[operation_id]

            if record.status not in {
                OperationStatus.TRANSMITTED,
                OperationStatus.ACKNOWLEDGED,
                OperationStatus.INDETERMINATE,
            }:
                return

            now = datetime.now(timezone.utc)

            acknowledgment_deadline = (
                self._acknowledgment_deadlines.get(
                    correlation_key
                )
            )

            outcome_indeterminate = (
                record.status != OperationStatus.TRANSMITTED
                or acknowledgment_deadline is None
                or monotonic() >= acknowledgment_deadline
                or self._acknowledgment_registry.is_quarantined(
                    correlation_key
                )
                or operation_id in self._observed_completion_evidence
            )

            if record.acknowledged_at is None:
                record.acknowledged_at = now

            self._acknowledgment_deadlines.pop(
                correlation_key,
                None,
            )

            self._resolved_acknowledgments.add(
                operation_id
            )

            self._observed_completion_evidence.pop(
                operation_id,
                None,
            )

            if outcome_indeterminate:
                self._acknowledgment_registry.quarantine(
                    correlation_key,
                    operation_id,
                )

                self._quarantine_completion_evidence(
                    operation_id
                )

                record.status = OperationStatus.INDETERMINATE
                record.finished_at = now
                record.diagnostic_message = (
                    f"Command acknowledgment returned result {result}; "
                    "physical operation outcome is uncertain."
                )

                return

            self._acknowledgment_registry.release(
                correlation_key,
                operation_id,
            )

            self._release_completion_evidence(
                operation_id
            )

            if (
                result
                == resolve_peripheral_dialect().MAV_RESULT_TEMPORARILY_REJECTED
            ):
                retry_delay = self._resolve_retry_delay(
                    record,
                    outcome_indeterminate=False,
                )

                if retry_delay is not None:
                    self._schedule_operation_retry(
                        record,
                        delay_seconds=retry_delay,
                        diagnostic_message=(
                            "Command temporarily rejected; "
                            "retry pending."
                        ),
                    )

                    return

            record.status = OperationStatus.FAILED
            record.finished_at = now
            record.diagnostic_message = (
                f"Command acknowledgment returned result {result}."
            )


    def _process_acknowledgment_indeterminate(
        self,
        correlation_key,
        operation_id,
        result,
    ) -> None:
        with self._state_lock:
            if operation_id in self._resolved_acknowledgments:
                return

            record = self._operations[operation_id]

            if record.status not in {
                OperationStatus.TRANSMITTED,
                OperationStatus.ACKNOWLEDGED,
                OperationStatus.INDETERMINATE,
            }:
                return

            now = datetime.now(timezone.utc)

            if record.acknowledged_at is None:
                record.acknowledged_at = now

            self._acknowledgment_registry.quarantine(
                correlation_key,
                operation_id,
            )

            self._acknowledgment_deadlines.pop(
                correlation_key,
                None,
            )

            self._resolved_acknowledgments.add(
                operation_id
            )

            self._quarantine_completion_evidence(
                operation_id
            )

            self._observed_completion_evidence.pop(
                operation_id,
                None,
            )

            record.status = OperationStatus.INDETERMINATE
            record.finished_at = now
            record.diagnostic_message = (
                f"Command acknowledgment returned result {result}; "
                "physical operation outcome is uncertain."
            )


    def _process_acknowledgment_result(
        self,
        correlation_key: AcknowledgmentCorrelationKey,
        operation_id: str,
        message,
    ) -> None:
        """Dispatch a command acknowledgment according to its result."""

        dialect = resolve_peripheral_dialect()

        result = message.result

        if result == dialect.MAV_RESULT_IN_PROGRESS:
            self._process_acknowledgment_in_progress(
                correlation_key,
                operation_id,
            )

        elif result == dialect.MAV_RESULT_ACCEPTED:
            self._process_acknowledgment_accepted(
                correlation_key,
                operation_id,
            )

        elif result in {
            dialect.MAV_RESULT_TEMPORARILY_REJECTED,
            dialect.MAV_RESULT_DENIED,
            dialect.MAV_RESULT_UNSUPPORTED,
        }:
            self._process_acknowledgment_failed(
                correlation_key,
                operation_id,
                result,
            )

        else:
            self._process_acknowledgment_indeterminate(
                correlation_key,
                operation_id,
                result,
            )


    def _process_acknowledgment(self, message) -> None:
        """Resolve an incoming acknowledgment to its original operation."""

        if self._status.communication_state != (
            CommunicationState.CONNECTED
        ):
            return

        if self._communication_configuration is None:
            return

        correlation_key = resolve_acknowledgment_key(
            message,
            source_system=(
                self._communication_configuration.source_system
            ),
            source_component=(
                self._communication_configuration.source_component
            ),
        )

        if correlation_key is None:
            return

        owner = self._acknowledgment_registry.get_owner(
            correlation_key
        )

        if owner is None:
            return

        self._process_acknowledgment_result(
            correlation_key,
            owner.operation_id,
            message,
        )


    def _process_completion_evidence(self, message) -> None:
        """Evaluate incoming independent operation completion evidence."""

        if self._status.communication_state != (
            CommunicationState.CONNECTED
        ):
            return

        if self._communication is None:
            return

        if message.get_type() == "COMMAND_ACK":
            return

        if not self._communication.is_target_system_message(
            message
        ):
            return

        with self._state_lock:
            for operation_id, evidence in (
                tuple(self._completion_evidence.items())
            ):
                record = self._operations[operation_id]

                if record.status == OperationStatus.INDETERMINATE:
                    if operation_id not in self._completion_deadlines:
                        continue

                elif record.status not in {
                    OperationStatus.TRANSMITTED,
                    OperationStatus.ACKNOWLEDGED,
                }:
                    continue

                if not matches_resolved_message_evidence(
                    message=message,
                    evidence=evidence,
                ):
                    continue

                self._observed_completion_evidence[
                    operation_id
                ] = datetime.now(timezone.utc)

                self._complete_operation_from_evidence(
                    operation_id
                )

                break


    def _process_communication(self) -> None:
        """Execute one peripheral communications processing cycle."""

        if self._communication is None:
            return

        if not self._communication.is_open():
            self._attempt_connection()
            return

        try:
            if self._communication.connection_closed():
                self._handle_communication_loss(
                    "Peripheral communication connection closed."
                )
                return

            message = self._communication.receive_message()

        except OSError as exc:
            self._handle_communication_loss(str(exc))
            return

        if message is not None:
            if message.get_type() == "HEARTBEAT":
                self._process_heartbeat(message)

        self._check_heartbeat_timeout()

        if message is not None:
            self._process_acknowledgment(message)
            self._process_peripheral_evidence(message)
            self._process_completion_evidence(message)


    def _cancel_untransmitted_operations(self) -> None:
        with self._state_lock:
            now = datetime.now(timezone.utc)

            for operation_id, record in self._operations.items():
                if record.status not in {
                    OperationStatus.REQUESTED,
                    OperationStatus.QUEUED,
                    OperationStatus.RETRY_PENDING,
                }:
                    continue

                record.status = OperationStatus.CANCELLED
                record.finished_at = now
                record.diagnostic_message = (
                    "Peripheral Manager shutdown before transmission."
                )

                self._prepared_commands.pop(
                    operation_id,
                    None,
                )


    def _shutdown_communication(self) -> None:
        """Release independent peripheral communications."""

        shutdown_message = (
            "Peripheral Manager shutdown before operation resolution."
        )

        self._invalidate_outstanding_acknowledgments(
            shutdown_message
        )

        self._invalidate_outstanding_completions(
            shutdown_message
        )

        self._cancel_pending_retries(
            shutdown_message
        )

        self._cancel_untransmitted_operations()

        diagnostic_message = None

        if self._communication is not None:
            try:
                self._communication.close()

            except Exception as exc:
                diagnostic_message = (
                    "Peripheral communication cleanup error: "
                    f"{type(exc).__name__}: {exc}"
                )

                with self._state_lock:
                    self._status.manager_state = ManagerState.FAILED

                    if self._status.diagnostic_message is None:
                        self._status.diagnostic_message = (
                            diagnostic_message
                        )

        self._connection_opened_at = None
        self._last_heartbeat_monotonic = None

        with self._state_lock:
            if self._status.communication_state != (
                CommunicationState.NOT_REQUIRED
            ):
                self._status.communication_state = (
                    CommunicationState.DISCONNECTED
                )

                if self._status.last_connection_at is not None:
                    if self._status.last_disconnection_at is None or (
                        self._status.last_connection_at
                        > self._status.last_disconnection_at
                    ):
                        self._status.last_disconnection_at = (
                            datetime.now(timezone.utc)
                        )

            observed_at = datetime.now(timezone.utc)

            for peripheral_id, entry in self._registry.items():
                process_communication_unavailable(
                    entry=entry,
                    evidence_state=self._evidence_states[
                        peripheral_id
                    ],
                    observed_at=observed_at,
                )

            if diagnostic_message is not None:
                self._status.communication_diagnostic_message = (
                    diagnostic_message
                )

    def _resolve_command_correlation_key(
        self,
        compiled_command: dict[str, Any],
    ) -> AcknowledgmentCorrelationKey:
        """Resolve the correlation identity of an outgoing command."""

        if self._communication is None:
            raise PeripheralOperationValidationError(
                "Peripheral communication is not initialized."
            )

        target_identity = (
            self._communication.get_target_identity()
        )

        if target_identity is None:
            raise PeripheralOperationValidationError(
                "Flight controller identity is not established."
            )

        target_system, target_component = target_identity

        if target_system == 0 or target_component == 0:
            raise PeripheralOperationValidationError(
                "Flight controller identity is invalid."
            )

        return AcknowledgmentCorrelationKey(
            target_system=target_system,
            target_component=target_component,
            command_id=compiled_command["command_id"],
        )


    def _process_operation_request(
        self,
        request: PeripheralOperationRequest,
    ) -> None:
        """Validate and prepare an initial operation or retry."""

        try:
            entry = self._registry.get(
                request.aircraft_peripheral_id
            )

            if entry is None:
                raise PeripheralOperationValidationError(
                    "Unknown aircraft peripheral."
                )

            if (
                self._status.communication_state
                != CommunicationState.CONNECTED
            ):
                raise PeripheralOperationValidationError(
                    "Peripheral communication is not connected."
                )

            validated_parameters, compiled_command = (
                prepare_operation(
                    entry=entry,
                    request=request,
                    command_metadata=self._command_metadata,
                )
            )

            correlation_key = (
                self._resolve_command_correlation_key(
                    compiled_command
                )
            )

            if self._acknowledgment_registry.is_quarantined(
                correlation_key
            ):
                raise PeripheralOperationValidationError(
                    "Command acknowledgment correlation "
                    "is quarantined."
                )

            with self._state_lock:
                validate_operation_compatibility(
                    entry=entry,
                    request=request,
                    existing_operations=self._operations.values(),
                )

        except (
            PeripheralOperationValidationError,
            PeripheralParameterValidationError,
            CommandValidationError,
        ) as exc:
            with self._state_lock:
                record = self._operations[request.operation_id]

                if record.attempt_count > 0:
                    record.status = OperationStatus.FAILED
                    record.diagnostic_message = (
                        f"Retry preparation rejected: {exc}"
                    )

                else:
                    record.status = OperationStatus.REJECTED
                    record.diagnostic_message = str(exc)

                record.finished_at = datetime.now(timezone.utc)

            return

        except Exception as exc:
            with self._state_lock:
                record = self._operations[request.operation_id]
                record.status = OperationStatus.FAILED
                record.diagnostic_message = (
                    f"{type(exc).__name__}: {exc}"
                )
                record.finished_at = datetime.now(timezone.utc)

            return

        with self._state_lock:
            record = self._operations[request.operation_id]

            record.validated_parameters = validated_parameters

            self._prepared_commands[request.operation_id] = (
                compiled_command
            )

            record.status = OperationStatus.QUEUED


    def _process_operation_requests(self) -> None:
        """Process the next pending peripheral operation request."""

        if self._stop_event.is_set():
            return

        try:
            request = self._request_queue.get_nowait()

        except Empty:
            return

        try:
            self._process_operation_request(request)

        finally:
            self._request_queue.task_done()


    def _validate_scheduled_operation(
        self,
        request: PeripheralOperationRequest,
    ) -> None:
        """Revalidate an operation immediately before transmission."""

        entry = self._registry.get(
            request.aircraft_peripheral_id
        )

        if entry is None:
            raise PeripheralOperationValidationError(
                "Unknown aircraft peripheral."
            )

        if (
            self._status.communication_state
            != CommunicationState.CONNECTED
        ):
            raise PeripheralOperationValidationError(
                "Peripheral communication is not connected."
            )

        validate_peripheral_eligibility(entry)

        with self._state_lock:
            validate_operation_compatibility(
                entry=entry,
                request=request,
                existing_operations=self._operations.values(),
            )


    def _prepare_scheduled_command(
        self,
        request: PeripheralOperationRequest,
        compiled_command: dict[str, Any],
    ) -> tuple[
        AcknowledgmentCorrelationKey,
        dict[str, Any],
         ] | None:
        """Prepare an eligible queued initial command or retry."""

        self._validate_scheduled_operation(request)

        correlation_key = (
            self._resolve_command_correlation_key(
                compiled_command
            )
        )

        if self._acknowledgment_registry.is_quarantined(
            correlation_key
        ):
            raise PeripheralOperationValidationError(
                "Command acknowledgment correlation "
                "is quarantined."
            )

        if self._acknowledgment_registry.get_owner(
            correlation_key
        ) is not None:
            return None

        with self._state_lock:
            record = self._operations[request.operation_id]

            confirmation = min(
                record.attempt_count,
                255,
            )

        native_command = prepare_native_command(
            compiled_command=compiled_command,
            target_system=correlation_key.target_system,
            target_component=correlation_key.target_component,
            confirmation=confirmation,
        )

        return correlation_key, native_command


    def _reject_scheduled_operation(
        self,
        operation_id: str,
        diagnostic_message: str,
    ) -> None:
        """Reject a queued initial operation or retry."""

        with self._state_lock:
            record = self._operations[operation_id]

            if record.attempt_count > 0:
                record.status = OperationStatus.FAILED
                record.diagnostic_message = (
                    f"Retry dispatch rejected: {diagnostic_message}"
                )

            else:
                record.status = OperationStatus.REJECTED
                record.diagnostic_message = diagnostic_message

            record.finished_at = datetime.now(timezone.utc)

            self._prepared_commands.pop(
                operation_id,
                None,
            )


    def _acquire_scheduled_command(
        self,
        operation_id: str,
        correlation_key: AcknowledgmentCorrelationKey,
    ) -> bool:
        """Acquire correlation ownership before transmission."""

        if self._stop_event.is_set():
            return False

        return self._acknowledgment_registry.acquire(
            correlation_key,
            operation_id,
        )


    def _resolve_retry_policy(
        self,
        request: PeripheralOperationRequest,
    ) -> tuple[int, float, bool]:
        """Resolve the effective peripheral operation retry policy."""

        entry = self._registry[
            request.aircraft_peripheral_id
        ]

        operation = entry.installation.profile[
            "operations"
        ][request.operation_name]

        retry = operation["runtime"].get(
            "retry",
            {},
        )

        maximum_retries = retry.get(
            "maximum_retries",
            0,
        )

        interval_seconds = float(
            retry.get("interval_seconds", 0.0)
        )

        allow_indeterminate_retry = (
            retry.get("allow_indeterminate_retry", False)
            and not entry.installation.safety_critical
        )

        return (
            maximum_retries,
            interval_seconds,
            allow_indeterminate_retry,
        )


    def _resolve_retry_delay(
        self,
        record: PeripheralOperationRecord,
        *,
        outcome_indeterminate: bool,
    ) -> float | None:
        """Determine whether another attempt is authorized."""

        (
            maximum_retries,
            interval_seconds,
            allow_indeterminate_retry,
        ) = self._resolve_retry_policy(
            record.request
        )

        if maximum_retries == 0:
            return None

        if record.attempt_count == 0:
            return None

        if record.attempt_count > maximum_retries:
            return None

        if (
            outcome_indeterminate
            and not allow_indeterminate_retry
        ):
            return None

        return interval_seconds


    def _schedule_operation_retry(
        self,
        record: PeripheralOperationRecord,
        *,
        delay_seconds: float,
        diagnostic_message: str,
    ) -> None:
        """Schedule an authorized retry while holding the state lock."""

        operation_id = record.request.operation_id

        self._retry_deadlines[operation_id] = (
            monotonic() + delay_seconds
        )

        record.status = OperationStatus.RETRY_PENDING
        record.finished_at = None
        record.diagnostic_message = diagnostic_message


    def _resolve_acknowledgment_timeout(
        self,
        request: PeripheralOperationRequest,
    ) -> float:
        """Resolve the acknowledgment timeout from the Peripheral Profile."""

        entry = self._registry[
            request.aircraft_peripheral_id
        ]

        operation = entry.installation.profile[
            "operations"
        ][request.operation_name]

        return float(
            operation["runtime"][
                "acknowledgment_timeout_seconds"
            ]
        )


    def _transmit_scheduled_command(
        self,
        operation_id: str,
        correlation_key: AcknowledgmentCorrelationKey,
        native_command: dict[str, Any],
    ) -> None:
        """Transmit an initial command or retry with correlation ownership."""

        communication_failure = None

        with self._state_lock:
            if self._stop_event.is_set():
                self._acknowledgment_registry.release(
                    correlation_key,
                    operation_id,
                )

                self._release_completion_evidence(
                    operation_id
                )

                return

            record = self._operations[operation_id]

            acknowledgment_timeout = (
                self._resolve_acknowledgment_timeout(
                    record.request
                )
            )

            try:
                self._communication.transmit_command(
                    native_command
                )

            except PeripheralTransportUnavailableError as exc:
                self._acknowledgment_registry.release(
                    correlation_key,
                    operation_id,
                )

                self._release_completion_evidence(
                    operation_id
                )

                if record.attempt_count > 0:
                    record.status = OperationStatus.FAILED
                    record.diagnostic_message = (
                        f"Retry transport unavailable: {exc}"
                    )

                else:
                    record.status = OperationStatus.REJECTED
                    record.diagnostic_message = str(exc)

                record.finished_at = datetime.now(timezone.utc)

                communication_failure = str(exc)

            except Exception as exc:
                self._resolved_acknowledgments.discard(
                    operation_id
                )

                self._observed_completion_evidence.pop(
                    operation_id,
                    None,
                )

                self._acknowledgment_registry.quarantine(
                    correlation_key,
                    operation_id,
                )

                self._quarantine_completion_evidence(
                    operation_id
                )

                record.attempt_count += 1
                record.transmitted_at = None
                record.acknowledged_at = None
                record.completed_at = None

                record.status = OperationStatus.INDETERMINATE
                record.diagnostic_message = (
                    f"{type(exc).__name__}: {exc}"
                )
                record.finished_at = datetime.now(timezone.utc)

                communication_failure = (
                    record.diagnostic_message
                )

            else:
                self._resolved_acknowledgments.discard(
                    operation_id
                )

                self._observed_completion_evidence.pop(
                    operation_id,
                    None,
                )

                self._acknowledgment_deadlines[
                    correlation_key
                ] = monotonic() + acknowledgment_timeout

                record.attempt_count += 1
                record.transmitted_at = datetime.now(timezone.utc)
                record.acknowledged_at = None
                record.completed_at = None
                record.finished_at = None
                record.diagnostic_message = None
                record.status = OperationStatus.TRANSMITTED

            self._prepared_commands.pop(
                operation_id,
                None,
            )

        if communication_failure is not None:
            self._handle_communication_loss(
                communication_failure
            )


    def _process_pending_retries(self) -> None:
        """Return eligible retries to the existing operation dispatcher."""

        if self._stop_event.is_set():
            return

        now = monotonic()

        with self._state_lock:
            due_operation_ids = [
                operation_id
                for operation_id, deadline
                in self._retry_deadlines.items()
                if now >= deadline
            ]

        for operation_id in due_operation_ids:
            if self._stop_event.is_set():
                return

            with self._state_lock:
                record = self._operations[operation_id]

                self._retry_deadlines.pop(
                    operation_id,
                    None,
                )

                if record.status != OperationStatus.RETRY_PENDING:
                    continue

                request = record.request

            self._process_operation_request(request)


    def _process_scheduled_operations(self) -> None:
        """Process queued operations in scheduling order."""

        for operation_id in tuple(self._prepared_commands):
            if self._stop_event.is_set():
                return

            with self._state_lock:
                compiled_command = (
                    self._prepared_commands.get(operation_id)
                )

                if compiled_command is None:
                    continue

                record = self._operations[operation_id]
                request = record.request

            try:
                prepared = self._prepare_scheduled_command(
                    request,
                    compiled_command,
                )

                completion_evidence = (
                    self._resolve_completion_evidence(record)
                )

                evidence_available = (
                    self._completion_evidence_available(
                        completion_evidence
                    )
                )

            except PeripheralOperationValidationError as exc:
                self._reject_scheduled_operation(
                    operation_id,
                    str(exc),
                )
                continue

            if prepared is None or not evidence_available:
                continue

            correlation_key, native_command = prepared

            if not self._acquire_scheduled_command(
                operation_id,
                correlation_key,
            ):
                continue

            if completion_evidence is not None:
                self._completion_evidence[
                    operation_id
                ] = completion_evidence

            self._transmit_scheduled_command(
                operation_id,
                correlation_key,
                native_command,
            )


    def _expire_acknowledgment_deadlines(self) -> None:
        now = monotonic()

        for correlation_key, deadline in tuple(
            self._acknowledgment_deadlines.items()
        ):
            if now < deadline:
                continue

            owner = self._acknowledgment_registry.get_owner(
                correlation_key
            )

            if owner is None:
                raise RuntimeError(
                    "Acknowledgment deadline has no correlation owner."
                )

            with self._state_lock:
                operation_id = owner.operation_id
                record = self._operations[operation_id]

                self._acknowledgment_registry.quarantine(
                    correlation_key,
                    operation_id,
                )

                self._quarantine_completion_evidence(
                    operation_id
                )

                self._observed_completion_evidence.pop(
                    operation_id,
                    None,
                )

                record.status = OperationStatus.INDETERMINATE
                record.diagnostic_message = (
                    "Command acknowledgment deadline expired."
                )
                record.finished_at = datetime.now(timezone.utc)

                del self._acknowledgment_deadlines[
                    correlation_key
                ]


    def _expire_completion_deadlines(self) -> None:
        """Quarantine operations whose completion deadlines have expired."""

        now = monotonic()

        with self._state_lock:
            for operation_id, deadline in tuple(
                self._completion_deadlines.items()
            ):
                if now < deadline:
                    continue

                record = self._operations[operation_id]

                self._quarantine_completion_evidence(
                    operation_id
                )

                self._observed_completion_evidence.pop(
                    operation_id,
                    None,
                )

                record.status = OperationStatus.INDETERMINATE
                record.finished_at = datetime.now(timezone.utc)
                record.diagnostic_message = (
                    "Independent completion evidence deadline expired."
                )


    def _run(self) -> None:
        """Execute the dedicated Peripheral Manager worker."""

        try:
            with self._state_lock:
                self._status.started_at = datetime.now(
                    timezone.utc
                )

            LOGGER.info(
                "Peripheral Manager worker started: aircraft=%s",
                self._aircraft_id,
            )

            self._initialize_configuration()
            self._initialize_command_metadata()
            self._initialize_communication()

            with self._state_lock:
                if self._status.manager_state == ManagerState.STARTING:
                    self._status.manager_state = ManagerState.RUNNING

            LOGGER.info(
                "Peripheral Manager initialization completed: "
                "aircraft=%s state=%s communication=%s",
                self._aircraft_id,
                self.get_status().manager_state,
                self.get_status().communication_state,
            )

            while not self._stop_event.is_set():
                self._expire_acknowledgment_deadlines()
                self._expire_completion_deadlines()
                self._process_communication()
                self._expire_peripheral_evidence()
                self._process_operation_requests()
                self._process_pending_retries()
                self._process_scheduled_operations()

                self._stop_event.wait(timeout=0.1)

        except Exception as exc:
            with self._state_lock:
                self._status.manager_state = ManagerState.FAILED
                self._status.diagnostic_message = str(exc)

            LOGGER.exception(
                "Peripheral Manager worker failed: aircraft=%s",
                self._aircraft_id,
            )

        finally:
            try:
                self._shutdown_communication()

            except Exception as exc:
                with self._state_lock:
                    self._status.manager_state = ManagerState.FAILED

                    if self._status.diagnostic_message is None:
                        self._status.diagnostic_message = (
                            "Peripheral Manager cleanup error: "
                            f"{type(exc).__name__}: {exc}"
                        )

                LOGGER.exception(
                    "Peripheral Manager cleanup failed: aircraft=%s",
                    self._aircraft_id,
                )

            finally:
                with self._state_lock:
                    if self._status.manager_state != ManagerState.FAILED:
                        self._status.manager_state = ManagerState.STOPPED

                    self._status.stopped_at = datetime.now(
                        timezone.utc
                    )

                status = self.get_status()

                LOGGER.info(
                    "Peripheral Manager worker terminated: "
                    "aircraft=%s state=%s communication=%s "
                    "diagnostic=%s",
                    self._aircraft_id,
                    status.manager_state,
                    status.communication_state,
                    status.diagnostic_message,
                )


    def get_status(self) -> PeripheralManagerRuntimeStatus:
        """Return a thread-safe snapshot of manager status."""

        with self._state_lock:
            return replace(self._status)


    def get_peripherals(
        self,
    ) -> dict[str, PeripheralRuntimeStatus]:
        """Return status snapshots of all installed peripherals."""

        with self._state_lock:
            return {
                peripheral_id: replace(entry.runtime_status)
                for peripheral_id, entry in self._registry.items()
            }

    def get_peripheral_status(
        self,
        aircraft_peripheral_id: str,
    ) -> PeripheralRuntimeStatus | None:
        """Return the status snapshot of an installed peripheral."""

        with self._state_lock:
            entry = self._registry.get(
                aircraft_peripheral_id
            )

            if entry is None:
                return None

            return replace(entry.runtime_status)


    def get_operation_status(
        self,
        operation_id: str,
    ) -> PeripheralOperationRecord | None:
        """Return a thread-safe snapshot of an operation."""

        with self._state_lock:
            record = self._operations.get(operation_id)

            if record is None:
                return None

            return deepcopy(record)


    def submit_operation(
        self,
        aircraft_peripheral_id: str,
        operation_name: str,
        operation_parameters: dict[str, Any],
        *,
        operation_id: str | None = None,
        requested_at: datetime | None = None,
    ) -> str:
        """Submit an asynchronous peripheral operation request."""

        request = PeripheralOperationRequest(
            operation_id=operation_id or str(uuid4()),
            aircraft_peripheral_id=aircraft_peripheral_id,
            operation_name=operation_name,
            operation_parameters=deepcopy(operation_parameters),
            requested_at=requested_at or datetime.now(timezone.utc),
        )

        with self._state_lock:
            if self._status.manager_state != ManagerState.RUNNING:
                raise RuntimeError(
                    "Peripheral Manager is not running."
                )

            existing = self._operations.get(request.operation_id)

            if existing is not None:
                if (
                    existing.request.aircraft_peripheral_id
                    != request.aircraft_peripheral_id
                    or existing.request.operation_name
                    != request.operation_name
                    or existing.request.operation_parameters
                    != request.operation_parameters
                ):
                    raise ValueError(
                        "Conflicting peripheral operation ID."
                    )

                return request.operation_id

            self._operations[request.operation_id] = (
                PeripheralOperationRecord(request=request)
            )

            self._request_queue.put_nowait(request)

        return request.operation_id


