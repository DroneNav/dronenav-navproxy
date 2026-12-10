"""Independent peripheral control worker."""

from __future__ import annotations

import logging

from threading import Event, Thread

from .control_consumer import PeripheralControlConsumer
from .message_handler import (
    dispatch_operation_request,
    build_operation_result,
)
from .manager import PeripheralManager
from .peripheral_constants import ManagerState


LOGGER = logging.getLogger(__name__)


class PeripheralControlWorker:
    """Receive and dispatch peripheral operation requests."""

    def __init__(
        self,
        flight_execution_id: str,
        manager: PeripheralManager,
    ) -> None:
        self._flight_execution_id = flight_execution_id
        self._manager = manager
        self._pending_operations: set[str] = set()

        self._stop_event = Event()
        self._worker_thread: Thread | None = None


    def start(self) -> None:
        """Start the independent control worker."""

        self._worker_thread = Thread(
            target=self._run,
            name=(
                f"PeripheralControl-"
                f"{self._flight_execution_id}"
            ),
            daemon=False,
        )

        self._worker_thread.start()


    def stop(self) -> None:
        """Stop the control worker."""

        self._stop_event.set()

        if self._worker_thread is not None:
            self._worker_thread.join()


    def _publish_completed_operations(
        self,
        consumer: PeripheralControlConsumer,
    ) -> None:
        """Publish results for finished peripheral operations."""

        for operation_id in tuple(self._pending_operations):
            record = self._manager.get_operation_status(
                operation_id
            )

            if record is None or record.finished_at is None:
                continue

            message = build_operation_result(
                self._flight_execution_id,
                record,
            )

            consumer.publish_result(message)

            self._pending_operations.remove(operation_id)

            LOGGER.info(
                "Peripheral operation result published: "
                "operation=%s status=%s",
                operation_id,
                record.status,
            )


    def _run(self) -> None:
        """Receive and dispatch operation requests."""

        consumer = PeripheralControlConsumer(
            self._flight_execution_id
        )

        try:
            while not self._stop_event.is_set():
                state = self._manager.get_status().manager_state

                if state == ManagerState.RUNNING:
                    break

                if state != ManagerState.STARTING:
                    return

                self._stop_event.wait(0.1)

            if self._stop_event.is_set():
                return

            consumer.connect()

            LOGGER.info(
                "Peripheral control worker started: execution=%s",
                self._flight_execution_id,
            )

            while not self._stop_event.is_set():
                self._publish_completed_operations(consumer)

                method, properties, body = consumer.receive()

                if method is None:
                    self._stop_event.wait(0.1)
                    continue

                try:
                    operation_id = dispatch_operation_request(
                        body,
                        self._flight_execution_id,
                        self._manager,
                    )

                except ValueError as exc:
                    LOGGER.warning(
                        "Peripheral request rejected: %s",
                        exc,
                    )

                    consumer.reject(method.delivery_tag)
                    continue

                self._pending_operations.add(operation_id)

                consumer.acknowledge(method.delivery_tag)

                LOGGER.info(
                    "Peripheral operation submitted: operation=%s",
                    operation_id,
                )

        except Exception:
            LOGGER.exception(
                "Peripheral control worker failed: execution=%s",
                self._flight_execution_id,
            )

        finally:
            consumer.close()

            LOGGER.info(
                "Peripheral control worker stopped: execution=%s",
                self._flight_execution_id,
            )


