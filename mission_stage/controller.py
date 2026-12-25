from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..peripheral.manager import PeripheralManager
from .definition_loader import load_stage_definition
from .executor import MissionStageExecutor, StageStatus
from .flight_handler import FlightOperationHandler
from .peripheral_bindings import resolve_peripheral_bindings
from .peripheral_handler import PeripheralOperationHandler
from .parameter_validation import validate_stage_parameters
from ..simulator import TelemetryReading
from ..flight_log_service import (
    FlightProcessContext,
    append_flight_log,
)
from ..telemetry.telemetry_publisher import TelemetryPublisher


SUPPORTED_FLIGHT_OPERATIONS = frozenset({
    "establish_hover",
    "resume_mission",
})


def validate_stage_operations(
    definition: dict[str, Any],
) -> None:
    """Validate supported Mission Stage Operations."""

    for operation in definition["sequence"]:
        if operation["type"] != "flight":
            continue

        if operation["operation"] not in SUPPORTED_FLIGHT_OPERATIONS:
            raise ValueError(
                "Unsupported Flight Operation: "
                f"{operation['operation']}."
            )


@dataclass
class PreparedMissionStage:
    stage: dict[str, Any]
    executor: MissionStageExecutor
    flight_handler: FlightOperationHandler
    peripheral_handler: PeripheralOperationHandler | None


class MissionStageController:
    """Coordinate Flight and Peripheral Operations."""

    def __init__(
        self,
        peripheral_manager: PeripheralManager | None = None,
        telemetry_publisher: TelemetryPublisher | None = None,
    ) -> None:
        self.peripheral_manager = peripheral_manager
        self.telemetry_publisher = telemetry_publisher
        self.stages: list[PreparedMissionStage] = []
        self.prepared = False

    def prepare(
        self,
        mission_stages: list[dict[str, Any]],
        aircraft_id: str,
    ) -> None:
        """Prepare Mission Stages before flight execution."""

        if self.prepared:
            raise RuntimeError(
                "Mission Stage Controller is already prepared."
            )

        prepared_stages = []

        for stage in mission_stages:
            definition = load_stage_definition(
                stage["name"],
            )

            validate_stage_operations(definition)
            validate_stage_parameters(stage, definition)

            peripheral_bindings = resolve_peripheral_bindings(
                definition,
                aircraft_id,
                self.peripheral_manager,
            )

            peripheral_handler = None

            if peripheral_bindings:
                peripheral_handler = PeripheralOperationHandler(
                    self.peripheral_manager,
                    peripheral_bindings,
                )

            prepared_stages.append(
                PreparedMissionStage(
                    stage=stage,
                    executor=MissionStageExecutor(definition),
                    flight_handler=FlightOperationHandler(),
                    peripheral_handler=peripheral_handler,
                )
            )

        self.stages = prepared_stages
        self.prepared = True


    @staticmethod
    def can_continue_after_failure(
        prepared: PreparedMissionStage,
    ) -> bool:
        operation = prepared.executor.current_operation

        if operation is None:
            return False

        if operation["type"] == "peripheral":
            handler = prepared.peripheral_handler

            return (
                handler is not None
                and not handler.is_safety_critical(operation)
            )

        return operation["operation"] == "establish_hover"


    @staticmethod
    def log_stage_failure(
        context: FlightProcessContext,
        prepared: PreparedMissionStage,
    ) -> None:
        executor = prepared.executor

        append_flight_log(
            context=context,
            lifecycle_phase="in_flight",
            event_type="Mission Stage Failed",
            event_status="Warning",
            message=executor.diagnostic_message,
            details={
                "mission_stage": executor.name,
                "operation": executor.current_operation,
                "mission_sequence": prepared.stage[
                    "mission_sequence"
                ],
            },
        )


    def process(
        self,
        telemetry: TelemetryReading,
        normalized_sequence: int | None,
        request_resume,
        context: FlightProcessContext | None = None,
    ) -> None:
        """Process the current Mission Stage Operation."""

        if not self.prepared:
            raise RuntimeError(
                "Mission Stage Controller is not prepared."
            )

        for prepared in self.stages:
            if prepared.executor.status != StageStatus.FAILED:
                continue

            if not self.can_continue_after_failure(prepared):
                continue

            handler = prepared.flight_handler
            parameters = prepared.stage.get("parameters", {})
            resume_sequence = parameters.get("resume_sequence")

            if resume_sequence is None:
                continue

            if handler.resume_requested_at is not None:
                continue

            if handler.can_resume_mission(
                telemetry,
                normalized_sequence,
                prepared.stage["mission_sequence"],
            ):
                handler.request_mission_resumption(
                    resume_sequence,
                    request_resume,
                )
                return

        active_stage = next(
            (
                prepared
                for prepared in self.stages
                if prepared.executor.status == StageStatus.RUNNING
            ),
            None,
        )

        if active_stage is None:
            if not telemetry.armed or not telemetry.heartbeat_active:
                return

            if telemetry.flight_mode != "AUTO":
                return

            active_stage = next(
                (
                    prepared
                    for prepared in self.stages
                    if prepared.executor.status == StageStatus.PENDING
                    and prepared.stage["mission_sequence"]
                    == normalized_sequence
                ),
                None,
            )

            if active_stage is None:
                return

            active_stage.executor.start()

            if self.telemetry_publisher is not None and context is not None:
                self.telemetry_publisher.publish_runtime(
                    flight_execution_id=context.flight_execution_id,
                    flight_id=context.flight_id,
                    navproxy_stage="in_flight",
                    event_type="mission_stage",
                    event_status="started",
                    message=(
                        f"Mission Stage started: "
                        f"{active_stage.executor.name}."
                    ),
                    details={
                        "mission_stage": active_stage.executor.name,
                        "mission_sequence": active_stage.stage["mission_sequence"],
                    },
                )

        executor = active_stage.executor
        operation = executor.current_operation

        if operation is None:
            return

        if operation["type"] == "peripheral":
            if active_stage.peripheral_handler is None:
                executor.operation_failed(
                    "Peripheral Operation Handler is unavailable."
                )
            else:
                active_stage.peripheral_handler.process(
                    executor,
                    operation,
                )

        elif operation["operation"] == "establish_hover":
            active_stage.flight_handler.establish_hover(
                executor,
                telemetry,
                normalized_sequence,
                active_stage.stage,
            )

        elif operation["operation"] == "resume_mission":
            active_stage.flight_handler.resume_mission(
                executor,
                telemetry,
                normalized_sequence,
                active_stage.stage,
                request_resume,
            )

        if (
            executor.status == StageStatus.COMPLETED
            and self.telemetry_publisher is not None
            and context is not None
        ):
            self.telemetry_publisher.publish_runtime(
                flight_execution_id=context.flight_execution_id,
                flight_id=context.flight_id,
                navproxy_stage="in_flight",
                event_type="mission_stage",
                event_status="completed",
                message=f"Mission Stage completed: {executor.name}.",
                details={
                    "mission_stage": executor.name,
                    "mission_sequence": active_stage.stage["mission_sequence"],
                },
            )

        if (
            executor.status == StageStatus.FAILED
            and context is not None
        ):
            self.log_stage_failure(context, active_stage)

            if self.telemetry_publisher is not None:
                self.telemetry_publisher.publish_runtime(
                    flight_execution_id=context.flight_execution_id,
                    flight_id=context.flight_id,
                    navproxy_stage="in_flight",
                    event_type="mission_stage",
                    event_status="failed",
                    message=(
                        f"Mission Stage failed: {executor.name}. "
                        f"Reason: {executor.diagnostic_message}"
                    ),
                    details={
                        "mission_stage": executor.name,
                        "mission_sequence": active_stage.stage["mission_sequence"],
                        "operation": executor.current_operation,
                        "reason": executor.diagnostic_message,
                    },
                )


    def interrupt(
        self,
        reason: str,
        context: FlightProcessContext | None = None,
    ) -> None:
        """Interrupt the active Mission Stage."""

        for prepared in self.stages:
            if prepared.executor.status == StageStatus.RUNNING:
                prepared.executor.interrupt(reason)

                if (
                    self.telemetry_publisher is not None
                    and context is not None
                ):
                    self.telemetry_publisher.publish_runtime(
                        flight_execution_id=context.flight_execution_id,
                        flight_id=context.flight_id,
                        navproxy_stage="in_flight",
                        event_type="mission_stage",
                        event_status="warning",
                        message=(
                            f"Mission Stage interrupted: "
                            f"{prepared.executor.name}. Reason: {reason}"
                        ),
                        details={
                            "mission_stage": prepared.executor.name,
                            "mission_sequence": prepared.stage["mission_sequence"],
                            "reason": reason,
                        },
                    )


    def get_status(self) -> list[dict[str, Any]]:
        """Return the execution status of all Mission Stages."""

        return [
            {
                "name": prepared.executor.name,
                "mission_sequence": prepared.stage["mission_sequence"],
                "status": prepared.executor.status.value,
                "operation_index": prepared.executor.operation_index,
                "operation_status": prepared.executor.operation_status.value,
                "current_operation": (
                    prepared.executor.current_operation["operation"]
                    if prepared.executor.current_operation is not None
                    else None
                ),
                "diagnostic_message": (
                    prepared.executor.diagnostic_message
                ),
            }
            for prepared in self.stages
        ]


