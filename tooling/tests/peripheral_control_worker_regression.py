"""Regression tests for the peripheral control worker."""

import unittest

from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.navproxy.peripheral.control_worker import (
    PeripheralControlWorker,
)
from app.navproxy.peripheral.peripheral_constants import (
    ManagerState,
)


class PeripheralControlWorkerRegressionTests(
    unittest.TestCase
):

    @patch(
        "app.navproxy.peripheral.control_worker."
        "dispatch_operation_request"
    )
    @patch(
        "app.navproxy.peripheral.control_worker."
        "PeripheralControlConsumer"
    )
    def test_receive_and_dispatch(
        self,
        consumer_class,
        dispatch,
    ):
        manager = Mock()

        manager.get_status.return_value = SimpleNamespace(
            manager_state=ManagerState.RUNNING,
        )

        worker = PeripheralControlWorker(
            "test-execution",
            manager,
        )

        consumer = consumer_class.return_value

        method = SimpleNamespace(delivery_tag=1)
        body = b"test-request"

        dispatch.return_value = "test-operation"

        def receive():
            worker._stop_event.set()
            return method, None, body

        consumer.receive.side_effect = receive

        worker._run()

        consumer.connect.assert_called_once()

        dispatch.assert_called_once_with(
            body,
            "test-execution",
            manager,
        )

        consumer.acknowledge.assert_called_once_with(1)
        consumer.reject.assert_not_called()
        consumer.close.assert_called_once()


    @patch(
        "app.navproxy.peripheral.control_worker."
        "build_operation_result"
    )
    def test_publish_completed_operation(
        self,
        build_result,
    ):
        manager = Mock()
        consumer = Mock()

        worker = PeripheralControlWorker(
            "test-execution",
            manager,
        )

        operation_id = "test-operation"

        worker._pending_operations.add(operation_id)

        record = SimpleNamespace(
            finished_at=None,
            status="transmitted",
        )

        manager.get_operation_status.return_value = record

        worker._publish_completed_operations(consumer)

        consumer.publish_result.assert_not_called()

        self.assertIn(
            operation_id,
            worker._pending_operations,
        )

        record.finished_at = "finished"
        record.status = "completed"

        message = {"message_type": "peripheral.operation.result"}

        build_result.return_value = message

        worker._publish_completed_operations(consumer)

        build_result.assert_called_once_with(
            "test-execution",
            record,
        )

        consumer.publish_result.assert_called_once_with(
            message
        )

        self.assertNotIn(
            operation_id,
            worker._pending_operations,
        )


if __name__ == "__main__":
    unittest.main()


