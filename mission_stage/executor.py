from __future__ import annotations

from enum import Enum
from typing import Any


class StageStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class OperationStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class MissionStageExecutor:
    """Coordinate an ordered sequence of operations."""

    def __init__(
        self,
        definition: dict[str, Any],
    ) -> None:
        self.definition = definition
        self.name = definition["mission_stage"]
        self.sequence = definition["sequence"]

        self.status = StageStatus.PENDING
        self.operation_index = 0
        self.operation_status = OperationStatus.PENDING
        self.diagnostic_message: str | None = None

    @property
    def current_operation(self) -> dict[str, Any] | None:
        if self.operation_index >= len(self.sequence):
            return None

        return self.sequence[self.operation_index]

    def start(self) -> None:
        if self.status != StageStatus.PENDING:
            raise RuntimeError(
                "Mission Stage has already been started."
            )

        self.status = StageStatus.RUNNING

    def interrupt(self, reason: str) -> None:
        if self.status == StageStatus.RUNNING:
            self.status = StageStatus.INTERRUPTED
            self.diagnostic_message = reason


    def operation_started(self) -> None:
        if self.status != StageStatus.RUNNING:
            raise RuntimeError(
                "Mission Stage is not running."
            )

        if self.operation_status != OperationStatus.PENDING:
            raise RuntimeError(
                "Current operation is not pending."
            )

        self.operation_status = OperationStatus.RUNNING

    def operation_completed(self) -> None:
        if self.status != StageStatus.RUNNING:
            raise RuntimeError(
                "Mission Stage is not running."
            )

        if self.operation_status != OperationStatus.RUNNING:
            raise RuntimeError(
                "Current operation is not running."
            )

        self.operation_status = OperationStatus.COMPLETED
        self.operation_index += 1

        if self.operation_index >= len(self.sequence):
            self.status = StageStatus.COMPLETED
        else:
            self.operation_status = OperationStatus.PENDING

    def operation_failed(self, reason: str) -> None:
        if self.status != StageStatus.RUNNING:
            raise RuntimeError(
                "Mission Stage is not running."
            )

        self.operation_status = OperationStatus.FAILED
        self.status = StageStatus.FAILED
        self.diagnostic_message = reason


