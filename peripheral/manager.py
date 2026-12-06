"""Independent Peripheral Manager for NAVProxy."""

from __future__ import annotations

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
            return

        if self._communication_configuration is None:
            with self._state_lock:
                self._status.communication_diagnostic_message = (
                    "Peripheral communication configuration "
                    "has not been supplied."
                )

            return

        self._communication = PeripheralCommunication(
            self._communication_configuration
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

            return

        self._connection_opened_at = monotonic()
        self._last_heartbeat_monotonic = None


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

        with self._state_lock:
            self._status.last_heartbeat_at = observed_at

            if self._status.communication_state != (
                CommunicationState.CONNECTED
            ):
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
            self._process_peripheral_evidence(message)


    def _shutdown_communication(self) -> None:
        """Release independent peripheral communications."""

        diagnostic_message = None

        if self._communication is not None:
            try:
                self._communication.close()

            except OSError as exc:
                diagnostic_message = (
                    f"Peripheral communication cleanup error: {exc}"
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


    def _process_operation_request(
        self,
        request: PeripheralOperationRequest,
    ) -> None:
        """Validate and prepare an individual operation request."""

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

        except (
            PeripheralOperationValidationError,
            PeripheralParameterValidationError,
            CommandValidationError,
        ) as exc:
            with self._state_lock:
                record = self._operations[request.operation_id]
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


    def _run(self) -> None:
        """Execute the dedicated Peripheral Manager worker."""

        try:
            with self._state_lock:
                self._status.started_at = datetime.now(
                    timezone.utc
                )

            self._initialize_configuration()
            self._initialize_command_metadata()
            self._initialize_communication()

            with self._state_lock:
                if self._status.manager_state == ManagerState.STARTING:
                    self._status.manager_state = ManagerState.RUNNING

            while not self._stop_event.is_set():
                self._process_communication()
                self._expire_peripheral_evidence()
                self._process_operation_requests()

                self._stop_event.wait(timeout=0.1)

        except Exception as exc:
            with self._state_lock:
                self._status.manager_state = ManagerState.FAILED
                self._status.diagnostic_message = str(exc)

        finally:
            self._shutdown_communication()

            with self._state_lock:
                if self._status.manager_state != ManagerState.FAILED:
                    self._status.manager_state = ManagerState.STOPPED

                self._status.stopped_at = datetime.now(
                    timezone.utc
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
    ) -> str:
        """Submit an asynchronous peripheral operation request."""

        request = PeripheralOperationRequest(
            operation_id=str(uuid4()),
            aircraft_peripheral_id=aircraft_peripheral_id,
            operation_name=operation_name,
            operation_parameters=deepcopy(operation_parameters),
            requested_at=datetime.now(timezone.utc),
        )

        with self._state_lock:
            if self._status.manager_state != ManagerState.RUNNING:
                raise RuntimeError(
                    "Peripheral Manager is not running."
                )

            self._operations[request.operation_id] = (
                PeripheralOperationRecord(request=request)
            )

            self._request_queue.put_nowait(request)

        return request.operation_id


