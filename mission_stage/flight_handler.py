from __future__ import annotations

import time

from ..simulator import TelemetryReading
from .executor import MissionStageExecutor, OperationStatus
from .hover_confirmation import HoverConfirmation


HOVER_ESTABLISHMENT_TIMEOUT_SECONDS = 30.0
MISSION_RESUMPTION_TIMEOUT_SECONDS = 5.0


class FlightOperationHandler:
    """Execute flight operations within a Mission Stage."""

    def __init__(self) -> None:
        self.hover_confirmation = HoverConfirmation()
        self.hover_started_at: float | None = None
        self.resume_requested_at: float | None = None

    def establish_hover(
        self,
        executor: MissionStageExecutor,
        telemetry: TelemetryReading,
        normalized_sequence: int | None,
        stage: dict,
    ) -> None:
        """Confirm that the aircraft has established hover."""

        if executor.operation_status == OperationStatus.PENDING:
            self.hover_confirmation.reset()
            executor.operation_started()

        if executor.operation_status != OperationStatus.RUNNING:
            return

        if self.hover_started_at is None:
            if normalized_sequence != stage["mission_sequence"]:
                return

            self.hover_started_at = time.monotonic()

        if (
            time.monotonic() - self.hover_started_at
            >= HOVER_ESTABLISHMENT_TIMEOUT_SECONDS
        ):
            executor.operation_failed(
                "Hover establishment timed out after 30 seconds."
            )
            return

        if self.hover_confirmation.evaluate(
            telemetry,
            normalized_sequence,
            stage["mission_sequence"],
            stage["parameters"]["hold_position"],
        ):
            executor.operation_completed()


    @staticmethod
    def can_resume_mission(
        telemetry: TelemetryReading,
        normalized_sequence: int | None,
        hold_sequence: int,
    ) -> bool:
        """Determine whether mission resumption is permitted."""

        return (
            telemetry.armed
            and telemetry.heartbeat_active
            and telemetry.flight_mode == "AUTO"
            and normalized_sequence == hold_sequence
        )


    def request_mission_resumption(
        self,
        resume_sequence: int,
        request_resume,
    ) -> None:
        """Request continuation of the programmed mission."""

        self.resume_requested_at = time.monotonic()
        request_resume(resume_sequence)


    @staticmethod
    def is_mission_resumed(
        telemetry: TelemetryReading,
        normalized_sequence: int | None,
        resume_sequence: int,
    ) -> bool:
        """Confirm resumption of the programmed mission."""

        return (
            telemetry.armed
            and telemetry.heartbeat_active
            and telemetry.flight_mode == "AUTO"
            and normalized_sequence == resume_sequence
        )


    def has_resumption_timed_out(self) -> bool:
        """Determine whether mission resumption has timed out."""

        return (
            self.resume_requested_at is not None
            and time.monotonic() - self.resume_requested_at
            >= MISSION_RESUMPTION_TIMEOUT_SECONDS
        )


    def resume_mission(
        self,
        executor: MissionStageExecutor,
        telemetry: TelemetryReading,
        normalized_sequence: int | None,
        stage: dict,
        request_resume,
    ) -> None:
        """Request and confirm resumption of the programmed mission."""

        hold_sequence = stage["mission_sequence"]
        resume_sequence = stage["parameters"]["resume_sequence"]

        if executor.operation_status == OperationStatus.PENDING:
            if not self.can_resume_mission(
                telemetry,
                normalized_sequence,
                hold_sequence,
            ):
                executor.operation_failed(
                    "Aircraft is not ready for mission resumption."
                )
                return

            executor.operation_started()

            try:
                self.request_mission_resumption(
                    resume_sequence,
                    request_resume,
                )
            except (RuntimeError, OSError, ValueError) as exc:
                executor.operation_failed(
                    f"Mission resumption request failed: {exc}"
                )

            return

        if executor.operation_status != OperationStatus.RUNNING:
            return

        if self.has_resumption_timed_out():
            executor.operation_failed(
                "Mission resumption timed out after 5 seconds."
            )
            return

        if self.is_mission_resumed(
            telemetry,
            normalized_sequence,
            resume_sequence,
        ):
            executor.operation_completed()

