from typing import Any

from ..peripheral.manager import PeripheralManager
from ..peripheral.peripheral_constants import (
    OperationStatus as PeripheralOperationStatus,
)
from .executor import MissionStageExecutor, OperationStatus


class PeripheralOperationHandler:
    """Coordinate Mission Stage peripheral operations."""

    def __init__(
        self,
        peripheral_manager: PeripheralManager,
        peripheral_bindings: dict[str, str],
    ) -> None:
        self.peripheral_manager = peripheral_manager
        self.peripheral_bindings = dict(peripheral_bindings)
        self.operation_id: str | None = None


    def is_safety_critical(
        self,
        operation: dict[str, Any],
    ) -> bool:
        peripheral_id = self.peripheral_bindings.get(
            operation["peripheral"]
        )

        entry = self.peripheral_manager.get_peripherals().get(
            peripheral_id
        )

        return entry.installation.safety_critical


    def process(
        self,
        executor: MissionStageExecutor,
        operation: dict[str, Any],
    ) -> None:
        if executor.operation_status == OperationStatus.PENDING:
            identifier = operation["peripheral"]
            peripheral_id = self.peripheral_bindings.get(identifier)

            if peripheral_id is None:
                executor.operation_failed(
                    f"Unresolved peripheral binding: {identifier}."
                )
                return

            try:
                self.operation_id = (
                    self.peripheral_manager.submit_operation(
                        aircraft_peripheral_id=peripheral_id,
                        operation_name=operation["operation"],
                        operation_parameters=operation.get(
                            "parameters", {}
                        ),
                    )
                )
            except (RuntimeError, ValueError) as error:
                executor.operation_failed(str(error))
                return

            executor.operation_started()
            return

        if executor.operation_status != OperationStatus.RUNNING:
            return

        if self.operation_id is None:
            executor.operation_failed(
                "Peripheral operation ID is missing."
            )
            return

        record = self.peripheral_manager.get_operation_status(
            self.operation_id
        )

        if record is None:
            executor.operation_failed(
                "Peripheral operation record is missing."
            )
            self.operation_id = None
            return

        if record.finished_at is None:
            return

        self.operation_id = None

        if record.status == PeripheralOperationStatus.COMPLETED:
            executor.operation_completed()
        else:
            executor.operation_failed(
                record.diagnostic_message
                or f"Peripheral operation {record.status.value}."
            )


